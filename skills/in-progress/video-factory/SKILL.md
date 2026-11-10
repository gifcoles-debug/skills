---
name: video-factory
description: AI 影視剪輯工廠 — turn raw footage (毛片) into a long-form edit, vertical shorts and a highlight reel with subtitles, transitions, filters/LUT colour, music and logo, fully local (ffmpeg + Whisper). Use when the user wants to edit / cut / 剪片 / 剪輯 a video, add 字幕 or captions, make Reels / Shorts / TikTok / 短影音 from a long video, 抓精華 / highlights, add 轉場 / 濾鏡 / 調色, remove silences or NG takes, process the 01_毛片 folder, set up or fix the video factory, or change its 設定.
---

# AI 影視剪輯工廠

一條本機剪輯產線：**毛片 → 整理素材 → 語音辨識（字幕）→ 分析（停頓、音量高點、場景）→ 規劃（你＝AI 剪輯師）→ 算圖 → 成品**。
成品每支影片三種：**長片**（剪掉停頓／NG、字幕、章節轉場、濾鏡）、**短片**（9:16、逐字變色大字幕、上方標題）、**精華**（多段＋輪流轉場＋配樂）。

完整中文規劃與每個設定的意義：[使用說明.md](./使用說明.md)。程式都在這個資料夾，不需要網路服務（第一次下載語音模型除外）。

## 指令

`VF` = `~/.video-factory/bin/vf`（Windows：`%USERPROFILE%\.video-factory\bin\vf.cmd`）。不存在 → 先做「安裝」。

| 指令 | 用途 |
|---|---|
| `VF doctor` | 檢查 ffmpeg／套件／硬體，推薦語音模型 |
| `VF run <影片或資料夾> --until analyze` | 整理＋辨識＋分析，停下來給你規劃 |
| `VF plan <工作> --ai <檔案>` | 套用你寫的 ai_plan.json（會驗證、對齊句子邊界） |
| `VF render <工作> [--only long,shorts,highlights]` | 依 plan.json 算圖、交付到 03_成品 |
| `VF run <影片>` | 一鍵全自動（內部用 `claude -p` 當剪輯師；失敗就用內建規則） |
| `VF inbox` / `VF watch` | 處理 01_毛片 現有的 / 持續監看（手機上傳） |
| `VF preview <影片>` | 縮圖總覽 PNG，用 Read 看畫面 |
| `VF status`、`VF clean` | 工作清單、清暫存大檔 |

`<工作>` 是工作名稱（影片檔名或資料夾名）或 `~/.video-factory/work/<名稱>` 路徑。

## 安裝（第一次）

1. 跟使用者說你要安裝什麼（ffmpeg、Python 套件、約 1–3 GB 語音模型），然後執行 `python3 <這個資料夾>/install.py --yes`（Windows 用 `py`）。它會印出這台電腦找到的雲端同步資料夾。
2. 問使用者工廠資料夾要放哪裡：**要用手機上傳就放進 Google 雲端硬碟／iCloud／Dropbox 的同步資料夾**，否則放家目錄。用 `VF init "<路徑>"` 建立（會記住成為預設）。
3. 跑 `VF doctor`。有 ❌ 就照提示修（常見：ffmpeg 缺 libass → Mac 用 homebrew-ffmpeg tap、Windows 用 `winget install Gyan.FFmpeg`）。修到沒有 ❌ 為止。
4. 想要開機自動監看：`VF autostart install`（Mac 用 launchd、Windows 用啟動資料夾）。

## 剪一支影片（互動模式：你就是剪輯師）

互動時**不要**用一鍵 `VF run`（它會再開一個 claude）。照這個流程：

1. `VF run "<檔案或資料夾>" --until analyze` — 記下印出的工作資料夾。長片辨識要幾分鐘到幾十分鐘，用背景執行並回報進度。
2. Read `<工作>/transcript.md`：逐字稿（`[S段落 開始-結束]` 秒數）、停頓、場景切換、🔊 音量高點、內建規則的候選。
3. 寫 `<工作>/ai_plan.json`（格式見下），遵守剪輯原則。
4. `VF plan <工作> --ai <工作>/ai_plan.json` — 看印出的結果，時間被調整或片段被丟掉代表你的時間不合規格，修正後重跑。
5. `VF render <工作>`。
6. 驗收：對每支成品 `VF preview "<影片>"`，Read 圖片確認字幕看得清楚、直式構圖沒切到人、標題沒被擋。有問題就改 `設定.yaml` 或 `plan.json` 再 render。
7. 回報：成品資料夾、每支影片的標題與長度、`短片文案.txt` 內容、`章節.txt`，以及 `報告.html`（瀏覽器打開可直接看所有成品）。

