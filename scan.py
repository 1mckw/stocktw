#!/usr/bin/env python3
"""Headless 台灣50 / 中型100 / 富櫃50 scanner.

Same four-point trend lines as stock-us:
  ≥4 merged wick touches, support slope ≥ 0, resistance slope ≤ 0.
  Touches within 5 bars collapse to the cluster high (resistance) or low (support).
  Anchor pivots must sit on the drawn line and inside the accepted touch segment.
  Draw from the first touch through the latest bar of the search window.
  A new scan fits the latest bars, recounts the previous chartpack line on those
  bars, and keeps the line with more touches.
Constituents stay 台灣50 / 中型100 / 富櫃50 (Yahoo .TW / .TWO).
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

try:
    import numpy as np
except ImportError:
    np = None

from server import (
    INDEX_IDS,
    INDEX_LABELS,
    PACKS_DIR,
    canonical_index,
    ensure_packs_dir,
    fetch_listed_stocks,
    http_get,
    universe_indexes,
)

PIVOT_LEFT = 3
PIVOT_RIGHT = 3
MIN_ANCHOR_GAP = 5
TOUCH_TOL_PCT = 0.0045
BREAK_TOL_PCT = 0.015
TOUCH_MERGE_BARS = 5
MAX_TOUCH_GAP_BARS = 120
RECENT_TOUCH_BARS = 60
MAX_BODY_BREAKS = 3
MAX_WICK_BREAKS = 5
MIN_TOUCHES = 4
WINDOWS = [200, 300, 400, 500, 600, 800, 1000]
CHART_WINDOW = 1000
TREND_SIGNAL_BARS = 5
HL_WINDOW = 200
HL_FRESH_BARS = 20


def today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def bars_as_of(bars: list[dict], date_str: str) -> list[dict]:
    if not date_str or not bars:
        return bars or []
    end = datetime.fromisoformat(date_str + "T23:59:59").timestamp() * 1000
    return [b for b in bars if b["t"] <= end]


def median_gap_days(bars: list[dict]) -> float:
    if not bars or len(bars) < 3:
        return float("inf")
    gaps = sorted((bars[i]["t"] - bars[i - 1]["t"]) / 86400000 for i in range(1, len(bars)))
    return gaps[len(gaps) // 2]


def price_decimals(symbol: str, sample: float) -> int:
    return 2


def parse_yahoo_bars(payload: dict, symbol: str = "") -> list[dict]:
    r = (payload.get("chart") or {}).get("result") or [None]
    r = r[0]
    if not r:
        raise ValueError("no result")
    gran = (r.get("meta") or {}).get("dataGranularity")
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    bars = []
    for i, t in enumerate(ts):
        try:
            o = q["open"][i]
            h = q["high"][i]
            l = q["low"][i]
            c = q["close"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if any(x is None for x in (o, h, l, c)):
            continue
        o, h, l, c = float(o), float(h), float(l), float(c)
        nd = price_decimals(symbol, c)
        bars.append({
            "t": int(t) * 1000,
            "o": round(o, nd),
            "h": round(h, nd),
            "l": round(l, nd),
            "c": round(c, nd),
        })
    if len(bars) < 50:
        raise ValueError("too few bars")
    if gran and gran != "1d":
        raise ValueError(f"非日線資料（gran={gran}）")
    if median_gap_days(bars) > 5:
        raise ValueError(f"非日線資料（gap≈{median_gap_days(bars):.1f}d）")
    return bars


def _is_rate_limit(err: BaseException) -> bool:
    if getattr(err, "code", None) == 429:
        return True
    msg = str(err)
    return "429" in msg or "Too Many Requests" in msg


def fetch_daily_bars(symbol: str) -> list[dict]:
    last = None
    backoff = 0.4
    for rng in ("5y", "10y"):
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            f"?interval=1d&range={rng}&includePrePost=false"
        )
        for attempt in range(4):
            try:
                raw = http_get(url, timeout=40)
                return parse_yahoo_bars(json.loads(raw.decode("utf-8")), symbol)
            except Exception as e:
                last = e
                if _is_rate_limit(e) and attempt < 3:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 8)
                    continue
                if attempt == 0:
                    time.sleep(0.15)
                break
    raise last or RuntimeError("fetch failed")


def find_pivots(bars, left, right):
    highs, lows = [], []
    n = len(bars)
    for i in range(left, n - right):
        is_h = is_l = True
        for j in range(i - left, i + right + 1):
            if j == i:
                continue
            if bars[j]["h"] >= bars[i]["h"]:
                is_h = False
            if bars[j]["l"] <= bars[i]["l"]:
                is_l = False
        if is_h:
            highs.append(i)
        if is_l:
            lows.append(i)
    return highs, lows


def line_through(i1, p1, i2, p2):
    m = (p2 - p1) / (i2 - i1)
    return {"m": m, "b": p1 - m * i1}


def y_at(line, i):
    return line["m"] * i + line["b"]


def body_top(bar):
    return max(bar["o"], bar["c"])


def body_bot(bar):
    return min(bar["o"], bar["c"])


def _tol(lp):
    return max(abs(lp) * TOUCH_TOL_PCT, 1e-9)


def is_touch_bar(bar, lp, resistance):
    """Wick tip within 0.45%, or the tip has crossed farther while the body stays inside that band."""
    tol = _tol(lp)
    wick = bar["h"] if resistance else bar["l"]
    if abs(wick - lp) <= tol:
        return True
    if body_full_cross(bar, lp, resistance):
        return False
    if bar["h"] < lp - tol or bar["l"] > lp + tol:
        return False
    if resistance:
        return body_top(bar) <= lp + tol
    return body_bot(bar) >= lp - tol


def body_full_cross(bar, lp, resistance):
    if resistance:
        return body_bot(bar) > lp
    return body_top(bar) < lp


def wick_only_cross(bar, lp, resistance):
    if body_full_cross(bar, lp, resistance):
        return False
    if resistance:
        return bar["h"] > lp and body_top(bar) <= lp
    return bar["l"] < lp and body_bot(bar) >= lp


def body_fully_held(bar, lp, resistance):
    return body_top(bar) < lp if resistance else body_bot(bar) > lp


def close_cross(bar, lp, resistance):
    return bar["c"] > lp if resistance else bar["c"] < lp


def close_beyond_tol(bar, lp, resistance):
    """突破：收盤超出趨勢線 1.5% 才算。以內的收盤改記觸碰。"""
    tol = max(abs(lp) * BREAK_TOL_PCT, 1e-9)
    return bar["c"] > lp + tol if resistance else bar["c"] < lp - tol


def close_held(bar, lp, resistance):
    return bar["c"] < lp if resistance else bar["c"] > lp


def bar_fully_held(bar, lp, resistance):
    """整根 K（含影線）在持有側：壓力最高價在線下、支撐最低價在線上。"""
    return bar["h"] < lp if resistance else bar["l"] > lp


def _touch_clusters(indices):
    if not indices:
        return []
    clusters = [[indices[0]]]
    for i in indices[1:]:
        if i - clusters[-1][-1] <= TOUCH_MERGE_BARS:
            clusters[-1].append(i)
        else:
            clusters.append([i])
    return clusters


def _cluster_rep(cluster, bars, resistance):
    """Keep the cluster extreme: resistance = highest high, support = lowest low."""
    if resistance:
        return min(cluster, key=lambda i: (-bars[i]["h"], i))
    return min(cluster, key=lambda i: (bars[i]["l"], i))


def merge_touch_indices(indices, bars, resistance):
    return [_cluster_rep(cl, bars, resistance) for cl in _touch_clusters(indices)]


def _touch_segments(indices, bars, resistance):
    merged = merge_touch_indices(indices, bars, resistance)
    if not merged:
        return []
    segs = [[merged[0]]]
    for i in merged[1:]:
        if i - segs[-1][-1] > MAX_TOUCH_GAP_BARS:
            segs.append([i])
        else:
            segs[-1].append(i)
    return segs


def _seg_key(s):
    return (len(s), s[-1] - s[0])


def choose_touch_segment(indices, min_touches, recent_lo=None, bars=None, resistance=False):
    segs = _touch_segments(indices, bars, resistance)
    if not segs:
        return {"seg": [], "fail": "touches", "touches": 0}
    enough = [s for s in segs if len(s) >= min_touches]
    if not enough:
        best = max(segs, key=_seg_key)
        return {"seg": best, "fail": "touches", "touches": len(best)}
    if recent_lo is not None:
        recent = [s for s in enough if any(i >= recent_lo for i in s)]
        if recent:
            return {"seg": max(recent, key=_seg_key)}
        best = max(enough, key=_seg_key)
        return {"seg": best, "fail": "recent", "touches": len(best)}
    return {"seg": max(enough, key=_seg_key)}


def _bar_cols(bars):
    """Parallel columns so the touch scan does not call back into dict helpers."""
    h, l, bt, bb = [], [], [], []
    for bar in bars:
        o = bar["o"]
        c = bar["c"]
        h.append(bar["h"])
        l.append(bar["l"])
        if o >= c:
            bt.append(o)
            bb.append(c)
        else:
            bt.append(c)
            bb.append(o)
    if np is None:
        return h, l, bt, bb
    return (
        np.asarray(h, dtype=np.float64),
        np.asarray(l, dtype=np.float64),
        np.asarray(bt, dtype=np.float64),
        np.asarray(bb, dtype=np.float64),
    )


def collect_raw_touches(cols, line, resistance, start_i, end_i):
    """Same hits as is_touch_bar, without a Python call per bar."""
    h, l, bt, bb = cols
    m = line["m"]
    b0 = line["b"]
    pct = TOUCH_TOL_PCT
    hits = []
    append = hits.append
    if resistance:
        for i in range(start_i, end_i + 1):
            lp = m * i + b0
            tol = abs(lp) * pct
            if tol < 1e-9:
                tol = 1e-9
            hv = h[i]
            if abs(hv - lp) <= tol:
                append(i)
                continue
            if bb[i] > lp:
                continue
            if hv < lp - tol or l[i] > lp + tol:
                continue
            if bt[i] <= lp + tol:
                append(i)
    else:
        for i in range(start_i, end_i + 1):
            lp = m * i + b0
            tol = abs(lp) * pct
            if tol < 1e-9:
                tol = 1e-9
            lv = l[i]
            if abs(lv - lp) <= tol:
                append(i)
                continue
            if bt[i] < lp:
                continue
            if h[i] < lp - tol or lv > lp + tol:
                continue
            if bb[i] >= lp - tol:
                append(i)
    return hits


def _pierce_numpy(cols, line, resistance, start_i, end_i):
    if start_i > end_i:
        return 0, 0
    h, l, bt, bb = cols
    idx = np.arange(start_i, end_i + 1, dtype=np.float64)
    lp = line["m"] * idx + line["b"]
    hv = h[start_i:end_i + 1]
    lv = l[start_i:end_i + 1]
    btv = bt[start_i:end_i + 1]
    bbv = bb[start_i:end_i + 1]
    tol = np.maximum(np.abs(lp) * TOUCH_TOL_PCT, 1e-9)
    outside = (hv < lp - tol) | (lv > lp + tol)
    if resistance:
        full = bbv > lp
        tip = np.abs(hv - lp) <= tol
        touch = tip | (~full & ~outside & (btv <= lp + tol))
        wick = ~full & ~touch & (hv > lp) & (btv <= lp)
    else:
        full = btv < lp
        tip = np.abs(lv - lp) <= tol
        touch = tip | (~full & ~outside & (bbv >= lp - tol))
        wick = ~full & ~touch & (lv < lp) & (bbv >= lp)
    return int(full.sum()), int(wick.sum())


def pierce_counts(cols, line, resistance, start_i, end_i):
    """Same body/wick counts as the dict helpers, without a Python call per bar."""
    if np is not None:
        return _pierce_numpy(cols, line, resistance, start_i, end_i)
    h, l, bt, bb = cols
    m = line["m"]
    b0 = line["b"]
    pct = TOUCH_TOL_PCT
    body_n = 0
    wick_n = 0
    if resistance:
        for i in range(start_i, end_i + 1):
            lp = m * i + b0
            if bb[i] > lp:
                body_n += 1
                continue
            tol = abs(lp) * pct
            if tol < 1e-9:
                tol = 1e-9
            hv = h[i]
            lv = l[i]
            btv = bt[i]
            if abs(hv - lp) <= tol:
                continue
            if hv < lp - tol or lv > lp + tol:
                if hv > lp and btv <= lp:
                    wick_n += 1
                continue
            if btv <= lp + tol:
                continue
            if hv > lp and btv <= lp:
                wick_n += 1
    else:
        for i in range(start_i, end_i + 1):
            lp = m * i + b0
            if bt[i] < lp:
                body_n += 1
                continue
            tol = abs(lp) * pct
            if tol < 1e-9:
                tol = 1e-9
            hv = h[i]
            lv = l[i]
            bbv = bb[i]
            if abs(lv - lp) <= tol:
                continue
            if hv < lp - tol or lv > lp + tol:
                if lv < lp and bbv >= lp:
                    wick_n += 1
                continue
            if bbv >= lp - tol:
                continue
            if lv < lp and bbv >= lp:
                wick_n += 1
    return body_n, wick_n


def _line_score(L):
    return (len(L["touches"]), L.get("_span", 0), -L["touches"][0])


def pack_line(bars, line, kind, touches, body_n, wick_n, lookback, *, pivots=None):
    n = len(bars)
    first_i, last_touch = touches[0], touches[-1]
    span = last_touch - first_i
    typ = "uptrend" if kind == "support" else "downtrend"
    label = "向上趨勢線" if kind == "support" else "向下趨勢線"
    out = {
        "kind": kind,
        "line": line,
        "touches": touches,
        "bodyBreaks": body_n,
        "wickBreaks": wick_n,
        "start": max(0, n - lookback),
        "drawFrom": first_i,
        "drawTo": n - 1,
        "windowSize": lookback,
        "score": len(touches) * 10 + span * 0.01,
        "_span": span,
        "label": label,
        "type": typ,
    }
    if pivots is not None:
        out["pivots"] = list(pivots)
    return out


def _arg_hl_extreme(bars, start, end, kind):
    i = start
    for j in range(start + 1, end):
        if kind == "low":
            if bars[j]["l"] <= bars[i]["l"]:
                i = j
        elif bars[j]["h"] >= bars[i]["h"]:
            i = j
    return i


def _pack_hl_level(bars, kind, idx, lookback):
    px = bars[idx]["l"] if kind == "support" else bars[idx]["h"]
    line = {"m": 0.0, "b": px}
    resistance = kind == "resistance"
    body_n, wick_n = pierce_counts(_bar_cols(bars), line, resistance, idx + 1, len(bars) - 1)
    packed = pack_line(bars, line, kind, [idx], body_n, wick_n, lookback)
    packed["label"] = "200低" if kind == "support" else "200高"
    packed["type"] = "hlLow" if kind == "support" else "hlHigh"
    packed["drawFrom"] = idx
    packed["drawTo"] = len(bars) - 1
    return packed


def _analyze_hl200(bars):
    """Highest and lowest in the 200 bars before the latest 20, drawn flat through those 20 bars."""
    n = len(bars)
    struct_to = n - HL_FRESH_BARS
    struct_from = max(0, struct_to - HL_WINDOW)
    span = struct_to - struct_from
    if n < HL_FRESH_BARS + 20 or span < 20:
        return None
    hi_i = _arg_hl_extreme(bars, struct_from, struct_to, "high")
    lo_i = _arg_hl_extreme(bars, struct_from, struct_to, "low")
    return {
        "up": _pack_hl_level(bars, "support", lo_i, HL_WINDOW),
        "down": _pack_hl_level(bars, "resistance", hi_i, HL_WINDOW),
        "window": HL_WINDOW,
    }


def _apply_hl_fallback(analysis, bars):
    """A side with no trend line gets that side's 200-bar high or low."""
    if not analysis:
        return analysis
    need_up = not analysis.get("up")
    need_down = not analysis.get("down")
    if not need_up and not need_down:
        return analysis
    hl = _analyze_hl200(bars)
    if not hl:
        return analysis
    why = dict(analysis.get("why") or {})
    if need_up and hl.get("up"):
        analysis["up"] = hl["up"]
        why["support"] = None
    if need_down and hl.get("down"):
        analysis["down"] = hl["down"]
        why["resistance"] = None
    if not analysis.get("window") and hl.get("window"):
        analysis["window"] = hl["window"]
    analysis["why"] = why
    return analysis


