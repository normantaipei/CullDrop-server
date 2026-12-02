# 修容（捏臉）API

返圖頁和 app 的修容編輯器（`web/static/retouch.js`）用的端點。iOS repo 的 `docs/SERVER.md` 裡只有補特徵點那一列，這份是完整版，那邊可以照這份補齊。

## 共通規則
- 伺服器要設定 `CULLDROP_RETOUCH=1` 才會開；沒開時，下面所有端點都回 404「修容沒有開啟」。
- 都不需要 token，拿到分享連結就能用。分享連結不存在或照片不在這本相簿裡，回 404。
- 寫入的端點（存檔、還原、補特徵點）：
  - body 是 JSON，上限 512 KB，超過回 413。不是 JSON 物件回 400。
  - 限流以 IP 計算，額度分兩組：存檔和還原共用每 60 秒 30 次；補特徵點另外算，每 60 秒 120 次。超過回 429，帶 `Retry-After: 60`。
- 錯誤回應的 `detail` 會依 `?lang=` 或 `Accept-Language` 回繁中、英文或日文。
- 臉的 id 格式是 `^[0-9a-z]{6,16}$`。一張照片最多 64 張臉。
- 座標以照片寬度為 1：x 的範圍是 0～1，y 的範圍是 0～高/寬。
- 每張照片只保留最近 500 筆紀錄，更舊的會被清掉。

## 端點

| 端點 | 說明 |
|---|---|
| `GET /api/share/{key}/retouch/{photo_id}` | 這張照片的修容。回傳 `{"head": 最新一筆的 id 或 null, "state": {臉 id: {box, params, prims, …, by, at}}, "commits": [{id, parent, seq, author, message, kind: "edit"\|"restore", ref, changed: [臉 id], params, boxes, at}], "landmarks": {臉 id: [x0, y0, …]}}`。commits 新的在前；landmarks 只回現在還有修的臉。帶 `?head=<手上那筆>` 而且沒有變時，只回 `{"head", "unchanged": true}`（返圖頁用來輪詢） |
| `GET /api/share/{key}/retouch/{photo_id}/commits/{commit}` | 某一筆的完整狀態，回傳 `{"id", "state"}`。找不到或已經被清掉回 404 |
| `POST /api/share/{key}/retouch/{photo_id}` | 存一筆。body 見表格下方說明。成功回 200 和整份資料（格式同 GET）；內容跟最新一筆一樣時不會多一筆 |
| `POST /api/share/{key}/retouch/{photo_id}/restore` | `{"author", "commit": id 或 null（原圖）}`：還原到某一筆。還原本身也算一筆，之後還能再還原回來。回整份資料。要還原的那筆找不到（含已經被清掉）回 404 |
| `POST /api/share/{key}/retouch/{photo_id}/landmarks` | 補特徵點，不會多一筆紀錄。body 見表格下方說明 |
| `GET/HEAD /media/{key}/retouch/{commit}/{o\|p\|t\|s}/{photo_id}` | 修容後的圖：`o` 是原尺寸 JPG（下載檔名 `<原檔名>_retouch.jpg`），`p` 是預覽 JPG，`t`／`s` 是縮圖 WebP。網址帶著那一筆的 id，內容不會變，所以用 immutable 快取 |
| `GET /api/share/{key}/zip?min_stars=&fmt=jpg\|raw\|all` | `jpg` 和 `all` 會為每張修過的照片多放一個 `<原檔名>_retouch.jpg`；`raw` 不放 |
| `GET /vendor/{version}/{name}` | 修容用的 MediaPipe 檔案（已拿掉送去 Google 的使用紀錄）。路徑要從分享 JSON（`GET /api/share/{key}`）最上層的 `retouch.vendor` 拿（例如 `/vendor/mediapipe-1.2.3-nolog1`，後面再接檔名），不要寫死；沒開修容時 `retouch` 是 `null`（app 用的 `/api/manage/albums/{slug}` 也有同一個欄位）。不認得的 version 或檔名回 404；伺服器還沒準備好（模型下載失敗）回 503 |

### 存檔 body
`{"parent": 開始改時的那一筆或 null, "author": 名字 1～24 字, "message"?: 說明（存的時候會拿掉控制字元、把連續空白併成一個，超過 120 字的部分會直接截掉，不會回錯誤）, "faces": {臉 id: 臉 或 null（重設這張臉）}, "force"?: true, "landmarks"?: {臉 id: [478×2 個數字]}}`
- `faces` 只放這次有動的臉。別人在這段時間改的其他臉，會自動併進來。
- 新加的臉跟現有的臉框重疊（IoU > 0.4）時，算同一張臉。
- 他動的臉在這段時間也被別人改過，回 409：`{"code": "retouch_conflict", "conflicts": [臉 id], "detail", …最新的整份資料}`。同樣的內容帶 `force: true` 再送一次，就會用他的版本。
- `parent` 那一筆已經被清掉或不存在時，當作從空白開始合併：他動的臉現在有不同的版本就回 409，沒有就照常存。不會回 404。
- 一起帶上來的 `landmarks` 只收現在有修的臉，格式不對的會直接略過，不會讓存檔失敗。

### 補特徵點 body 與回應
- body：`{"landmarks": {臉 id: [x0, y0, …（478 點，共 956 個數字）]}}`
- 只收「現在有修、而且還沒有特徵點」的臉，已經有的不會被蓋掉。
- 成功回 200：`{"added": 這次記了幾張, "known": [現在有特徵點的臉 id]}`。資料合法但一張都沒收（臉沒修、已經有了）時，回 200 `added: 0`。
- 資料不合法回 400，`detail` 說明原因：`landmarks` 少了或不是物件、超過 64 張臉、臉 id 格式不對、點數不是 956 個數字、座標不是數字、座標超出照片範圍（x 不在 -1～2，或 y 不在 -1～高/寬+1）。
