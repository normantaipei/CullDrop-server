#!/bin/zsh
# 端到端 smoke test：起一個暫時的 Culldrop server，用 curl 跑完整情境。
#   server/tests/smoke.sh [python 直譯器]   （需要 server/requirements.txt 裡的套件；可用 server/.venv/bin/python）
set -u
PY=${1:-python3}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
# 埠號：SMOKE_PORT 指定；沒指定就請作業系統給一個空的（以前寫死 8766，被別的程式佔住時會打到別人的服務、跑出一整排假失敗）
port_busy() { python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)" "$1"; }
PORT=${SMOKE_PORT:-$(python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])")}
if port_busy "$PORT"; then echo "✘ 埠 $PORT 已經有別的程式在聽，smoke 沒有跑。換一個：SMOKE_PORT=<埠號> $0，或不設 SMOKE_PORT 讓它自己挑"; exit 2; fi
TMP=$(mktemp -d); B=http://127.0.0.1:$PORT; T="Authorization: Bearer devtok"
fail=0; pass=0
chk() { if [ "$1" = "$2" ]; then pass=$((pass+1)); else echo "✘ $3 (got $1, want $2)"; fail=$((fail+1)); fi }
j() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(sys.argv[1]))" "$1" 2>/dev/null; }

# 測試用 JPG（帶 EXIF）與假 RAW（TIFF 檔頭）
$PY - "$TMP" <<'PYEOF'
import sys, struct
from PIL import Image
from pathlib import Path
tmp = Path(sys.argv[1])
for i, color in enumerate([(200, 80, 80), (80, 200, 80), (80, 80, 200)], 1):
    im = Image.new("RGB", (600, 400) if i != 2 else (400, 600), color)
    ex = Image.Exif(); ex[0x010f] = "SONY"; ex[0x0110] = "ILCE-7M4"
    ex.get_ifd(0x8769)[36867] = f"2026:10:31 14:3{i}:00"   # DateTimeOriginal 放在 Exif IFD，和相機一樣
    im.save(tmp / f"DSC0000{i}.JPG", "JPEG", exif=ex)
# 假 RAW：TIFF little-endian 檔頭 + 垃圾
(tmp / "DSC00001.ARW").write_bytes(b"II*\x00" + b"\x08\x00\x00\x00" + b"\x00" * 5000)
(tmp / "capt0009.ARW").write_bytes(b"II*\x00" + b"\x08\x00\x00\x00" + b"\x01" * 5000)   # 先到的 RAW，等 JPG 來配
PYEOF
# 修容的 MediaPipe 檔先放假的（全部都放，伺服器才不會去外網下載）。.nolog = 拿掉 Google 使用紀錄的版本，瀏覽器只該拿到它
V=$TMP/data/vendor/mediapipe-1.2.3; mkdir -p $V
for f in vision_wasm_internal.js vision_wasm_internal.wasm face_landmarker.task blaze_face_short_range.tflite pose_landmarker_full.task selfie_multiclass_256x256.tflite; do echo "fake $f" > $V/$f; done
echo 'ORIGINAL url:"https://odml.pa.googleapis.com/v1/log"' > $V/vision_bundle.mjs; echo 'PATCHED' > $V/vision_bundle.mjs.nolog

(cd "$ROOT/server" && CULLDROP_RENDER_BACKFILL=0 CULLDROP_DATA=$TMP/data CULLDROP_NAS_DIR=$TMP/nas CULLDROP_NAS_POLL=0.2 CULLDROP_TRUSTED_PROXIES=127.0.0.1 CULLDROP_DEVICE_TOKENS="iphone:devtok,ipad:tok2" CULLDROP_PUBLIC_URL=https://photos.test CULLDROP_RETOUCH=1 CULLDROP_WEB=$ROOT/web \
  $PY -m uvicorn app.main:app --host 127.0.0.1 --port $PORT > $TMP/server.log 2>&1 &)
trap 'pkill -f "uvicorn app.main:app --host 127.0.0.1 --port $PORT"; cp $TMP/server.log /tmp/smoke_server.log 2>/dev/null; rm -rf "$TMP"' EXIT
for i in {1..40}; do curl -s $B/healthz >/dev/null && break; sleep 0.25; done
# 確認回應的是剛起的這一個（這組 token 和 public_url 只有它有），不是就停，不要拿別人的回應跑檢查
WHO=$(curl -s -H "$T" $B/api/manage/me | j '(d["device"], d["public_url"])')
if [ "$WHO" != "('iphone', 'https://photos.test')" ]; then
  echo "✘ $B 上回應的不是 smoke 自己起的伺服器（伺服器沒起來，或埠被佔），smoke 沒有跑。伺服器紀錄最後幾行："; tail -n 15 $TMP/server.log 2>/dev/null
  exit 2
fi

put() { # put <file> <upload_id> <album> [extra headers...]
  local f=$1 uid=$2 album=$3; shift 3; local SZ=$(stat -f %z "$f")
  curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" \
    -H "X-SnapPipe-Album: $album" -H "X-SnapPipe-Filename: $(basename $f)" "$@" --data-binary @"$f" $B/api/uploads/$uid
}

echo "— 身分"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/manage/albums)" 401 "no token → 401"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["device"]')" iphone "me → device name"

echo "— 建相簿（多本）"
R=$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"cos_2026","title":"cos 外拍","shoot_date":"2026-10-31"}' $B/api/manage/albums)
KEY=$(echo $R | j 'd["share_key"]'); chk "$(echo $R | j 'd["title"]')" "cos 外拍" "create album 1"
R2=$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"wedding_2026"}' $B/api/manage/albums)
KEY2=$(echo $R2 | j 'd["share_key"]'); chk "$(echo $R2 | j 'd["title"]')" wedding_2026 "create album 2 (title=slug)"
chk "$(curl -s -H "$T" $B/api/manage/albums | j 'len(d["albums"])')" 2 "two albums on one server"
chk "$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"bad slug"}' -o /dev/null -w '%{http_code}' $B/api/manage/albums)" 400 "bad slug → 400"

echo "— 上傳 JPG（帶星等 / 標籤 / 相機 / 署名）+ RAW 配對"
IDS=()
for i in 1 2 3; do
  R=$(put $TMP/DSC0000$i.JPG "aaaa000$i$(printf '%036d' 0)" cos_2026 -H "X-SnapPipe-Stars: $((6-i))" -H 'X-SnapPipe-Tags: ["portrait","人像","AI_VISION"]' -H "X-SnapPipe-Camera: SERIAL5530" -H "X-SnapPipe-Creator: Norman" -H "X-SnapPipe-Source: culldrop")
  IDS+=($(echo $R | j 'd["photo_id"]'))
done
chk "$(echo $R | j 'd["complete"]')" True "jpg complete"
chk "$(echo $R | j 'd["share_url"]')" "https://photos.test/a/$KEY" "share_url uses public url"
R=$(put $TMP/DSC00001.ARW "bbbb0001$(printf '%036d' 0)" cos_2026)
chk "$(echo $R | j 'd["complete"]')" True "raw complete"
D=$(curl -s -H "$T" $B/api/manage/albums/cos_2026)
chk "$(echo $D | j 'len(d["photos"])')" 3 "3 photos"
chk "$(echo $D | j '[p["stars"] for p in d["photos"]]')" "[5, 4, 3]" "stars from header, ordered"
chk "$(echo $D | j 'd["photos"][0]["tags"]')" "['portrait', '人像', 'AI_VISION']" "tags from header"
chk "$(echo $D | j 'd["photos"][0]["raw_name"]')" DSC00001.ARW "raw paired by stem"
chk "$(echo $D | j 'd["photos"][0]["camera"]')" SERIAL5530 "camera key kept"
chk "$(echo $D | j 'd["photos"][0]["creator"]')" Norman "creator kept"
chk "$(echo $D | j 'd["photos"][1]["h"]')" 600 "portrait size"

echo "— RAW 先到、JPG 後到（PTP 流水號，用拍攝時間配）"
R=$(put $TMP/capt0009.ARW "cccc0009$(printf '%036d' 0)" wedding_2026 -H "X-SnapPipe-Taken-At: 2026-10-31T14:32:01")
cp $TMP/DSC00002.JPG $TMP/capt0010.JPG
R=$(put $TMP/capt0010.JPG "cccc0010$(printf '%036d' 0)" wedding_2026)   # EXIF 14:32:00，差 1 秒
chk "$(curl -s -H "$T" $B/api/manage/albums/wedding_2026 | j 'd["photos"][0]["raw_name"]')" capt0009.ARW "raw_pending paired by time"

echo "— Hasselblad 3FR（TIFF 檔頭）也收、也配對"
cp $TMP/DSC00002.JPG $TMP/B0000079.JPG
printf 'II*\000\010\000\000\000' > $TMP/B0000079.3FR; head -c 5000 /dev/zero >> $TMP/B0000079.3FR
R=$(put $TMP/B0000079.JPG "eeee0079$(printf '%036d' 0)" hassel_2026)
R=$(put $TMP/B0000079.3FR "eeee0080$(printf '%036d' 0)" hassel_2026)
chk "$(echo $R | j 'd["complete"]')" True "3fr accepted"
chk "$(curl -s -H "$T" $B/api/manage/albums/hassel_2026 | j 'd["photos"][0]["raw_name"]')" B0000079.3FR "3fr paired by stem"
curl -s -o /dev/null -X DELETE -H "$T" $B/api/manage/albums/hassel_2026     # 後面有數相簿的測試

echo "— 分段上傳、續傳、409"
f=$TMP/DSC00003.JPG; SZ=$(stat -f %z $f); UID3=dddd0003$(printf '%036d' 0); HALF=$((SZ/2))
head -c $HALF $f > $TMP/part1; tail -c $((SZ-HALF)) $f > $TMP/part2
R=$(curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes 0-$((HALF-1))/$SZ" -H "X-SnapPipe-Album: wedding_2026" -H "X-SnapPipe-Filename: DSC00003.JPG" --data-binary @$TMP/part1 $B/api/uploads/$UID3)
chk "$(echo $R | j 'd["offset"]')" $HALF "partial offset"
chk "$(curl -s -I -H "$T" $B/api/uploads/$UID3 | grep -i upload-offset | tr -d '\r' | awk '{print $2}')" $HALF "HEAD offset"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "$T" -H "Content-Range: bytes 0-$((HALF-1))/$SZ" --data-binary @$TMP/part1 $B/api/uploads/$UID3)" 409 "wrong offset → 409"
R=$(curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes $HALF-$((SZ-1))/$SZ" --data-binary @$TMP/part2 $B/api/uploads/$UID3)
chk "$(echo $R | j 'd["complete"]')" True "resume completes"
chk "$(echo $R | j 'd["duplicate"]')" False "new in this album"
chk "$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" --data-binary @$f $B/api/uploads/$UID3 | j 'd["duplicate"]')" True "re-send finished id → duplicate"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer tok2" -H "Content-Range: bytes 0-1/$SZ" --data-binary 'xx' $B/api/uploads/$UID3)" 403 "other device → 403"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "$T" -H "Content-Range: bytes 0-3/4" -H "X-SnapPipe-Album: cos_2026" -H "X-SnapPipe-Filename: x.png" --data-binary 'abcd' $B/api/uploads/eeee$(printf '%040d' 0))" 415 "png → 415"

echo "— 公開：分享 API、媒體、返圖頁、zip（都不用 token）"
S=$(curl -s $B/api/share/$KEY)
chk "$(echo $S | j 'len(d["photos"])')" 3 "share photos"
chk "$(echo $S | j '"creator" in d["photos"][0]')" False "share hides creator"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$KEY/s/${IDS[1]})" 200 "small thumb"
chk "$(curl -s -o /dev/null -w '%{content_type}' $B/media/$KEY/p/${IDS[1]})" image/jpeg "preview jpeg"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$KEY/raw/${IDS[1]})" 200 "raw download"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$KEY/raw/${IDS[2]})" 404 "no raw → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$KEY2/s/${IDS[1]})" 404 "photo not in other album"
chk "$(curl -s $B/a/$KEY | grep -c '<title>cos 外拍 · 返圖')" 1 "album page title"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/static/app.js)" 200 "static js"
curl -s "$B/api/share/$KEY/zip?min_stars=4" -o $TMP/a.zip
chk "$(python3 -c "import zipfile,sys; print(len(zipfile.ZipFile(sys.argv[1]).namelist()))" $TMP/a.zip)" 2 "zip ★4+ has 2"
chk "$(python3 -c "import zipfile,sys; print(zipfile.ZipFile(sys.argv[1]).testzip())" $TMP/a.zip)" None "zip valid"

curl -s "$B/api/share/$KEY/zip?fmt=raw" -o $TMP/r.zip
chk "$(python3 -c "import zipfile,sys; print(zipfile.ZipFile(sys.argv[1]).namelist())" $TMP/r.zip)" "['DSC00001.ARW']" "zip raw only"
curl -s "$B/api/share/$KEY/zip?fmt=all" -o $TMP/b.zip
chk "$(python3 -c "import zipfile,sys; n=zipfile.ZipFile(sys.argv[1]).namelist(); print(len(n), sum(x.endswith('.ARW') for x in n))" $TMP/b.zip)" "4 1" "zip jpg + raw"
chk "$(curl -s -o /dev/null -w '%{http_code}' "$B/api/share/$KEY/zip?fmt=nope")" 400 "bad zip format"

echo "— 相機名稱同步 → 返圖頁 chip"
curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d '{"cameras":{"SERIAL5530":{"name":"A7IV","creator":"Norman"}}}' $B/api/manage/cameras >/dev/null
chk "$(curl -s $B/api/share/$KEY | j 'd["cameras"]["SERIAL5530"]')" A7IV "camera name on share"

echo "— 多語系"
chk "$(curl -s -H 'Accept-Language: en' -H "$T" $B/api/manage/albums/no-such | j 'd["detail"]')" "Album not found" "error in English"
chk "$(curl -s -H 'Accept-Language: ja' -H "$T" $B/api/manage/albums/no-such | j 'd["code"]')" album_not_found "code does not depend on language"
chk "$(curl -s -H 'Accept-Language: ja' $B/a/$KEY | grep -c '<html lang="ja">')" 1 "page language from browser"
chk "$(curl -s "$B/a/$KEY?lang=en" | grep -c '<html lang="en">')" 1 "page language from ?lang="

echo "— 改星、改相簿"
chk "$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"stars":2}' $B/api/photos/${IDS[1]}/rating | j 'd["stars"]')" 2 "rating"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"title":"cos 外拍 v2"}' $B/api/manage/albums/cos_2026 | j 'd["title"]')" "cos 外拍 v2" "patch title"

echo "— 個人連結：只看得到這個人的照片"
J2=${IDS[2]}; J1X=${IDS[1]}
R=$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d "{\"name\":\"Saki\",\"photo_ids\":[\"$J2\",\"bad\"]}" $B/api/manage/albums/cos_2026/people/person-1)
PK=$(echo $R | j 'd["share_key"]')
chk "$(echo $R | j 'd["photos"]')" 1 "person link created, bad id dropped"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H 'Content-Type: application/json' -d '{"name":"x","photo_ids":[]}' $B/api/manage/albums/cos_2026/people/p2)" 401 "person link needs token"
chk "$(curl -s $B/api/share/$PK | j 'len(d["photos"])')" 1 "only this person's photos"
chk "$(curl -s $B/api/share/$PK | j 'd["photos"][0]["id"]')" "$J2" "the right photo"
chk "$(curl -s $B/api/share/$PK | j 'd["title"]')" "cos 外拍 v2 · Saki" "title has the name"
chk "$(curl -s $B/api/share/$PK | grep -c $KEY)" 0 "album share key not leaked"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/o/$J2)" 200 "own photo opens"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/o/$J1X)" 404 "other photo blocked"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/s/$J1X)" 404 "other thumbnail blocked"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/raw/$J1X)" 404 "other raw blocked"
curl -s "$B/api/share/$PK/zip" -o $TMP/p.zip
chk "$(python3 -c "import zipfile,sys; print(len(zipfile.ZipFile(sys.argv[1]).namelist()))" $TMP/p.zip)" 1 "zip has only this person"
chk "$(curl -s $B/a/$PK | grep -c '<title>cos 外拍 v2 · Saki · 返圖')" 1 "page title"
chk "$(curl -s $B/api/share/$KEY | j 'len(d["photos"])')" 3 "album link unaffected"
echo "— 通訊軟體預覽圖"
ogurl() { curl -s $B/a/$1 | sed -n 's/.*og:image" content="\([^"]*\)".*/\1/p' | sed "s#https://photos.test#$B#"; }
OG=$(ogurl $KEY); OGP=$(ogurl $PK)
chk "$(curl -s $B/a/$KEY | grep -c 'photos.test/og/')" 1 "album page has absolute og:image"
chk "$(curl -s $B/a/$KEY | grep -c 'summary_large_image')" 1 "large card"
chk "$(curl -s $B/a/$KEY | grep -c 'name="robots" content="noindex"')" 1 "not indexed"
chk "$(curl -s -o $TMP/og.jpg -w '%{http_code} %{content_type}' $OG)" "200 image/jpeg" "og image served without token"
chk "$($PY -c "from PIL import Image; import sys; print(Image.open(sys.argv[1]).size)" $TMP/og.jpg)" "(1200, 630)" "og size"
chk "$(curl -s -o /dev/null -w '%{http_code}' -I $OG)" 200 "og head works for crawlers"
chk "$OGP" "$(echo $OG | sed "s#/og/$KEY/#/og/$PK/#")" "person cover is their own photo"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/og/$PK/$(echo $J1X | cut -c1-20).jpg)" 404 "person link cannot fetch someone else as cover"
R=$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d "{\"name\":\"Low\",\"photo_ids\":[\"${IDS[3]}\"]}" $B/api/manage/albums/cos_2026/people/low)
LK=$(echo $R | j 'd["share_key"]')
chk "$(curl -s $B/a/$LK | grep -c 'og:image')" 0 "no ★4 photo, no preview image"
chk "$(curl -s $B/a/$LK | grep -c 'og:url')" 1 "text preview still there"
curl -s -X DELETE -H "$T" $B/api/manage/albums/cos_2026/people/low >/dev/null