def _empty_miss():
    return {"rank": -1, "tried": 0, "maxTouches": 0, "fail": None, "bodyN": 0, "wickN": 0, "touches": 0}


def _note_miss(miss, ev):
    miss["tried"] += 1
    t = int(ev.get("touches") or 0)
    if t > miss["maxTouches"]:
        miss["maxTouches"] = t
    rank = t * 10 + (
        3 if ev.get("fail") == "breaks" else 2 if ev.get("fail") in ("recent", "pivots") else 1
    )
    if rank < miss["rank"]:
        return
    miss["rank"] = rank
    miss["fail"] = ev.get("fail")
    miss["bodyN"] = int(ev.get("bodyN") or 0)
    miss["wickN"] = int(ev.get("wickN") or 0)
    miss["touches"] = t


def _merge_miss(into, frm):
    if not frm or frm.get("tried", 0) <= 0:
        return into
    if frm["rank"] > into["rank"]:
        return dict(frm)
    if frm["maxTouches"] > into["maxTouches"]:
        into["maxTouches"] = frm["maxTouches"]
    into["tried"] += frm["tried"]
    return into


def format_why(kind, miss, no_window=False):
    side = "壓力" if kind == "resistance" else "支撐"
    if no_window:
        return f"{side}不成線：做線資料不足（少於 80 根）"
    if not miss or miss.get("tried", 0) <= 0:
        return f"{side}不成線：沒有可用樞軸錨點"
    if miss.get("fail") == "breaks":
        bits = []
        if miss["bodyN"] > MAX_BODY_BREAKS:
            bits.append(f"實體穿越 {miss['bodyN']}（最多 {MAX_BODY_BREAKS}）")
        if miss["wickN"] > MAX_WICK_BREAKS:
            bits.append(f"引線穿越 {miss['wickN']}（最多 {MAX_WICK_BREAKS}）")
        return f"{side}不成線：{'、'.join(bits) or '穿越過多'}"
    if miss.get("fail") == "recent":
        return f"{side}不成線：最新 {RECENT_TOUCH_BARS} 根沒有觸點"
    if miss.get("fail") == "pivots":
        return f"{side}不成線：樞點未同時符合趨勢線規範"
    if miss.get("maxTouches", 0) < MIN_TOUCHES:
        return f"{side}不成線：觸點不足（最長 {miss.get('maxTouches', 0)} 點，需 ≥{MIN_TOUCHES}）"
    return f"{side}不成線：未通過四點成線規則"


