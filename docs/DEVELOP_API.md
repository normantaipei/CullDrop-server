# 網頁調色（伺服器算圖）API — SERVER_API 7、8

app 存的調色配方（`/api/share/{key}/develop/{photo_id}`），伺服器照同一套公式算出調色版，返圖頁不用 token 就能查狀態、看預覽、下載單張和打包。
這一期只讀不寫：網頁不能改配方。

## 一張照片

`GET /api/share/{key}/render/{photo_id}` 只查，不排隊。`POST` 同一路徑 = 排隊做（做好了、在做的不會重做；失敗過的會重試），回傳一樣。

```json
{"photo_id": "…", "develop": "a1b2c3d4e5f6", "retouch": "…或 null", "look": "0123456789ab", "version": 1,
 "recipe": {…}, "source": "image" | "raw", "skipped": ["clarity", …],
 "state": "none" | "queued" | "rendering" | "done" | "failed", "reason": "…（只有 failed 有）",
 "urls": {"o": "/media/{key}/render/{look}/o/{photo_id}", "p": "/media/{key}/render/{look}/p/{photo_id}"}}
```

- 沒調色的照片：`{"photo_id", "develop": null, "state": "none"}`；對它 POST → 404「這張照片沒有調色」。
- 有修容的照片，調色版是做在修容後的圖上（和 app 一樣）；`look` 和相簿 JSON 裡的 `look` 是同一個值，配方或修容改了就換。
- 相簿 JSON（`GET /api/share/{key}`）裡調色版做好的照片多 `"render_ready": true` 和 `"render_v": "<tag>"`。每張有調色的照片另外帶 `"render_state"`：`none`（還沒算）、`queued`、`rendering`、`done`、`failed`（做不出來，下載和打包會用原圖）。
- `skipped`：網頁版做不到、這張照片又有用到的項目，前端拿來提示「這些效果要在 app 看」。可能的值：
  `clarity` `dehaze` `glow` `vignette` `sharpen` `luminanceNoise` `colorNoise` `denoise`（app 的 AI 降噪，模型只在手機上） `masks`；配方來源是 RAW（`source: "raw"`）時還有 `temperature` `tint`（RAW 的白平衡伺服器做不到，用原本的 JPG 當底）。
- **對著 RAW 調的紀錄（`source: "raw"`）照 app 的預覽校正**：伺服器只有相機的 JPG 可以當底，RAW 的色溫是絕對值（K）、換算不了，
  RAW 解出來的亮度和飽和度也和相機 JPG 不一樣；硬套的話室內黃光拍、在 app 把色溫拉回來的照片，網頁上會一片黃又過曝。
  app 存檔時會傳自己算好的預覽（`look`，長邊 2048），有這張就拿它當目標：找一個線性空間的 3×3 矩陣（白平衡 + 曝光 + 飽和度）
  和每個色版一條輸出曲線，讓伺服器的結果最接近它，再套到全尺寸（`develop.match_look`）。這時 `skipped` 不會有 `temperature` `tint`。
  沒有預覽（舊版 app、還沒傳上來）就照舊跳過白平衡。
- `tag`：這一份調色版的版本標記，`v<管線版本>`，有照 app 的預覽校正過再加 `m`（例 `v2m`）。`urls` 和相簿 JSON 的 `render_v` 都帶著它（`?v=`）：
  預覽比調色版晚到時標記會變，沒校正的那一份（和瀏覽器快取的）不會再被用到，`state` 回到 `none`，下次要的時候重做。
- 返圖頁：有 app 預覽的照片，大圖直接顯示預覽（app 算的，顏色一定對，也不用等）；伺服器的調色版只給下載用。沒有預覽的照片大圖才用調色版。
- **只算最新的**：同一張照片連續存很多次、每次都要求算圖，輪到時已經不是現在這份編輯的就跳過（`state` 回到 `none`）。
  例外是還沒完成的打包要用的那一版：照樣會算，但排在大家正在等的後面（每算 4 張現在的就輪到一張，不會一直等不到）。
- `reason`（failed 時）：`source_missing`（原圖不見了）`too_large` `out_of_memory` `decode_failed` `render_failed`。失敗記錄留 1 小時，之後 GET 會回 `none`，可以再 POST。