R=$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d "{\"name\":\"Saki 2\",\"photo_ids\":[\"$J1X\"]}" $B/api/manage/albums/cos_2026/people/person-1)
chk "$(echo $R | j 'd["share_key"]')" "$PK" "update keeps the link"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/o/$J2)" 404 "removed photo blocked at once"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/o/$J1X)" 200 "added photo opens"
curl -s -X DELETE -H "$T" $B/api/manage/albums/cos_2026/people/person-1 >/dev/null
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$PK)" 404 "stopped link is gone"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$PK/o/$J1X)" 404 "stopped link media gone"
R=$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d '{"name":"W","photo_ids":[]}' $B/api/manage/albums/wedding_2026/people/w1)
WK=$(echo $R | j 'd["share_key"]')

echo "— 版本：app 靠它知道伺服器要不要更新"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["api"]')" 9 "api level reported"

echo "— 人物同步：名字 → 照片，帶版本寫入"
FT=$B/api/manage/albums/cos_2026/face-tags; T2="Authorization: Bearer tok2"
ftput() { curl -s -o $TMP/ft.json -w '%{http_code}' -X PUT -H "$1" -H 'Content-Type: application/json' -d "$2" $FT; }
chk "$(curl -s -o /dev/null -w '%{http_code}' $FT)" 401 "face tags need token"
chk "$(curl -s -H "$T" $FT | j 'd["rev"]')" 0 "nothing written yet"
chk "$(ftput "$T" "{\"base_rev\":0,\"people\":{\" Saki \":[\"$J2\",\"bad\"],\"\":[\"$J1X\"],\"Mio\":[\"$J1X\",\"$J2\"]}}")" 200 "first write"
chk "$(j 'd["rev"]' < $TMP/ft.json)" 1 "rev starts at 1"
chk "$(j 'sorted(d["people"])' < $TMP/ft.json)" "['Mio', 'Saki']" "names trimmed, empty name dropped"
chk "$(j 'len(d["people"]["Saki"])' < $TMP/ft.json)" 1 "bad photo id dropped"
chk "$(curl -s -H "$T2" $FT | j 'len(d["people"]["Mio"])')" 2 "another device reads the same"
chk "$(ftput "$T2" "{\"base_rev\":0,\"people\":{\"Other\":[\"$J2\"]}}")" 409 "stale write is refused"
chk "$(j 'd["rev"]' < $TMP/ft.json)" 1 "conflict returns the current version"
chk "$(j 'sorted(d["people"])' < $TMP/ft.json)" "['Mio', 'Saki']" "conflict returns the current people"
chk "$(curl -s -H "$T" $FT | j 'sorted(d["people"])')" "['Mio', 'Saki']" "refused write changed nothing"
chk "$(ftput "$T2" "{\"base_rev\":1,\"people\":{\"Saki\":[\"$J1X\"]}}")" 200 "write with the current version"
chk "$(curl -s -H "$T" $FT | j '(d["rev"], d["people"])')" "(2, {'Saki': ['$J1X']})" "whole document replaced"
EP=$(curl -s -H "$T" $FT | j 'd["epoch"]')
chk "${#EP}" 16 "epoch issued on first write"
chk "$(j 'd["epoch"]' < $TMP/ft.json)" "$EP" "epoch stays across writes"
chk "$(curl -s -H "$T" $B/api/manage/albums/wedding_2026/face-tags | j '(d["rev"], d["people"])')" "(0, {})" "other album untouched"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/manage/albums/nope/face-tags)" 404 "unknown album"
chk "$(curl -s $B/api/share/$KEY | grep -c Saki)" 0 "names are not on the public share API"
chk "$(curl -s -X DELETE -H "$T" $FT | j 'd["removed"]')" 1 "cleared"
chk "$(curl -s -H "$T" $FT | j '(d["rev"], d["epoch"], d["people"])')" "(0, '', {})" "version back to 0 after clearing"
ftput "$T" "{\"base_rev\":0,\"people\":{\"Saki\":[\"$J2\"]}}" >/dev/null
chk "$([ "$(j 'd["epoch"]' < $TMP/ft.json)" != "$EP" ] && echo new)" new "new epoch after clearing"
curl -s -X DELETE -H "$T" $FT >/dev/null

echo "— 人臉分群完整同步：一張照片只分群一次，其他手機拉下來用"
FS=$B/api/manage/faces
P1=11111111-1111-4111-8111-111111111111; P2=22222222-2222-4222-8222-222222222222
F1=AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAA1; F2=AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAA2; F3=AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAA3
fpost() { curl -s -o $TMP/fs.json -w '%{http_code}' -X POST -H "$1" -H 'Content-Type: application/json' -d "$2" $FS; }
chk "$(curl -s -o /dev/null -w '%{http_code}' $FS)" 401 "face sync needs token"
chk "$(curl -s -H "$T" $FS | j '(d["epoch"], d["seq"], d["more"], d["records"])')" "('', 0, False, [])" "empty at first"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["api"]')" 9 "api level 9 (reported)"
NOPE=$(printf 'f%.0s' {1..64})
chk "$(fpost "$T" "{\"source\":\"one\",\"epoch\":\"\",\"people\":[{\"id\":\"$P1\",\"name\":\" Saki \",\"created\":1},{\"id\":\"bad\"}],\"scans\":[{\"photo\":\"$J2\",\"faces\":[{\"id\":\"$F1\",\"person\":\"$P1\",\"vector\":\"AAEC\",\"box\":[0.1,0.2,0.3,0.4]},{\"id\":\"$F2\",\"person\":\"nope\"}]},{\"photo\":\"$NOPE\",\"faces\":[]}]}")" 200 "first scan accepted"
EPF=$(j 'd["epoch"]' < $TMP/fs.json)
chk "${#EPF}" 16 "epoch issued"
chk "$(j 'd["unknown"]' < $TMP/fs.json)" "['$NOPE']" "photo not on the server is held back"
chk "$(j 'd["skipped"]' < $TMP/fs.json)" "[]" "nothing skipped"
chk "$(curl -s -H "$T2" "$FS?source=two" | j 'sorted((r["kind"], r.get("name"), r.get("photo"), r.get("vector"), r.get("box")) for r in d["records"])' | tr -d ' ')" "[('face',None,'$J2','AAEC',[0.1,0.2,0.3,0.4]),('person','Saki',None,None,None),('photo',None,None,None,None)]" "another phone pulls people, faces and the scanned marker"
chk "$(curl -s -H "$T" "$FS?source=one" | j '(len(d["records"]), d["seq"])')" "(0, 3)" "own writes are not sent back, cursor still advances"
chk "$(fpost "$T2" "{\"source\":\"two\",\"epoch\":\"$EPF\",\"scans\":[{\"photo\":\"$J2\",\"faces\":[{\"id\":\"$F3\",\"person\":\"$P2\"}]}]}")" 200 "second scan of the same photo"
chk "$(j 'd["skipped"]' < $TMP/fs.json)" "['$J2']" "already clustered photo is not clustered again"
chk "$(curl -s -H "$T" $FS | j 'len([r for r in d["records"] if r["kind"]=="face"])')" 1 "the first result stands"
chk "$(fpost "$T2" "{\"source\":\"two\",\"epoch\":\"stale\",\"people\":[{\"id\":\"$P2\",\"name\":\"X\"}]}")" 409 "wrong epoch refused"
chk "$(j 'd["epoch"]' < $TMP/fs.json)" "$EPF" "conflict tells the current epoch"
chk "$(fpost "$T2" "{\"source\":\"two\",\"epoch\":\"$EPF\",\"people\":[{\"id\":\"$P2\",\"name\":\"Mio\"}],\"faces\":[{\"id\":\"$F1\",\"photo\":\"$J2\",\"person\":\"$P2\",\"vector\":\"AAEC\"},{\"id\":\"$F3\",\"photo\":\"$J2\",\"person\":\"$P2\"}]}")" 200 "edit: reassign a face, add a manual one"
SEQ=$(j 'd["seq"]' < $TMP/fs.json)
chk "$(curl -s -H "$T" "$FS?since=3&source=one" | j 'sorted((r["kind"], r.get("person") or r.get("name")) for r in d["records"])' | tr -d ' ')" "[('face','$P2'),('face','$P2'),('person','Mio')]" "only what changed since the cursor"
chk "$(curl -s -H "$T" "$FS?since=3&limit=1" | j '(len(d["records"]), d["more"])')" "(1, True)" "paged"
chk "$(fpost "$T" "{\"source\":\"one\",\"epoch\":\"$EPF\",\"faces\":[{\"id\":\"$F3\",\"deleted\":true}],\"people\":[{\"id\":\"$P1\",\"deleted\":true}]}")" 200 "delete a face and a person"
chk "$(curl -s -H "$T2" "$FS?since=$SEQ" | j 'sorted((r["kind"], r.get("deleted"), "vector" in r) for r in d["records"])' | tr -d ' ')" "[('face',True,False),('person',True,False)]" "deletions arrive as markers without data"
chk "$(curl -s $B/api/share/$KEY | grep -c -E 'AAEC|Mio')" 0 "face data is not on the public share API"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X DELETE $FS)" 401 "clearing needs token"

echo "— NAS 備份（沒有標記檔 = 沒掛上，不能算備份）"
mkdir -p $TMP/nas
J1=${IDS[1]}
bstat() { curl -s -H "$T" -H 'Content-Type: application/json' -d "{\"shas\":[\"$J1\",\"nope\"]}" $B/api/manage/backup-status | j 'len(d["done"])'; }
me() { curl -s -H "$T" $B/api/manage/me | j "d['backup']['$1']"; }
sleep 0.6
chk "$(ls $TMP/nas | wc -l | tr -d ' ')" 0 "nothing written while not mounted"
chk "$(bstat)" 0 "not done while not mounted"
chk "$(me available)" False "me: nas not available"
touch $TMP/nas/.culldrop-nas
for i in {1..60}; do [ "$(me pending)" = 0 ] && break; sleep 0.25; done
chk "$(me pending)" 0 "queue drained"
chk "$(bstat)" 1 "done after mount"
chk "$(ls $TMP/nas/cos_2026/DSC00001.JPG $TMP/nas/cos_2026/DSC00001.ARW 2>/dev/null | wc -l | tr -d ' ')" 2 "jpg + raw in album folder, original names"
chk "$(ls $TMP/nas/*/capt0009.ARW 2>/dev/null | wc -l | tr -d ' ')" 1 "raw that came first copied"
chk "$(find $TMP/nas -name '*.part' | wc -l | tr -d ' ')" 0 "no partial files"
if command -v exiftool >/dev/null; then
  xr() { exiftool -s3 -XMP:Rating $TMP/nas/cos_2026/$1; }
  chk "$(xr DSC00001.JPG)" 2 "rating in nas jpg"
  chk "$(xr DSC00001.xmp)" 2 "rating in raw sidecar"
  chk "$(exiftool -s3 -XMP:Subject $TMP/nas/cos_2026/DSC00001.xmp)" "portrait, 人像, AI_VISION" "tags in raw sidecar"
  chk "$(exiftool -s3 -IPTC:Keywords $TMP/nas/cos_2026/DSC00001.JPG)" "portrait, 人像, AI_VISION" "utf-8 iptc keywords"
  curl -s -H "$T" -H 'Content-Type: application/json' -d '{"stars":4}' $B/api/photos/$J1/rating >/dev/null
  for i in {1..40}; do [ "$(xr DSC00001.JPG)$(xr DSC00001.xmp)" = 44 ] && break; sleep 0.25; done
  chk "$(xr DSC00001.JPG)$(xr DSC00001.xmp)" 44 "re-rate reaches nas"
  curl -s -H "$T" -H 'Content-Type: application/json' -d '{"stars":2}' $B/api/photos/$J1/rating >/dev/null
fi
NASCOUNT=$(ls $TMP/nas/cos_2026 | wc -l | tr -d ' ')

echo "— 刪除：依星等、多選、整本"
R=$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"max_stars":2}' $B/api/manage/albums/cos_2026/delete-photos)
chk "$(echo $R | j 'd["deleted"]')" 1 "delete ★2 → 1"; chk "$(echo $R | j 'd["remaining"]')" 2 "remaining 2"
P1=${IDS[1]}
chk "$(ls $TMP/data/originals/${P1:0:2}/$P1.jpg 2>/dev/null | wc -l | tr -d ' ')" 0 "original removed"
chk "$(ls $TMP/data/derived/${P1:0:2}/ 2>/dev/null | grep -c $P1)" 0 "derived removed"
chk "$(ls $TMP/data/originals/*/*.arw 2>/dev/null | wc -l | tr -d ' ')" 1 "paired raw removed, other raw kept"
chk "$(curl -s -o /dev/null -w '%{http_code}' -I -H "$T" $B/api/uploads/aaaa0001$(printf '%036d' 0))" 404 "upload record cleared"
R=$(curl -s -H "$T" -H 'Content-Type: application/json' -d "{\"photo_ids\":[\"${IDS[2]}\",\"nope\"]}" $B/api/manage/albums/cos_2026/delete-photos)
chk "$(echo $R | j 'd["deleted"]')" 1 "delete by id"
chk "$(curl -s -o /dev/null -w '%{http_code}' $OG)" 404 "deleted cover: preview url gone"
R=$(curl -s -X DELETE -H "$T" $B/api/manage/albums/wedding_2026); chk "$(echo $R | j 'd["album_removed"]')" True "album removed"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$KEY2)" 404 "removed album share → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$WK)" 404 "person links go with the album"
chk "$(find $TMP/data/derived -name '*_og.jpg' | wc -l | tr -d ' ')" 0 "preview file removed with the last copy"
chk "$(curl -s -H "$T" $B/api/manage/albums | j 'len(d["albums"])')" 1 "one album left"
chk "$(ls $TMP/nas/cos_2026 | wc -l | tr -d ' ')" $NASCOUNT "deleting photos keeps nas copies"
chk "$(me failed)" 0 "no backup failures"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["storage"]["total_gb"] > 0')" True "me: server disk"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["nas_storage"]["free_gb"] > 0')" True "me: nas disk"
chk "$(grep -ci 'traceback' $TMP/server.log)" 0 "no server tracebacks"

echo "— 刪照片後那張的人臉資料也清掉；清空後重新開始"
chk "$(curl -s -H "$T" "$B/api/manage/faces" | j 'len([r for r in d["records"] if r["kind"] != "person" and not r.get("deleted")])')" 0 "faces of deleted photos are gone"
chk "$(curl -s -H "$T" "$B/api/manage/faces" | j 'len([r for r in d["records"] if "vector" in r])')" 0 "no vector left behind"
chk "$(curl -s -X DELETE -H "$T" $B/api/manage/faces | j 'd["removed"] > 0')" True "cleared"
chk "$(curl -s -H "$T" $B/api/manage/faces | j '(d["epoch"], d["seq"])')" "('', 0)" "fresh epoch after clearing"

echo "— 封鎖：只鎖連錯的人，正確的 token 永遠放行"
BAD="Authorization: Bearer wrong"
code() { curl -s -o /dev/null -w '%{http_code}' "$@" $B/api/manage/me; }
for i in {1..10}; do code -H "$BAD" -H 'X-Forwarded-For: 203.0.113.9' >/dev/null; done
chk "$(code -H "$BAD" -H 'X-Forwarded-For: 203.0.113.9')" 429 "attacker banned"
chk "$(code -H "$T" -H 'X-Forwarded-For: 198.51.100.7')" 200 "phone from elsewhere unaffected"
chk "$(code -H "$BAD" -H 'X-Forwarded-For: 198.51.100.8')" 401 "others not banned"
chk "$(code -H "$BAD" -H 'X-Forwarded-For: 1.2.3.4, 203.0.113.9')" 429 "fake left entry does not escape the ban"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "$T" -H 'X-Forwarded-For: 203.0.113.9' -H 'Content-Type: application/json' -d '{"shas":[]}' $B/api/manage/backup-status)" 200 "correct token passes even from a banned ip"
chk "$(code -H "$BAD" -H 'X-Forwarded-For: 203.0.113.9')" 401 "correct token clears the ban"
(cd "$ROOT/server" && CULLDROP_DATA=$TMP/ip CULLDROP_TRUSTED_PROXIES=10.0.0.1,192.168.1.0/24 $PY - <<'PYEOF'
from starlette.requests import Request
from app.main import client_ip
def req(peer, xff=None):
    h = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return Request({"type": "http", "headers": h, "client": (peer, 1)})
cases = [
    (req("8.8.8.8", "9.9.9.9"), "8.8.8.8", "untrusted peer cannot spoof"),
    (req("10.0.0.1", "9.9.9.9"), "9.9.9.9", "trusted proxy"),
    (req("192.168.1.10", "9.9.9.9"), "9.9.9.9", "trusted cidr"),
    (req("10.0.0.1", "7.7.7.7, 9.9.9.9"), "9.9.9.9", "rightmost wins"),
    (req("10.0.0.1"), "10.0.0.1", "no header"),
    (req("10.0.0.1", "garbage"), "10.0.0.1", "garbage header"),
    (req("10.0.0.1", " ::ffff:9.9.9.9 "), "9.9.9.9", "ipv4 mapped"),
]
for r, want, name in cases:
    got = client_ip(r)
    print("ok" if got == want else f"bad {name}: {got}")
PYEOF
) > $TMP/ip.txt 2>&1
chk "$(sort -u $TMP/ip.txt)" ok "client ip rules"

echo "— 中文相簿名、標籤：iOS 會把 header 從中文處切掉，用 -Encoded 那份"
enc() { python3 -c "import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=''))" "$1"; }
$PY - "$TMP" <<'PYEOF'
import sys
from PIL import Image
for i in (7, 8):
    Image.new("RGB", (300, 200), (i * 20, 90, 90)).save(f"{sys.argv[1]}/zh{i}.jpg", "JPEG")