### ai_plan.json

```json
{"title": "長片 YouTube 標題（30 字內）", "summary": "2–3 句摘要", "highlights_title": "精華標題",
 "removes": [{"start": 36.1, "end": 42.7, "reason": "講錯重來的 NG"}],
 "chapters": [{"start": 0, "title": "開場"}, {"start": 95.2, "title": "第一個重點"}],
 "shorts": [{"start": 120.5, "end": 165.0, "title": "14 字內吸睛標題", "hook": "畫面上方大標12字內",
             "caption": "貼文文案 1–3 句", "hashtags": ["剪輯", "自媒體"], "reason": "為什麼選"}],
 "highlights": [{"start": 201.0, "end": 208.5, "label": "金句"}]}
```

時間一律是**來源影片的秒數**，對齊 transcript.md 的段落開始／結束。停頓與「嗯、呃」系統會自動剪，`removes` 只放整段要刪的內容。

### 剪輯原則

- **長片**：`removes` 抓 NG（講錯重來 → 刪前面那次、留最後講好的）、離題、重複、開頭結尾的準備動作。章節每章 ≥ `long.min_chapter_seconds`、第一章從 0 開始、標題 4–12 字讓人一看就懂。
- **短片**（`shorts.count` 支、`shorts.min_seconds`–`max_seconds` 秒）：必須**單獨看得懂**；前 3 秒要有鉤子（問題、反差、先講結論）；結尾落在重點或收尾句；不能從句子中間開始；避開「剛剛說的」「等一下」這種依賴上下文的段落；`hook` 是觀眾滑到時第一眼看到的字。
- **精華**：情緒高點、金句、笑點、反應大的地方（🔊 標記是線索），每段 `highlights.clip_min_seconds`–`clip_max_seconds` 秒、總長約 `highlights.target_seconds`，照時間排序。
- 標題文案用影片的語言；中文用**台灣繁體與台灣用語**。

## 使用者想改東西時

先判斷是「改風格」（改 `<工廠>/設定.yaml`，之後每支都套用）還是「只改這支」（改 `<工作>/plan.json` 或 ai_plan.json 後重新 `plan`／`render`）。常見對照：

| 使用者說 | 改哪裡 |
|---|---|
| 濾鏡換暖色／用我的 LUT | `look.filter: warm`／`look.filter: lut` + `look.lut_file`（檔案放 04_素材庫/LUT） |
| 濾鏡淡一點 | `look.intensity: 0.5` |
| 節奏再緊湊／保留停頓 | `long.pace: tight`／`relaxed`／`off` |
| 轉場換成黑場／不要轉場 | `long.transition: fadeblack`／`none`；精華用 `highlights.transitions` 清單 |
| 短片 5 支、每支 30 秒內 | `shorts.count: 5`、`shorts.max_seconds: 30`，然後重新規劃這支 |
| 字幕大一點／換字型 | `subtitles.size: 1.2`／字型檔放 04_素材庫/字型，`subtitles.font` 填字型名稱 |
| 不要背景音樂 | `audio.music: off` |
| 短片不要追臉、完整畫面 | `shorts.reframe: blur` |
| 第 2 支短片開頭早一點 | 改 `plan.json` 的 `shorts[1].start`，`VF render <工作> --only shorts` |

改 `設定.yaml` 時保留註解與縮排；改完跑一次 `VF doctor` 確認讀得到。

## 疑難排解

- 字幕是簡體 → `traditional_chinese: true`，且 `VF doctor` 不能缺 opencc。
- 辨識太慢 → `VF doctor` 看推薦；Apple 晶片要有 mlx-whisper；`transcribe.model: medium` 更快。
- 字幕錯字多 → `transcribe.model: large-v3`；或把正確的 .srt 放在毛片旁邊（同檔名）就不會重新辨識。
- HDR（iPhone）影片顏色灰 → ffmpeg 缺 zscale，換完整版 ffmpeg。
- 手機上傳後沒開始 → 檔案要先同步到電腦（Google 雲端硬碟建議設「鏡像」或「可離線使用」），`watch.stable_seconds` 秒內沒變動才會開始；看 `~/.video-factory/logs/watch.log`。
- 失敗時 `02_處理中/<名稱>_失敗.txt` 和 `<工作>/log.txt` 有原因；修好後 `VF render <工作>` 或把毛片放回 01_毛片。
- 驗證安裝：`<venv python> tests/smoke_test.py`（合成測試片，不需要模型）。
