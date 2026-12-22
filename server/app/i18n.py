"""伺服器的多語系：回應語言與錯誤訊息。程式裡的原文是繁中，這裡只放英文與日文。

語言順序：?lang= → Accept-Language → CULLDROP_LANG（沒帶語言的請求，例如通訊軟體抓預覽）。
"""
import os
import re
from typing import Optional

LANGS = ("zh-Hant", "en", "ja")


def normalize(value: Optional[str]) -> Optional[str]:
    v = (value or "").strip().lower()
    if v.startswith("zh"):
        return "zh-Hant"
    if v.startswith("ja"):
        return "ja"
    if v.startswith("en"):
        return "en"
    return None


DEFAULT_LANG = normalize(os.environ.get("CULLDROP_LANG")) or "zh-Hant"


def pick(accept_language: Optional[str], query: Optional[str] = None) -> str:
    """Accept-Language 有帶但都不支援時用英文，和 app 一樣。"""
    chosen = normalize(query)
    if chosen:
        return chosen
    if not accept_language:
        return DEFAULT_LANG
    ranked = []
    for i, part in enumerate(accept_language.split(",")):
        tag, _, params = part.strip().partition(";")
        m = re.search(r"q=([0-9.]+)", params)
        try:
            q = float(m.group(1)) if m else 1.0
        except ValueError:
            q = 0.0
        ranked.append((-q, i, tag))
    for _, _, tag in sorted(ranked):
        chosen = normalize(tag)
        if chosen:
            return chosen
    return "en"