PYEOF
SZ=$(stat -f %z $TMP/zh7.jpg)
R=$(curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" \
  -H "X-SnapPipe-Album: 2026_11_15_" -H "X-Culldrop-Album-Encoded: $(enc 2026_11_15_殘星會)" \
  -H "X-SnapPipe-Filename: ZH7.JPG" -H 'X-SnapPipe-Tags: ["' -H "X-Culldrop-Tags-Encoded: $(enc '["人像","AI_VISION"]')" \
  -H "X-Culldrop-Creator-Encoded: $(enc 諾曼)" --data-binary @$TMP/zh7.jpg $B/api/uploads/cccc0007$(printf '%032d' 0))
chk "$(echo $R | j 'd["album"]')" "2026_11_15_殘星會" "chinese album name kept"
chk "$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_殘星會 | j 'd["photos"][0]["tags"]')" "['人像', 'AI_VISION']" "chinese tags kept"
chk "$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_殘星會 | j 'd["photos"][0]["creator"]')" "諾曼" "chinese creator kept"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["api"]')" 9 "api level 9"
# 相簿清單每張帶進伺服器的時間（app「依上傳日期」排序用）：管理 API 和返圖頁的清單都有，是剛才的時間
chk "$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_殘星會 | j 'all(isinstance(p["uploaded_at"], float) and abs(p["uploaded_at"] - __import__("time").time()) < 600 for p in d["photos"])')" True "manage listing carries uploaded_at"
chk "$(curl -s $B/api/share/$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_殘星會 | j 'd["share_key"]') | j 'all(isinstance(p["uploaded_at"], float) for p in d["photos"])')" True "share listing carries uploaded_at"
# 舊版 app 造成的分裂：同一場被拆成兩本，用工具併回來
SZ=$(stat -f %z $TMP/zh8.jpg)
curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" \
  -H "X-SnapPipe-Album: 2026_11_15_" -H "X-SnapPipe-Filename: ZH8.JPG" --data-binary @$TMP/zh8.jpg $B/api/uploads/cccc0008$(printf '%032d' 0) >/dev/null
SPLIT_KEY=$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_ | j 'd["share_key"]')
curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d '{"name":"Saki","photo_ids":[]}' $B/api/manage/albums/2026_11_15_/people/saki >/dev/null
MERGE() { (cd "$ROOT/server" && CULLDROP_DATA=$TMP/data $PY -m tools.merge_album 2026_11_15_ 2026_11_15_殘星會 "$@" 2>&1); }
chk "$(MERGE | head -1)" "「2026_11_15_」→「2026_11_15_殘星會」：搬 1 張，重複 0 張（丟掉來源那筆），「2026_11_15_」會刪掉" "merge preview"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/manage/albums/2026_11_15_)" 200 "preview changes nothing"
chk "$(MERGE --apply | tail -1)" "完成：「2026_11_15_殘星會」現在 2 張" "merge applied"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/manage/albums/2026_11_15_)" 404 "split album gone"
chk "$(curl -s -H "$T" $B/api/manage/albums/2026_11_15_殘星會 | j 'sorted(p["name"] for p in d["photos"])')" "['ZH7.JPG', 'ZH8.JPG']" "photos together"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$SPLIT_KEY)" 404 "old split link gone"
chk "$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d '{"name":"Saki","photo_ids":[]}' $B/api/manage/albums/2026_11_15_殘星會/people/saki | j 'd["share_key"] is not None')" True "person link moved"
chk "$(curl -s -X PUT -H "$T" -H "Content-Type: application/octet-stream" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" -H "X-SnapPipe-Album: 2026_11_15_" -H "X-SnapPipe-Filename: ZH8.JPG" --data-binary @$TMP/zh8.jpg $B/api/uploads/cccc0008$(printf '%032d' 0) | j 'd["duplicate"]')" True "re-send after merge is a duplicate"
chk "$(MERGE nope 2>&1 | tail -1)" "找不到相簿：2026_11_15_" "merge refuses missing album"

echo "— 修容（捏臉）：存紀錄、兩個人接力自動合併、改到同一張臉、輸出、還原"
$PY - "$TMP" "$ROOT/server" <<'PYEOF'
import sys
from pathlib import Path
from PIL import Image, ImageChops
sys.path.insert(0, sys.argv[2])
from app import retouch
im = Image.effect_noise((1200, 800), 60).convert("RGB")
ex = Image.Exif(); ex.get_ifd(0x8769)[36867] = "2026:11:20 10:00:00"
im.save(Path(sys.argv[1]) / "RT01.JPG", "JPEG", quality=90, exif=ex)
# 位移是 0 的格子要和原圖一模一樣；動過的只在元件的半徑內
box = (300, 200, 900, 600)
flat = im.transform((600, 400), Image.Transform.MESH, retouch.mesh(box, [["m", 0.5, 0.33, 0.1, 0.0, 0.0]], 1200, 800), Image.Resampling.BICUBIC)
assert ImageChops.difference(flat, im.crop(box)).getbbox() is None, "identity mesh changed pixels"
moved = retouch.warp(im.copy(), {"f": {"prims": [["m", 0.5, 400 / 1200, 0.1, 0.025, 0.0]]}})
x0, y0, x1, y1 = ImageChops.difference(moved, im).getbbox()      # 圓心 (600, 400)、半徑 120px，格子邊緣差 1～2px
assert 478 <= x0 <= 500 and 278 <= y0 <= 300 and 700 <= x1 <= 722 and 500 <= y1 <= 522, (x0, y0, x1, y1)
# 圖層（磨皮、調色…）：只動形狀裡面，沒用到的形狀不存，不合規格的擋掉
square = [0.4, 0.25, 0.6, 0.25, 0.6, 0.45, 0.4, 0.45]
raw = {"box": [0.35, 0.2, 0.65, 0.5], "shapes": {"skin": square, "unused": square},
       "layers": [["band", ["skin"], [], 0.004, 0.002, 0.02, 0.9, 0.5, 1], ["color", ["skin"], [], 0.004, 0.8, [1.05, 1, 0.95], [0, 0, 0], 0.9, 0, 0],
                  ["even", ["skin"], [], 0.004, 0.03, 0.5], ["shine", ["skin"], [], 0.004, 0.03, 0.5, 0.5], ["color", ["skin"], [], 0.004, 1, [1, 1, 1], [0, 0, 0], 1, 0, 0]]}