## 圖檔

`GET|HEAD /media/{key}/render/{look}/{o|p}/{photo_id}`
- `o`：裁切後的原尺寸 JPG（q92，已照 EXIF 轉正），下載檔名 `<原檔名>_edit.jpg`；`p`：長邊 2048（q88）。
- 網址帶 `look`，內容不會變（`Cache-Control: immutable`）。還沒做好 → 404「調色版還沒做好」。

## 打包

1. `POST /api/share/{key}/export?min_stars=0` → `{"job", "state", "total", "done", "pending", "edited", "failed", "zip"}`，同時把需要的調色版排隊。照片和編輯一樣 = 同一個 `job`（可以重複 POST）。
2. `GET /api/share/{key}/export/{job}` 輪詢，`state` 從 `rendering` 到 `done`。`failed: [{"id","filename","reason"}]` 列出做不出來的，不會擋住打包。
   打包途中照片被刪掉：那張算在 `failed`（`source_missing`），zip 裡沒有它，其他照常。
3. `done` 後 `GET /api/share/{key}/export/{job}/zip`（還沒好回 409「打包還沒準備好」；不認得的 job 404「沒有這個打包工作」）。
   zip 內：每張原檔 + 有調色的 `<原檔名>_edit.jpg`（失敗的只有原檔）+ 只有修容沒調色的 `<原檔名>_retouch.jpg`。

舊的 `GET /api/share/{key}/zip` 不變；有已做好的調色版會一起放 `_edit.jpg`，但不會臨時算圖。

打包也可以帶輸出設定（見下一節）：`POST /api/share/{key}/export?min_stars=0&src=edit&size=fb&aspect=4x5&frame=bar`。
有設定時 zip 裡每張只放一個檔（`src=edit`：調色版 → 修容版 → 原圖；`src=orig`：原圖），照設定裁、加框、縮。來源是調色版或修容版叫 `<原檔名>_edit.jpg`；來源是原圖（沒編輯過、或調色版做不出來）維持原檔名，免得把算圖失敗的當成調色版。設定不同就是不同的 `job`。

## 下載前的輸出設定（裁切比例、相機資訊邊框、FB 優化輸出）

返圖頁按下載、「存到照片」、「全部 JPG」都先開設定面板，和 app 的「輸出」同一套規則（`server/app/shape.py`，對照 app 的 `ShareSize.swift`、`PhotoFrame.swift`）：裁比例 → 加邊框 → 縮尺寸。

`GET|HEAD /shaped/{key}/{photo_id}?src=edit|orig&size=original|fb&aspect=original|4x5|1x1|2x3|9x16&frame=none|bar|barDark|gallery&lens=1&date=1`
- 照設定做好的 JPG（q95，帶原圖的 EXIF、方向改成 1），來源是調色版或修容版時檔名 `<原檔名>_edit.jpg`，來源是原圖時用原檔名。設定什麼都沒動就直接給那張原檔（原本的檔名）。
- `size=fb`：整張（含邊框）長邊 2048（2026-12 實測 FB 網頁版長邊超過 2048 會被縮回 2048、2048 以下只重壓）。只用 JPEG 縮小解碼解到夠用的大小（多留 25%），61MP 約 0.2 秒、峰值約 150 MB。
- `aspect`：照片直的用直的比例、橫的用橫的，從正中間裁。`frame`：白色／黑色資訊列（短邊 12%）、白框（四邊 4.5%、底 17%），字是原圖 EXIF 的機型、焦距、光圈、快門、ISO、鏡頭、日期。字型用 DejaVu（`fonts-dejavu-core`，安裝腳本和 Docker 會裝）；找不到就用 Pillow 內建的。
- `src=edit` 而調色版還沒做好 → 409「調色版還沒做好」（頁面先走 `/render` 等它做好）。
- `preview=1`：設定面板的預覽（長邊 1000、不留快取），`X-Culldrop-Shot-Info: 0` 表示原圖沒有相機資訊、邊框上不會有字。
- **參數寫錯回 400（2026-12-22 起）**：參數可以不帶（= 預設）；帶了但不是上面列的值（例 `size=xx`、`aspect=3x2`、`frame=red`、`src=raw`，`lens` `date` 只收 `0 1 false true`）
  → 400「輸出設定不正確（<參數名>）」（三語）。打包（`POST /api/share/{key}/export`）帶這些參數時也一樣，不會開始打包。
  以前是當成預設、回 200 和原尺寸，寫錯了看不出來。返圖頁送的值都在清單裡；app 不用這兩個端點。