def _pivots_on_line(bars, line, resistance, raw, seg, pivots):
    """Pivots that belong to this touch segment and still sit on the drawn line."""
    rep_of = {}
    for cl in _touch_clusters(raw):
        rep = _cluster_rep(cl, bars, resistance)
        for i in cl:
            rep_of[i] = rep
    seg_set = set(seg)
    used = []
    for p in pivots or []:
        rep = rep_of.get(p)
        if rep is None or rep not in seg_set:
            continue
        if not is_touch_bar(bars[p], y_at(line, p), resistance):
            continue
        used.append(p)
    return used


def evaluate_candidate(
    bars, cols, line, kind, win_lo, lookback,
    min_touches=None, require_recent=True, anchors=None, pivots=None, raw=None,
):
    min_touches = MIN_TOUCHES if min_touches is None else min_touches
    n = len(bars)
    last_i = n - 1
    resistance = kind == "resistance"
    if raw is None:
        raw = collect_raw_touches(cols, line, resistance, win_lo, last_i)
    recent_lo = (last_i - (RECENT_TOUCH_BARS - 1)) if (require_recent and RECENT_TOUCH_BARS > 0) else None
    picked = choose_touch_segment(raw, min_touches, recent_lo, bars, resistance)
    if picked.get("fail"):
        return {"fail": picked["fail"], "touches": picked.get("touches", 0)}
    seg = picked["seg"]
    first_i = seg[0]
    body_n, wick_n = pierce_counts(cols, line, resistance, first_i + 1, last_i)
    if body_n > MAX_BODY_BREAKS or wick_n > MAX_WICK_BREAKS:
        return {"fail": "breaks", "touches": len(seg), "bodyN": body_n, "wickN": wick_n}
    used = _pivots_on_line(bars, line, resistance, raw, seg, pivots)
    if anchors and any(a not in used for a in anchors):
        return {"fail": "pivots", "touches": len(seg)}
    packed = pack_line(
        bars, line, kind, seg, body_n, wick_n, lookback, pivots=used,
    )
    return {"line": packed}


