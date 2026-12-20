# Culldrop Server

[Culldrop](https://normantaipei.github.io/CullDrop-server/zh-Hant/) iOS app 的自架伺服器與返圖頁。

[English](README.md) · **繁體中文** · [日本語](README.ja.md)

一台伺服器放多本相簿。app 用裝置 token 管理相簿，客戶用分享連結看圖、下載，不需要帳號或 token。app 不接伺服器也能用，要返圖連結或把照片存到手機以外才需要。

## 安裝

Debian 或 Ubuntu，用 root 跑，最後會印出伺服器網址和裝置 token。

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install.sh | bash
```

把兩個值填進 app 的「設定 → 伺服器」，網址要連 `http://` 或 `https://` 一起填。

重跑就是更新程式，token 和照片不會動。

### Proxmox

在 Proxmox 主機上跑，會開一台 LXC 再裝進去。磁碟預設 200 GB，照片都存在裡面。

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install-lxc.sh | CT_DISK_GB=200 bash
```

要固定 IP 就加 `CT_NET=name=eth0,bridge=vmbr0,ip=192.168.1.50/24,gw=192.168.1.1`。

### Docker

```bash
git clone https://github.com/normantaipei/CullDrop-server.git && cd CullDrop-server
CULLDROP_DEVICE_TOKENS="iphone:$(openssl rand -hex 24)" docker compose -f deploy/docker-compose.yml up -d
```

### 手動

```bash
cd server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CULLDROP_DEVICE_TOKENS="iphone:$(openssl rand -hex 24)" CULLDROP_DATA=./data \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 從外部連線

分享連結要有對外網址，而 iOS 在區網以外只允許 `https://`。在 8000 port 前面放 Caddy 或 Nginx 這類反向代理，再這樣安裝：

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install.sh | CULLDROP_PUBLIC_URL=https://photos.example.com CULLDROP_TRUSTED_PROXIES=192.168.1.10 bash
```

`CULLDROP_TRUSTED_PROXIES` 填反向代理的 IP，登入封鎖才看得到真實來源。

## NAS 備份

收到的檔案會複製到 `<NAS>/<相簿>/<原檔名>`，星等與標籤寫進 JPG，RAW 則寫進同名 `.xmp`。NAS 收到後 app 才刪本機檔。在 app 刪除不會動到 NAS。

在 Proxmox 主機上跑，會把 SMB 掛在主機再綁進 LXC，過程會問 NAS 密碼。

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/setup-nas.sh | NAS_SHARE=//192.168.1.10/share/photos NAS_USER=photos bash
```

其他系統請自己掛載，在裡面建立空檔案 `.culldrop-nas`，再設定 `CULLDROP_NAS_DIR`。

## 修容

給團照用：每個人修自己的臉，一個接一個。預設不開，因為拿得到分享連結的人都能用。設 `CULLDROP_RETOUCH=1` 開啟。

- **選臉。** 在返圖頁打開照片，按「修容」，點一張臉。沒抓到的臉可以手動加。
- **調整。** 滑桿分九組。臉型：臉部大小、瘦臉、V 臉、顴骨、下顎、下巴長度與寬度、太陽穴、額頭高度與寬度。頭與脖子：頭部大小、瘦脖子。眼睛與眉毛：眼睛大小、高度、寬度、眼距、位置、眼尾，眉毛高度。鼻子：大小、鼻翼、鼻樑、長度、鼻尖。嘴巴：大小、寬度、上下唇厚度、人中長度與寬度、嘴角。皮膚：磨皮、去瑕疵、均勻膚色、去油光、黑眼圈、法令紋。膚色：美白、冷暖、綠紫、紅潤，以及把身體的膚色統一成和臉一樣、身體美白。妝感：亮眼、美牙、唇色、腮紅。身體：瘦身、肩膀寬度、瘦手臂、胸部大小、瘦腰、臀部大小、瘦大腿、瘦小腿、腿長；照片裡看不到的部位（例如半身照的腿）那幾條不能調。輪廓類的滑桿（下顎、下巴、太陽穴、眼皮、嘴唇的邊）是沿著那條邊整條一起推，同一段輪廓移動得一樣多，不會只在幾個點附近凸一塊。
- **從預設開始。** 一鍵美顏一次設好一整組滑桿，另有強度可調。也可以把一張臉的數值複製後貼到別張照片的臉上，或套用到這張照片全部的臉。複製的數值只留在那個瀏覽器裡。調的過程可以按上一步、下一步來回，「還原到上次存檔」會丟掉這張臉還沒存的修改。
- **存一筆紀錄。** 每存一次就多一筆紀錄，記著你的名字，像 commit 一樣。下一個人從這裡接著改。改不同的臉會自動合併；兩個人改到同一張臉時，後存的人選要用誰的。
- **隨時還原。** 紀錄會列出誰改了什麼。任何一筆都能預覽或還原，也能還原成原圖。

原檔永遠不會被改。返圖頁顯示修容後的版本，下載時會多一張原尺寸的 `<檔名>_retouch.jpg`。RAW 和 NAS 上的備份不會修容。

找臉是在訪客的瀏覽器裡用 MediaPipe 做的，照片不會送到第三方。Culldrop app 的修容用的是同一組模型和同一段程式（在 app 裡載入這台伺服器的檔案），所以手機和返圖頁抓到的位置一樣，兩邊可以接著改。第一次有人開修容時，伺服器會從 jsDelivr 與 Google 下載模型檔（約 19 MB），並用固定的 SHA-256 核對。另外兩個模型用到才下載：身體膚色的滑桿要一個找出露出皮膚的模型（16 MB），瘦脖子和身體那一組要一個人體骨架模型（9 MB）。身體的調整以骨架為準：沿著手臂、腿、軀幹的骨頭把兩側往中間收，不改長度；腿長是把腰線往上提。脖子的位置和輪廓取自臉底下露出來的皮膚，骨架只用來判斷脖子的走向（頭到肩膀），以及在脖子被遮住時代替。伺服器要能連外網才能完成這次下載。

## 下載設定

客戶在返圖頁下載（單張、存到照片、全部 JPG）時會先開設定面板：選尺寸（原尺寸，或 **FB 優化輸出**：長邊 2048，上傳 Facebook 不會再被縮）、比例（4:5、1:1、2:3、9:16，從正中間裁）和相機資訊邊框，上面有預覽。和 Culldrop app 的「輸出」同一套。什麼都不選就和以前一樣下載原檔。邊框的字用 DejaVu 字型，安裝腳本和 Docker 映像會裝。

## 語言

返圖頁依訪客的瀏覽器語言顯示（English、繁體中文、日本語），也可以用 `?lang=ja` 指定。安裝提示依 `CULLDROP_LANG` 或系統語言，並存成伺服器預設語言，用於連結預覽。

## 設定

寫在 `/etc/culldrop.env`，改完跑 `systemctl restart culldrop`。

| 變數 | 用途 | 預設 |
|---|---|---|
| `CULLDROP_DEVICE_TOKENS` | `名稱:token`，多組用逗號分隔 | 必填 |
| `CULLDROP_DATA` | 資料目錄 | `./data` |
| `CULLDROP_PUBLIC_URL` | 對外網址，連結預覽會用到 | |
| `CULLDROP_LANG` | 請求沒帶語言時用：`en`、`ja`、`zh-Hant` | `zh-Hant` |
| `CULLDROP_SITE_NAME` | 返圖頁標題後綴 | 依語言 |
| `CULLDROP_MIN_FREE_GB` | 空間低於此值就停止收件 | `2` |
| `CULLDROP_MAX_INFLIGHT` | 每台裝置的同時上傳數 | `4` |
| `CULLDROP_DEVICE_NETS` | 允許使用裝置 API 的網段 | 不限 |
| `CULLDROP_TRUSTED_PROXIES` | 反向代理的 IP 或 CIDR | |
| `CULLDROP_NAS_DIR` | NAS 備份目錄 | |
| `CULLDROP_RETOUCH` | 設 `1` 開啟返圖頁的修容 | 關閉 |

## 你的責任

伺服器由你自己架設，上面的照片和照片裡的人都由你負責。開發者無法存取你的伺服器。拿到分享連結的人都看得到該相簿，請妥善保管，案子結束後記得停止分享。

## 協助

請寄信到 csps40608a@gmail.com，或開 [Issue](https://github.com/normantaipei/CullDrop-server/issues)。貼內容前請拿掉 token 和私人網址。

## 授權

[PolyForm Noncommercial 1.0.0](LICENSE)，並額外開放給攝影師使用。個人用途和你自己的攝影工作都可以使用，包括收費案件。不得轉售，也不得包裝成代管服務或其他商業產品提供給他人。其他商業用途請寄信到 csps40608a@gmail.com。以英文的 LICENSE 為準。