face = retouch.clean_face(raw, 800 / 1200)
assert [layer[0] for layer in face["layers"]] == ["band", "color", "even", "shine"] and sorted(face["shapes"]) == ["skin"], face
x0, y0, x1, y1 = ImageChops.difference(retouch.paint(im.copy(), {"f": face}), im).getbbox()
assert 440 <= x0 <= 482 and 260 <= y0 <= 302 and 718 <= x1 <= 760 and 538 <= y1 <= 580, (x0, y0, x1, y1)
# 身體的皮膚用點陣遮罩（PNG）：只給調色圖層用，範圍要在這個人附近，圖不能太大
import base64, io
from PIL import ImageDraw
def png_of(size):
    m = Image.new("L", size, 0); ImageDraw.Draw(m).rectangle((size[0] // 4, size[1] // 2, size[0] * 3 // 4, size[1] - 1), fill=255)
    buf = io.BytesIO(); m.save(buf, "PNG"); return base64.b64encode(buf.getvalue()).decode()
body = {"box": [0.3, 0.2, 0.7, 0.6], "png": png_of((40, 40))}
tint = ["color", ["body"], [], 0.002, 1, [1.2, 1, 0.9], [0, 0, 0], 1, 0, 0]
person = retouch.clean_face({**raw, "shapes": {**raw["shapes"], "body": body}, "layers": raw["layers"] + [tint]}, 800 / 1200)
assert person["shapes"]["body"]["png"] == body["png"] and person["layers"][-1][0] == "color", person["layers"]
x0, y0, x1, y1 = ImageChops.difference(retouch.paint(im.copy(), {"f": retouch.clean_face({**raw, "shapes": {"body": body}, "layers": [tint]}, 800 / 1200)}), im).getbbox()
assert 465 <= x0 <= 482 and 465 <= y0 <= 482 and 725 <= x1 <= 746 and 718 <= y1 <= 730, (x0, y0, x1, y1)      # 遮罩的下半、中間一半（放大後邊緣會糊開幾個像素）
for shapes, layers in (({"body": body}, [["band", ["body"], [], 0.004, 0.002, 0.02, 0.9, 0.5, 1]]),              # 不是調色
                       ({"body": {"box": [0.3, 0.2, 0.7, 0.6], "png": png_of((400, 400))}}, [tint]),             # 太大
                       ({"body": {"box": [0.3, 0.2, 0.7, 0.6], "png": "not a png"}}, [tint]),
                       ({"body": {"box": [-0.4, 0.2, 0.2, 0.6], "png": body["png"]}}, [tint])):                  # 離這張臉太遠
    try:
        retouch.clean_face({**raw, "box": [0.45, 0.2, 0.55, 0.3], "shapes": shapes, "layers": layers}, 800 / 1200)
        raise SystemExit(f"accepted a bad raster: {list(shapes['body'])} {layers[0][0]}")
    except retouch.Invalid:
        pass
for bad in (["band", ["nope"], [], 0.004, 0.002, 0.02, 0.9, 0.5, 1], ["band", ["skin"], [], 0.004, 0.02, 0.002, 0.9, 0.5, 1],
            ["color", ["skin"], [], 0.004, 9, [1, 1, 1], [0, 0, 0], 1, 0, 0], ["blur", ["skin"], [], 0.004]):
    try:
        retouch.clean_face({**raw, "layers": [bad]}, 800 / 1200)
        raise SystemExit(f"accepted a bad layer: {bad}")
    except retouch.Invalid:
        pass
# 身體的元件：另一份清單（body），範圍放寬到這個人的全身；多了「夾」和「長條形的推」兩種
tall = Image.effect_noise((1200, 1800), 60).convert("RGB")
head = [0.45, 0.1, 0.55, 0.2]
pinch, slide = ["c", 0.5, 0.5, 0.5, 0.9, 0.08, -0.3, 0.03, 0.03], ["e", 0.5, 0.7, 0, -1, 0.3, 0.6, 0.2, 0, -0.03]
person = retouch.clean_face({"box": head, "params": {"thigh": 50}, "body": [pinch, slide, ["c", 0.5, 0.5, 0.5, 0.9, 0.08, 0, 0.03, 0.03]]}, 1.5)
assert person["prims"] == [] and [p[0] for p in person["body"]] == ["c", "e"], person
assert retouch.same(person, dict(person)) and not retouch.same(person, {**person, "body": person["body"][:1]})
dx, dy = retouch.displace([pinch], 0.53, 0.7)             # 軸右邊：變細 = 從更外面取樣，而且只動垂直軸的方向
assert dx > 0.005 and dy == 0, (dx, dy)
assert retouch.displace([pinch], 0.53, 0.47) == (0.0, 0.0) and abs(retouch.displace([pinch], 0.53, 0.5)[0] - dx / 2) < 1e-9     # 端點外沒有，端點上剛好一半
knee = retouch.displace([["c", 0.5, 0.3, 0.5, 0.5, 0.08, -0.3, 0.03, 0.03], ["c", 0.5, 0.5, 0.5, 0.7, 0.08, -0.3, 0.03, 0.03]], 0.53, 0.51)
assert abs(knee[0] - dx) < 1e-9, (knee, dx)               # 兩段接在同一個關節：接縫處加起來和中段一樣
assert retouch.displace([slide], 0.5, 0.7) == (0.0, 0.03) and retouch.displace([slide], 0.5, 0.39) == (0.0, 0.0) and retouch.displace([slide], 0.5, 1.0)[1] > 0.01
x0, y0, x1, y1 = ImageChops.difference(retouch.warp(tall.copy(), {"f": {"prims": [], "body": [pinch]}}), tall).getbbox()
assert 500 <= x0 <= 512 and 560 <= y0 <= 572 and 688 <= x1 <= 700 and 1108 <= y1 <= 1120, (x0, y0, x1, y1)
# 臉和身體併成一大塊時，臉上細的元件還是用細格子：和單獨算臉的結果幾乎一樣（格子的起點不同，差不到一個灰階）
from PIL import ImageFilter
soft = tall.filter(ImageFilter.GaussianBlur(2))
eye = ["s", 0.48, 0.14, 1, 0, 0.03, 0.025, 0.4]
alone = retouch.warp(soft.copy(), {"f": {"prims": [eye]}})
both = retouch.warp(soft.copy(), {"f": {"prims": [eye], "body": [["c", 0.5, 0.5, 0.5, 0.9, 0.08, -0.3, 0.03, 0.03]]}})
area = (500, 100, 660, 240)
moved = max(hi for _, hi in ImageChops.difference(alone.crop(area), soft.crop(area)).getextrema())
worst = max(hi for _, hi in ImageChops.difference(alone.crop(area), both.crop(area)).getextrema())
assert moved >= 10 and worst <= 3, f"face detail changed when merged with the body: moved {moved}, differs by {worst}"
for bad in ([["c", 0.5, 0.5, 0.5, 0.5, 0.08, -0.3, 0.03, 0.03]], [["c", 0.5, 0.5, 0.5, 0.9, 0.08, -0.9, 0.03, 0.03]], [["c", 0.5, 0.5, 0.5, 0.9, 0.9, -0.3, 0.03, 0.03]],
            [["e", 0.5, 0.7, 0, -1, 0.3, 0.6, 0.02, 0, -0.03]], [["e", 0.5, 0.7, 0, 0, 0.3, 0.6, 0.2, 0, -0.03]], [["m", 0.5, 1.7, 0.1, 0.01, 0]], [["x", 0.5, 0.5]]):
    try:
        retouch.clean_face({"box": head, "body": bad}, 1.5)
        raise SystemExit(f"accepted a bad body prim: {bad}")
    except retouch.Invalid:
        pass
try:
    retouch.clean_face({"box": head, "prims": [["m", 0.5, 0.7, 0.05, 0.01, 0]]}, 1.5)      # 臉的那一份還是只能在臉附近
    raise SystemExit("accepted a face prim far from the face")
except retouch.Invalid:
    pass
PYEOF
chk $? 0 "warp and layers: identity stays identical, changes stay inside the face, bad layers are refused, body prims"
$PY - "$ROOT/server" <<'PYEOF'
import math, random, sys
from PIL import Image, ImageChops
sys.path.insert(0, sys.argv[1])
from app import retouch
# 沿線推（"l"）：沿著線對「推」做積分。直線中段線上的內容剛好移動 m，離線 d 是 m·(1 − d²/r²)^2.5，端點一半，處處連續
r, m = 0.1, 0.03
straight = ["l", r, 0.2, 0.5, 0, m, 0.8, 0.5, 0, m]
near = lambda a, b: abs(a - b) < 1e-9
dx, dy = retouch.displace([straight], 0.5, 0.5)
assert dx == 0 and near(dy, -m), (dx, dy)                                              # 輸出的點往回取樣 = 內容往 m 的方向移動 m
for d in (0.02, 0.05, 0.08):
    assert near(retouch.displace([straight], 0.5, 0.5 + d)[1], -m * (1 - d * d / (r * r)) ** 2.5), d
assert retouch.displace([straight], 0.5, 0.5 + r + 1e-6) == (0.0, 0.0)
assert near(retouch.displace([straight], 0.2, 0.5)[1], -m / 2) and near(retouch.displace([straight], 0.8, 0.5)[1], -m / 2)      # 端點剛好一半
assert retouch.displace([straight], 0.2 - r - 1e-6, 0.5) == (0.0, 0.0)
bent = ["l", r, 0.3, 0.3, m, 0, 0.3, 0.6, m, 0, 0.7, 0.6, m, 0]                         # 轉角：兩邊各一半，加起來還是 m
assert near(retouch.displace([bent], 0.3, 0.6)[0], -m)
ramp = ["l", r, 0.2, 0.5, 0, 0, 0.8, 0.5, 0, m]                                         # 每個點各自的推動向量，中間線性內插
assert near(retouch.displace([ramp], 0.5, 0.5)[1], -m / 2) and abs(retouch.displace([ramp], 0.65, 0.5)[1]) > abs(retouch.displace([ramp], 0.35, 0.5)[1])
# 和直接數值積分比；沿任意方向走一小步，位移不會跳
wavy = ["l", 0.12, 0.2, 0.5, 0.01, 0.03, 0.4, 0.42, -0.02, 0.04, 0.55, 0.6, 0.03, 0.0, 0.56, 0.75, 0.0, -0.05]
def numeric(p, x, y, n=4000):
    dx = dy = 0.0
    for i in range(2, len(p) - 4, 4):
        x0, y0, a0, b0, x1, y1, a1, b1 = p[i:i + 8]
        length = math.hypot(x1 - x0, y1 - y0)
        for k in range(n):
            t = (k + 0.5) / n
            w = 1 - ((x - x0 - (x1 - x0) * t) ** 2 + (y - y0 - (y1 - y0) * t) ** 2) / (p[1] * p[1])
            if w > 0:
                dx -= (a0 + (a1 - a0) * t) * w * w * length / n
                dy -= (b0 + (b1 - b0) * t) * w * w * length / n
    return dx * 15 / 16 / p[1], dy * 15 / 16 / p[1]
random.seed(7)
for _ in range(60):
    x, y = random.uniform(0.05, 0.75), random.uniform(0.25, 0.9)
    a, b = retouch.displace([wavy], x, y), numeric(wavy, x, y)
    assert abs(a[0] - b[0]) < 1e-7 and abs(a[1] - b[1]) < 1e-7, (x, y, a, b)
jump = 0.0
for k in range(4000):
    t = k / 4000
    p0, p1 = retouch.displace([wavy], 0.05 + 0.7 * t, 0.3 + 0.55 * t), retouch.displace([wavy], 0.05 + 0.7 * (t + 0.00025), 0.3 + 0.55 * (t + 0.00025))
    jump = max(jump, math.hypot(p1[0] - p0[0], p1[1] - p0[1]))
assert jump < 2e-4, jump                                                                 # 一步 0.0002：最多動 |m| / r × 1.7 × 步長
# 存檔的檢查：沒有效果的丟掉，不合規格的擋掉
box = [0.35, 0.2, 0.65, 0.5]
face = retouch.clean_face({"box": box, "prims": [["l", 0.1, 0.4, 0.3, 0.02, 0, 0.4, 0.4, 0.02, 0.01, 0.45, 0.45, 0, 0], ["l", 0.1, 0.4, 0.3, 0, 0, 0.4, 0.4, 0, 0]]}, 800 / 1200)
assert face["prims"] == [["l", 0.1, 0.4, 0.3, 0.02, 0.0, 0.4, 0.4, 0.02, 0.01, 0.45, 0.45, 0.0, 0.0]], face
many = lambda n: ["l", 0.1] + [v for i in range(n) for v in (0.4 + 0.005 * i, 0.3, 0.01, 0)]
assert len(retouch.clean_face({"box": box, "prims": [many(24)]}, 800 / 1200)["prims"][0]) == 98
for bad in (["l", 0.1, 0.4, 0.3, 0.02, 0], many(25), ["l", 0.1, 0.4, 0.3, 0.02, 0, 0.4, 0.4, 0.02],             # 一個點、太多點、長度不對
            ["l", 0.1, 0.4, 0.3, 0.06, 0, 0.4, 0.4, 0, 0], ["l", 0.9, 0.4, 0.3, 0.02, 0, 0.4, 0.4, 0, 0],      # 推太遠（超過半徑的一半）、半徑太大
            ["l", 0.1, 0.4, 0.3, 0.02, 0, 0.4, 1.4, 0, 0], ["l", 0.1, 0.4, 0.3, 0.02, 0, 0.4, 0.3, 0.02, 0],   # 離臉太遠、長度是 0
            ["l", 0.1, 0.4, 0.3, 0.02, 0, 0.4, "x", 0, 0]):
    try:
        retouch.clean_face({"box": box, "prims": [bad]}, 800 / 1200)
        raise SystemExit(f"accepted a bad line: {bad}")
    except retouch.Invalid:
        pass
assert retouch.clean_face({"box": box, "body": [["l", 0.2, 0.4, 0.9, 0.02, 0, 0.4, 1.2, 0.02, 0]]}, 1.5)["body"]     # 身體那一份範圍比較大
# 輸出：只動線的兩側 r 以內
im = Image.effect_noise((1200, 800), 60).convert("RGB")
x0, y0, x1, y1 = ImageChops.difference(retouch.warp(im.copy(), {"f": {"prims": [["l", 0.05, 0.4, 0.3, 0.015, 0, 0.4, 0.4, 0.015, 0]]}}), im).getbbox()
assert 416 <= x0 <= 440 and 296 <= y0 <= 320 and 520 <= x1 <= 544 and 520 <= y1 <= 544, (x0, y0, x1, y1)        # 線 (480, 360)→(480, 480)、r = 60px
PYEOF
chk $? 0 "line push: moves by m on the line, falls off away from it, half at the ends, continuous, bad lines are refused"
RK=$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"retouch_test"}' $B/api/manage/albums | j 'd["share_key"]')
RP=$(put $TMP/RT01.JPG "dddd0001$(printf '%036d' 0)" retouch_test | j 'd["photo_id"]')
RU=$B/api/share/$RK/retouch/$RP
# 返圖頁的 CSS / JS 網址帶版本：更新伺服器後瀏覽器不會拿舊的快取來配新的頁面
chk "$(curl -s $B/a/$RK | grep -c -E '/static/(style\.css|i18n\.js|retouch\.js|app\.js)\?v=[0-9a-f]{10}"')" 4 "static files are versioned"
rt() { curl -s -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
rtc() { curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
FA='{"box":[0.2,0.2,0.4,0.4],"params":{"slim":40},"prims":[["m",0.3,0.3,0.08,0.01,0]]}'
FA2='{"box":[0.21,0.2,0.41,0.4],"params":{"slim":80},"prims":[["m",0.3,0.3,0.08,0.02,0]]}'
FB='{"box":[0.6,0.2,0.8,0.4],"params":{"eye":30},"prims":[["s",0.7,0.3,1,0,0.05,0.04,0.2]]}'
chk "$(curl -s $B/api/share/$RK | j 'd["retouch"]["vendor"].startswith("/vendor/")')" True "share json says retouch is on"
chk "$(curl -s $RU | j '(d["head"], d["state"], d["commits"])')" "(None, {}, [])" "no history yet"
R=$(rt "{\"parent\":null,\"author\":\"阿明\",\"message\":\"第一筆\",\"faces\":{\"faceaaaa\":$FA}}"); C1=$(echo $R | j 'd["head"]')
chk "$(echo $R | j '(len(d["commits"]), d["state"]["faceaaaa"]["by"], d["commits"][0]["changed"], d["commits"][0]["message"])')" "(1, '阿明', ['faceaaaa'], '第一筆')" "first commit"
chk "$(echo $R | j '(d["commits"][0]["params"], d["commits"][0]["boxes"])')" "({'faceaaaa': {'slim': 40.0}}, {'faceaaaa': [0.2, 0.2, 0.4, 0.4]})" "commit list carries each face's sliders and position"
chk "$(curl -s $B/api/share/$RK | j 'd["photos"][0]["retouch"]')" "$C1" "gallery points at the commit"
chk "$(curl -s -H "$T" $B/api/manage/albums/retouch_test | j '(d["photos"][0]["retouch"], d["retouch"]["vendor"].startswith("/vendor/"))')" "('$C1', True)" "the app's album json points at the commit too"
chk "$(curl -s "$RU?head=$C1" | j 'd')" "{'head': '$C1', 'unchanged': True}" "polling with the current head is cheap"
# 小美開始改的時候還沒人存過（parent = null），她改的是另一張臉 → 自動接在阿明後面
R=$(rt "{\"parent\":null,\"author\":\"小美\",\"faces\":{\"facebbbb\":$FB}}"); C2=$(echo $R | j 'd["head"]')
chk "$(echo $R | j '(sorted(d["state"]), d["commits"][0]["parent"] == d["commits"][1]["id"])')" "(['faceaaaa', 'facebbbb'], True)" "another face merges on top"
# 同一張臉（位置重疊、id 不同）兩邊都改 → 409，什麼都不存；force → 用後到的
R=$(rt "{\"parent\":null,\"author\":\"小美\",\"faces\":{\"facecccc\":$FA2}}")
chk "$(rtc "{\"parent\":null,\"author\":\"小美\",\"faces\":{\"facecccc\":$FA2}}")" 409 "same face changed by both → 409"
chk "$(echo $R | j '(d["code"], d["conflicts"], d["head"])')" "('retouch_conflict', ['faceaaaa'], '$C2')" "conflict names the face, nothing saved"
R=$(rt "{\"parent\":null,\"author\":\"小美\",\"force\":true,\"faces\":{\"facecccc\":$FA2}}"); C3=$(echo $R | j 'd["head"]')
chk "$(echo $R | j '(sorted(d["state"]), d["state"]["faceaaaa"]["params"], d["state"]["faceaaaa"]["by"])')" "(['faceaaaa', 'facebbbb'], {'slim': 80.0}, '小美')" "force keeps mine, under the existing face id"
chk "$(rt "{\"parent\":\"$C3\",\"author\":\"小美\",\"faces\":{\"faceaaaa\":$FA2}}" | j '(d["head"], len(d["commits"]))')" "('$C3', 3)" "saving the same thing adds no commit"
# 輸出：原尺寸、保留 EXIF、只動臉的範圍
curl -s -o $TMP/rt_o.jpg -D $TMP/rt_h.txt $B/media/$RK/retouch/$C3/o/$RP
chk "$(grep -ci 'RT01_retouch.jpg' $TMP/rt_h.txt)" 1 "retouched download has its own filename"
chk "$($PY -c "
from PIL import Image, ImageChops, ImageStat
a, b = Image.open('$TMP/RT01.JPG'), Image.open('$TMP/rt_o.jpg')
d = ImageChops.difference(a, b)
inside, outside = ImageStat.Stat(d.crop((310, 310, 410, 410))).mean[0], ImageStat.Stat(d.crop((0, 600, 200, 800))).mean[0]
print(b.size, b.getexif().get_ifd(0x8769).get(36867), inside > 4 * outside)")" "(1200, 800) 2026:11:20 10:00:00 True" "full-size render: warped at the face, untouched elsewhere, EXIF kept"
chk "$(curl -s -o /dev/null -w '%{http_code} %{content_type}' $B/media/$RK/retouch/$C3/t/$RP)" "200 image/webp" "retouched thumbnail"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$RK/retouch/000000000000/p/$RP)" 404 "unknown commit → 404"
chk "$(curl -s $B/api/share/$RK/zip | $PY -c "import sys, zipfile, io; print(sorted(zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())).namelist()))")" "['RT01.JPG', 'RT01_retouch.jpg']" "zip has the original and the retouched copy"
# 還原：不刪紀錄，還原本身也是一筆
R=$(rt "{\"commit\":\"$C1\",\"author\":\"阿明\"}" $RU/restore)
chk "$(echo $R | j '(sorted(d["state"]), d["state"]["faceaaaa"]["params"], d["commits"][0]["kind"], d["commits"][0]["ref"], len(d["commits"]))')" "(['faceaaaa'], {'slim': 40.0}, 'restore', '$C1', 4)" "restore is a new commit, history kept"
chk "$(ls $TMP/data/retouch/*/ | grep -c "_${C3}_")" 0 "renders of the replaced commit are removed"
R=$(rt '{"commit":null,"author":"阿明"}' $RU/restore)
chk "$(echo $R | j '(d["state"], len(d["commits"]))')" "({}, 5)" "restore to the original"
chk "$(curl -s $B/api/share/$RK | j 'd["photos"][0].get("retouch")')" None "gallery shows the original again"
chk "$(curl -s $RU/commits/$C2 | j 'sorted(d["state"])')" "['faceaaaa', 'facebbbb']" "old commits stay readable"
# 擋掉的
chk "$(rtc '{"author":"x","faces":{"faceaaaa":{"box":[0.2,0.2,0.4,0.4],"prims":[["m",0.9,0.6,0.05,0.01,0]]}}}')" 400 "can't warp far from the face"
chk "$(rtc '{"author":"x","faces":{"faceaaaa":{"box":[0.2,0.2,0.4,0.4],"prims":[["m",0.3,0.65,0.05,0.01,0]]}}}')" 400 "…nor more than a face height below it"
chk "$(curl -s -H 'Content-Type: application/json' -d '{"parent":null,"author":"x","force":true,"faces":{"faceaaaa":{"box":[0.2,0.2,0.4,0.4],"params":{"neck":50},"prims":[["m",0.3,0.55,0.05,0.01,0]]}}}' $RU | j 'd["state"]["faceaaaa"]["params"]')" "{'neck': 50.0}" "the neck, up to a face height below the face, is allowed"
rt '{"commit":null,"author":"x"}' $RU/restore >/dev/null
chk "$(rtc '{"author":"x","faces":{"faceaaaa":{"box":[0.2,0.2,0.4,0.4],"prims":[["m",0.3,0.3,0.05,0.04,0]]}}}')" 400 "can't push further than half the radius"
chk "$(rtc "{\"author\":\"x\",\"faces\":{\"BAD ID\":$FA}}")" 400 "bad face id → 400"
# 開始改時的那一筆已經被清掉（每張只留 500 筆）：不回 404，當作從空白開始合併——別人的臉有不同版本就 409 讓他決定
rp() { curl -s -H 'X-Forwarded-For: 10.9.9.9' -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
rpc() { curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 10.9.9.9' -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
P1=$(rp "{\"parent\":null,\"author\":\"阿明\",\"faces\":{\"faceaaaa\":$FA}}" | j 'd["head"]')
P2=$(rp "{\"parent\":\"$P1\",\"author\":\"小美\",\"faces\":{\"faceaaaa\":$FA2}}" | j 'd["head"]')
$PY -c "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('DELETE FROM retouch_commits WHERE id=?', (sys.argv[2],)); c.commit()" "$TMP/data/culldrop.db" "$P1"
chk "$(rp "{\"author\":\"阿明\",\"parent\":\"$P1\",\"faces\":{\"faceaaaa\":$FA}}" | j '(d["code"], d["conflicts"], d["head"] == "'$P2'")')" "('retouch_conflict', ['faceaaaa'], True)" "pruned parent, same face changed since → 409 with the latest state, not 404"
chk "$(rp "{\"author\":\"阿明\",\"parent\":\"$P1\",\"faces\":{\"facebbbb\":$FB}}" | j 'sorted(d["state"])')" "['faceaaaa', 'facebbbb']" "pruned parent, another face → merges on top"
chk "$(rp "{\"author\":\"阿明\",\"parent\":\"$P1\",\"force\":true,\"faces\":{\"faceaaaa\":$FA}}" | j 'd["state"]["faceaaaa"]["params"]')" "{'slim': 40.0}" "pruned parent + force → mine wins"
chk "$(rpc "{\"author\":\"x\",\"parent\":\"000000000000\",\"faces\":{\"facecccc\":$FA2}}")" 409 "an unknown parent is treated the same way (a new id over the same face → 409, not 404)"
chk "$(rpc "{\"commit\":\"$P1\",\"author\":\"阿明\"}" $RU/restore)" 404 "restoring to a pruned commit is still 404"
rp '{"commit":null,"author":"x"}' $RU/restore >/dev/null
chk "$(curl -s -H 'Accept-Language: en' -H 'Content-Type: application/json' -d "{\"author\":\"\",\"faces\":{\"faceaaaa\":$FA}}" $RU | j 'd["detail"]')" "The name must be 1 to 24 characters" "a name is required, errors are localized"
chk "$(rtc "{\"author\":\"x\",\"faces\":{\"faceaaaa\":$FA}}" $B/api/share/nokey/retouch/$RP)" 404 "unknown share key → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/vendor/mediapipe-0.0.0/vision_bundle.mjs)" 404 "only the pinned vendor files are served"
# MediaPipe 會把使用紀錄送去 Google：瀏覽器拿到的是拿掉這段的版本，換了網址（舊網址的原版被當 immutable 快取著）
chk "$(curl -s $B/api/share/$RK | j 'd["retouch"]["vendor"]')" "/vendor/mediapipe-1.2.3-nolog1" "vendor url moved so cached bundles with telemetry are not reused"
chk "$(curl -s $B/vendor/mediapipe-1.2.3-nolog1/vision_bundle.mjs)" "PATCHED" "the bundle served has the Google usage logging removed"
chk "$(curl -s $B/vendor/mediapipe-1.2.3/vision_bundle.mjs)" "PATCHED" "…also on the old url (apps remember it)"
chk "$(curl -s $B/vendor/mediapipe-1.2.3-nolog1/face_landmarker.task)" "fake face_landmarker.task" "models are served as downloaded"
# 皮膚、膚色的圖層也跟著紀錄走，輸出時先調色再變形
FL='{"box":[0.2,0.2,0.4,0.4],"params":{"smooth":60,"whiten":30},"shapes":{"oval":[0.22,0.22,0.38,0.22,0.38,0.38,0.22,0.38]},"layers":[["band",["oval"],[],0.004,0.001,0.01,0.6,0.02,0.1],["color",["oval"],[],0.004,0.8,[1,1,1],[0,0,0],0.95,0,0]]}'
R=$(rt "{\"parent\":null,\"author\":\"小美\",\"faces\":{\"faceaaaa\":$FL}}"); C6=$(echo $R | j 'd["head"]')
chk "$(echo $R | j '([l[0] for l in d["state"]["faceaaaa"]["layers"]], d["state"]["faceaaaa"]["prims"], d["commits"][0]["params"]["faceaaaa"])')" "(['band', 'color'], [], {'smooth': 60.0, 'whiten': 30.0})" "skin layers are saved with the face"
curl -s -o $TMP/rt_l.jpg $B/media/$RK/retouch/$C6/o/$RP
chk "$($PY -c "
from PIL import Image, ImageStat
a, b = Image.open('$TMP/RT01.JPG'), Image.open('$TMP/rt_l.jpg')
inside = lambda im: ImageStat.Stat(im.crop((300, 300, 420, 420)).convert('L'))
print(inside(b).mean[0] > inside(a).mean[0] + 5, inside(b).stddev[0] < inside(a).stddev[0])")" "True True" "render with layers: brighter and smoother inside the shape"
chk "$(rtc '{"author":"x","faces":{"faceaaaa":{"box":[0.2,0.2,0.4,0.4],"shapes":{"oval":[0.22,0.22,0.38,0.22,0.38,0.38]},"layers":[["band",["nope"],[],0.004,0.001,0.01,0.6,0.02,0.1]]}}}')" 400 "layer naming a missing shape → 400"
# 身體的元件（body）也跟著紀錄走；只有身體、沒有臉的元件也算修過。順便帶一條沿線推（"l"，長度不固定的那一種）
FBODY='{"box":[0.45,0.1,0.55,0.25],"params":{"waist":60},"body":[["c",0.5,0.3,0.5,0.5,0.1,-0.3,0.04,0.04],["l",0.03,0.5,0.35,0.005,0,0.5,0.45,0.005,0]]}'
R=$(rt "{\"parent\":\"$C6\",\"author\":\"小美\",\"faces\":{\"facecccc\":$FBODY}}"); C7=$(echo $R | j 'd["head"]')
chk "$(echo $R | j '(d["state"]["facecccc"]["body"], d["state"]["facecccc"]["prims"], d["commits"][0]["params"]["facecccc"])')" "([['c', 0.5, 0.3, 0.5, 0.5, 0.1, -0.3, 0.04, 0.04], ['l', 0.03, 0.5, 0.35, 0.005, 0.0, 0.5, 0.45, 0.005, 0.0]], [], {'waist': 60.0})" "body prims are saved with the face"
curl -s -o $TMP/rt_b.jpg $B/media/$RK/retouch/$C7/o/$RP
chk "$($PY -c "
from PIL import Image, ImageChops
a, b = Image.open('$TMP/rt_l.jpg'), Image.open('$TMP/rt_b.jpg')
x0, y0, x1, y1 = ImageChops.difference(a, b).point(lambda v: 255 if v > 24 else 0).getbbox()
print(470 <= x0 <= 500 and 300 <= y0 <= 340 and 700 <= x1 <= 730 and 620 <= y1 <= 660)")" "True" "render with body prims: only the body area moves"
chk "$(rtc '{"author":"x","faces":{"facecccc":{"box":[0.45,0.1,0.55,0.25],"body":[["c",0.5,0.3,0.5,0.5,0.1,-0.9,0.04,0.04]]}}}')" 400 "body prim out of range → 400"
rt "{\"commit\":null,\"author\":\"阿明\"}" $RU/restore >/dev/null
echo "— 修容的特徵點：跟著存檔帶上來、讀紀錄時回來、存檔帶的格式不對就略過、補的格式不對回 400、只留現在有修的臉"
# 這一段的寫入算在另一個來源 IP 上：整份測試的修容寫入已經接近每分鐘的上限
rtl() { curl -s -H 'X-Forwarded-For: 10.7.7.7' -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
rtlc() { curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 10.7.7.7' -H 'Content-Type: application/json' -d "$1" ${2:-$RU}; }
LM=$($PY -c "import json; print(json.dumps([round(0.45 + 0.1 * (i % 7) / 7, 6) if i % 2 == 0 else round(0.1 + 0.15 * (i % 11) / 11, 6) for i in range(956)]))")
C8=$(rtl "{\"parent\":$(curl -s $RU | j 'json.dumps(d["head"])'),\"author\":\"阿明\",\"faces\":{\"faceaaaa\":$FA},\"landmarks\":{\"faceaaaa\":$LM,\"facezzzz\":$LM,\"faceshort\":[0.1,0.2]}}" | j 'd["head"]')
chk "$(curl -s $RU | j '(sorted(d["landmarks"]), len(d["landmarks"]["faceaaaa"]), d["landmarks"]["faceaaaa"][:2])')" "(['faceaaaa'], 956, [0.45, 0.113636])" "landmarks come back for faces that are retouched, and only those"
chk "$(curl -s "$RU?head=$C8" | j 'd.get("landmarks")')" None "polling with nothing new does not resend them"
# 補傳：有這個功能之前存的臉沒有特徵點，誰打開照片認得它就補上（不多一筆紀錄，已經有的不蓋）
LM2=$($PY -c "import json; print(json.dumps([0.7 if i % 2 == 0 else 0.25 for i in range(956)]))")
chk "$(rtl "{\"landmarks\":{\"faceaaaa\":$LM2,\"facenone\":$LM2}}" $RU/landmarks | j '(d["added"], d["known"])')" "(0, ['faceaaaa'])" "backfill never overwrites what the saver sent, and ignores faces that are not retouched"
FB2='{"box":[0.6,0.2,0.8,0.4],"params":{"slim":40},"prims":[["m",0.7,0.3,0.08,0.01,0]]}'
C9=$(rtl "{\"parent\":\"$C8\",\"author\":\"阿明\",\"faces\":{\"facebbbb\":$FB2}}" | j 'd["head"]')
chk "$(curl -s $RU | j 'sorted(d["landmarks"])')" "['faceaaaa']" "a face saved without landmarks has none yet"
chk "$(rtl "{\"landmarks\":{\"facebbbb\":$LM2}}" $RU/landmarks | j '(d["added"], d["known"])')" "(1, ['faceaaaa', 'facebbbb'])" "backfill adds the missing one"
chk "$(curl -s $RU | j '(d["head"] == "'$C9'", len(d["commits"]) , d["landmarks"]["facebbbb"][:2])' | sed 's/, [0-9]*, /, N, /')" "(True, N, [0.7, 0.25])" "…without making a commit"
# 補特徵點收到不合法的資料：400 並說明原因（合法但沒收才是 200 added:0）
lmerr() { curl -s -H 'X-Forwarded-For: 10.7.7.7' -H "Accept-Language: ${2:-zh-TW}" -H 'Content-Type: application/json' -d "$1" $RU/landmarks | j 'd["detail"]'; }
chk "$(rtlc '{"landmarks":{"facebbbb":[1,2,3]}}' $RU/landmarks)" 400 "a malformed backfill is a 400, not a silent added:0"
chk "$(lmerr '{"landmarks":{"facebbbb":[1,2,3]}}')" "每張臉要有 478 個特徵點（956 個數字）" "…saying the point count is wrong"
chk "$(lmerr '{"landmarks":{"facebbbb":[1,2,3]}}' en)" "Each face needs 478 landmarks (956 numbers)" "…localized (en)"
chk "$(lmerr '{}' ja)" "特徴点データは「顔 ID → 座標」のオブジェクトにしてください" "missing landmarks → 400 (ja)"
chk "$(lmerr '{"landmarks":[]}')" "特徵點資料要是「臉 id → 座標」的物件" "landmarks not an object → 400"
chk "$(lmerr "{\"landmarks\":{\"BAD ID\":$LM2}}" en)" "Invalid face id: BAD ID" "bad face id → 400"
chk "$(lmerr "{\"landmarks\":{\"facebbbb\":$(echo $LM2 | sed 's/0.7/"x"/')}}")" "特徵點座標要是數字" "non-number → 400"
chk "$(lmerr "{\"landmarks\":{\"facebbbb\":$(echo $LM2 | sed 's/0.7/9/')}}")" "特徵點超出照片範圍" "outside the photo → 400"
chk "$(lmerr "$($PY -c 'import json; print(json.dumps({"landmarks": {f"face{i:04d}": [1] for i in range(65)}}))')" en)" "Landmarks for up to 64 faces at a time" "too many faces → 400"
chk "$(rtl "{\"landmarks\":{\"facenone\":$LM2}}" $RU/landmarks | j 'd["added"]')" 0 "valid but not taken (face not retouched) → 200 added:0"
chk "$(rtlc "{\"parent\":\"$C9\",\"author\":\"阿明\",\"faces\":{\"facebbbb\":$FB2},\"landmarks\":{\"facebbbb\":[1,2,3]}}")" 200 "a save with malformed landmarks still saves (they are skipped there)"
rtl "{\"commit\":null,\"author\":\"阿明\"}" $RU/restore >/dev/null
chk "$(curl -s $RU | j 'd["landmarks"]')" "{}" "a face that is no longer retouched has none"
chk "$(rtl "{\"commit\":\"$C8\",\"author\":\"阿明\"}" $RU/restore | j 'len(d["landmarks"].get("faceaaaa", []))')" 956 "restoring the face brings its landmarks back"
rtl "{\"commit\":null,\"author\":\"阿明\"}" $RU/restore >/dev/null
echo "— 修容限流：自動補特徵點和使用者存檔各算各的額度"
rq() { curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 10.8.8.8' -H 'Content-Type: application/json' -d "$1" $2; }
LMOK="{\"landmarks\":{\"faceaaaa\":$LM}}"
N429=0; for i in $(seq 40); do [ "$(rq "$LMOK" $RU/landmarks)" = 429 ] && N429=$((N429+1)); done
chk "$N429" 0 "40 landmark backfills in a minute are not throttled"
chk "$(rq '{"author":"x","faces":{}}' $RU)" 400 "…and do not use up the save quota (the save is checked, not 429)"
for i in $(seq 29); do rq '{"author":"x","faces":{}}' $RU >/dev/null; done
chk "$(rq '{"author":"x","faces":{}}' $RU)" 429 "the 31st save in a minute is throttled"
chk "$(curl -s -i -H 'X-Forwarded-For: 10.8.8.8' -H 'Content-Type: application/json' -d '{"author":"x","faces":{}}' $RU | grep -i '^retry-after' | tr -d '\r' | tr A-Z a-z)" "retry-after: 60" "…with Retry-After"
chk "$(rq "$LMOK" $RU/landmarks)" 200 "landmarks still go through while saves are throttled"
echo "— 調色紀錄（app 用）：要裝置 token、存一筆、一樣的不重複、還原、刪照片一起清"
DU=$B/api/share/$RK/develop/$RP
dv() { curl -s -H "$T" -H 'Content-Type: application/json' -d "$1" "${2:-$DU}"; }
chk "$(curl -s -o /dev/null -w '%{http_code}' $DU)" 401 "develop history needs the device token"
chk "$(curl -s -H "$T" $DU | j 'len(d["commits"])')" 0 "no colour history yet"
D1=$(dv '{"recipe":{"version":1,"basic":{"exposure":0.5}}}' | j 'd["commits"][0]["id"]')
chk "${#D1}" 12 "saving a recipe makes a commit"
chk "$(dv '{"recipe":{"version":1,"basic":{"exposure":0.5}}}' | j 'len(d["commits"])')" 1 "saving the same recipe again adds nothing"
chk "$(dv '{"recipe":{"version":1,"basic":{"exposure":0.5,"contrast":20},"curve":{"rgb":[0,0,0.5,0.6,1,1]}}}' | j '(len(d["commits"]), d["commits"][0]["recipe"]["basic"]["contrast"], d["commits"][0]["kind"])')" "(2, 20, 'edit')" "a second commit, newest first"
chk "$(dv "{\"commit\":\"$D1\"}" $DU/restore | j '(len(d["commits"]), d["commits"][0]["kind"], d["commits"][0]["ref"] == "'$D1'", d["commits"][0]["recipe"]["basic"])')" "(3, 'restore', True, {'exposure': 0.5})" "restoring is a commit of its own"
chk "$(dv '{"commit":null}' $DU/restore | j '(len(d["commits"]), d["commits"][0]["recipe"])')" "(4, {})" "restore to the original = an empty recipe"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"commit":"000000000000"}' $DU/restore)" 404 "unknown commit → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":[1,2]}' $DU)" 400 "a recipe must be an object"
for bc in '{"w":1.5,"h":1}' '{"x":0,"y":0,"w":0,"h":1}' '{"x":-0.2,"y":0,"w":0.5,"h":0.5}' '{"quarter":"a"}' '{"x":0.6,"y":0,"w":0.6,"h":1}' '[1]' \
          '{"angle":999}' '{"angle":-45.5}' '{"quarter":7}' '{"quarter":-1}' '{"quarter":1.5}' '{"quarter":true}'; do
  chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d "{\"recipe\":{\"crop\":$bc}}" $DU)" 400 "bad crop $bc → 400"
done
chk "$(curl -s -H "$T" -H 'Accept-Language: ja' -H 'Content-Type: application/json' -d '{"recipe":{"crop":{"w":2}}}' $DU | j 'd["detail"]')" "切り抜き範囲が正しくありません" "bad crop message is translated"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"crop":{"quarter":1,"angle":2.5,"x":0.1,"y":0.1,"w":0.8,"h":0.8}}}' $DU)" 200 "a valid crop saves"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"crop":{"quarter":3,"angle":-45,"x":0,"y":0,"w":1,"h":1}}}' $DU)" 200 "crop at the app's limits (quarter 3, angle -45) saves"
# 舊資料：角度／quarter 的範圍是後來才檢查的，以前存進來的紀錄可能超出範圍。直接寫一筆進資料庫當作舊紀錄
$PY -c "
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1])
a, s = c.execute('SELECT album_id, MAX(seq) FROM develop_commits WHERE photo_id=?', (sys.argv[2],)).fetchone()
c.execute('INSERT INTO develop_commits (id, album_id, photo_id, seq, device, kind, ref, recipe, created_at) VALUES (?,?,?,?,?,?,?,?,?)',
          ('01d01d01d01d', a, sys.argv[2], s + 1, 'old-app', 'edit', None, sys.argv[3], time.time()))