def _pivots_in_lookback(bars, lookback):
    start_idx = max(0, len(bars) - lookback)
    slice_b = bars[start_idx:]
    highs, lows = find_pivots(slice_b, PIVOT_LEFT, PIVOT_RIGHT)
    return [i + start_idx for i in highs], [i + start_idx for i in lows]


def _pair_lines(bars, pts, kind):
    price = "l" if kind == "support" else "h"
    lines = []
    for a in range(len(pts)):
        i1 = pts[a]
        p1 = bars[i1][price]
        for c in range(a + 1, len(pts)):
            i2 = pts[c]
            if i2 - i1 < MIN_ANCHOR_GAP:
                continue
            p2 = bars[i2][price]
            if kind == "support" and p2 < p1:
                continue
            if kind == "resistance" and p2 > p1:
                continue
            lines.append((i1, i2, line_through(i1, p1, i2, p2)))
    return lines


def _batch_raw_touches(cols, lines, resistance, start_i, end_i):
    """Touch indexes for many lines at once. Same rules as collect_raw_touches."""
    h, l, bt, bb = cols
    idx = np.arange(start_i, end_i + 1, dtype=np.float64)
    hv = h[start_i:end_i + 1]
    lv = l[start_i:end_i + 1]
    btv = bt[start_i:end_i + 1]
    bbv = bb[start_i:end_i + 1]
    found = []
    for off in range(0, len(lines), 4096):
        chunk = lines[off:off + 4096]
        m = np.fromiter((ln["m"] for _, _, ln in chunk), dtype=np.float64, count=len(chunk))
        b0 = np.fromiter((ln["b"] for _, _, ln in chunk), dtype=np.float64, count=len(chunk))
        lp = m[:, None] * idx[None, :] + b0[:, None]
        tol = np.maximum(np.abs(lp) * TOUCH_TOL_PCT, 1e-9)
        outside = (hv < lp - tol) | (lv > lp + tol)
        if resistance:
            tip = np.abs(hv - lp) <= tol
            full = bbv > lp
            body = btv <= lp + tol
        else:
            tip = np.abs(lv - lp) <= tol
            full = btv < lp
            body = bbv >= lp - tol
        hit = tip | (~full & ~outside & body)
        for row in hit:
            ix = np.flatnonzero(row)
            found.append((ix + start_i).tolist() if ix.size else [])
    return found


