# stocktw

**台灣50、中型100、富櫃50** 日線掃描器：沿用 [stock-us](https://github.com/1mckw/stock-us) 現在這套四點成線（觸點合併、收盤超出 1.5% 才算突破、觸點較多的前一條線會留下）。商品仍是這三個指數。代號旁顯示公司名稱（Yahoo 上市 `.TW`、上櫃 `.TWO`）。

## 本機執行

```bash
python server.py
```

瀏覽器開啟 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)

- `server.py`：靜態頁面、Yahoo 圖表代理、成分股名單、Chartpack 存檔
- `listed.json`：台灣50 / 中型100 / 富櫃50 代號與公司名稱
- `ndx100-scanner.html`：掃描與圖表 UI（含手機版面）；可用 ALL / 台灣50 / 中型100 / 富櫃50 篩選
- `scan.py`：無介面掃描（與網頁同一套規則）。Chartpack 最多最近 1000 根、不存成交量；預覽預設 400 根

```bash
python scan.py
python scan.py --index tw50
```

## GitHub Actions / Pages

在 GitHub 跑 **Actions → Scan → Run workflow**，會掃描三個指數並更新網站。

平日自動三次（台北時間）：**08:00 開盤前**、**11:00 盤中**、**14:00 收盤後**。

- 表格：[LATEST.md](https://github.com/1mckw/stocktw/blob/main/LATEST.md)
- 圖表站：[https://1mckw.github.io/stocktw/](https://1mckw.github.io/stocktw/)

第一次請到倉庫 **Settings → Pages → Source: GitHub Actions**。環境 `github-pages` 若出現等待審核，按 Approve。