c.commit()" "$TMP/data/culldrop.db" "$RP" '{"basic":{"exposure":0.15},"crop":{"angle":60,"quarter":5},"version":1}'
dc() { curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d "{\"recipe\":{\"version\":1,\"basic\":{\"exposure\":$1},\"crop\":$2}}" $DU; }
chk "$(curl -s -H "$T" $DU | j '(d["commits"][0]["id"], d["commits"][0]["recipe"]["crop"])')" "('01d01d01d01d', {'angle': 60, 'quarter': 5})" "an old out-of-range crop still reads back"
chk "$(dc 0.4 '{"angle":60,"quarter":5}')" 200 "…and saving another value with that old crop untouched goes through"
chk "$(dc 0.5 '{"quarter":5,"angle":60.0,"x":0,"y":0,"w":1,"h":1}')" 200 "…also when the app fills in the default fields"
chk "$(dc 0.6 '{"angle":61,"quarter":5}')" 400 "…but a different out-of-range crop is still refused"
chk "$(dc 0.6 '{"angle":60,"quarter":6}')" 400 "…(quarter changed too)"
chk "$(dc 0.6 '{"angle":10,"quarter":1}')" 200 "…and moving back into range saves"
chk "$(dc 0.7 '{"angle":60,"quarter":5}')" 200 "…the old crop stays usable while it is in this photo's history"
chk "$(dv '{"commit":"01d01d01d01d"}' $DU/restore | j 'd["commits"][0]["recipe"]["crop"]')" "{'angle': 60, 'quarter': 5}" "…and the old commit can be restored"
# 每一段的型別在存檔時就檢查：以前 basic 傳陣列也收（200），到查調色版狀態才整個 500
DN=$(curl -s -H "$T" $DU | j 'len(d["commits"])')
for br in '{"basic":[1]}' '{"basic":"x"}' '{"basic":{"exposure":"1"}}' '{"basic":{"exposure":true}}' '{"basic":{"exposure":null}}' '{"basic":{"exposure":[1]}}' \
          '{"basic":{"exposure":1e400}}' '{"basic":{"exposure":NaN}}' '{"basic":{"exposure":-Infinity}}' '{"basic":{"exposure":10000000}}' \
          '{"mixer":[1]}' '{"mixer":{"red.hue":"a"}}' '{"curve":[0,0,1,1]}' '{"curve":{"rgb":"x"}}' '{"curve":{"rgb":[0,"a"]}}' '{"grade":5}' '{"grade":{"shadowsHue":{}}}' \
          '{"masks":{}}' '{"masks":[1]}' '{"masks":[{"amount":NaN}]}' '{"source":1}' '{"version":"1"}' '{"version":1.5}' '{"look":[1]}' '{"later":Infinity}'; do
  chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d "{\"recipe\":$br}" $DU)" 400 "bad recipe type $br → 400"
done
$PY -c "
import sys
n = int(sys.argv[2]); open(sys.argv[1], 'w').write('{\"recipe\":{\"version\":1,\"masks\":[' + '{\"a\":' * n + '1' + '}' * n + ']}}')" $TMP/deep100.json 100
$PY -c "
import sys
n = int(sys.argv[2]); open(sys.argv[1], 'w').write('{\"recipe\":{\"version\":1,\"masks\":' + '[' * n + ']' * n + '}}')" $TMP/deep5000.json 5000
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d @$TMP/deep100.json $DU)" 400 "a mask nested 100 levels deep → 400"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d @$TMP/deep5000.json $DU)" 400 "…5000 levels (the JSON parser gives up) → 400, not 500"
chk "$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"version":1,"basic":[1]}}' $DU | j 'd["detail"]')" "調色資料格式錯誤（basic）" "…the message names the section"
chk "$(curl -s -H "$T" -H 'Accept-Language: en' -H 'Content-Type: application/json' -d '{"recipe":{"curve":{"rgb":"x"}}}' $DU | j 'd["detail"]')" "Invalid color edit data (curve)" "…in English"
chk "$(curl -s -H "$T" -H 'Accept-Language: ja' -H 'Content-Type: application/json' -d '{"recipe":{"masks":{}}}' $DU | j 'd["detail"]')" "カラー編集データの形式が正しくありません(masks)" "…in Japanese"
chk "$(curl -s -H "$T" -H 'Accept-Language: en' -H 'Content-Type: application/json' -d '{"recipe":{"a b\n{0}":Infinity}}' $DU | j 'd["detail"]')" "Invalid color edit data (recipe)" "…an odd key name is not echoed back"
chk "$(curl -s -H "$T" $DU | j 'len(d["commits"])')" "$DN" "none of the refused recipes was stored"
chk "$(dv '{"recipe":{"version":1,"basic":{"exposure":0.33,"contrast":-5},"mixer":null,"curve":{"rgb":[0,0,1,1],"red":[]},"grade":{},"masks":[{"kind":"brush","strokes":[{"points":[[0.1,0.2]],"size":0.1}],"adjust":{"exposure":0.3}}],"source":"image","look":{"name":"x"},"later":{"a":[1,{"b":"c"}]}}}' \
       | j '(len(d["commits"]) - '$DN', d["commits"][0]["recipe"]["later"], "mixer" in d["commits"][0]["recipe"])')" "(1, {'a': [1, {'b': 'c'}]}, False)" "a full recipe with a section this server does not know still saves (null sections read back as absent)"
# 舊資料：型別檢查加上之前存進來的壞紀錄。讀得到（壞的段落當作沒有）、查狀態不會 500、可以還原、不擋打包
oldrec() { $PY -c "
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1])
a, s = c.execute('SELECT album_id, MAX(seq) FROM develop_commits WHERE photo_id=?', (sys.argv[2],)).fetchone()
c.execute('INSERT INTO develop_commits (id, album_id, photo_id, seq, device, kind, ref, recipe, created_at) VALUES (?,?,?,?,?,?,?,?,?)',
          (sys.argv[3], a, sys.argv[2], s + 1, 'by-hand', 'edit', None, sys.argv[4], time.time()))