def collect_side_line(bars, lookback, kind, min_touches=None, require_recent=True, cols=None):
    n = len(bars)
    actual = min(lookback, n)
    win_lo = n - actual
    highs, lows = _pivots_in_lookback(bars, actual)
    pts = lows if kind == "support" else highs
    if cols is None:
        cols = _bar_cols(bars)
    pairs = _pair_lines(bars, pts, kind)
    raws = None
    if np is not None and pairs:
        raws = _batch_raw_touches(cols, pairs, kind == "resistance", win_lo, n - 1)
    best = None
    miss = _empty_miss()
    for k, (i1, i2, line) in enumerate(pairs):
        ev = evaluate_candidate(
            bars, cols, line, kind, win_lo, actual,
            min_touches=min_touches, require_recent=require_recent,
            anchors=(i1, i2), pivots=pts,
            raw=None if raws is None else raws[k],
        )
        cand = ev.get("line")
        if cand is None:
            _note_miss(miss, ev)
            continue
        if best is None or _line_score(cand) > _line_score(best):
            best = cand
    return best, miss


def _analyze_once(bars, windows=None):
    windows = list(windows or WINDOWS)
    n = len(bars)
    found = {}
    why = {"support": None, "resistance": None}

    def search_kind(kind, min_touches=None, require_recent=True):
        miss = _empty_miss()
        windows_tried = 0
        cols = _bar_cols(bars)
        for lookback in windows:
            actual = min(lookback, n)
            if actual < 80 and lookback >= 80:
                continue
            windows_tried += 1
            line, got_miss = collect_side_line(
                bars, actual, kind, min_touches=min_touches, require_recent=require_recent, cols=cols
            )
            if line:
                return line, None, windows_tried
            miss = _merge_miss(miss, got_miss)
            if actual >= n:
                break
        return None, miss, windows_tried

    for kind in ("support", "resistance"):
        line, miss, windows_tried = search_kind(kind)
        if line:
            found[kind] = line
        else:
            why[kind] = format_why(kind, miss, windows_tried == 0)
    up = found.get("support")
    down = found.get("resistance")
    used = None
    for L in (up, down):
        if L and L.get("windowSize"):
            used = L["windowSize"] if used is None else max(used, L["windowSize"])
    return {"up": up, "down": down, "window": used, "why": why}


def _fit_key(L, skip):
    return (len(L.get("touches") or []), len(L.get("pivots") or []), -int(skip))


def analyze_symbol(bars, windows=None):
    """Fit each side, then retry cutting the latest 1–10 bars. Prefer more touches, then more pivots, then fewer bars cut."""
    best = {"support": None, "resistance": None}
    why = {"support": None, "resistance": None}
    for extra in range(11):
        if len(bars) - extra < 80:
            break
        fit = bars if extra == 0 else bars[:-extra]
        got = _analyze_once(fit, windows)
        for kind, key in (("support", "up"), ("resistance", "down")):
            L = got.get(key)
            if not L:
                if best[kind] is None:
                    why[kind] = (got.get("why") or {}).get(kind)
                continue
            cand = (_fit_key(L, extra), extra, L)
            prev = best[kind]
            if prev is None or cand[0] > prev[0]:
                best[kind] = cand
    chosen = {}
    for kind, key in (("support", "up"), ("resistance", "down")):
        if not best[kind]:
            chosen[key] = None
            continue
        L = dict(best[kind][2])
        L["fitSkip"] = best[kind][1]
        chosen[key] = L
    up, down = chosen.get("up"), chosen.get("down")
    used = None
    for L in (up, down):
        if L and L.get("windowSize"):
            used = L["windowSize"] if used is None else max(used, L["windowSize"])
    return _apply_hl_fallback({"up": up, "down": down, "window": used, "why": why}, bars)