- 成品放 `render/shaped/`，同一份來源＋設定只做一次，72 小時沒人拿就刪。原尺寸的整台同時最多做 `CULLDROP_SHAPE_WORKERS`（預設 1）張（slot 檔鎖、跨 worker）；FB 優化輸出和預覽每個 worker 同時兩張。

## app 傳上來的全尺寸成品（SERVER_API 8）

伺服器算的調色版是近似（相機 JPG 當底、清晰度這類不做）。app 存到「照片」時本來就會用 RAW 算一張全尺寸的，順手傳上來，
之後這張照片的調色版就是它：

`POST /api/share/{key}/final/{photo_id}?develop=<調色最新那一筆>&retouch=<修容最新那一筆，沒有就空的>`（要裝置 token，body 是 JPG，上限 200 MB）
- 兩筆要和伺服器現在的一樣，不然回 409「編輯已經有新的版本」；不是 JPG 回 400；空間不夠回 507。
- 成功回 `{"look", "tag": "app", "bytes"}`。伺服器另外做一張長邊 2048 的預覽。
- 之後 `render` 的 `tag` 是 `"app"`、`state` 是 `done`、`skipped` 是空的；相簿 JSON 的 `render_v` 是 `"app"`；
  `/media/{key}/render/{look}/{o|p}/{photo_id}` 回的就是這張（`o` 和上傳的位元組完全一樣）。伺服器不會再為這份編輯另外算，背景補算也跳過。
- `GET /media/{key}/render/{look}/o/{photo_id}?v=app`：只要 app 傳的成品，沒有就 404（就算伺服器自己算的那份在也是 404）。
  app 用它判斷：有成品就直接抓，不用下載 RAW 重算；沒有才自己算。
- 編輯一改（調色或修容多一筆），look 換了，這張成品就不再適用；30 天後清掉。

## 背景補算

調色版原本是有人點開照片（或按打包）才算。現在伺服器閒著的時候會自己把「現在這份編輯還沒有調色版」的照片補上，
舊相簿裡調過色的照片不用一張一張點開就能下載（相簿 JSON 的 `render_ready` 會自己變成 true）。

- 整台只有一個行程在補，一次一張；有人在等（點開照片、打包、修容輸出）就先讓，補算只在沒人排隊時拿下一張。
- 剛存的調色先等 app 的預覽傳上來（最多 2 分鐘），照它校正再算，免得算兩次。
- 磁碟快滿就停（剩不到 `CULLDROP_MIN_FREE_GB` + 1 GB；紀錄裡會說原因）。有設 `CULLDROP_RENDER_CACHE_GB` 的話，到上限的 85% 也停。
- 進度看紀錄：`journalctl -u culldrop | grep backfill`（`有 N 張調色版要補算`、`補算了 N 張調色版`）。

## 伺服器端的設定（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `CULLDROP_RENDER_WORKERS` | 1 | 同時算幾張（跨 uvicorn worker 共用）。60MP 一張約 11 秒、峰值約 1 GB |
| `CULLDROP_RENDER_BACKFILL` | 60 | 背景補算多久巡一次（秒）；0 = 關掉，有人要才算 |
| `CULLDROP_RENDER_CACHE_GB` | 0 | 調色版總量上限；0 = 不限（預設）。設了才會在超過時刪到 90%：先刪用不到的，再從最久沒用的刪 |
| `CULLDROP_SHAPE_WORKERS` | 1 | 下載前的輸出設定：整台同時做幾張原尺寸的（60MP 一張峰值約 600 MB）。FB 優化輸出（約 150 MB）不受這個限制 |
| `CULLDROP_RENDER_CACHE_DAYS` | 30 | 已經用不到的調色版（編輯改過、管線改版、補上校正之前的那一份）超過這麼久沒人拿就刪 |