c.commit()" "$TMP/data/culldrop.db" "$RP" "$1" "$2"; }
oldrec 0bad0bad0001 '{"basic":[1],"curve":{"rgb":[0,0,0.5,0.6,1,1]},"mixer":{"red.hue":"a"},"version":1}'
chk "$(curl -s -H "$T" $DU | j '(d["commits"][0]["id"], d["commits"][0]["recipe"])')" "('0bad0bad0001', {'curve': {'rgb': [0, 0, 0.5, 0.6, 1, 1]}, 'version': 1})" "an old record with wrong-typed sections reads back without them"
chk "$(curl -s -w ' %{http_code}' $B/api/share/$RK/render/$RP | $PY -c "import sys, json; t = sys.stdin.read().rsplit(' ', 1); d = json.loads(t[0]); print(t[1], d['develop'], sorted(d['recipe']), d['state'])")" "200 0bad0bad0001 ['curve', 'version'] none" "…its render status is JSON (was a 500 page), with what is left of the recipe"
chk "$(curl -s $B/api/share/$RK | j '[p.get("develop") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "…still marked as colour-edited: the curve is usable"
BEJ=$(curl -s -X POST $B/api/share/$RK/export | j 'd["job"]')
for i in $(seq 1 60); do BES=$(curl -s $B/api/share/$RK/export/$BEJ | j '(d["state"], d["edited"], d["failed"])'); [ "${BES:0:7}" = "('done'" ] && break; sleep 0.5; done
chk "$BES" "('done', 1, [])" "…and the album export renders it from what is left (was listed as failed)"
oldrec 0bad0bad0002 '{"basic":{"exposure":Infinity},"masks":{},"version":1}'
chk "$(curl -s -o /dev/null -w '%{http_code} %{content_type}' -H "$T" $DU)" "200 application/json" "an old record holding Infinity no longer breaks the history (was a 500 page)"
chk "$(curl -s -H "$T" $DU | j '(d["commits"][0]["id"], d["commits"][0]["recipe"])')" "('0bad0bad0002', {'version': 1})" "…it reads back with nothing but the version"
chk "$(curl -s -w ' %{http_code}' $B/api/share/$RK/render/$RP | $PY -c "import sys, json; t = sys.stdin.read().rsplit(' ', 1); d = json.loads(t[0]); print(t[1], d['develop'], d['state'])")" "200 None none" "…nothing usable left → the photo counts as not colour-edited"
chk "$(curl -s $B/api/share/$RK | j '[p.get("develop") for p in d["photos"] if p["id"] == "'$RP'"]')" "[None]" "…in the listing too"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST $B/api/share/$RK/render/$RP)" 404 "…and there is nothing to render"
chk "$(curl -s -X POST $B/api/share/$RK/export | j '(d["state"] in ("done", "rendering"), d["failed"])')" "(True, [])" "…an export of the album goes through with nothing failed"
oldrec 0bad0bad0003 'not json at all'
chk "$(curl -s -H "$T" $DU | j '(d["commits"][0]["id"], d["commits"][0]["recipe"])')" "('0bad0bad0003', {})" "an unreadable old record reads back as an empty recipe"
chk "$(dv '{"commit":"0bad0bad0001"}' $DU/restore | j '(d["commits"][0]["kind"], d["commits"][0]["ref"], d["commits"][0]["recipe"])')" "('restore', '0bad0bad0001', {'curve': {'rgb': [0, 0, 0.5, 0.6, 1, 1]}, 'version': 1})" "restoring an old bad record keeps only its well-typed sections"
chk "$(dv '{"recipe":{"version":1,"basic":{"exposure":0.25},"curve":{"rgb":[0,0,0.5,0.6,1,1]}}}' | j 'd["commits"][0]["recipe"]["basic"]')" "{'exposure': 0.25}" "…and the photo can be edited and saved again"
dv '{"commit":null}' $DU/restore > /dev/null
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/share/nokey/develop/$RP)" 404 "unknown share key → 404"
chk "$(curl -s -H "$T" $DU | j 'd["commits"][0]["device"] != ""')" True "the commit records which device saved it"
chk "$(curl -s $B/api/share/$RK | j '[p.get("develop") for p in d["photos"] if p["id"] == "'$RP'"]')" "[None]" "restored to the original: not marked as colour-edited"
dv '{"recipe":{"version":1,"basic":{"exposure":0.2}}}' >/dev/null
chk "$(curl -s $B/api/share/$RK | j '[p.get("develop") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "the album marks photos with colour edits"
chk "$(curl -s -H "$T" $B/api/manage/albums/retouch_test | j '[p.get("develop") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "…in the manage listing too"
# 編輯後的預覽：app 算好傳上來，清單告訴其他裝置該用哪一份
LK=$(curl -s $B/api/share/$RK | j '[p.get("look") for p in d["photos"] if p["id"] == "'$RP'"][0]')
chk "${#LK}" 12 "an edited photo has a preview id"
chk "$(curl -s $B/api/share/$RK | j '[p.get("look_ready") for p in d["photos"] if p["id"] == "'$RP'"]')" "[None]" "…not uploaded yet"
DH=$(curl -s -H "$T" $DU | j 'd["commits"][0]["id"]'); RH=$(curl -s $RU | j 'd["head"] if d["state"] else ""')
$PY -c "from PIL import Image; Image.new('RGB', (3000, 2000), (200, 120, 60)).save('$TMP/look.jpg', 'JPEG')"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST --data-binary @$TMP/look.jpg "$B/api/share/$RK/look/$RP?develop=$DH&retouch=$RH")" 401 "uploading a preview needs the device token"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -X POST --data-binary @$TMP/look.jpg "$B/api/share/$RK/look/$RP?develop=000000000000&retouch=$RH")" 409 "a preview of an older edit is refused"
chk "$(curl -s -H "$T" -X POST --data-binary @$TMP/look.jpg "$B/api/share/$RK/look/$RP?develop=$DH&retouch=$RH" | j 'd["look"]')" "$LK" "the uploaded preview gets the same id the listing gives"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -X POST --data-binary 'not a jpeg' "$B/api/share/$RK/look/$RP?develop=$DH&retouch=$RH")" 400 "a broken image is refused"
chk "$(curl -s $B/api/share/$RK | j '[p.get("look_ready") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "…and is ready now"
chk "$(curl -s $B/api/share/$RK | j '[(p.get("look_w"), p.get("look_h")) for p in d["photos"] if p["id"] == "'$RP'"]')" "[(2048, 1365)]" "the listing gives the preview's size (cropped photos change shape)"
chk "$(curl -s $B/media/$RK/look/$LK/p/$RP | $PY -c "import sys,io; from PIL import Image; print(Image.open(io.BytesIO(sys.stdin.buffer.read())).size)")" "(2048, 1365)" "previews are at most 2048 wide"
chk "$(curl -s -o /dev/null -w '%{http_code} %{content_type}' $B/media/$RK/look/$LK/s/$RP)" "200 image/webp" "…with a small thumbnail"
dv '{"recipe":{"version":1,"basic":{"exposure":0.4}}}' >/dev/null
chk "$(curl -s $B/api/share/$RK | j '[(p.get("look") != "'$LK'", p.get("look_ready")) for p in d["photos"] if p["id"] == "'$RP'"]')" "[(True, None)]" "a newer edit makes the old preview stale"

echo "— 網頁調色（伺服器算圖）：ΔE 回歸、不用 token 查狀態、排隊、下載、打包"
chk "$($PY server/tests/develop_deltae.py | j 'd["ok"]')" True "server render vs app reference: 1600px mean ΔE2000 ≤ 2, ¼ p99 ≤ 4"
REALDE=$($PY server/tests/develop_deltae_real.py | j 'd["ok"]')
if [ "$REALDE" = "None" ]; then echo "  (skip) real-photo ΔE: no fixtures in server/tests/real/"
else chk "$REALDE" True "real photos vs app reference: mean ΔE2000 ≤ 2, ¼ p99 ≤ 4"; fi
RR=$B/api/share/$RK/render/$RP
waitdone() { for i in $(seq 1 60); do s=$(curl -s $1 | j "$2"); [ "$s" = "${3:-done}" ] && break; sleep 0.5; done; echo $s; }
dv '{"commit":null}' $DU/restore >/dev/null
chk "$(curl -s $RR | j '(d["develop"], d["state"])')" "(None, 'none')" "no colour edit → nothing to render (no token needed)"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST $RR)" 404 "asking to render a photo with no colour edit → 404"
chk "$(curl -s -X POST -H 'Accept-Language: en' $RR | j 'd["detail"]')" "This photo has no color edits" "…with a translated message"
dv '{"recipe":{"version":1,"source":"raw","basic":{"exposure":0.3,"temperature":5000,"tint":8,"clarity":20,"sharpen":30}}}' >/dev/null
chk "$(curl -s $RR | j '(d["source"], d["skipped"], d["state"])')" "('raw', ['clarity', 'sharpen', 'temperature', 'tint'], 'none')" "RAW recipe: white balance, clarity and sharpen are listed as skipped"
dv '{"recipe":{"version":1,"source":"image","basic":{"exposure":0.2,"denoise":60}}}' >/dev/null
chk "$(curl -s $RR | j '(d["source"], d["skipped"])')" "('image', ['denoise'])" "the app's AI denoise is listed as skipped (the model only runs on the phone)"
dv '{"recipe":{"version":1,"source":"image","basic":{"exposure":0.4,"highlights":-30},"curve":{"rgb":[0,0,0.5,0.55,1,1]}}}' >/dev/null
RL=$(curl -s $RR | j 'd["look"]')
chk "$(curl -s $RR | j '(d["skipped"], d["state"])')" "([], 'none')" "JPG recipe the web can do fully: nothing skipped, not rendered yet"
chk "$(curl -s $B/api/share/$RK | j '[p.get("look") for p in d["photos"] if p["id"] == "'$RP'"][0]')" "$RL" "render look = the listing's look id"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$RK/render/$RL/o/$RP)" 404 "edited version not ready → 404"
chk "$(curl -s -X POST $RR | j 'd["state"] in ("queued", "rendering", "done")')" True "POST queues the render (no token)"
chk "$(waitdone $RR 'd["state"]')" done "…and it finishes"
chk "$(curl -s $RR | j 'sorted(d["urls"])')" "['o', 'p']" "done → full size and preview urls"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST $RR)" 200 "asking again for a finished render is fine"
chk "$(curl -s -D - -o $TMP/edit.jpg $B/media/$RK/render/$RL/o/$RP | grep -ci '_edit.jpg')" 1 "full size downloads as <name>_edit.jpg"
chk "$($PY -c "from PIL import Image; a=Image.open('$TMP/edit.jpg'); b=Image.open('$TMP/RT01.JPG'); print(a.size == b.size and a.format)")" JPEG "…same size as the original, JPEG"
chk "$(curl -s -o /dev/null -w '%{http_code} %{content_type}' $B/media/$RK/render/$RL/p/$RP)" "200 image/jpeg" "preview of the edited version"
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_ready") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "the listing says the edited version is ready"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$RK/render/$RL/x/$RP)" 404 "unknown kind → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/nokey/render/$RP)" 404 "unknown share key → 404"
# 對著 RAW 調的紀錄：伺服器只有相機的 JPG，RAW 的色溫換算不了。有 app 傳上來的預覽就照它校正（白平衡、曝光），沒有才照舊跳過
dv '{"recipe":{"version":1,"source":"raw","basic":{"exposure":0.3,"temperature":3600,"tint":8,"clarity":20}}}' >/dev/null
ML=$(curl -s $RR | j 'd["look"]')
chk "$(curl -s $RR | j '(d["tag"], d["skipped"])')" "('v$($PY -c "import sys; sys.path.insert(0, 'server/app'); import develop; print(develop.VERSION)")', ['clarity', 'temperature', 'tint'])" "RAW recipe, no app preview: white balance is skipped"
chk "$(curl -s -X POST $RR | j 'd["state"] in ("queued", "rendering", "done")')" True "…and it still renders (the old way)"
chk "$(waitdone $RR 'd["state"]')" done "…to the end"
curl -s -o $TMP/raw_plain.jpg "$B$(curl -s $RR | j 'd["urls"]["p"]')"
# app 的預覽：同一張照片偏冷、亮一點（等於 app 用 RAW 把色溫拉回來的樣子）
MSRC=$(curl -s $RU | j 'd["head"] if d["state"] else ""')
if [ -n "$MSRC" ]; then curl -s -o $TMP/msrc.jpg $B/media/$RK/retouch/$MSRC/o/$RP; else cp $TMP/RT01.JPG $TMP/msrc.jpg; fi
$PY -c "
import numpy as np
from PIL import Image
a = np.asarray(Image.open('$TMP/msrc.jpg').convert('RGB'), np.float32) / 255
lin = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4) * np.array([0.8, 1.15, 1.7], np.float32)
out = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.clip(lin, 0, 1) ** (1 / 2.4) - 0.055)
Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8)).save('$TMP/mlook.jpg', 'JPEG', quality=92)"
MDH=$(curl -s -H "$T" $DU | j 'd["commits"][0]["id"]')
chk "$(curl -s -H "$T" -X POST --data-binary @$TMP/mlook.jpg "$B/api/share/$RK/look/$RP?develop=$MDH&retouch=$MSRC" | j 'd["look"]')" "$ML" "the app uploads its preview of this edit"
chk "$(curl -s $RR | j '(d["tag"][-1], d["skipped"], d["state"])')" "('m', ['clarity'], 'none')" "with the app preview: white balance is no longer skipped, and the uncalibrated render is not reused"
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_ready") for p in d["photos"] if p["id"] == "'$RP'"]')" "[None]" "…the listing agrees"
curl -s -o /dev/null -X POST $RR
chk "$(waitdone $RR 'd["state"]')" done "calibrated render finishes"
MURL=$(curl -s $RR | j 'd["urls"]["p"]')
chk "$(echo $MURL | grep -c '?v=v.*m$')" 1 "its url carries the calibrated tag (so browsers don't show the cached uncalibrated one)"
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_v", "")[-1:] for p in d["photos"] if p["id"] == "'$RP'"]')" "['m']" "…and the listing gives the same tag"
curl -s -o $TMP/raw_match.jpg "$B$MURL"
chk "$($PY -c "
import numpy as np
from PIL import Image
ref = Image.open('$TMP/mlook.jpg').convert('RGB')
d = lambda f: float(np.abs(np.asarray(Image.open(f).convert('RGB').resize((96, 64), Image.BOX), np.float32) - np.asarray(ref.resize((96, 64), Image.BOX), np.float32)).mean())
plain, match = d('$TMP/raw_plain.jpg'), d('$TMP/raw_match.jpg')
print(match < 4 and plain > 3 * match or (plain, match))")" True "calibrated render matches the app preview (uncalibrated one is far off)"
# 背景補算：不用點開，伺服器自己把還沒有調色版的照片算好（主伺服器關著補算，這裡直接叫同一段程式）
BF() { (cd "$ROOT/server" && env CULLDROP_DATA=$TMP/data CULLDROP_DEVICE_TOKENS=iphone:devtok "$@" $PY -c "
import json, sys
import app.main as m
print(json.dumps(eval(sys.argv[1])))" "$BFX"); }
BFX='m.backfill_once(grace=0)'; chk "$(BF | j '(d["pending"], d["done"])')" "(0, 0)" "backfill: everything already rendered → nothing to do"
dv '{"recipe":{"version":1,"source":"image","basic":{"exposure":0.5,"contrast":10}}}' >/dev/null
BL=$(curl -s $RR | j 'd["look"]')
chk "$(curl -s $RR | j 'd["state"]')" none "a new edit has no edited version yet"
BFX='m.backfill_once()'; chk "$(BF | j '(d["pending"], d["done"])')" "(0, 0)" "backfill waits for the app preview of a fresh edit"
BFX='m.backfill_once(grace=0)'; chk "$(BF CULLDROP_RENDER_CACHE_GB=0.000001 | j '(d["pending"], d["done"], bool(d["blocked"]))')" "(1, 0, True)" "backfill stops at the size limit, when one is set"
BFX='m.backfill_once(grace=0)'; chk "$(BF | j '(d["pending"], d["done"], d["failed"], d["blocked"])')" "(1, 1, 0, None)" "backfill renders the missing edited version"
chk "$(curl -s $RR | j 'd["state"]')" done "…without anyone opening the photo"
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_ready") for p in d["photos"] if p["id"] == "'$RP'"]')" "[True]" "…and the listing says it's ready to download"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$RK/render/$BL/o/$RP)" 200 "…and it downloads"
BFX='m.backfill_once(grace=0)'; chk "$(BF | j '(d["pending"], d["done"])')" "(0, 0)" "a second pass has nothing left"
# 調色版是成品：現在這份編輯的不會被清掉，就算很久沒人拿、就算沒設上限以外的東西；編輯改過之前的那一份過期才刪
BCUR=$(ls $TMP/data/render/*/ | grep "_${BL}_" | grep -c '_o.jpg'); BOLD=$(ls $TMP/data/render/*/ | grep -v "_${BL}_" | grep -c '_o.jpg')
chk "$BCUR $([ $BOLD -ge 1 ] && echo old)" "1 old" "on disk: the current edited version, and ones from earlier edits"
$PY -c "
import glob, os, time
for f in glob.glob('$TMP/data/render/*/*.jpg'): os.utime(f, (time.time() - 90 * 86400,) * 2)"
BFX='(m.render_sweep(force=True), 0)[1]'; BF >/dev/null
chk "$(ls $TMP/data/render/*/ | grep "_${BL}_" | grep -c '_o.jpg') $(ls $TMP/data/render/*/ | grep -v "_${BL}_" | grep -c '_o.jpg')" "1 0" "cleanup after 90 unused days: the current version stays, superseded ones go"
chk "$(curl -s $RR | j 'd["state"]')" done "…still ready to download"
BFX='(m.render_sweep(force=True), 0)[1]'; BF CULLDROP_RENDER_CACHE_GB=0.000001 >/dev/null
chk "$(ls $TMP/data/render/*/ | grep -c '_o.jpg')" 0 "only an explicit size limit removes current versions"
BFX='m.backfill_once(grace=0)'; chk "$(BF | j '(d["pending"], d["done"])')" "(1, 1)" "…and backfill brings it back once the limit is lifted"
# 有人在排隊就讓：別的行程留的 .queued（行程還在）算有人在等；行程不在了的是當掉留下的，不算，順手清掉
mkdir -p $TMP/data/render/zz
BFX='(open("'$TMP'/data/render/zz/x.queued", "w").write(str(__import__("os").getpid())), m._someone_waiting())[1]'; chk "$(BF)" true "backfill yields while someone is queued"
echo 999999 > $TMP/data/render/zz/x.queued
BFX='m._someone_waiting()'; chk "$(BF)" false "a .queued left by a dead process doesn't block it"
chk "$(ls $TMP/data/render/zz/ | grep -c .)" 0 "…and is cleaned up"
rmdir $TMP/data/render/zz
# 背景執行緒本身：另外起一台開著補算的伺服器（同一個資料目錄），存一筆新的調色、傳預覽，不點開它也會算好
dv '{"recipe":{"version":1,"source":"image","basic":{"exposure":-0.3}}}' >/dev/null
BDH=$(curl -s -H "$T" $DU | j 'd["commits"][0]["id"]'); BRH=$(curl -s $RU | j 'd["head"] if d["state"] else ""')
curl -s -o /dev/null -H "$T" -X POST --data-binary @$TMP/mlook.jpg "$B/api/share/$RK/look/$RP?develop=$BDH&retouch=$BRH"
chk "$(curl -s $RR | j 'd["state"]')" none "new edit with a preview, not rendered yet"
BPORT=$(python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])")
(cd "$ROOT/server" && CULLDROP_RENDER_BACKFILL=0.5 CULLDROP_DATA=$TMP/data CULLDROP_DEVICE_TOKENS="iphone:devtok" $PY -m uvicorn app.main:app --host 127.0.0.1 --port $BPORT > $TMP/backfill.log 2>&1 &)
chk "$(waitdone $RR 'd["state"]')" done "the background thread renders it by itself"
pkill -f "uvicorn app.main:app --host 127.0.0.1 --port $BPORT"
chk "$(grep -c 'backfill: ' $TMP/backfill.log)" 2 "…and says so in the log (how many to do, how many done)"
# app 算好的全尺寸成品：傳上來之後就用它，不用伺服器算的近似版（清晰度這類伺服器不做的效果也都在）
dv '{"recipe":{"version":1,"source":"raw","basic":{"exposure":0.2,"temperature":4200,"clarity":30}}}' >/dev/null
FDH=$(curl -s -H "$T" $DU | j 'd["commits"][0]["id"]'); FRH=$(curl -s $RU | j 'd["head"] if d["state"] else ""'); FL=$(curl -s $RR | j 'd["look"]')
FU="$B/api/share/$RK/final/$RP"
curl -s -o /dev/null -X POST $RR; chk "$(waitdone $RR 'd["state"]')" done "the server's own version of this edit"
chk "$(curl -s $RR | j '(d["tag"][:1], "clarity" in d["skipped"])')" "('v', True)" "…is an approximation: clarity is skipped"
chk "$(curl -s -o /dev/null -w '%{http_code}' "$B/media/$RK/render/$FL/o/$RP?v=app")" 404 "?v=app only serves what the app uploaded: nothing yet → 404"
$PY -c "from PIL import Image; Image.effect_noise((3000, 2000), 40).convert('RGB').save('$TMP/final.jpg', 'JPEG', quality=92)"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X POST --data-binary @$TMP/final.jpg "$FU?develop=$FDH&retouch=$FRH")" 401 "uploading the finished photo needs the device token"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -X POST --data-binary @$TMP/final.jpg "$FU?develop=000000000000&retouch=$FRH")" 409 "a finished photo of an older edit is refused"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -X POST --data-binary 'not a jpeg' "$FU?develop=$FDH&retouch=$FRH")" 400 "a broken file is refused"
chk "$(curl -s $RR | j 'd["tag"][:1]')" v "…and refused uploads change nothing"
chk "$(curl -s -H "$T" -X POST --data-binary @$TMP/final.jpg "$FU?develop=$FDH&retouch=$FRH" | j '(d["look"], d["tag"])')" "('$FL', 'app')" "the app uploads its finished photo"
chk "$(curl -s $RR | j '(d["tag"], d["state"], d["skipped"], d["urls"]["o"][-6:])')" "('app', 'done', [], '?v=app')" "now the edited version is the app's: done, nothing skipped"
chk "$(curl -s "$B$(curl -s $RR | j 'd["urls"]["o"]')" | shasum -a 256 | cut -c1-16)" "$(shasum -a 256 $TMP/final.jpg | cut -c1-16)" "the download is byte for byte what the app uploaded"
chk "$(curl -s -D - -o /dev/null "$B/media/$RK/render/$FL/o/$RP?v=app" | grep -ci '_edit.jpg')" 1 "…also with ?v=app, as <name>_edit.jpg"
chk "$(curl -s $B/media/$RK/render/$FL/p/$RP | $PY -c "import sys,io; from PIL import Image; im = Image.open(io.BytesIO(sys.stdin.buffer.read())); print(im.size, im.format)")" "(2048, 1365) JPEG" "…with a 2048 preview made from it"
chk "$(curl -s $B/api/share/$RK | j '[(p.get("render_ready"), p.get("render_v")) for p in d["photos"] if p["id"] == "'$RP'"]')" "[(True, 'app')]" "the listing points at the app's version"
BFX='m.backfill_once(grace=0)'; chk "$(BF | j '(d["pending"], d["done"])')" "(0, 0)" "backfill leaves it alone"
BFX='(m.render_sweep(force=True), 0)[1]'; BF >/dev/null
chk "$(ls $TMP/data/render/*/ | grep "_${FL}_" | grep -c '_app_o.jpg')" 1 "cleanup keeps it"
dv '{"recipe":{"version":1,"source":"image","basic":{"exposure":0.1}}}' >/dev/null
chk "$(curl -s $RR | j '(d["tag"][:1], d["state"])')" "('v', 'none')" "a new edit: the old finished photo no longer applies"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'd["api"]')" 9 "server API 9"
EJ=$(curl -s -X POST $B/api/share/$RK/export | j 'd["job"]')
chk "${#EJ}" 16 "export makes a job"
chk "$(curl -s -X POST $B/api/share/$RK/export | j 'd["job"]')" "$EJ" "the same photos + edits = the same job"
chk "$(waitdone $B/api/share/$RK/export/$EJ 'd["state"]')" done "export job finishes"
chk "$(curl -s $B/api/share/$RK/export/$EJ | j '(d["total"], d["edited"], d["failed"], d["zip"].endswith("/zip"))')" "(1, 1, [], True)" "job counts and an empty failed list"
curl -s -o $TMP/export.zip $B/api/share/$RK/export/$EJ/zip
chk "$($PY -c "import zipfile; print(sorted(n.split('_')[-1] for n in zipfile.ZipFile('$TMP/export.zip').namelist()))")" "['RT01.JPG', 'edit.jpg']" "zip has the original and the edited version"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$RK/export/0000000000000000)" 404 "unknown export job → 404"
echo "— 下載前的輸出設定（shape）"
SH="$B/shaped/$RK/$RP"
dims() { $PY -c "import sys,io; from PIL import Image; im = Image.open(io.BytesIO(sys.stdin.buffer.read())); print(im.size)"; }
# 編輯後的要等調色版做好（上面的打包已經做好了）
curl -s -o /dev/null -X POST $RR; waitdone $RR 'd["state"]' >/dev/null
chk "$(curl -s "$SH?src=orig" | dims)" "(1200, 800)" "nothing chosen: the original as it is"
chk "$(curl -s -D - -o /dev/null "$SH?src=orig" | grep -ci 'RT01.JPG')" 1 "…under its own name"
chk "$(curl -s "$SH?src=orig&aspect=4x5" | dims)" "(1000, 800)" "4:5 on a landscape photo is 5:4 (from the middle)"
chk "$(curl -s "$SH?src=orig&aspect=1x1" | dims)" "(800, 800)" "1:1 crops from the middle"
chk "$(curl -s "$SH?src=orig&frame=bar" | dims)" "(1200, 896)" "white info bar adds 12% of the short side"
chk "$(curl -s "$SH?src=orig&frame=gallery" | dims)" "(1272, 972)" "gallery border: 4.5% sides, 17% bottom"
chk "$(curl -s -D - -o /dev/null "$SH?src=edit&frame=bar" | grep -ci '_edit.jpg')" 1 "shaped downloads are named <name>_edit.jpg"
chk "$(curl -s "$SH?src=orig&size=fb&frame=bar&preview=1" | dims)" "(1000, 747)" "preview: long edge 1000"
chk "$(curl -s -o /dev/null -w '%{http_code}' "$SH?src=orig&size=bogus&aspect=7x9")" 200 "unknown values fall back to defaults"
chk "$(curl -s -o /dev/null -w '%{http_code}' "$B/shaped/zzzzzzzzzzzz/$RP?src=orig&frame=bar")" 404 "shaped: a wrong link gets nothing"
SEJ=$(curl -s -X POST "$B/api/share/$RK/export?src=edit&size=fb&aspect=1x1&frame=bar" | j 'd["job"]')
chk "$([ "$SEJ" != "$EJ" ] && echo diff)" diff "export with settings is a different job"
chk "$(waitdone $B/api/share/$RK/export/$SEJ 'd["state"]')" done "…and finishes"
curl -s -o $TMP/shaped.zip $B/api/share/$RK/export/$SEJ/zip
chk "$($PY -c "
import zipfile, io; from PIL import Image
z = zipfile.ZipFile('$TMP/shaped.zip'); n = z.namelist()
print(n, Image.open(io.BytesIO(z.read(n[0]))).size)")" "['RT01_edit.jpg'] (800, 896)" "zip with settings: one shaped file per photo"
chk "$(ls $TMP/data/render/shaped/*/ | grep -c "${RP}_.*_fb-1x1-bar-11.jpg")" 1 "shaped files are kept for reuse"
# 檔名：來源是原圖（沒編輯、或調色版做不出來）就用原檔名，_edit.jpg 只給真的編輯過的
chk "$(curl -s -D - -o /dev/null "$SH?src=orig&frame=bar" | grep -i '^content-disposition' | grep -c 'RT01.JPG')" 1 "shaped from the original keeps the original name"
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_state") for p in d["photos"] if p["id"] == "'$RP'"]')" "['done']" "the listing carries render_state"
GOODC=$(curl -s -H "$T" $B/api/share/$RK/develop/$RP | j 'd["commits"][0]["id"]')
# 要一筆「存得進去、但算不出來」的配方：型別不對的存檔時就 400 了，所以用型別對、數值離譜的（2 ** 5000.5 會溢位）
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"version":1,"source":"image","basic":{"exposure":5000.5}}}' $B/api/share/$RK/develop/$RP)" 200 "a recipe with the right types but an absurd value still saves (its render will fail)"
FEJ=$(curl -s -X POST "$B/api/share/$RK/export?src=edit&size=fb&aspect=1x1&frame=bar" | j 'd["job"]')
chk "$(waitdone $B/api/share/$RK/export/$FEJ 'd["state"]')" done "export with a photo whose render fails still finishes"
chk "$(curl -s $B/api/share/$RK/export/$FEJ | j 'str(d["failed"]).count("RT01.JPG")')" 1 "…and lists it as failed"
curl -s -o $TMP/failed.zip $B/api/share/$RK/export/$FEJ/zip
chk "$($PY -c "import zipfile; print(zipfile.ZipFile('$TMP/failed.zip').namelist())")" "['RT01.JPG']" "…in the zip it keeps the original name, not _edit.jpg"
chk "$(curl -s $B/api/share/$RK | j '[(p.get("render_state"), p.get("render_ready")) for p in d["photos"] if p["id"] == "'$RP'"]')" "[('failed', None)]" "the listing says the render failed"
chk "$(curl -s -D - -o /dev/null "$SH?src=edit&frame=bar" | grep -i '^content-disposition' | grep -c 'RT01.JPG')" 1 "single shaped download of a failed render keeps the original name too"
curl -s -o /dev/null -H "$T" -H 'Content-Type: application/json' -d "{\"commit\":\"$GOODC\"}" $B/api/share/$RK/develop/$RP/restore
curl -s -o /dev/null -X POST $RR; waitdone $RR 'd["state"]' >/dev/null
chk "$(curl -s $B/api/share/$RK | j '[p.get("render_state") for p in d["photos"] if p["id"] == "'$RP'"]')" "['done']" "restoring the good recipe brings the render back"
echo "— 連結預覽圖用編輯後的版本"
curl -s -o /dev/null -H "$T" -H 'Content-Type: application/json' -d '{"stars":5}' $B/api/photos/$RP/rating
ROG=$(ogurl $RK)
chk "$(echo $ROG | grep -cE "/og/$RK/$(echo $RP | cut -c1-20)-[0-9a-f]{10}\.jpg$")" 1 "edited cover: the preview URL carries the edit's version"
chk "$(curl -s -o /dev/null -w '%{http_code}' $ROG)" 200 "…and serves"
chk "$($PY -c "
import io, json, urllib.request; from PIL import Image, ImageChops, ImageOps, ImageStat
get = lambda u: urllib.request.urlopen(u).read()
og = Image.open(io.BytesIO(get('$ROG'))).convert('RGB')
p = [x for x in json.loads(get('$B/api/share/$RK'))['photos'] if x['id'] == '$RP'][0]
edited_url = '$B/media/$RK/look/%s/p/$RP' % p['look'] if p.get('look_ready') else '$B/media/$RK/render/%s/p/$RP' % p['look']
def diff(u):
    im = ImageOps.contain(Image.open(io.BytesIO(get(u))).convert('RGB'), og.size)
    x, y = (og.width - im.width) // 2, (og.height - im.height) // 2
    return ImageStat.Stat(ImageChops.difference(og.crop((x, y, x + im.width, y + im.height)), im)).mean[0]