def shift_line(L, offset: int):
    """Map line indices from a longer bar series onto a suffix of `offset` fewer bars."""
    if not L or offset <= 0:
        return L
    line = L.get("line")
    if line:
        line = {"m": line["m"], "b": line["b"] + line["m"] * offset}
    touches = [i - offset for i in (L.get("touches") or []) if i >= offset]
    out = dict(L)
    out["line"] = line
    out["touches"] = touches
    if L.get("pivots") is not None:
        out["pivots"] = [i - offset for i in L["pivots"] if i >= offset]
    for key in ("start", "drawFrom", "drawTo"):
        if out.get(key) is not None:
            out[key] = out[key] - offset
    return out


def shift_analysis(analysis: dict, offset: int) -> dict:
    if offset <= 0:
        return analysis
    return {
        "window": analysis.get("window"),
        "up": shift_line(analysis.get("up"), offset),
        "down": shift_line(analysis.get("down"), offset),
        "why": analysis.get("why"),
    }


def slim_line(L):
    if not L:
        return None
    return {
        "kind": L.get("kind"),
        "line": L.get("line"),
        "touches": L.get("touches"),
        "bodyBreaks": L.get("bodyBreaks"),
        "wickBreaks": L.get("wickBreaks"),
        "start": L.get("start"),
        "drawFrom": L.get("drawFrom"),
        "drawTo": L.get("drawTo"),
        "windowSize": L.get("windowSize"),
        "score": L.get("score"),
        "label": L.get("label"),
        "type": L.get("type"),
        "pivots": L.get("pivots"),
        "fitSkip": L.get("fitSkip") or 0,
        **({"keptFrom": L["keptFrom"]} if L.get("keptFrom") else {}),
    }


def _is_trend_line(L) -> bool:
    if not L or not L.get("line"):
        return False
    if L.get("type") in ("hlLow", "hlHigh", "creek", "ice"):
        return False
    return L.get("kind") in ("support", "resistance")


def _align_shift(prev_bars, next_bars):
    """prev_index - shift = next_index for the same bar time."""
    if not prev_bars or not next_bars:
        return None
    index = {}
    for i, bar in enumerate(prev_bars):
        t = bar.get("t")
        if t is not None and t not in index:
            index[t] = i
    for j, bar in enumerate(next_bars):
        t = bar.get("t")
        if t in index:
            return index[t] - j
    return None


def _project_line(L, shift, n):
    line = L.get("line") or {}
    m = float(line.get("m") or 0)
    b = float(line.get("b") or 0)
    out = dict(L)
    out["line"] = {"m": m, "b": b + m * shift}

    def move(xs):
        return [i - shift for i in (xs or []) if 0 <= (i - shift) < n]

    out["touches"] = move(L.get("touches"))
    if L.get("pivots") is not None:
        out["pivots"] = move(L["pivots"])
    for key in ("start", "drawFrom", "drawTo"):
        if out.get(key) is not None:
            out[key] = out[key] - shift
    return out


def _recount_line(bars, L):
    """Re-apply touch, break, and pivot rules to a carried line on the latest bars."""
    if not _is_trend_line(L):
        return None
    n = len(bars)
    if n < 80:
        return None
    kind = L["kind"]
    lookback = int(L.get("windowSize") or n)
    lookback = max(80, min(lookback, n))
    win_lo = n - lookback
    highs, lows = _pivots_in_lookback(bars, lookback)
    pts = lows if kind == "support" else highs
    ev = evaluate_candidate(
        bars, _bar_cols(bars), L["line"], kind, win_lo, lookback,
        require_recent=True, anchors=None, pivots=pts,
    )
    line = ev.get("line")
    if not line:
        return None
    if L.get("fitSkip"):
        line["fitSkip"] = L["fitSkip"]
    line["keptFrom"] = "previous"
    return line


def _pick_line(fresh, carried):
    """More recounted touches wins. Equal touches: more pivots, then the fresh line."""
    fresh_ok = fresh if _is_trend_line(fresh) else None
    if carried is None:
        return fresh
    if fresh_ok is None:
        return carried
    fresh_n = len(fresh_ok.get("touches") or [])
    carried_n = len(carried.get("touches") or [])
    if carried_n != fresh_n:
        return carried if carried_n > fresh_n else fresh_ok
    if len(carried.get("pivots") or []) > len(fresh_ok.get("pivots") or []):
        return carried
    return fresh_ok