# 繁中原文（{} 是變動的部分）、英文、日文
_MESSAGES = [
    ("無法辨識來源 IP", "Can't identify the source IP", "接続元の IP を識別できません"),
    ("來源 {} 不在允許的網段", "Source {0} is not in an allowed network", "接続元 {0} は許可されたネットワークにありません"),
    ("伺服器未設定 CULLDROP_DEVICE_TOKENS", "CULLDROP_DEVICE_TOKENS is not set on the server", "サーバーに CULLDROP_DEVICE_TOKENS が設定されていません"),
    ("token 錯太多次，暫時封鎖", "Too many wrong tokens. Temporarily blocked.", "トークンの誤りが多すぎるため、一時的にブロックしました"),
    ("裝置 token 錯誤", "Wrong device token", "デバイストークンが正しくありません"),
    ("沒有這本相簿", "Album not found", "アルバムが見つかりません"),
    ("沒有這張照片", "Photo not found", "写真が見つかりません"),
    ("這張沒有 RAW", "This photo has no RAW", "この写真に RAW はありません"),
    ("沒有可下載的檔案", "No files to download", "ダウンロードできるファイルがありません"),
    ("這張照片沒有調色", "This photo has no color edits", "この写真はカラー編集されていません"),
    ("調色版還沒做好", "The edited version isn't ready yet", "編集版はまだ準備できていません"),
    ("沒有這個打包工作", "No such download job", "このダウンロードジョブはありません"),
    ("裁切範圍不正確", "Invalid crop", "切り抜き範囲が正しくありません"),
    ("打包還沒準備好","The download isn't ready yet", "ダウンロードはまだ準備できていません"),
    ("Content-Range 格式要是 bytes S-E/T", "Content-Range must be bytes S-E/T", "Content-Range は bytes S-E/T の形式にしてください"),
    ("Content-Range 範圍不合理", "Content-Range is out of range", "Content-Range の範囲が正しくありません"),
    ("upload id 格式錯誤", "Invalid upload id", "upload id の形式が正しくありません"),
    ("這個上傳屬於別的裝置", "This upload belongs to another device", "このアップロードは別のデバイスのものです"),
    ("第一段要帶 X-SnapPipe-Album（相簿名稱：文字、數字、. _ -）", "The first chunk needs X-SnapPipe-Album (album name: letters, numbers, . _ -)", "最初のチャンクには X-SnapPipe-Album(アルバム名: 文字、数字、. _ -)が必要です"),
    ("第一段要帶 X-SnapPipe-Filename", "The first chunk needs X-SnapPipe-Filename", "最初のチャンクには X-SnapPipe-Filename が必要です"),
    ("只收 JPG 與 RAW（{}）", "Only JPG and RAW are accepted ({0})", "JPG と RAW のみ受け付けます({0})"),
    ("沒看過這個上傳，請從 0 開始", "Unknown upload. Start from 0.", "不明なアップロードです。0 からやり直してください"),
    ("伺服器磁碟空間不足", "The server is out of disk space", "サーバーのディスク容量が足りません"),
    ("同時進行中的上傳太多（{}），先把手上的傳完", "Too many uploads in progress ({0}). Finish the current ones first.", "同時アップロードが多すぎます({0})。先に進行中のものを完了してください"),
    ("檔案大小和一開始的不一樣", "The file size changed since the upload started", "ファイルサイズが最初と異なります"),
    ("請從 Upload-Offset 繼續", "Continue from Upload-Offset", "Upload-Offset から続けてください"),
    ("這一段只收到 {}/{} bytes", "Only {0}/{1} bytes of this chunk arrived", "このチャンクは {0}/{1} バイトしか受信できませんでした"),
    ("不是可接受的 RAW（{}）", "Not an accepted RAW file ({0})", "受け付けられる RAW ではありません({0})"),
    ("{} 檔頭不符", "{0} header doesn't match", "{0} のヘッダーが一致しません"),
    ("只接受 JPEG（{}）", "Only JPEG is accepted ({0})", "JPEG のみ受け付けます({0})"),
    ("只接受 JPEG", "Only JPEG is accepted", "JPEG のみ受け付けます"),
    ("無法讀取圖片，檔案可能不完整", "Can't read the image. The file may be incomplete.", "画像を読み込めません。ファイルが不完全な可能性があります"),
    ("拍攝日期格式要是 YYYY-MM-DD", "The shoot date must be YYYY-MM-DD", "撮影日は YYYY-MM-DD の形式にしてください"),
    ("相簿標題不能是空的", "The album title can't be empty", "アルバムのタイトルは空にできません"),
    ("相簿標題太長（最多 {} 字）", "The album title is too long (max {0} characters)", "アルバムのタイトルが長すぎます(最大 {0} 文字)"),
    ("備註太長（最多 {} 字）", "The notes are too long (max {0} characters)", "メモが長すぎます(最大 {0} 文字)"),
    ("相簿名稱只能用文字、數字、. _ -", "Album names can only use letters, numbers, . _ -", "アルバム名に使えるのは文字、数字、. _ - のみです"),
    ("要給 photo_ids 或 max_stars", "Provide photo_ids or max_stars", "photo_ids または max_stars を指定してください"),
    ("max_stars 要在 1～5", "max_stars must be 1 to 5", "max_stars は 1〜5 で指定してください"),
    ("人物 id 格式錯誤", "Invalid person id", "人物 id の形式が正しくありません"),
    ("要有名字", "A name is required", "名前が必要です"),
    ("人物資料太多", "Too much people data", "人物データが多すぎます"),
    ("stars 要在 1～5", "stars must be 1 to 5", "stars は 1〜5 で指定してください"),
    ("fmt 要是 jpg、raw 或 all", "fmt must be jpg, raw, or all", "fmt は jpg、raw、all のいずれかにしてください"),
    ("返圖頁檔案不存在：{}", "Gallery page file is missing: {0}", "ギャラリーページのファイルがありません: {0}"),
    ("修容沒有開啟", "Retouching is not turned on", "レタッチは有効になっていません"),
    ("修容資料格式錯誤", "Invalid retouch data", "レタッチデータの形式が正しくありません"),
    ("找不到這筆修容紀錄", "Retouch record not found", "このレタッチ履歴が見つかりません"),
    ("名字要 1～24 個字", "The name must be 1 to 24 characters", "名前は 1〜24 文字で入力してください"),
    ("存得太頻繁，等一下再試", "Saving too often. Try again in a moment.", "保存の頻度が高すぎます。少し待ってからお試しください"),
    ("資料太大", "The data is too large", "データが大きすぎます"),
    ("調色資料格式錯誤（{}）", "Invalid color edit data ({0})", "カラー編集データの形式が正しくありません({0})"),
    ("這張臉剛被別人改過", "Someone else just changed this face", "この顔はほかの人が変更したばかりです"),
    ("特徵點資料要是「臉 id → 座標」的物件", "Landmarks must be an object of face id → points", "特徴点データは「顔 ID → 座標」のオブジェクトにしてください"),
    ("一次最多 {} 張臉的特徵點", "Landmarks for up to {} faces at a time", "特徴点は一度に {} 人分までです"),
    ("臉的 id 格式不對：{}", "Invalid face id: {}", "顔 ID の形式が正しくありません：{}"),
    ("每張臉要有 {} 個特徵點（{} 個數字）", "Each face needs {} landmarks ({} numbers)", "各顔に {} 個の特徴点（{} 個の数値）が必要です"),
    ("特徵點座標要是數字", "Landmark coordinates must be numbers", "特徴点の座標は数値にしてください"),
    ("特徵點超出照片範圍", "Landmarks are outside the photo", "特徴点が写真の範囲外です"),
    ("修容輸出失敗", "Couldn't render the retouched photo", "レタッチした写真を出力できませんでした"),
    ("臉部模型下載失敗，伺服器要能連外網", "Couldn't download the face model. The server needs internet access.", "顔モデルをダウンロードできませんでした。サーバーがインターネットに接続できる必要があります"),
]
_COMPILED = [(re.compile("^" + re.escape(zh).replace(r"\{\}", "(.+)") + "$", re.S), en, ja) for zh, en, ja in _MESSAGES]


def tr(message: str, lang: str) -> str:
    """翻譯錯誤訊息；不在表上的（例如框架的 Not Found）原樣回傳。"""
    if lang == "zh-Hant" or not isinstance(message, str):
        return message
    for pattern, en, ja in _COMPILED:
        m = pattern.match(message)
        if m:
            parts = [tr(g, lang) for g in m.groups()]
            return (ja if lang == "ja" else en).format(*parts)
    return message


def code_for(message) -> Optional[str]:
    """訊息會翻譯，程式要判斷就看 code。"""
    return "album_not_found" if message == "沒有這本相簿" else None


SITE_NAMES = {"zh-Hant": "返圖", "en": "Photos", "ja": "写真"}


def photo_count(n: int, lang: str) -> str:
    if lang == "ja":
        return f"{n} 枚"
    if lang == "en":
        return "1 photo" if n == 1 else f"{n} photos"
    return f"{n} 張"


HOME_TEXT = {
    "zh-Hant": "Culldrop Server · 請用相簿分享連結開啟",
    "en": "Culldrop Server · Open this with an album share link",
    "ja": "Culldrop Server · アルバムの共有リンクから開いてください",
}