print(diff(edited_url) < diff('$B/media/$RK/p/$RP'))")" True "…made from the edited photo, not the original"
chk "$(curl -s -D - -o /dev/null $B/og/$RK/$(echo $RP | cut -c1-20)-0000000000.jpg | grep -ci 'no-cache')" 1 "an old version's URL still shows the current one (not cached forever)"
# 刪照片：紀錄和輸出的檔一起清
C5=$(rt "{\"parent\":null,\"author\":\"阿明\",\"faces\":{\"faceaaaa\":$FA}}" | j 'd["head"]')
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$RK/retouch/$C5/s/$RP)" 200 "render again after restoring"
curl -s -o /dev/null -H "$T" -H 'Content-Type: application/json' -d "{\"photo_ids\":[\"$RP\"]}" $B/api/manage/albums/retouch_test/delete-photos
chk "$(ls $TMP/data/retouch/*/ | grep -c .)" 0 "deleting the photo removes its renders"
chk "$(curl -s -o /dev/null -w '%{http_code}' $RU)" 404 "and its history"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $DU)" 404 "and its colour history"
chk "$(ls $TMP/data/looks/*/ 2>/dev/null | grep -c .)" 0 "and its edited previews"
chk "$(ls $TMP/data/render/[0-9a-f][0-9a-f]/ 2>/dev/null | grep -c .)" 0 "and the server-rendered edited versions"

echo "— QA 補測：沒帶 / 帶錯 token（每個寫入端點都要 401，錯誤訊息三種語言）"
# 每個請求換一個來源 IP，免得前面的錯誤次數觸發封鎖（429）
bad() { local n=$(( $(cat $TMP/badn 2>/dev/null || echo 0) + 1 )); echo $n > $TMP/badn; curl -s -o /dev/null -w '%{http_code}' -H "X-Forwarded-For: 10.9.9.$n" "$@"; }
QU=aa$(printf '%038d' 1)
chk "$(bad -H 'Authorization: Bearer nope' $B/api/manage/me)" 401 "wrong token: me"
chk "$(bad -H 'Authorization: Bearer ' $B/api/manage/albums)" 401 "empty bearer: albums"
chk "$(bad -X HEAD -H 'Authorization: Bearer nope' $B/api/uploads/$QU)" 401 "wrong token: upload HEAD"
chk "$(bad -X PUT -H 'Authorization: Bearer nope' -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd $B/api/uploads/$QU)" 401 "wrong token: upload PUT"
chk "$(bad -X PUT -H 'Content-Range: bytes 0-3/4' --data-binary abcd $B/api/uploads/$QU)" 401 "no token: upload PUT"
chk "$(bad -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d '{"shas":[]}' $B/api/manage/backup-status)" 401 "wrong token: backup-status"
chk "$(bad -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d '{"stars":1}' $B/api/photos/${IDS[1]}/rating)" 401 "wrong token: rating"
chk "$(bad -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d '{"photo_ids":[]}' $B/api/manage/albums/cos_2026/delete-photos)" 401 "wrong token: delete-photos"
chk "$(bad -X DELETE -H 'Authorization: Bearer nope' $B/api/manage/albums/cos_2026)" 401 "wrong token: delete album"
chk "$(bad -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d '{"recipe":{"a":1}}' $B/api/share/$KEY/develop/${IDS[1]})" 401 "wrong token: develop save"
chk "$(bad -H 'Authorization: Bearer devtokX' $B/api/manage/me)" 401 "token with extra char"
chk "$(bad -H 'Authorization: Bearer devto' $B/api/manage/me)" 401 "token prefix only"
chk "$(curl -s -H 'X-Forwarded-For: 10.9.8.1' -H 'Accept-Language: en' -H 'Authorization: Bearer nope' $B/api/manage/me | j 'd["detail"]')" "Wrong device token" "401 in English"
chk "$(curl -s -H 'X-Forwarded-For: 10.9.8.2' -H 'Accept-Language: ja' -H 'Authorization: Bearer nope' $B/api/manage/me | j 'd["detail"] != "裝置 token 錯誤"')" True "401 in Japanese is translated"
chk "$(curl -s -H 'X-Forwarded-For: 10.9.8.3' -H 'Authorization: Bearer nope' $B/api/manage/me | j 'd["detail"]')" "裝置 token 錯誤" "401 in Chinese"