def merge_with_previous(bars, analysis, prev_row):
    if not analysis or not prev_row or not prev_row.get("bars"):
        return analysis
    shift = _align_shift(prev_row.get("bars") or [], bars)
    if shift is None:
        return analysis
    prev_a = prev_row.get("analysis") or {}
    out = dict(analysis)
    why = dict(analysis.get("why") or {})
    n = len(bars)
    for key, kind in (("up", "support"), ("down", "resistance")):
        carried = None
        prev_L = prev_a.get(key)
        if _is_trend_line(prev_L):
            carried = _recount_line(bars, _project_line(prev_L, shift, n))
        chosen = _pick_line(analysis.get(key), carried)
        out[key] = chosen
        if chosen is not analysis.get(key) and _is_trend_line(chosen):
            why[kind] = None
    out["why"] = why
    used = None
    for L in (out.get("up"), out.get("down")):
        if L and L.get("windowSize"):
            used = L["windowSize"] if used is None else max(used, L["windowSize"])
    if used is not None:
        out["window"] = used
    return out


def load_previous_rows(out: Path, index: str, date_str: str) -> dict:
    """Latest saved pack for this index on or before date_str, including shards."""
    by_date: dict[str, list[Path]] = {}
    for fp in out.glob("*.json"):
        stem = fp.stem
        if stem == "manifest" or len(stem) < 11:
            continue
        date = stem[-10:]
        if not (len(date) == 10 and date[4] == "-" and date[7] == "-"):
            continue
        if canonical_index(stem) != index or date > date_str:
            continue
        by_date.setdefault(date, []).append(fp)
    if not by_date:
        return {}
    rows = {}
    for fp in by_date[max(by_date)]:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        for row in data.get("results") or []:
            sym = row.get("symbol")
            if sym and row.get("bars") and row.get("analysis") and sym not in rows:
                rows[sym] = row
    return rows


def _scan_one(payload: tuple) -> dict:
    sym, name, indexes, date_str, sleep_s = payload
    try:
        full = fetch_daily_bars(sym)
        bars = bars_as_of(full, date_str)
        if len(bars) < 50:
            raise ValueError("該日期前資料不足")
        analysis = analyze_symbol(bars)
        if len(bars) > CHART_WINDOW:
            analysis = shift_analysis(analysis, len(bars) - CHART_WINDOW)
            bars = bars[-CHART_WINDOW:]
        if sleep_s > 0:
            time.sleep(sleep_s)
        return {
            "symbol": sym,
            "name": name,
            "index": indexes[0] if indexes else None,
            "indexes": list(indexes),
            "bars": bars,
            "analysis": {
                "window": analysis["window"],
                "up": slim_line(analysis["up"]),
                "down": slim_line(analysis["down"]),
                "why": analysis.get("why"),
            },
        }
    except Exception as e:
        print(f"  fail {sym}: {e}", flush=True)
        time.sleep(sleep_s if sleep_s > 0 else 0.4)
        return {
            "symbol": sym,
            "name": name,
            "index": indexes[0] if indexes else None,
            "indexes": list(indexes),
            "error": str(e),
        }