調色版是成品、不是隨時可以丟的快取：**現在這份編輯的調色版一直留著**，不會因為太久沒人看或總量太大被刪（除非自己設了上限）。
照片刪掉、編輯改掉，它才跟著走。刪照片或相簿時，它在 `render/`、`render/shaped/`、`retouch/` 的檔案當場一起刪（正在算的，算完就刪）；
同一張照片在別的相簿裡的檔案不動。定期清理會再掃一次，漏掉的和過期的失敗記錄（`.err`）也清掉。打包工作記錄留 24 小時。快取的 key 是 `photo + album + look + tag（管線版本、有沒有校正）`，管線（`server/app/develop.py` 的 `VERSION`）改了就整批重算。

## 和 app 的差距（回歸測試）

`server/tests/develop_deltae.py`：合成測試圖 + `develop_recipe.json`，伺服器的結果和 app（`CulldropCoreChecks --develop`）做的 `develop_ref.jpg` 比 ΔE2000。
標準：1600px 平均 ≤ 2.0、縮 ¼ 後 p99 ≤ 4。smoke 會跑。app 的管線改了要重做參考圖（做法寫在腳本開頭）。

`server/tests/develop_deltae_real.py`：真實照片版。照片不進 repo（公開），放 `server/tests/real/`（已 gitignore）或 `CULLDROP_REAL_DELTAE` 指的資料夾，每組 `<名>.jpg`、`<名>.recipe.json`、`<名>.app.jpg`。沒有就略過，有就 smoke 一起檢查。

管線 v2（2026-12-19）：自然飽和度改成照 app 的 CIVibrance 實測擬合（灰點用 RGB 平均、依色相加權，膚色少加、藍綠多加）；色溫色調重新擬合（`TINT_SCALE` 3.6、暖色溫補洋紅 `WARM_TINT`）。

管線 v3（2026-12-22）：真實照片有一張平均 ΔE 2.145 過不了，追到兩個地方和 app 不一樣：
- 自然飽和度：用色塊圖（每個頻道 17 階、4913 色）把 app 的 CIVibrance 量出來重做（`develop.vibrance`）。
  加的時候是「離灰的比例」s（0 = 灰、1 = 有頻道碰到 0 或 1）照 `1 − s' = (1 − s)^p` 走，p 只看強度和色相（膚色 3–42° 幾乎不動）；
  v2 是整張同一個倍率，接近灰的顏色加太少、已經很鮮豔的加太多。減的時候是線性的，膚色少減。
  沒照做的角落：減的時候很純的紅色 app 不保護；洋紅那一側（327–357°）的過渡是概略的。
- 亮部／陰影的遮罩：app 是亮度取 gamma 1/2.2、模糊半徑 = 圖寬 × 0.006（`DevelopPipeline.luma`）；
  伺服器原本用 sRGB 曲線、半徑 = 短邊 × 0.02，遮罩太糊，邊緣的亮部／陰影會差一截。改成和 app 一樣（`ZONE_BLUR`）。

三張真實照片（平均／縮 ¼ 後 p99）：2.145／3.627 → 1.776／3.540、1.566／3.929 → 1.187／2.773、1.224／3.268 → 1.207／3.053。
`VERSION` 2 → 3：部署後伺服器自己算的調色版會整批重算（背景補算會慢慢補；app 傳上來的成品不受影響）。

## 存檔驗證

`POST /api/share/{key}/develop/{photo}` 的 `recipe.crop` 若有，必須是物件：`quarter` 整數、`angle` 數字或 null、`x y w h` 是 0–1 的數字且 `w,h > 0`、`x+w ≤ 1`、`y+h ≤ 1`、`flipH` `flipV` 若有要是布林、`distortion` `perspectiveV` `perspectiveH` 若有要是 −100–100 的數字（翻轉和鏡頭校正 SERVER_API 10、透視校正 11；算圖的順序是鏡頭校正 → 轉 90° → 翻 → 透視 → 拉直 → 裁，和 app 的 `DevelopGeometry` 一樣）；不合就 400「裁切範圍不正確」（三語）。app 送的裁切本來就在範圍內，舊版不受影響。