echo "— QA 補測：上傳的邊界（非法 id / Content-Range / slug / 檔名、大小不符、中斷、重傳）"
q() { curl -s -o /dev/null -w '%{http_code}' -X PUT -H "$T" "$@"; }
chk "$(q -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd $B/api/uploads/ZZZZ$(printf '%036d' 0))" 400 "upload id not hex → 400"
chk "$(q -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd $B/api/uploads/abc)" 400 "upload id too short → 400"
chk "$(q -H 'Content-Range: 0-3/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd $B/api/uploads/aa$(printf '%038d' 2))" 400 "bad Content-Range → 400"
chk "$(q -H 'Content-Range: bytes 0-4/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcde $B/api/uploads/aa$(printf '%038d' 2))" 400 "range end >= total → 400"
chk "$(q $B/api/uploads/aa$(printf '%038d' 2) -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: ../etc' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd)" 400 "album ../etc → 400"
chk "$(q $B/api/uploads/aa$(printf '%038d' 2) -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: a/b' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd)" 400 "album with slash → 400"
# 相簿名 '..' 是允許的（_nas_dest 會 strip 成 album），這裡只確認它不會被當成上一層：走到檔頭檢查（415）而不是 5xx
chk "$(q $B/api/uploads/aa$(printf '%038d' 2) -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: ..' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd)" 415 "album '..' is just a name (reaches the JPEG check)"
chk "$(q $B/api/uploads/aa$(printf '%038d' 2) -H 'Content-Range: bytes 0-3/4' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: ../' --data-binary abcd)" 400 "filename '../' → 400"
chk "$(q $B/api/uploads/aa$(printf '%038d' 3) -H 'Content-Range: bytes 5-8/9' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: a.jpg' --data-binary abcd)" 409 "unknown upload starting mid-file → 409"
# 路徑穿越的檔名：只留最後一段，檔案不能寫到資料夾外面
cp $TMP/DSC00001.JPG $TMP/trav.jpg
SZ=$(stat -f %z $TMP/trav.jpg)
R=$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: ../../..\..\evil.JPG' --data-binary @$TMP/trav.jpg $B/api/uploads/aa$(printf '%038d' 4))
chk "$(echo $R | j 'd["complete"]')" True "traversal filename still uploads"
chk "$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j '[p["name"] for p in d["photos"]]')" "['evil.JPG']" "…stored as the last path part only"
chk "$(ls $TMP | grep -c evil)" 0 "…nothing written outside the data folder"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" "$B/api/manage/albums/..%2F..%2Fetc")" 404 "manage slug traversal → 404"
chk "$(curl -s -o /dev/null -w '%{http_code}' "$B/media/$KEY/o/..%2F..%2Fdata")" 404 "media id traversal → 404"
# 大小在中途變了
f=$TMP/DSC00002.JPG; SZ=$(stat -f %z $f); HALF=$((SZ/2)); UQ=aa$(printf '%038d' 5)
head -c $HALF $f > $TMP/q1; tail -c $((SZ-HALF)) $f > $TMP/q2
curl -s -o /dev/null -X PUT -H "$T" -H "Content-Range: bytes 0-$((HALF-1))/$SZ" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: Q2.JPG' --data-binary @$TMP/q1 $B/api/uploads/$UQ
chk "$(q -H "Content-Range: bytes $HALF-$((SZ))/$((SZ+1))" --data-binary @$TMP/q2 $B/api/uploads/$UQ)" 400 "total changed mid-upload → 400"
# 中斷：這一段宣告的比實際送來的長（連線斷掉）→ 400，offset 不前進，之後照 HEAD 續傳能完成
head -c 100 $TMP/q2 > $TMP/q2short
R=$(curl -s -i -X PUT -H "$T" -H "Content-Range: bytes $HALF-$((SZ-1))/$SZ" -H "Content-Length: 100" --data-binary @$TMP/q2short $B/api/uploads/$UQ)
chk "$(echo "$R" | head -1 | awk '{print $2}')" 400 "chunk shorter than its range → 400"
chk "$(curl -s -I -H "$T" $B/api/uploads/$UQ | grep -i upload-offset | tr -d '\r' | awk '{print $2}')" $HALF "…offset rolled back to before the chunk"
R=$(curl -s -X PUT -H "$T" -H "Content-Range: bytes $HALF-$((SZ-1))/$SZ" --data-binary @$TMP/q2 $B/api/uploads/$UQ)
chk "$(echo $R | j '(d["complete"], d["duplicate"])')" "(True, False)" "…and resuming from HEAD completes"
chk "$(curl -s $B/media/$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j 'd["share_key"]')/o/$(echo $R | j 'd["photo_id"]') | shasum -a 256 | awk '{print $1}')" "$(shasum -a 256 $f | awk '{print $1}')" "…and the stored file is byte-identical"
# 內容壞掉但大小對：伺服器只看大小，壞的 JPG 會被擋（415），能重新從 0 傳
head -c 200 $f > $TMP/bad.jpg; head -c $((SZ-200)) /dev/zero >> $TMP/bad.jpg
chk "$(q -H "Content-Range: bytes 0-$((SZ-1))/$SZ" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: BAD.JPG' --data-binary @$TMP/bad.jpg $B/api/uploads/aa$(printf '%038d' 6))" 415 "same size, broken JPEG → 415"
chk "$(curl -s -o /dev/null -w '%{http_code}' -I -H "$T" $B/api/uploads/aa$(printf '%038d' 6))" 404 "…the failed upload is forgotten"
chk "$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$((SZ-1))/$SZ" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: BAD.JPG' --data-binary @$f $B/api/uploads/aa$(printf '%038d' 6) | j 'd["complete"]')" True "…and the same id can start over"
# 只有尾巴壞掉的 JPG（檔頭對、中間被截斷）
head -c $((SZ*2/3)) $f > $TMP/trunc.jpg; TS=$(stat -f %z $TMP/trunc.jpg)
R=$(curl -s -w ' %{http_code}' -X PUT -H "$T" -H "Content-Range: bytes 0-$((TS-1))/$TS" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: TRUNC.JPG' --data-binary @$TMP/trunc.jpg $B/api/uploads/aa$(printf '%038d' 7))
chk "$(echo $R | awk '{print $NF}' | grep -cE '^(200|400|415)$')" 1 "truncated JPEG gets a clear answer"
chk "$(echo "$R" | grep -ciE 'truncated|not processed|cannot identify|/tmp/|\.part')" 0 "…without PIL's exception text or a server path"
TSHA=$(shasum -a 256 $TMP/trunc.jpg | awk '{print $1}')
chk "$(ls $TMP/data/originals/${TSHA:0:2}/$TSHA.jpg 2>/dev/null | wc -l | tr -d ' ')" 0 "…the rejected file is not left in originals"
# 副檔名是 .JPG 但內容不是圖（純文字、HTML、1 byte）：415，訊息不能帶伺服器的暫存檔路徑或 PIL 的例外文字
printf 'this is not a picture, just text\n' > $TMP/fake_txt; printf '<html><body>hi</body></html>' > $TMP/fake_html; printf 'x' > $TMP/fake_one
n=20
for fk in fake_txt fake_html fake_one; do
  n=$((n+1)); FS=$(stat -f %z $TMP/$fk)
  for lang in zh-Hant en ja; do
    R=$(curl -s -w ' %{http_code}' -X PUT -H "$T" -H "Accept-Language: $lang" -H "Content-Range: bytes 0-$((FS-1))/$FS" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: FAKE.JPG' --data-binary @$TMP/$fk $B/api/uploads/ab$(printf '%038d' $n))
    chk "$(echo "$R" | awk '{print $NF}')" 415 "$fk named .JPG ($lang) → 415"
    chk "$(echo "$R" | grep -ciE 'cannot identify|/tmp/|\.part|/Users|/data/|Errno')" 0 "…and the message has no server path / PIL text ($lang)"
  done
done
FS=$(stat -f %z $TMP/fake_txt)
chk "$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$((FS-1))/$FS" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: FAKE.JPG' --data-binary @$TMP/fake_txt $B/api/uploads/ab$(printf '%038d' 30) | j 'd["detail"]')" "只接受 JPEG" "non-image: plain 只接受 JPEG"
chk "$(curl -s -X PUT -H "$T" -H 'Accept-Language: en' -H "Content-Range: bytes 0-$((FS-1))/$FS" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: FAKE.JPG' --data-binary @$TMP/fake_txt $B/api/uploads/ab$(printf '%038d' 31) | j 'd["detail"]')" "Only JPEG is accepted" "…translated (en)"
$PY -c "
from PIL import Image
Image.new('RGB', (64, 64), (200, 30, 30)).save('$TMP/fake.png')"
FS=$(stat -f %z $TMP/fake.png)
chk "$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$((FS-1))/$FS" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: FAKEPNG.JPG' --data-binary @$TMP/fake.png $B/api/uploads/ab$(printf '%038d' 32) | j 'd["detail"]')" "只接受 JPEG（PNG）" "a PNG named .JPG still says which format it is"

echo "— 相簿資料的驗證（拍攝日、標題、備註）"
pa() { curl -s -o /dev/null -w '%{http_code}' -X PATCH -H "$T" -H 'Content-Type: application/json' -d "$1" $B/api/manage/albums/qa_gap; }
for bd in 'not-a-date' '2026-13-45' '2026/12/20' '<script>alert(1)</script>' '2026-02-30' '20261220' ' 2026-12-20' '2026-12-20T00:00:00'; do
  chk "$(pa "{\"shoot_date\":\"$bd\"}")" 400 "patch shoot_date '$bd' → 400"
done
chk "$(curl -s -X PATCH -H "$T" -H 'Accept-Language: ja' -H 'Content-Type: application/json' -d '{"shoot_date":"not-a-date"}' $B/api/manage/albums/qa_gap | j 'd["detail"]')" "撮影日は YYYY-MM-DD の形式にしてください" "…translated (ja)"
chk "$(curl -s -X PATCH -H "$T" -H 'Accept-Language: en' -H 'Content-Type: application/json' -d '{"shoot_date":"not-a-date"}' $B/api/manage/albums/qa_gap | j 'd["detail"]')" "The shoot date must be YYYY-MM-DD" "…translated (en)"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"shoot_date":"2026-12-20"}' $B/api/manage/albums/qa_gap | j 'd["shoot_date"]')" "2026-12-20" "a real date saves"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"notes":"n1"}' $B/api/manage/albums/qa_gap | j '(d["shoot_date"], d["notes"])')" "('2026-12-20', 'n1')" "a patch without shoot_date leaves it alone"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"shoot_date":""}' $B/api/manage/albums/qa_gap | j 'd["shoot_date"]')" None "empty shoot_date clears it"
chk "$(pa '{"title":""}')" 400 "patch empty title → 400"
chk "$(pa '{"title":"   "}')" 400 "patch blank title → 400"
chk "$(pa '{"title":"​"}')" 400 "patch zero-width-only title → 400"
chk "$(pa '{"title":"​ ﻿⁠　‍ㅤ"}')" 400 "patch title of mixed invisible characters → 400"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"title":"a‍b ❤️"}' $B/api/manage/albums/qa_gap | j 'len(d["title"])')" 6 "invisible characters inside a real title are kept"
# 建相簿和改相簿同一套規則
ca() { curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d "$1" $B/api/${2:-manage/albums}; }
for bt in '' '   ' '​' '​﻿ '; do
  chk "$(ca "{\"slug\":\"qa_blank\",\"title\":\"$bt\"}")" 400 "create album with blank title '$bt' → 400"
  chk "$(ca "{\"slug\":\"qa_blank\",\"title\":\"$bt\"}" albums)" 400 "…same on the legacy path"
done
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/manage/albums/qa_blank)" 404 "…and the album was not created"
chk "$(curl -s -H "$T" -H 'Accept-Language: en' -H 'Content-Type: application/json' -d '{"slug":"qa_blank","title":"​"}' $B/api/manage/albums | j 'd["detail"]')" "The album title can't be empty" "…translated (en)"
chk "$(ca "{\"slug\":\"qa_long\",\"title\":\"$(printf 'a%.0s' $(seq 201))\"}")" 400 "create album with a title over 200 chars → 400"
chk "$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"qa_nodate","shoot_date":""}' $B/api/manage/albums | j '(d["title"], d["shoot_date"])')" "('qa_nodate', None)" "create with empty shoot_date stores no date (not an empty string); no title = the slug"
chk "$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"slug":"qa_nodate","title":"  Real  ","shoot_date":"2026-12-22"}' $B/api/manage/albums | j '(d["title"], d["shoot_date"])')" "('  Real  ', '2026-12-22')" "a real title and date save as sent"
chk "$(pa "{\"title\":\"$(printf 'a%.0s' $(seq 201))\"}")" 400 "patch title over 200 chars → 400"
chk "$(pa "{\"title\":\"$(printf 'a%.0s' $(seq 200))\"}")" 200 "200-char title is fine"
$PY -c "
import json
json.dump({'notes': 'n' * 10001}, open('$TMP/notes_long.json', 'w')); json.dump({'notes': 'n' * 10000}, open('$TMP/notes_ok.json', 'w'))"
chk "$(pa @$TMP/notes_long.json)" 400 "patch notes over 10000 chars → 400"
chk "$(pa @$TMP/notes_ok.json)" 200 "10000-char notes are fine"
chk "$(curl -s -X PATCH -H "$T" -H 'Content-Type: application/json' -d '{"title":"qa_gap","notes":""}' $B/api/manage/albums/qa_gap | j '(d["title"], d["notes"])')" "('qa_gap', '')" "empty notes still clears (what the app sends)"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"slug":"qa_baddate","shoot_date":"2026-13-45"}' $B/api/manage/albums)" 400 "create album with a bad shoot_date → 400"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/manage/albums/qa_baddate)" 404 "…and the album was not created"

# 被拒的上傳要像 415 那樣被忘掉：不留半成品、不佔同時上傳的名額、可以用同一個 id 從 0 重傳
chk "$(curl -s -o /dev/null -w '%{http_code}' -I -H "$T" $B/api/uploads/aa$(printf '%038d' 7))" 404 "…the rejected truncated upload is forgotten (HEAD → 404)"
chk "$(curl -s -X PUT -H "$T" -H "Content-Range: bytes 0-$(( $(stat -f %z $TMP/DSC00003.JPG)-1 ))/$(stat -f %z $TMP/DSC00003.JPG)" -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: TRUNC.JPG' --data-binary @$TMP/DSC00003.JPG $B/api/uploads/aa$(printf '%038d' 7) | j 'd.get("complete")')" True "…and the same id can start over with the good file"
# 同一張重傳：另一個 upload id、同一本 → duplicate，不多一張，新星等寫進去
N0=$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j 'len(d["photos"])')
R=$(put $f aa$(printf '%038d' 8) qa_gap -H 'X-SnapPipe-Stars: 5')
chk "$(echo $R | j 'd["duplicate"]')" True "same photo, new upload id → duplicate"
chk "$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j 'len(d["photos"])')" "$N0" "…no extra photo"
chk "$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j '[p["stars"] for p in d["photos"] if p["name"]=="Q2.JPG"]')" "[5]" "…new stars applied"
chk "$(put $f aa$(printf '%038d' 9) qa_gap2 | j 'd["duplicate"]')" False "same photo into another album → a new photo there"
# 同時進行中的上傳上限（另一台裝置，不影響前面）
for k in 1 2 3 4; do curl -s -o /dev/null -X PUT -H 'Authorization: Bearer tok2' -H 'Content-Range: bytes 0-0/10' -H 'X-SnapPipe-Album: qa_gap' -H "X-SnapPipe-Filename: p$k.jpg" --data-binary a $B/api/uploads/ab$(printf '%038d' $k); done
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H 'Authorization: Bearer tok2' -H 'Content-Range: bytes 0-0/10' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: p5.jpg' --data-binary a $B/api/uploads/ab$(printf '%038d' 5))" 429 "5th upload in flight → 429"
chk "$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "$T" -H 'Content-Range: bytes 0-0/10' -H 'X-SnapPipe-Album: qa_gap' -H 'X-SnapPipe-Filename: p5.jpg' --data-binary a $B/api/uploads/ac$(printf '%038d' 5))" 200 "…the other device is not affected"
chk "$(curl -s -o /dev/null -w '%{http_code}' -I -H 'Authorization: Bearer tok2' $B/api/uploads/ac$(printf '%038d' 5))" 404 "HEAD of another device's upload → 404"

echo "— QA 補測：分享連結的權限隔離（調色、預覽、修容）"
QK=$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j 'd["share_key"]')
# QP 只在 qa_gap（evil.JPG），QP2 是 Q2.JPG（qa_gap2 也有同一張）
QP=$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j '[p["id"] for p in d["photos"] if p["name"]=="evil.JPG"][0]')
QP2=$(curl -s -H "$T" $B/api/manage/albums/qa_gap | j '[p["id"] for p in d["photos"] if p["name"]=="Q2.JPG"][0]')
QK2=$(curl -s -H "$T" $B/api/manage/albums/qa_gap2 | j 'd["share_key"]')
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"basic":{"exposure":1}}}' $B/api/share/$QK2/develop/$QP)" 404 "develop: album B's key can't write album A's photo"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" $B/api/share/$QK2/develop/$QP)" 404 "develop: …nor read it"
QPK=$(curl -s -X PUT -H "$T" -H 'Content-Type: application/json' -d "{\"name\":\"QA\",\"photo_ids\":[\"$QP\"]}" $B/api/manage/albums/qa_gap/people/person-qa | j 'd["share_key"]')
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"basic":{"exposure":1}}}' $B/api/share/$QPK/develop/$QP2)" 404 "develop: person link can't touch someone else's photo"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$QPK/retouch/$QP2)" 404 "retouch: person link can't read someone else's photo"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d "{\"parent\":null,\"author\":\"x\",\"faces\":{\"faceaaaa\":$FA}}" $B/api/share/$QPK/retouch/$QP2)" 404 "retouch: …nor write it"
DQ=$(curl -s -H "$T" -H 'Content-Type: application/json' -d '{"recipe":{"basic":{"exposure":1}}}' $B/api/share/$QK/develop/$QP2 | j 'd["commits"][0]["id"]')
LQ=$(curl -s $B/api/share/$QK | j '[p.get("look") for p in d["photos"] if p["id"] == "'$QP2'"][0]')
curl -s -o /dev/null -H "$T" -X POST --data-binary @$TMP/look.jpg "$B/api/share/$QK/look/$QP2?develop=$DQ&retouch="
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$QK/look/$LQ/p/$QP2)" 200 "look preview via the album key"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$QPK/look/$LQ/p/$QP2)" 404 "look preview: person link can't see someone else's"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/media/$QK2/look/$LQ/p/$QP2)" 404 "look preview: another album's key can't see it"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -X POST --data-binary @$TMP/look.jpg "$B/api/share/$QPK/look/$QP2?develop=$DQ&retouch=")" 404 "look upload via a person link for someone else's photo → 404"
QEJ=$(curl -s -X POST $B/api/share/$QK/export | j 'd["job"]')
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$QK/export/$QEJ)" 200 "whole-album export job via the album key"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$QPK/export/$QEJ)" 404 "person link can't read a whole-album export job"
chk "$(curl -s -o /dev/null -w '%{http_code}' $B/api/share/$QPK/export/$QEJ/zip)" 404 "…nor download its zip"

echo "— QA 補測：容量與狀態"
chk "$(curl -s $B/healthz | j '(d["ok"], type(d["free_gb"]).__name__)')" "(True, 'float')" "healthz without token"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'sorted(k for k in d if k in ("api","free_gb","storage","backup"))')" "['api', 'backup', 'free_gb', 'storage']" "me has api / capacity / backup"
chk "$(curl -s -H "$T" $B/api/manage/me | j 'sorted(d["storage"])')" "['free_gb', 'total_gb', 'used_gb']" "storage numbers"
chk "$(curl -s -o /dev/null -w '%{http_code}' -H "$T" -H 'Content-Type: application/json' -d "{\"shas\":[$($PY -c "print(','.join(['\"'+'a'*64+'\"']*501))")]}" $B/api/manage/backup-status)" 200 "backup-status over 500 → answered (the first 500)"

echo "— 啟動：幾個 worker 同時在全新的資料目錄起來"
# 以前兩邊同時把新資料庫切成 WAL，後到的丟 database is locked、死在啟動（systemd 和 Docker 都是 --workers 2）
BAD=0
for r in 1 2 3 4 5 6; do
  PIDS=()
  for i in 1 2 3; do (cd "$ROOT/server" && CULLDROP_DATA=$TMP/fresh$r CULLDROP_WEB=$ROOT/web $PY -c "import app.main" > $TMP/fresh$r.$i.log 2>&1) & PIDS+=($!); done
  for p in $PIDS; do wait $p || BAD=$((BAD+1)); done
done
[ $BAD -eq 0 ] || grep -h "Error" $TMP/fresh*.log | sort | uniq -c
chk $BAD 0 "workers starting together on an empty data dir all come up"
chk "$($PY -c "import sqlite3, sys; print(sqlite3.connect(sys.argv[1]).execute('PRAGMA journal_mode').fetchone()[0])" $TMP/fresh1/culldrop.db)" wal "a new database ends up in WAL mode"

echo; echo "passed $pass, failed $fail"
[ $fail -eq 0 ]