def scan_listed(date_str: str, sleep_s: float, index: str, workers: int, out: Path) -> list[dict]:
    stocks = fetch_listed_stocks(refresh=True)
    stocks = [s for s in stocks if universe_indexes(s.get("indexes"))]
    want = canonical_index(index) if index and index != "all" else ""
    if want in INDEX_IDS:
        stocks = [s for s in stocks if want in universe_indexes(s.get("indexes"))]
    payloads = []
    for stock in stocks:
        idxs = [canonical_index(x) for x in (stock.get("indexes") or []) if canonical_index(x) in INDEX_IDS]
        payloads.append((stock["symbol"], stock.get("name") or "", idxs, date_str, sleep_s))
    rows_by_sym = {}
    total = len(payloads)
    if workers <= 1:
        for i, payload in enumerate(payloads, 1):
            row = _scan_one(payload)
            rows_by_sym[row["symbol"]] = row
            print(f"[{i}/{total}] {row['symbol']} {row.get('name') or ''}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_scan_one, payload) for payload in payloads]
            for i, fut in enumerate(as_completed(futs), 1):
                row = fut.result()
                rows_by_sym[row["symbol"]] = row
                print(f"[{i}/{total}] {row['symbol']} {row.get('name') or ''}", flush=True)
    results = [rows_by_sym[p[0]] for p in payloads if p[0] in rows_by_sym]
    previous = {}
    for idx in INDEX_IDS:
        for sym, row in load_previous_rows(out, idx, date_str).items():
            prev = previous.get(sym)
            if not prev or (not prev.get("bars") and row.get("bars")):
                previous[sym] = row
    if previous:
        kept = 0
        for row in results:
            prev = previous.get(row.get("symbol"))
            if not prev or not row.get("bars") or not row.get("analysis"):
                continue
            merged = merge_with_previous(row["bars"], row["analysis"], prev)
            row["analysis"] = {
                "window": merged.get("window"),
                "up": slim_line(merged.get("up")),
                "down": slim_line(merged.get("down")),
                "why": merged.get("why"),
            }
            for key in ("up", "down"):
                L = row["analysis"].get(key) or {}
                if L.get("keptFrom") == "previous":
                    kept += 1
        print(f"compared previous chartpack · kept {kept} lines", flush=True)
    saved_at = datetime.now(timezone.utc).isoformat()
    by_index = {k: [] for k in INDEX_IDS}
    for row in results:
        for idx in row.get("indexes") or []:
            if idx in by_index and (not want or idx == want):
                by_index[idx].append(row)
    packs = []
    for idx in INDEX_IDS:
        rows = by_index[idx]
        if not rows:
            continue
        packs.append({
            "date": date_str,
            "index": idx,
            "indexLabel": INDEX_LABELS[idx],
            "savedAt": saved_at,
            "count": sum(1 for r in rows if r.get("bars")),
            "results": rows,
        })
    ok = sum(1 for row in results if "error" not in row)
    print(f"scan ok {ok}/{total} · packs {len(packs)}", flush=True)
    return packs


def recent_signal(row: dict, lookback: int = TREND_SIGNAL_BARS) -> str:
    bars = row.get("bars") or []
    analysis = row.get("analysis") or {}
    if not bars:
        return row.get("error") or "無資料"
    n = len(bars)
    frm = max(0, n - lookback)
    breakout = touch = reclaim = False
    for key in ("up", "down"):
        L = analysis.get(key)
        if not L or not L.get("line"):
            continue
        if L.get("type") in ("hlLow", "hlHigh"):
            continue
        resistance = L.get("kind") == "resistance"
        body_broke_at = -1
        for i in range(frm, n):
            y = y_at(L["line"], i)
            bar = bars[i]
            close_brk = close_cross(bar, y, resistance)
            beyond = close_beyond_tol(bar, y, resistance)
            wick_brk = wick_only_cross(bar, y, resistance)
            if beyond:
                breakout = True
            elif close_brk:
                touch = True
            if close_brk and body_broke_at < 0:
                body_broke_at = i
            elif not close_brk and not wick_brk and is_touch_bar(bar, y, resistance):
                touch = True
            if body_broke_at >= 0 and i > body_broke_at and bar_fully_held(bar, y, resistance):
                reclaim = True
    if reclaim:
        return "收回"
    if breakout:
        return "突破"
    if touch:
        return "觸碰"
    return ""


def display_code(symbol: str) -> str:
    s = str(symbol or "")
    upper = s.upper()
    for suf in (".TWO", ".TW"):
        if upper.endswith(suf):
            return s[: -len(suf)]
    return s


def write_latest_md(out: Path, packs: list[dict]) -> None:
    lines = ["# 最新掃描", ""]
    for pack in packs:
        lines.append(f"## {pack.get('indexLabel') or pack.get('index')} · {pack.get('date')}")
        lines.append("")
        lines.append(f"可用圖表 **{pack.get('count', 0)}** 檔。在 GitHub Pages 開啟掃描器檢視圖表。")
        lines.append("")
        lines.append("| 代號 | 名稱 | 近 5 根 | 線 |")
        lines.append("| --- | --- | --- | --- |")
        for r in pack.get("results") or []:
            sig = recent_signal(r) if r.get("bars") else (r.get("error") or "無資料")
            a = r.get("analysis") or {}
            labels = []
            for key in ("up", "down"):
                L = a.get(key)
                if L and L.get("label"):
                    labels.append(L["label"])
            lines.append(
                f"| {display_code(r.get('symbol'))} | {r.get('name') or ''} | {sig or '—'} | {' / '.join(labels) or '—'} |"
            )
        lines.append("")
    (out.parent / "LATEST.md").write_text("\n".join(lines), encoding="utf-8")


def write_manifest(out: Path) -> dict:
    packs = []
    for fp in sorted(out.glob("*.json"), reverse=True):
        name = fp.stem
        if name == "manifest" or len(name) < 12:
            continue
        date = name[-10:]
        index = name[:-11]
        if not (len(date) == 10 and date[4] == "-" and date[7] == "-"):
            continue
        if canonical_index(index) not in INDEX_IDS:
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        canon = canonical_index(data.get("index") or index)
        packs.append({
            "index": data.get("index") or index,
            "date": data.get("date") or date,
            "file": fp.name,
            "label": data.get("indexLabel") or INDEX_LABELS.get(canon) or index,
            "count": data.get("count", 0),
        })
    packs.sort(key=lambda x: (x["date"], x["index"]), reverse=True)
    manifest = {"packs": packs}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    p = argparse.ArgumentParser(description="Scan 台灣50 / 中型100 / 富櫃50 daily trend lines")
    p.add_argument("--index", default="all", help="all | tw50 | mid100 | otc50")
    p.add_argument("--date", default="", help="YYYY-MM-DD (UTC today if empty)")
    p.add_argument("--sleep", type=float, default=0.15, help="delay after each successful Yahoo request")
    p.add_argument("--workers", type=int, default=2, help="parallel symbol workers (1 = sequential)")
    p.add_argument("--out", default="", help="output directory (default chartpacks/)")
    args = p.parse_args()
    want = (args.index or "all").strip()
    if want != "all" and canonical_index(want) not in INDEX_IDS:
        raise SystemExit(f"unknown index {want}")
    date_str = args.date.strip() or today_iso()
    out = Path(args.out) if args.out else PACKS_DIR
    out.mkdir(parents=True, exist_ok=True)
    ensure_packs_dir()
    written = scan_listed(date_str, args.sleep, want, max(1, args.workers), out)
    for pack in written:
        fp = out / f"{pack['index']}-{date_str}.json"
        fp.write_text(json.dumps(pack, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"wrote {fp} · {pack['count']} ok", flush=True)
    write_manifest(out)
    write_latest_md(out, written)
    print("wrote chartpacks/manifest.json and LATEST.md", flush=True)


if __name__ == "__main__":
    main()
