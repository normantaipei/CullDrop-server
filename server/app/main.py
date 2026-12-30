"""
Culldrop 伺服器：一台伺服器、多本相簿。

- 手機（Culldrop app）是相簿的管理系統：上傳、建相簿、刪照片、改星，每個操作都用裝置 token。
- 返圖頁 /a/<分享碼> 與 /api/share、/media 不用 token，給客戶 / coser 看圖、下載。
- 上傳協定與 Culldrop app 既有的實作一致（HEAD / PUT /api/uploads/{id}、Content-Range、X-SnapPipe-* header；
  也接受 X-Culldrop-* 同名 header）。

環境變數：
  CULLDROP_DATA            資料目錄（預設 ./data）：originals/ derived/ tmp/ culldrop.db
  CULLDROP_DEVICE_TOKENS   "iphone:token1,ipad:token2"（必填；逗號、空白或換行分隔）
  CULLDROP_PUBLIC_URL      對外網址（組分享連結用，例 https://photos.example.tw）
  CULLDROP_WEB             返圖頁靜態檔目錄（預設 ../../web）
  CULLDROP_SITE_NAME       返圖頁標題後綴（預設依語言：返圖 / Photos / 写真）
  CULLDROP_LANG            沒帶語言的請求用什麼語言（zh-Hant / en / ja，預設 zh-Hant）
  CULLDROP_MIN_FREE_GB     磁碟剩不到這麼多就拒收（507，預設 2）
  CULLDROP_MAX_INFLIGHT    每台裝置同時進行中的上傳數上限（預設 4）
  CULLDROP_DEVICE_NETS     限制裝置來源網段（逗號分隔 CIDR；不設 = 不限，只靠 token）
  CULLDROP_TRUSTED_PROXIES 反向代理的 IP 或 CIDR（逗號分隔）；只有從這裡來的連線才信 X-Forwarded-For，不設 = 都不信
  CULLDROP_NAS_DIR         NAS 掛載點；設了就把收到的檔案備份到 <NAS>/<相簿>/，手機等備份完才刪檔。
                           目錄裡要有 .culldrop-nas 標記檔才算掛上（沒掛上時掛載點是空資料夾，不能寫進去當備份）
  CULLDROP_NAS_POLL        沒工作時多久看一次（秒，預設 5）
  CULLDROP_RENDER_BACKFILL 背景補算調色版：伺服器閒著的時候把調過色、還沒算的照片一張一張算好，返圖頁不用點開就能下載。
                           數字是多久巡一次（秒，預設 60）；0 = 關掉，有人要才算
  CULLDROP_RETOUCH         設 1 才開返圖頁的修容（捏臉）。拿得到分享連結的人都能改，所以預設不開。
                           瀏覽器找臉用的模型（MediaPipe，約 45MB）第一次有人開修容時由伺服器下載到 <資料目錄>/vendor，伺服器要能連外網
"""

import asyncio
import fcntl
import hashlib
import hmac
import html
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.request
import zipfile
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import develop as dev_render
from . import i18n, retouch
from . import shape as shaping

# ---------- 設定 ----------

DATA_DIR = Path(os.environ.get("CULLDROP_DATA", "./data")).expanduser().resolve()
PUBLIC_URL = os.environ.get("CULLDROP_PUBLIC_URL", "").rstrip("/")
WEB_DIR = Path(os.environ.get("CULLDROP_WEB", Path(__file__).resolve().parents[2] / "web")).expanduser().resolve()
SITE_NAME = os.environ.get("CULLDROP_SITE_NAME", "").strip()   # 空的話依語言
MIN_FREE = int(os.environ.get("CULLDROP_MIN_FREE_GB", "2")) * (1 << 30)
MAX_INFLIGHT = int(os.environ.get("CULLDROP_MAX_INFLIGHT", "4"))
AUTH_FAILS, AUTH_BAN_SEC = 10, 600
NAS_DIR = Path(os.environ["CULLDROP_NAS_DIR"]).expanduser() if os.environ.get("CULLDROP_NAS_DIR", "").strip() else None
NAS_MARKER = ".culldrop-nas"
NAS_POLL_SEC = float(os.environ.get("CULLDROP_NAS_POLL", "5"))
NAS_MAX_BACKOFF = 3600
RETOUCH = os.environ.get("CULLDROP_RETOUCH", "").strip().lower() in ("1", "true", "yes", "on")

THUMB_EDGE, SMALL_EDGE, PREVIEW_EDGE = 800, 400, 2048
OG_SIZE = (1200, 630)         # 通訊軟體連結預覽圖
OG_MIN_STARS = 4              # 預覽圖貼出去就收不回來：只用挑過的照片
PAIR_TOLERANCE = 2.0          # JPG / RAW 拍攝時間相差幾秒內算同一張
UPLOAD_STALE_SEC = 6 * 3600   # 沒動靜的半成品上傳多久後清掉

# 手機端 API 的版本。加了 app 要靠它才能用的功能就加一；只能往上加東西，舊版 app 用到的不能改、不能拿掉。
# app 從 /api/manage/me 的 "api" 讀（舊伺服器沒有這一欄 = 1），比 app 認得的舊就提醒使用者更新伺服器。
#   1 = 上傳、相簿管理、人物分享連結
#   2 = 人物同步（/api/manage/albums/{slug}/face-tags；只有名字和照片清單，舊版 app 用）
#   3 = 人臉分群完整同步（/api/manage/faces；人物、每張臉、人臉向量）
#   4 = 上傳的中文相簿名、標籤、署名走 X-Culldrop-*-Encoded（iOS 送 header 遇到中文會從那個字切掉）
#   5 = 修容收身體的元件（每張臉多一份 body，元件多了 "c"、"e" 兩種）和沿線推（"l"：一條折線，臉的輪廓類滑桿用它）；
#       返圖頁的 retouch.js 匯出 CulldropRetouch.engine，app 在看不見的網頁裡載入它，用同一套模型找臉、骨架、脖子、身體皮膚
#       （engine 的照片 id 給 data: 開頭的網址就直接用那張圖，手機上還沒上傳的照片也能找）。app 的修容畫面要靠這幾樣
#   6 = 調色紀錄（/api/share/{key}/develop/{photo_id}，要裝置 token）：app 的調色按「儲存」存在這裡，一筆一筆像 git；
#       伺服器只保管配方，不照著算圖（調色只在手機上做）。
#       修容多存每張臉的特徵點（存檔時帶 "landmarks"，讀紀錄時回 "landmarks"）：手動加的臉換一台裝置也能接著調，不用重找。
#       編輯後的預覽（/api/share/{key}/look/{photo_id}）：app 算好調色＋修容＋裁切的樣子傳上來，相簿清單用 "look" 告訴其他裝置
#   7 = 伺服器照調色紀錄算圖（develop.py，只照 JPG、只做逐像素的項目）：/api/share/{key}/render/{photo_id}（不用 token，
#       回配方、skipped、狀態 queued/rendering/done/failed）、/media/{key}/render/{look}/{o|p}/{photo_id}、
#       打包下載 /api/share/{key}/export（先排隊做好再打包）。相簿清單多 "render_ready"。app 不用改，舊版照舊能用
#   8 = 收 app 算好的全尺寸成品（POST /api/share/{key}/final/{photo_id}?develop=&retouch=，要裝置 token）：app 存到「照片」時
#       本來就會算一張全尺寸的，順手傳上來。有它就不用伺服器自己算的近似版：返圖頁下載到的和 app 裡看到的一樣，
#       別台裝置要「編輯後的樣子」也直接抓這張（/media/{key}/render/{look}/o/{photo_id}?v=app，沒有就 404）。
#       調色版的 "tag"、相簿清單的 "render_v" 這時是 "app"
#   9 = 相簿清單的每張照片多 "uploaded_at"（這張 JPG 進伺服器的時間，epoch 秒）：app 的相簿「依上傳日期」排序用。
#       舊版 app 不看這一欄，照舊能用
#  10 = 調色紀錄的裁切多了左右／上下翻轉（flipH、flipV）和鏡頭校正（distortion，−100..100）：伺服器算調色版時照著做，
#       存檔時也檢查這幾欄。更舊的伺服器會略過這幾欄（網頁上的調色版沒有翻、沒有校正；app 傳上來的成品不受影響）。
#       暈影多的範圍、羽化（vignetteRange、vignetteFeather）伺服器不用管：暈影本來就只在 app 做
#  11 = 裁切再多透視校正（perspectiveV、perspectiveH，各 −100..100）：算調色版時照著做、存檔時檢查。更舊的伺服器一樣是略過
SERVER_API = 11

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SLUG_RE = re.compile(r"^[\w.\-]{1,100}$")
NAME_RE = re.compile(r"^[\w.\-]{1,40}$")
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{20,64}$")
PERSON_RE = re.compile(r"^[\w\-]{1,64}$")
UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
RAW_EXT = {".arw", ".cr2", ".cr3", ".nef", ".nrw", ".raf", ".orf", ".rw2", ".dng", ".pef", ".srw", ".3fr"}
JPG_EXT = {".jpg", ".jpeg", ".jpe"}

for sub in ("originals", "derived", "tmp/uploads"):
    (DATA_DIR / sub).mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "culldrop.db"


def _nets(env: str):
    v = os.environ.get(env, "").strip()
    return [ipaddress.ip_network(n.strip(), strict=False) for n in v.split(",") if n.strip()] if v else None


DEVICE_NETS = _nets("CULLDROP_DEVICE_NETS")
TRUSTED_PROXIES = _nets("CULLDROP_TRUSTED_PROXIES") or []


def _device_tokens() -> dict:
    out = {}
    for item in re.split(r"[,\s]+", os.environ.get("CULLDROP_DEVICE_TOKENS", "").strip()):
        if ":" in item:
            name, tok = item.split(":", 1)
            if NAME_RE.match(name) and tok:
                out[tok] = name
    return out


DEVICE_TOKENS = _device_tokens()

# ---------- DB ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS albums (
    id INTEGER PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    shoot_date TEXT,
    notes TEXT,
    share_key TEXT UNIQUE NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    album_id INTEGER NOT NULL REFERENCES albums(id),
    photo_id TEXT NOT NULL,          -- 原始 JPG 的 SHA-256
    filename TEXT NOT NULL,
    stars INTEGER,
    aesthetic REAL,
    tags TEXT NOT NULL DEFAULT '[]',
    taken_at TEXT,
    width INTEGER,
    height INTEGER,
    bytes INTEGER,
    raw_sha TEXT,
    raw_name TEXT,
    raw_bytes INTEGER,
    camera TEXT,
    creator TEXT,
    source TEXT NOT NULL DEFAULT 'culldrop',
    device TEXT,
    uploaded_at REAL NOT NULL,
    updated_at REAL,
    UNIQUE (album_id, photo_id)
);
CREATE INDEX IF NOT EXISTS photos_album ON photos(album_id);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    album TEXT NOT NULL,
    filename TEXT NOT NULL,
    kind TEXT NOT NULL,              -- jpeg / raw
    total INTEGER NOT NULL,
    received INTEGER NOT NULL DEFAULT 0,
    camera TEXT,
    taken_at TEXT,
    stars INTEGER,
    tags TEXT,
    creator TEXT,
    source TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL,
    photo_id TEXT
);
CREATE TABLE IF NOT EXISTS raw_pending (   -- RAW 比 JPG 先到：先收著，JPG 入庫時再配對
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL, album TEXT NOT NULL, stem TEXT NOT NULL,
    sha256 TEXT NOT NULL, filename TEXT NOT NULL, bytes INTEGER NOT NULL,
    taken_at TEXT, camera TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS album_people (  -- 相簿裡一個人的分享連結：只看得到這個人的照片
    id INTEGER PRIMARY KEY,
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    person_id TEXT NOT NULL,         -- 手機端的 id；人臉資料不上傳，這裡只有「這張照片有誰」
    name TEXT NOT NULL,
    share_key TEXT UNIQUE NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (album_id, person_id)
);
CREATE TABLE IF NOT EXISTS album_people_photos (
    person_pk INTEGER NOT NULL REFERENCES album_people(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL,
    PRIMARY KEY (person_pk, photo_id)
);
CREATE TABLE IF NOT EXISTS album_face_tags (   -- 人物同步：哪張照片有誰。只有名字，沒有人臉資料；連同一台伺服器的其他手機拿來對齊名字和分類
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    photo_id TEXT NOT NULL,
    PRIMARY KEY (album_id, name, photo_id)
);
CREATE TABLE IF NOT EXISTS album_face_revs (   -- 每寫一次加一：手機帶著上次讀到的版本來寫，中間被別支改過就要重讀
    album_id INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
    rev INTEGER NOT NULL,
    epoch TEXT NOT NULL,             -- 清空後重新開始會換一個：手機靠它知道手上記的「上次同步」已經不能用
    device TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS face_sync (     -- 人臉分群完整同步：一筆一筆的紀錄，手機用 seq 拉「上次之後變了什麼」
    kind TEXT NOT NULL,              -- person（人物）/ face（一張臉）/ photo（這張照片分群過了，沒有臉也算）
    id TEXT NOT NULL,                -- person、face 是手機產生的 UUID；photo 是照片的 SHA-256
    photo_id TEXT,                   -- face 所在的照片：刪照片時一起清
    data TEXT NOT NULL DEFAULT '{}', -- person: name、created；face: person、vector（base64）、box
    deleted INTEGER NOT NULL DEFAULT 0,
    seq INTEGER NOT NULL,            -- 每寫一筆加一，全伺服器共用
    source TEXT,                     -- 最後寫的那支手機（安裝時產生的代號）：拉的時候不用把自己寫的再下載一次
    PRIMARY KEY (kind, id)
);
CREATE INDEX IF NOT EXISTS face_sync_seq ON face_sync(seq);
CREATE INDEX IF NOT EXISTS face_sync_photo ON face_sync(photo_id);
CREATE TABLE IF NOT EXISTS face_sync_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nas_files (     -- 每個檔案一列（只有 RAW 的照片不在 photos 表，也要備份）
    sha TEXT NOT NULL,
    album TEXT NOT NULL,
    kind TEXT NOT NULL,              -- jpeg / raw
    filename TEXT NOT NULL,
    path TEXT,                       -- 相對 NAS_DIR；決定後不變，重試時才會蓋同一個檔
    done_at REAL,
    meta_dirty INTEGER NOT NULL DEFAULT 1,   -- 星等 / 標籤要重寫
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    PRIMARY KEY (sha, album, kind)
);
CREATE TABLE IF NOT EXISTS cameras (       -- 手機端的相機顯示名稱（返圖頁 chip 用）
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    creator TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS retouch_commits (   -- 修容紀錄：存一次一筆，像 git 的 commit。每筆是這張照片當時每張臉的完整設定，不是差異
    id TEXT PRIMARY KEY,             -- 內容雜湊的前 12 碼
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL,
    parent TEXT,                     -- 接在哪一筆後面（第一筆是 NULL = 原圖）
    seq INTEGER NOT NULL,            -- 這張照片的第幾筆
    author TEXT NOT NULL,            -- 自己填的名字，沒有帳號
    message TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'edit',   -- edit（修）/ restore（還原到舊的一筆）
    ref TEXT,                        -- restore：還原到哪一筆（NULL = 原圖）
    changed TEXT NOT NULL DEFAULT '[]',  -- 這筆動了哪幾張臉
    summary TEXT NOT NULL DEFAULT '{}',  -- {"p": {臉 id: 滑桿值}, "b": {臉 id: 位置}}：列紀錄時不用把整個 state 讀出來
    state TEXT NOT NULL,             -- {臉 id: 臉}，格式見 retouch.py
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retouch_commits_photo ON retouch_commits(album_id, photo_id, seq);
CREATE TABLE IF NOT EXISTS retouch_landmarks (  -- 修過的每張臉的特徵點（MediaPipe 478 點），每張臉只留最新一份。
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,   -- 畫圖用不到（紀錄裡已經有算好的元件）；
    photo_id TEXT NOT NULL,                                              -- 是給別台裝置「接著調」用的：手動加的臉自動找不一定找得到
    face_id TEXT NOT NULL,
    points TEXT NOT NULL,            -- [x0, y0, x1, y1, …]，等比座標
    updated_at REAL NOT NULL,
    PRIMARY KEY (album_id, photo_id, face_id)
);
CREATE TABLE IF NOT EXISTS develop_commits (   -- 調色紀錄：app 存一次一筆。每筆是當時的整份配方（app 的 DevelopRecipe，伺服器不解讀）
    id TEXT PRIMARY KEY,             -- 內容雜湊的前 12 碼
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL,
    seq INTEGER NOT NULL,            -- 這張照片的第幾筆；最大的那一筆就是現在用的
    device TEXT NOT NULL DEFAULT '', -- 哪一台裝置存的
    kind TEXT NOT NULL DEFAULT 'edit',   -- edit / restore
    ref TEXT,                        -- restore：還原到哪一筆（NULL = 原圖）
    recipe TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS develop_commits_photo ON develop_commits(album_id, photo_id, seq);
CREATE TABLE IF NOT EXISTS retouch_heads (     -- 每張照片現在用哪一筆
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL,
    commit_id TEXT NOT NULL,
    active INTEGER NOT NULL,         -- 這一筆有沒有修過的臉（還原成原圖後是 0，返圖頁就顯示原圖）
    PRIMARY KEY (album_id, photo_id)
);
"""


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    """切成 WAL、建表。每個 worker 啟動時都會跑，所以要排隊：
    兩條連線同時把新資料庫切成 WAL，後到的那條 SQLite 不會等（它手上已經有讀鎖，等下去會互卡），
    直接丟 database is locked，那個 worker 就死在啟動。WAL 是寫進檔案裡的，切一次就好，之後的連線不用再設"""
    with open(DATA_DIR / "tmp" / "db.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with db() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)


init_db()


def new_key() -> str:
    return secrets.token_urlsafe(9)


# ---------- 路徑 ----------

def original_path(sha: str) -> Path:
    return DATA_DIR / "originals" / sha[:2] / f"{sha}.jpg"


def raw_path(sha: str, name: str) -> Path:
    return DATA_DIR / "originals" / sha[:2] / f"{sha}{Path(name).suffix.lower()}"


def derived_path(photo_id: str, kind: str) -> Path:
    ext = "jpg" if kind == "p" else "webp"
    return DATA_DIR / "derived" / photo_id[:2] / f"{photo_id}_{kind}.{ext}"


def og_path(photo_id: str, ver: str = "") -> Path:
    return DATA_DIR / "derived" / photo_id[:2] / (f"{photo_id}_og_{ver}.jpg" if ver else f"{photo_id}_og.jpg")


def upload_tmp(upload_id: str) -> Path:
    return DATA_DIR / "tmp" / "uploads" / f"{upload_id}.part"


def sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def store(tmp: Path, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        tmp.unlink(missing_ok=True)
    else:
        shutil.move(str(tmp), str(dest))


def _unlink(p: Path):
    try:
        p.unlink()
    except FileNotFoundError:
        pass


# ---------- 影像 ----------

def make_derivatives(src: Path, photo_id: str):
    """預覽 2048 / 縮圖 800 / 小縮圖 400（轉正）。回傳轉正後的寬高。已有的不重做。"""
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        for kind, edge in (("p", PREVIEW_EDGE), ("t", THUMB_EDGE), ("s", SMALL_EDGE)):
            dst = derived_path(photo_id, kind)
            if dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy = im.copy()
            copy.thumbnail((edge, edge), Image.LANCZOS)
            if kind == "p":
                copy.save(dst, "JPEG", quality=88, optimize=True, progressive=True)
            else:
                copy.save(dst, "WEBP", quality=80, method=4)
    return w, h


def make_og(photo_id: str, src: Optional[Path] = None, ver: str = "") -> Path:
    """1200×630 預覽圖：照片完整放中間，兩旁用自己模糊放大填滿，直式照片的臉才不會被切掉。
    `src`：用哪一張（調色、修容後的預覽）；沒給用原圖的 2048 預覽。`ver`：那一張的版本（換了就是新檔）"""
    dst = og_path(photo_id, ver)
    if dst.exists():
        return dst
    if src is None:
        src = derived_path(photo_id, "p")
        if not src.exists():
            make_derivatives(original_path(photo_id), photo_id)
    with Image.open(src) as im:
        im = im.convert("RGB")
        canvas = ImageOps.fit(im, OG_SIZE).filter(ImageFilter.GaussianBlur(28))
        canvas = ImageEnhance.Brightness(canvas).enhance(0.55)
        fg = ImageOps.contain(im, OG_SIZE, Image.LANCZOS)
        canvas.paste(fg, ((OG_SIZE[0] - fg.width) // 2, (OG_SIZE[1] - fg.height) // 2))
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    canvas.save(tmp, "JPEG", quality=85, optimize=True, progressive=True)
    os.replace(tmp, dst)
    return dst


def exif_info(path: Path) -> dict:
    """拍攝時間與機身序號（有就讀，沒有就算了）。"""
    out = {}
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            ifd = ex.get_ifd(0x8769)
            dt = ifd.get(36867) or ex.get(36867) or ex.get(306)
            if dt and len(str(dt)) >= 19:
                s = str(dt)
                out["taken_at"] = f"{s[0:4]}-{s[5:7]}-{s[8:10]}T{s[11:19]}"
            serial = ifd.get(42033)
            if serial:
                out["camera"] = str(serial).strip()[:60]
    except Exception:
        pass
    return out


def check_raw(path: Path, name: str):
    """看檔頭：TIFF（ARW / NEF / DNG / CR2 / PEF / ORF / RW2 / 3FR）、CR3（ISO BMFF）、RAF。"""
    ext = Path(name).suffix.lower()
    with open(path, "rb") as f:
        head = f.read(16)
    ok = (head[:4] in (b"II*\x00", b"MM\x00*", b"IIRO", b"IIRS", b"IIU\x00")
          or (ext == ".cr3" and head[4:12] == b"ftypcrx ")
          or (ext == ".raf" and head.startswith(b"FUJIFILM")))
    if not ok:
        raise ValueError(f"{ext} 檔頭不符")


# ---------- 身分 ----------

_auth_fails: dict = {}


def _ip(text: str):
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def client_ip(request: Request) -> str:
    """真正的來源。經過反向代理時連線對象都是代理，要看它加的 X-Forwarded-For。
    只取最右邊那個：那是代理自己加的，左邊的都可能是對方偽造的。"""
    peer = request.client.host if request.client else ""
    ip = _ip(peer)
    if ip is None or not any(ip in n for n in TRUSTED_PROXIES):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1]
    real = _ip(forwarded)
    return str(real) if real else peer


def _bearer(authorization: Optional[str]) -> str:
    return (authorization or "").removeprefix("Bearer ").strip()


def require_device(request: Request, authorization: Optional[str]) -> str:
    """裝置 token → 裝置名稱。所有手機端操作都要過這裡。"""
    if DEVICE_NETS is not None:
        ip = _ip(client_ip(request))
        if ip is None:
            raise HTTPException(403, "無法辨識來源 IP")
        if not any(ip in n for n in DEVICE_NETS):
            raise HTTPException(403, f"來源 {ip} 不在允許的網段")
    if not DEVICE_TOKENS:
        raise HTTPException(500, "伺服器未設定 CULLDROP_DEVICE_TOKENS")
    ip = client_ip(request)
    # 先比 token：正確的永遠放行。先看封鎖的話，別人連錯幾次就能把手機一起鎖在外面
    given = _bearer(authorization).encode()
    for tok, name in DEVICE_TOKENS.items():
        if hmac.compare_digest(given, tok.encode()):
            _auth_fails.pop(ip, None)
            return name
    rec = _auth_fails.get(ip)
    if rec and rec[0] >= AUTH_FAILS and time.time() - rec[1] < AUTH_BAN_SEC:
        raise HTTPException(429, "token 錯太多次，暫時封鎖", headers={"Retry-After": str(AUTH_BAN_SEC)})
    rec = _auth_fails.setdefault(ip, [0, 0.0])
    if time.time() - rec[1] > AUTH_BAN_SEC:
        rec[0] = 0
    rec[0] += 1
    rec[1] = time.time()
    if len(_auth_fails) > 10000:
        _auth_fails.clear()
    raise HTTPException(401, "裝置 token 錯誤")


# ---------- 共用查詢 / JSON ----------

def share_url(key: str) -> str:
    return f"{PUBLIC_URL}/a/{key}" if PUBLIC_URL else f"/a/{key}"


def album_by_slug(con, slug: str):
    row = con.execute("SELECT * FROM albums WHERE slug=?", (slug,)).fetchone()
    if not row:
        raise HTTPException(404, "沒有這本相簿")
    return row


def share_view(con, key: str):
    """分享碼 → (相簿, 看得到的 photo_id, 標題)。個人連結只看得到自己的照片；整本的 photo_ids 是 None。"""
    a = con.execute("SELECT * FROM albums WHERE share_key=?", (key,)).fetchone()
    if a:
        return a, None, a["title"]
    p = con.execute("SELECT * FROM album_people WHERE share_key=?", (key,)).fetchone()
    if not p:
        raise HTTPException(404, "沒有這本相簿")
    a = con.execute("SELECT * FROM albums WHERE id=?", (p["album_id"],)).fetchone()
    ids = {r["photo_id"] for r in con.execute("SELECT photo_id FROM album_people_photos WHERE person_pk=?", (p["id"],))}
    return a, ids, f"{a['title']} · {p['name']}"


def cover_photo(con, album_id: int, visible) -> Optional[str]:
    """這個連結的預覽圖用哪張：看得到的照片裡星等最高的；沒有 ★4 以上就不放。"""
    rows = con.execute("SELECT photo_id FROM photos WHERE album_id=? AND stars>=? ORDER BY stars DESC, taken_at IS NULL, taken_at, filename",
                       (album_id, OG_MIN_STARS)).fetchall()
    return next((r["photo_id"] for r in rows if visible is None or r["photo_id"] in visible), None)


def og_version(con, album_id: int, photo_id: str) -> str:
    """連結預覽圖用哪一版（和返圖頁格子顯示的同一張）：app 傳上來的調色預覽 l → 伺服器的調色版 r → 修容版 t → 原圖 o。
    只看檔案在不在、不做圖（開相簿頁時算，要快）。回傳像「l<look>」的版本代號"""
    info = render_infos(con, album_id).get(photo_id)
    if info:
        if look_path(album_id, photo_id, info["look"], "p").exists():
            return "l" + info["look"]
        if render_state(album_id, photo_id, info["look"])[0] == "done":
            return "r" + info["look"]
    rheads = retouch_active(con, album_id)
    if photo_id in rheads:
        return "t" + rheads[photo_id]
    return "o"


def og_source(con, album_id: int, photo_id: str, ver: str) -> Optional[Path]:
    """版本代號 → 那一張的 2048 預覽（原圖回 None：用原圖的）"""
    kind, rest = ver[:1], ver[1:]
    if kind == "l":
        return look_path(album_id, photo_id, rest, "p")
    if kind == "r":
        return render_path(album_id, photo_id, rest, "p")
    if kind == "t":
        rheads = retouch_active(con, album_id, with_state=True)
        if photo_id in rheads and rheads[photo_id][0] == rest:
            return retouch_files(album_id, photo_id, rest, rheads[photo_id][1])["p"]
    return None


def og_ver_tag(ver: str) -> str:
    """網址上的版本（短）：原圖不帶，舊連結的網址不變"""
    return "" if ver == "o" else hashlib.sha256(ver.encode()).hexdigest()[:10]


def og_tags(key: str, title: str, description: str, cover: Optional[str], lang: str, ver: str = "") -> str:
    """通訊軟體抓預覽用；網址要完整，沒設 CULLDROP_PUBLIC_URL 就只有文字。"""
    if not PUBLIC_URL:
        return ""
    tags = [("og:type", "website"), ("og:site_name", site_name(lang)), ("og:url", f"{PUBLIC_URL}/a/{key}")]
    if cover:
        # 網址帶封面 id 和版本：換封面、調色或修容改了就是新網址，通訊軟體才會重抓
        tags += [("og:image", f"{PUBLIC_URL}/og/{key}/{cover[:20]}{'-' + ver if ver else ''}.jpg"), ("og:image:type", "image/jpeg"),
                 ("og:image:width", str(OG_SIZE[0])), ("og:image:height", str(OG_SIZE[1]))]
    out = [f'<meta property="{k}" content="{html.escape(v)}">' for k, v in tags]
    if cover:
        out.append('<meta name="twitter:card" content="summary_large_image">')
    return "\n".join(out)


def ensure_album(con, slug: str, title: Optional[str] = None, shoot_date: Optional[str] = None):
    row = con.execute("SELECT * FROM albums WHERE slug=?", (slug,)).fetchone()
    now = time.time()
    if not row:
        con.execute("INSERT INTO albums (slug, title, shoot_date, share_key, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                    (slug, title or slug, shoot_date, new_key(), now, now))
    else:
        # 標題明確給了才改；拍攝日只在相簿還沒有時補上（上傳時從 EXIF 猜的日期不該蓋掉使用者設的）
        if (title and title != row["title"]) or (shoot_date and not row["shoot_date"]):
            con.execute("UPDATE albums SET title=COALESCE(?, title), shoot_date=COALESCE(shoot_date, ?) WHERE id=?",
                        (title, shoot_date, row["id"]))
    return con.execute("SELECT * FROM albums WHERE slug=?", (slug,)).fetchone()


ORDER = "ORDER BY stars IS NULL, stars DESC, taken_at IS NULL, taken_at, filename"


def star_counts(con, album_id: int) -> dict:
    out = {str(s): 0 for s in range(1, 6)}
    out["unrated"] = 0
    for r in con.execute("SELECT stars, COUNT(*) AS n FROM photos WHERE album_id=? GROUP BY stars", (album_id,)):
        key = str(r["stars"]) if r["stars"] in (1, 2, 3, 4, 5) else "unrated"
        out[key] += r["n"]
    return out


def album_json(con, a) -> dict:
    n = con.execute("SELECT COUNT(*) FROM photos WHERE album_id=?", (a["id"],)).fetchone()[0]
    return {"slug": a["slug"], "title": a["title"], "shoot_date": a["shoot_date"], "notes": a["notes"],
            "share_key": a["share_key"], "share_url": share_url(a["share_key"]),
            "created_at": a["created_at"], "updated_at": a["updated_at"], "photos": n, "stars": star_counts(con, a["id"])}


def photo_json(r) -> dict:
    return {"id": r["photo_id"], "sha": r["photo_id"], "name": r["filename"], "stars": r["stars"],
            "aesthetic": r["aesthetic"], "tags": json.loads(r["tags"] or "[]"), "taken_at": r["taken_at"],
            "w": r["width"], "h": r["height"], "bytes": r["bytes"],
            "raw_name": r["raw_name"] if r["raw_sha"] else None, "raw_bytes": r["raw_bytes"] if r["raw_sha"] else None,
            "camera": r["camera"], "creator": r["creator"], "source": r["source"], "status": "done",
            "uploaded_at": r["uploaded_at"]}


def camera_names(con) -> dict:
    return {r["key"]: {"name": r["name"], "creator": r["creator"]} for r in con.execute("SELECT * FROM cameras")}


# ---------- NAS 備份 ----------
# 伺服器的檔案用 SHA 命名，NAS 上要看得懂：<NAS>/<相簿>/<原檔名>。JPG 寫進星等標籤，RAW 用 .xmp 附檔。
# 刪照片不動 NAS（NAS 是備份，誤刪救得回來）。

def nas_ready() -> bool:
    try:
        return NAS_DIR is not None and (NAS_DIR / NAS_MARKER).is_file()
    except OSError:
        return False


def nas_enqueue(con, sha: str, album: str, kind: str, filename: str):
    if NAS_DIR is None:
        return
    con.execute("""INSERT INTO nas_files (sha, album, kind, filename) VALUES (?,?,?,?)
                   ON CONFLICT(sha, album, kind) DO UPDATE SET meta_dirty=meta_dirty+1, next_at=0""",
                (sha, album, kind, filename))


def nas_touch(con, *shas):
    """星等 / 標籤 / 配對變了：重寫 NAS 上的 metadata。"""
    if NAS_DIR is None:
        return
    for sha in filter(None, shas):
        con.execute("UPDATE nas_files SET meta_dirty=meta_dirty+1, next_at=0 WHERE sha=?", (sha,))


def backup_state(con, sha: str) -> str:
    """none = 沒設 NAS，手機傳完就能刪；pending = 要等；done = NAS 已有。"""
    if NAS_DIR is None:
        return "none"
    row = con.execute("SELECT 1 FROM nas_files WHERE sha=? AND done_at IS NOT NULL LIMIT 1", (sha,)).fetchone()
    return "done" if row else "pending"


def nas_backfill():
    """NAS 是後來才設的：之前收的照片也要備份。"""
    with db() as con:
        for r in con.execute("SELECT p.photo_id, p.filename, p.raw_sha, p.raw_name, a.slug FROM photos p JOIN albums a ON a.id=p.album_id").fetchall():
            con.execute("INSERT OR IGNORE INTO nas_files (sha, album, kind, filename) VALUES (?,?,'jpeg',?)", (r["photo_id"], r["slug"], r["filename"]))
            if r["raw_sha"]:
                con.execute("INSERT OR IGNORE INTO nas_files (sha, album, kind, filename) VALUES (?,?,'raw',?)", (r["raw_sha"], r["slug"], r["raw_name"]))
        for r in con.execute("SELECT sha256, album, filename FROM raw_pending").fetchall():
            con.execute("INSERT OR IGNORE INTO nas_files (sha, album, kind, filename) VALUES (?,?,'raw',?)", (r["sha256"], r["album"], r["filename"]))


def _nas_dest(con, row) -> str:
    folder = row["album"].strip(".") or "album"     # slug 可以是 ..，不能當路徑
    name = safe_filename(row["filename"])
    rel = f"{folder}/{name}"
    taken = con.execute("SELECT 1 FROM nas_files WHERE path=? LIMIT 1", (rel,)).fetchone()
    if taken or (NAS_DIR / rel).exists():
        rel = f"{folder}/{Path(name).stem}_{row['sha'][:8]}{Path(name).suffix}"
    return rel


def _nas_copy(src: Path, dest: Path):
    """先寫 .part、讀回來比對 SHA 才換名：網路斷在一半不會留下壞檔。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, part)
    if sha256_path(part) != sha256_path(src):
        _unlink(part)
        raise OSError(f"{dest.name} 寫到 NAS 後內容不符")
    os.replace(part, dest)


def _exiftool(target: Path, stars, tags: list) -> Optional[str]:
    """寫星等標籤。失敗回傳原因、不丟例外：檔案到 NAS 比標籤重要，寫不進去也要算備份完成。"""
    if not shutil.which("exiftool"):
        return "沒有 exiftool，星等標籤沒寫進檔案"
    if target.suffix == ".xmp" and not stars and not tags:
        return None
    args = ["exiftool", "-q", "-q", "-overwrite_original", "-charset", "iptc=UTF8", "-codedcharacterset=utf8"]
    if stars:
        args.append(f"-XMP:Rating={stars}")
    if target.suffix != ".xmp":
        args += [f"-IPTC:Keywords={t}" for t in tags] or ["-IPTC:Keywords="]
    args += [f"-XMP:Subject={t}" for t in tags] or ["-XMP:Subject="]
    try:
        subprocess.run(args + [str(target)], check=True, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError) as e:
        return f"{target.name} 寫星等標籤失敗：{e}"
    return None


def nas_export(row) -> Optional[str]:
    """備份一個檔案；回傳不影響備份的警告。"""
    sha, kind = row["sha"], row["kind"]
    src = original_path(sha) if kind == "jpeg" else raw_path(sha, row["filename"])
    with db() as con:
        if not src.exists():     # 還沒備份就被刪掉了
            con.execute("DELETE FROM nas_files WHERE sha=? AND album=? AND kind=?", (sha, row["album"], kind))
            return None
        rel = row["path"]
        if not rel:
            rel = _nas_dest(con, row)
            con.execute("UPDATE nas_files SET path=? WHERE sha=? AND album=? AND kind=?", (rel, sha, row["album"], kind))
        col = "photo_id" if kind == "jpeg" else "raw_sha"
        meta = con.execute(f"SELECT p.stars, p.tags FROM photos p JOIN albums a ON a.id=p.album_id WHERE p.{col}=? AND a.slug=?", (sha, row["album"])).fetchone()
    dest = NAS_DIR / rel
    stars, tags = (meta["stars"], json.loads(meta["tags"] or "[]")) if meta else (None, [])
    tmp = DATA_DIR / "tmp" / f"nas_{sha}_{kind}"
    if kind == "jpeg":
        work = tmp.with_suffix(".jpg")
        try:
            shutil.copyfile(src, work)
            warning = _exiftool(work, stars, tags)
            _nas_copy(src if warning else work, dest)
        finally:
            _unlink(work)
        return warning
    if not row["done_at"]:
        _nas_copy(src, dest)
    if not meta:
        return None
    side = tmp.with_suffix(".xmp")
    _unlink(side)
    try:
        warning = _exiftool(side, stars, tags)
        if side.exists():
            _nas_copy(side, dest.with_suffix(".xmp"))
    finally:
        _unlink(side)
    return warning


def nas_tick() -> bool:
    """做一件工作；回傳有沒有事做。"""
    if not nas_ready():
        return False
    now = time.time()
    with db() as con:
        row = con.execute("""SELECT rowid, * FROM nas_files WHERE (done_at IS NULL OR meta_dirty>0) AND next_at<=?
                             ORDER BY done_at IS NOT NULL, rowid LIMIT 1""", (now,)).fetchone()
    if not row:
        return False
    key = (row["sha"], row["album"], row["kind"])
    try:
        warning = nas_export(row)
    except Exception as e:
        delay = min(NAS_MAX_BACKOFF, 30 * 2 ** min(row["attempts"], 7))
        with db() as con:
            con.execute("UPDATE nas_files SET attempts=attempts+1, next_at=?, error=? WHERE sha=? AND album=? AND kind=?",
                        (time.time() + delay, str(e)[:300], *key))
        return True
    with db() as con:
        # 減掉這次讀到的數：做的時候又改星的話還會再寫一次
        con.execute("""UPDATE nas_files SET done_at=COALESCE(done_at, ?), meta_dirty=MAX(0, meta_dirty-?), attempts=0, error=?
                       WHERE sha=? AND album=? AND kind=?""", (time.time(), row["meta_dirty"], warning, *key))
    return True


def nas_worker():
    # uvicorn 開多個 worker 時只讓一個做
    lock = open(DATA_DIR / "nas.lock", "w")
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            time.sleep(30)
    nas_backfill()
    while True:
        try:
            if not nas_tick():
                time.sleep(NAS_POLL_SEC)
        except Exception:
            time.sleep(NAS_POLL_SEC)


def nas_summary(con) -> dict:
    if NAS_DIR is None:
        return {"enabled": False}
    r = con.execute("SELECT COUNT(*) AS n, COUNT(error) AS failed FROM nas_files WHERE done_at IS NULL").fetchone()   # 已完成的 error 只是警告
    err = con.execute("SELECT error FROM nas_files WHERE error IS NOT NULL ORDER BY rowid DESC LIMIT 1").fetchone()
    return {"enabled": True, "available": nas_ready(), "pending": r["n"], "failed": r["failed"], "last_error": err["error"] if err else None}


# ---------- App ----------

@asynccontextmanager
async def lifespan(_app):
    if NAS_DIR is not None:
        threading.Thread(target=nas_worker, daemon=True, name="nas").start()
    if RENDER_BACKFILL > 0:
        threading.Thread(target=backfill_worker, daemon=True, name="render-backfill").start()
    yield


app = FastAPI(title="Culldrop Server", docs_url=None, redoc_url=None, lifespan=lifespan)


class TokenFirstRoute(APIRoute):
    """要 token 的端點（參數裡有 authorization 的）先驗 token，才輪到 FastAPI 檢查 body／query 的格式。
    不然沒帶 token 又沒帶內容會先回 422，等於告訴沒登入的人這個端點要哪些欄位。"""

    def get_route_handler(self):
        handler = super().get_route_handler()
        if "authorization" not in inspect.signature(self.endpoint).parameters:
            return handler

        async def token_first(request: Request):
            require_device(request, request.headers.get("authorization"))
            return await handler(request)

        return token_first


app.router.route_class = TokenFirstRoute


def request_lang(request: Request) -> str:
    return i18n.pick(request.headers.get("accept-language"), request.query_params.get("lang"))


def site_name(lang: str) -> str:
    return SITE_NAME or i18n.SITE_NAMES[lang]


@app.exception_handler(StarletteHTTPException)
async def localized_error(request: Request, exc: StarletteHTTPException):
    """訊息在這裡統一翻譯。手機要判斷錯誤種類看 code，不要比對文字。"""
    body = {"detail": i18n.tr(exc.detail, request_lang(request))}
    code = i18n.code_for(exc.detail)
    if code:
        body["code"] = code
    return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    return {"ok": True, "free_gb": round(shutil.disk_usage(DATA_DIR).free / 1e9, 1)}


# ---------- 上傳（可續傳；與 Culldrop app 的 UploadService 對應）----------

def _h(headers, name: str) -> str:
    """同時接受 X-SnapPipe-* 與 X-Culldrop-*。
    HTTP header 以 latin-1 解碼，手機送的 UTF-8（中文標籤、署名）會變亂碼：能還原成 UTF-8 就還原。"""
    # iOS 的 URLSession 送 header 遇到非 Latin-1 的字會從那裡截斷（「2026_11_15_殘星會」只剩「2026_11_15_」），
    # 所以 app 另外送百分比編碼的一份；有就用這份
    enc = headers.get(f"x-culldrop-{name}-encoded")
    if enc:
        try:
            return unquote(enc.strip(), encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            pass
    v = (headers.get(f"x-snappipe-{name}") or headers.get(f"x-culldrop-{name}") or "").strip()
    try:
        return v.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return v


FILENAME_STEM = 190        # 主檔名最長幾個字


def safe_filename(name: str) -> str:
    """去掉路徑，太長就截短。截短的是主檔名、副檔名留著：檔名只是標籤，不該因為它太長就不收這張照片
    （連副檔名一起截掉會變成「只收 JPG 與 RAW」，app 收到就不再重試）。
    同一張的 JPG 和 RAW 主檔名一樣，截在同一個長度才配得起來"""
    name = os.path.basename(name.replace("\\", "/")).strip()
    stem, dot, ext = name.rpartition(".")
    if stem and len(stem) > FILENAME_STEM and len(ext) <= 9:
        return stem[:FILENAME_STEM].rstrip() + dot + ext
    return name[:200]


def file_kind(name: str) -> Optional[str]:
    ext = Path(name).suffix.lower()
    if ext in JPG_EXT:
        return "jpeg"
    if ext in RAW_EXT:
        return "raw"
    return None


def _offset_headers(row) -> dict:
    return {"Upload-Offset": str(row["received"]), "Upload-Length": str(row["total"]),
            "Upload-Complete": "1" if row["finished_at"] else "0"}


def cleanup_stale_uploads(con):
    cutoff = time.time() - UPLOAD_STALE_SEC
    for r in con.execute("SELECT id FROM uploads WHERE finished_at IS NULL AND updated_at < ?", (cutoff,)).fetchall():
        _unlink(upload_tmp(r["id"]))
        con.execute("DELETE FROM uploads WHERE id=?", (r["id"],))
    for p in (DATA_DIR / "tmp" / "uploads").glob("*.lock"):      # 正常會自己刪掉，留下來的是程序當掉時的
        try:
            if p.stat().st_mtime < cutoff:
                _unlink(p)
        except OSError:
            pass


# 同一個 upload id 同時只能有一個請求在寫。手機斷線重送時，舊的請求可能還沒結束、新的就到了；
# 兩個一起往同一個 .part 接，內容會變成兩份疊在一起，先收完的那個還會把檔案搬走，另一個就撲空。
# 用檔案鎖（跨 uvicorn worker 也有效），後到的等前一個做完再看要從哪裡接。
UPLOAD_LOCK_WAIT = 20      # 後到的最多等幾秒，等不到就回 409 和目前收到的位置（要比 app 的逾時 120 秒短很多）
UPLOAD_IDLE_YIELD = 5      # 正在收的這個請求幾秒沒收到資料、又有人在等，就讓給後到的（換網路時舊連線不會馬上斷）


def upload_lock_path(upload_id: str) -> Path:
    return DATA_DIR / "tmp" / "uploads" / f"{upload_id}.lock"


def upload_have(upload_id: str) -> int:
    try:
        return upload_tmp(upload_id).stat().st_size
    except FileNotFoundError:
        return 0


@asynccontextmanager
async def _upload_turn(upload_id: str):
    """輪到這個請求寫 <id>.part 時給 True；等太久給 False。等的時候會更新鎖檔的時間，讓正在寫的那個知道有人在等"""
    path = upload_lock_path(upload_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + UPLOAD_LOCK_WAIT
    f = None
    try:
        while True:
            f = f or open(path, "a")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if time.monotonic() > deadline:
                    yield False
                    return
                try:
                    os.utime(path)
                except OSError:
                    pass
                await asyncio.sleep(0.05)
                continue
            try:
                if os.path.samestat(os.fstat(f.fileno()), os.stat(path)):
                    break
            except FileNotFoundError:
                pass
            f.close()        # 前一個做完把鎖檔刪了，手上這個是舊的：重開
            f = None
        try:
            yield True
        finally:
            _unlink(path)    # 還拿著鎖的時候刪，等的人會發現檔案換了
    finally:
        if f:
            f.close()


def _upload_conflict(request: Request, offset: int):
    """409：app 會照 Upload-Offset 接著傳（沒有這個標頭會被當成 0）"""
    return JSONResponse({"detail": i18n.tr("請從 Upload-Offset 繼續", request_lang(request)), "offset": offset}, status_code=409,
                        headers={"Upload-Offset": str(offset)})


async def _receive_body(request: Request, f, want: int, lock: Path) -> tuple:
    """把內容接到 f 後面，最多 want bytes。回傳 (收到幾 bytes, 怎麼結束的)：
    "end" 內容收完了、"gone" 對方斷線、"yield" 太久沒資料而且有另一個請求在等"""
    got, last = 0, time.time()
    task = None
    try:
        while got < want:
            task = task or asyncio.ensure_future(request.receive())
            done, _ = await asyncio.wait({task}, timeout=1)
            if not done:
                try:
                    waiting = time.time() - lock.stat().st_mtime < 2
                except OSError:
                    waiting = False
                if waiting and time.time() - last > UPLOAD_IDLE_YIELD:
                    return got, "yield"
                continue
            message, task, last = task.result(), None, time.time()
            if message["type"] == "http.disconnect":
                return got, "gone"
            chunk = message.get("body", b"")[: want - got]
            f.write(chunk)
            got += len(chunk)
            if not message.get("more_body", False):
                break
        return got, "end"
    finally:
        if task:
            task.cancel()


@app.api_route("/api/uploads/{upload_id}", methods=["HEAD"])
def upload_status(upload_id: str, request: Request, authorization: Optional[str] = Header(None)):
    device = require_device(request, authorization)
    with db() as con:
        row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
    if not row or row["device"] != device:
        return Response(status_code=404)
    headers = _offset_headers(row)
    if not row["finished_at"]:       # 傳到一半：資料庫裡的數字是上一段收完時記的，磁碟上的檔案大小才是現在收到哪
        headers["Upload-Offset"] = str(min(upload_have(upload_id), row["total"]))
    return Response(status_code=200, headers=headers)


def _parse_range(h: str, total_hint: Optional[int]):
    m = re.match(r"^bytes (\d+)-(\d+)/(\d+)$", h or "")
    if not m:
        raise HTTPException(400, "Content-Range 格式要是 bytes S-E/T")
    start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if end < start or end >= total or total <= 0:
        raise HTTPException(400, "Content-Range 範圍不合理")
    return start, end, total


@app.put("/api/uploads/{upload_id}")
async def upload_chunk(upload_id: str, request: Request, authorization: Optional[str] = Header(None),
                       content_range: Optional[str] = Header(None)):
    device = require_device(request, authorization)
    if not UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(400, "upload id 格式錯誤")
    start, end, total = _parse_range(content_range, None)
    async with _upload_turn(upload_id) as mine:
        if mine:
            return await _upload_locked(upload_id, request, device, start, end, total)
    # 前一個請求還在收：告訴手機現在收到哪。最多回到倒數第二個 byte，回到底會被 app 當成要從頭重傳
    return _upload_conflict(request, min(upload_have(upload_id), total - 1))


async def _upload_locked(upload_id: str, request: Request, device: str, start: int, end: int, total: int):
    """收一段。呼叫的人要先拿到這個 upload id 的鎖"""
    h = request.headers
    with db() as con:
        row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
        if row and row["device"] != device:
            raise HTTPException(403, "這個上傳屬於別的裝置")
        if not row:
            album = _h(h, "album")
            filename = safe_filename(_h(h, "filename"))
            if not SLUG_RE.match(album):
                raise HTTPException(400, "第一段要帶 X-SnapPipe-Album（相簿名稱：文字、數字、. _ -）")
            if not filename:
                raise HTTPException(400, "第一段要帶 X-SnapPipe-Filename")
            kind = file_kind(filename)
            if not kind:
                raise HTTPException(415, f"只收 JPG 與 RAW（{', '.join(sorted(RAW_EXT))}）")
            if start != 0:
                raise HTTPException(409, "沒看過這個上傳，請從 0 開始", headers={"Upload-Offset": "0"})
            if shutil.disk_usage(DATA_DIR).free - total < MIN_FREE:
                raise HTTPException(507, "伺服器磁碟空間不足", headers={"Retry-After": "300"})
            cleanup_stale_uploads(con)
            inflight = con.execute("SELECT COUNT(*) FROM uploads WHERE device=? AND finished_at IS NULL", (device,)).fetchone()[0]
            if inflight >= MAX_INFLIGHT:
                raise HTTPException(429, f"同時進行中的上傳太多（{inflight}），先把手上的傳完", headers={"Retry-After": "10"})
            stars = _h(h, "stars")
            stars_v = int(stars) if stars.isdigit() and 1 <= int(stars) <= 5 else None
            tags = _h(h, "tags")
            try:
                tags_v = json.dumps([str(t)[:80] for t in json.loads(tags)][:40], ensure_ascii=False) if tags else None
            except ValueError:
                tags_v = None
            now = time.time()
            con.execute("""INSERT INTO uploads (id, device, album, filename, kind, total, received, camera, taken_at, stars, tags,
                                                creator, source, started_at, updated_at)
                           VALUES (?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                        (upload_id, device, album, filename, kind, total, _h(h, "camera")[:60] or None,
                         _h(h, "taken-at")[:19] or None, stars_v, tags_v, _h(h, "creator")[:80] or None,
                         (_h(h, "source") or "culldrop")[:20], now, now))
            row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
        if row["finished_at"]:
            a = con.execute("SELECT share_key FROM albums WHERE slug=?", (row["album"],)).fetchone()
            return {"complete": True, "photo_id": row["photo_id"], "duplicate": True, "album": row["album"],
                    "share_url": share_url(a["share_key"]) if a else None, "backup": backup_state(con, row["photo_id"])}
    if total != row["total"]:
        raise HTTPException(400, "檔案大小和一開始的不一樣")
    tmp = upload_tmp(upload_id)
    have = upload_have(upload_id)
    if have > total:       # 比整個檔案還大：舊版兩個請求一起寫留下來的，內容不能用，從頭收
        _unlink(tmp)
        have = 0
    if have != row["received"]:
        with db() as con:
            con.execute("UPDATE uploads SET received=? WHERE id=?", (have, upload_id))
    if have == total:      # 上次收齊了，但還沒登記進相簿程序就停了：不用再收，直接完成
        return finalize_upload(row, tmp)
    if start != have:
        return _upload_conflict(request, have)
    want = end - start + 1
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "ab", buffering=0) as f:      # 不留在緩衝區：HEAD 看檔案大小就知道收到哪
        got, ending = await _receive_body(request, f, want, upload_lock_path(upload_id))
        os.fsync(f.fileno())
    if got != want and ending == "end":
        # 連線好好的，內容卻比宣告的短：這一段的內容不可信，退回去重收。斷線的不一樣，收到的都是對的，留著接下去
        with open(tmp, "r+b") as f:
            f.truncate(have)
        raise HTTPException(400, f"這一段只收到 {got}/{want} bytes", headers={"Upload-Offset": str(have)})
    received = have + got
    with db() as con:
        con.execute("UPDATE uploads SET received=?, updated_at=? WHERE id=?", (received, time.time(), upload_id))
        row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
    if not row:            # 收到一半，這本相簿被刪了
        _unlink(tmp)
        raise HTTPException(409, "沒看過這個上傳，請從 0 開始", headers={"Upload-Offset": "0"})
    if got != want:        # 斷線（回應沒有人收得到），或讓給後到的請求
        return _upload_conflict(request, received)
    if received < total:
        return JSONResponse({"complete": False, "offset": received}, headers=_offset_headers(row))
    return finalize_upload(row, tmp)


def _reject(row, tmp: Path, status: int, msg: str):
    _unlink(tmp)
    with db() as con:
        con.execute("DELETE FROM uploads WHERE id=?", (row["id"],))
    raise HTTPException(status, msg)


def _ts(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def stem_of(name: str) -> str:
    return Path(name).stem.lower()


def finalize_upload(row, tmp: Path) -> dict:
    if row["kind"] == "raw":
        try:
            check_raw(tmp, row["filename"])
        except Exception as e:
            _reject(row, tmp, 415, f"不是可接受的 RAW（{e}）")
        return finalize_raw(row, tmp)
    try:
        with Image.open(tmp) as im:
            if im.format not in ("JPEG", "MPO"):
                raise ValueError(im.format)
            im.verify()
    except Exception as e:
        # 只把認得的格式名（PNG、HEIF…）回給對方；PIL 的例外文字會帶伺服器上的暫存檔路徑，不能外露
        fmt = str(e) if isinstance(e, ValueError) and re.fullmatch(r"[A-Z0-9]{2,12}", str(e)) else None
        print(f"upload {row['id']}: not a JPEG: {e}", flush=True)
        _reject(row, tmp, 415, f"只接受 JPEG（{fmt}）" if fmt else "只接受 JPEG")

    sha = sha256_path(tmp)
    size = tmp.stat().st_size
    info = exif_info(tmp)
    taken_at = info.get("taken_at") or row["taken_at"]
    camera = row["camera"] or info.get("camera")
    dest = original_path(sha)
    store(tmp, dest)
    try:
        w, h = make_derivatives(dest, sha)
    except Exception as e:
        # 檔頭對、內容不完整（例如截斷）的 JPG 會過 verify()，到這裡才解不開。
        # 跟 415 一樣把這次上傳忘掉：不留孤兒檔、不佔同時上傳名額、同 id 可從 0 重傳。
        # 只在沒有任何照片用到這個 sha 時才刪原檔和衍生檔。
        with db() as con:
            in_use = con.execute("SELECT 1 FROM photos WHERE photo_id=? LIMIT 1", (sha,)).fetchone()
        if not in_use:
            for kind in ("s", "t", "p"):
                _unlink(derived_path(sha, kind))
            for og in og_path(sha).parent.glob(f"{sha}_og*.jpg"):     # 連結預覽圖（每個版本一張）
                _unlink(og)
            _unlink(dest)
        print(f"upload {row['id']}: can't decode: {e}", flush=True)    # 細節只留在伺服器的 log，不回給對方
        _reject(row, tmp, 400, "無法讀取圖片，檔案可能不完整")

    now = time.time()
    with db() as con:
        album = ensure_album(con, row["album"], shoot_date=(taken_at or "")[:10] or None)
        existing = con.execute("SELECT id FROM photos WHERE album_id=? AND photo_id=?", (album["id"], sha)).fetchone()
        if existing:
            duplicate = True
            photo_pk = existing["id"]
            # 重傳時手機可能帶了新的星等 / 標籤：更新
            if row["stars"] is not None or row["tags"]:
                con.execute("UPDATE photos SET stars=COALESCE(?, stars), tags=COALESCE(?, tags), updated_at=? WHERE id=?",
                            (row["stars"], row["tags"], now, photo_pk))
                nas_touch(con, sha)
        else:
            duplicate = False
            cur = con.execute(
                """INSERT INTO photos (album_id, photo_id, filename, stars, tags, taken_at, width, height, bytes,
                                       camera, creator, source, device, uploaded_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (album["id"], sha, row["filename"], row["stars"], row["tags"] or "[]", taken_at, w, h, size,
                 camera, row["creator"], row["source"] or "culldrop", row["device"], now, now))
            photo_pk = cur.lastrowid
            attach_pending_raw(con, photo_pk, row["device"], row["album"], row["filename"], taken_at)
            con.execute("UPDATE albums SET updated_at=? WHERE id=?", (now, album["id"]))
        con.execute("UPDATE uploads SET received=total, finished_at=?, photo_id=?, taken_at=?, camera=? WHERE id=?",
                    (now, sha, taken_at, camera, row["id"]))
        nas_enqueue(con, sha, row["album"], "jpeg", row["filename"])
        share_key = album["share_key"]
        backup = backup_state(con, sha)
    return {"complete": True, "photo_id": sha, "duplicate": duplicate, "album": row["album"], "share_url": share_url(share_key), "backup": backup}


def find_jpg_for_raw(con, device: str, album: str, filename: str, taken_at: Optional[str]):
    """同裝置、同相簿：同檔名 stem → 拍攝時間 ±2 秒內最近的 → 最近 2 分鐘內還沒 RAW 的。"""
    stem = stem_of(filename)
    a = con.execute("SELECT id FROM albums WHERE slug=?", (album,)).fetchone()
    if not a:
        return None
    cands = con.execute("SELECT * FROM photos WHERE album_id=? AND device=? AND raw_sha IS NULL", (a["id"], device)).fetchall()
    for c in cands:
        if stem_of(c["filename"]) == stem:
            return c
    t = _ts(taken_at)
    if t is not None:
        best = None
        for c in cands:
            ct = _ts(c["taken_at"])
            if ct is not None and abs(ct - t) <= PAIR_TOLERANCE and (best is None or abs(ct - t) < best[0]):
                best = (abs(ct - t), c)
        if best:
            return best[1]
    return None


def attach_raw(con, photo_pk: int, sha: str, name: str, size: int):
    con.execute("UPDATE photos SET raw_sha=?, raw_name=?, raw_bytes=?, updated_at=? WHERE id=?",
                (sha, name, size, time.time(), photo_pk))
    nas_touch(con, sha)


def attach_pending_raw(con, photo_pk: int, device: str, album: str, jpg_name: str, taken_at: Optional[str]):
    stem = stem_of(jpg_name)
    rows = con.execute("SELECT * FROM raw_pending WHERE device=? AND album=?", (device, album)).fetchall()
    match = next((r for r in rows if r["stem"] == stem), None)
    if not match:
        t = _ts(taken_at)
        if t is not None:
            for r in rows:
                rt = _ts(r["taken_at"])
                if rt is not None and abs(rt - t) <= PAIR_TOLERANCE:
                    match = r
                    break
    if match:
        attach_raw(con, photo_pk, match["sha256"], match["filename"], match["bytes"])
        con.execute("DELETE FROM raw_pending WHERE id=?", (match["id"],))


def finalize_raw(row, tmp: Path) -> dict:
    sha = sha256_path(tmp)
    size = tmp.stat().st_size
    store(tmp, raw_path(sha, row["filename"]))
    now = time.time()
    with db() as con:
        album = ensure_album(con, row["album"])
        p = find_jpg_for_raw(con, row["device"], row["album"], row["filename"], row["taken_at"])
        if p:
            attach_raw(con, p["id"], sha, row["filename"], size)
            con.execute("UPDATE albums SET updated_at=? WHERE id=?", (now, album["id"]))
        else:
            con.execute("INSERT INTO raw_pending (device, album, stem, sha256, filename, bytes, taken_at, camera, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (row["device"], row["album"], stem_of(row["filename"]), sha, row["filename"], size,
                         row["taken_at"], row["camera"], now))
        con.execute("UPDATE uploads SET received=total, finished_at=?, photo_id=? WHERE id=?", (now, sha, row["id"]))
        nas_enqueue(con, sha, row["album"], "raw", row["filename"])
        share_key = album["share_key"]
        backup = backup_state(con, sha)
    return {"complete": True, "photo_id": sha, "duplicate": False, "album": row["album"], "share_url": share_url(share_key), "backup": backup}


# ---------- 管理 API（裝置 token；手機是相簿的管理系統）----------

class AlbumIn(BaseModel):
    slug: str
    title: Optional[str] = None
    shoot_date: Optional[str] = None
    notes: Optional[str] = None


class AlbumPatch(BaseModel):
    title: Optional[str] = None
    shoot_date: Optional[str] = None
    notes: Optional[str] = None


class DeleteIn(BaseModel):
    photo_ids: Optional[list] = None
    max_stars: Optional[int] = None
    include_unrated: bool = False


class RatingIn(BaseModel):
    stars: Optional[int] = None
    tags: Optional[list] = None


class BackupStatusIn(BaseModel):
    shas: list


class PersonIn(BaseModel):
    name: str
    photo_ids: list


class FaceTagsIn(BaseModel):
    base_rev: int = 0
    people: dict   # {名字: [photo_id, …]}


class FaceSyncIn(BaseModel):
    source: str = ""
    epoch: str = ""
    scans: list = []     # [{"photo": sha, "faces": [{id, person, vector, box}]}]：新分群的照片，伺服器已經有結果就不收
    people: list = []    # [{id, name, created, deleted}]
    faces: list = []     # [{id, photo, person, vector, box, deleted}]：改已經分群過的照片


class CamerasIn(BaseModel):
    cameras: dict   # {key: {"name": "...", "creator": "..."}} 或 {key: "name"}


def disk_json(path: Path) -> Optional[dict]:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total_gb": round(u.total / 1e9, 1), "used_gb": round(u.used / 1e9, 1), "free_gb": round(u.free / 1e9, 1)}


@app.get("/api/manage/me")
def manage_me(request: Request, authorization: Optional[str] = Header(None)):
    device = require_device(request, authorization)
    with db() as con:
        n = con.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        backup = nas_summary(con)
    return {"device": device, "api": SERVER_API, "albums": n, "free_gb": round(shutil.disk_usage(DATA_DIR).free / 1e9, 1), "public_url": PUBLIC_URL, "backup": backup,
            "storage": disk_json(DATA_DIR), "nas_storage": disk_json(NAS_DIR) if nas_ready() else None}


@app.post("/api/manage/backup-status")
def manage_backup_status(body: BackupStatusIn, request: Request, authorization: Optional[str] = Header(None)):
    """手機問哪些檔案 NAS 已經收到，收到的才能刪本機檔。"""
    require_device(request, authorization)
    shas = [s for s in body.shas if isinstance(s, str) and SHA_RE.match(s)][:500]
    if NAS_DIR is None:
        return {"enabled": False, "done": shas}
    with db() as con:
        return {"enabled": True, "done": [s for s in shas if backup_state(con, s) == "done"]}


@app.get("/api/manage/albums")
def manage_albums(request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    with db() as con:
        rows = con.execute("SELECT * FROM albums ORDER BY shoot_date DESC, created_at DESC").fetchall()
        return {"single_album": False, "albums": [album_json(con, a) for a in rows]}


def _create_album(body: AlbumIn, request: Request, authorization: Optional[str]):
    require_device(request, authorization)
    if not SLUG_RE.match(body.slug):
        raise HTTPException(400, "相簿名稱只能用文字、數字、. _ -")
    with db() as con:
        a = ensure_album(con, body.slug, body.title, body.shoot_date)
        if body.notes is not None:
            con.execute("UPDATE albums SET notes=? WHERE id=?", (body.notes, a["id"]))
            a = album_by_slug(con, body.slug)
        return album_json(con, a)


@app.post("/api/manage/albums")
def manage_create_album(body: AlbumIn, request: Request, authorization: Optional[str] = Header(None)):
    return _create_album(body, request, authorization)


@app.post("/api/albums")
def create_album_legacy(body: AlbumIn, request: Request, authorization: Optional[str] = Header(None)):
    """舊路徑（app 的 fallback）：同一件事。"""
    return _create_album(body, request, authorization)


@app.get("/api/manage/albums/{slug}")
def manage_album(slug: str, request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        rows = con.execute(f"SELECT * FROM photos WHERE album_id=? {ORDER}", (a["id"],)).fetchall()
        heads, looks = retouch_active(con, a["id"]), looks_current(con, a["id"])
        photos = [photo_json(r) for r in rows]
        for p in photos:
            if p["id"] in heads:
                p["retouch"] = heads[p["id"]]      # 修過：app 和返圖頁一樣改顯示 /media/<key>/retouch/<這筆>/…
            if p["id"] in looks:
                p["develop"] = True                # 在 app 調過色（相簿上標示用；返圖頁不顯示調色）
                p["look"] = looks[p["id"]][0]      # 編輯後的預覽該用哪一份；look_ready = 已經傳上來了
                if looks[p["id"]][1]:
                    p["look_ready"] = True
                    p["look_w"], p["look_h"] = looks[p["id"]][2], looks[p["id"]][3]
        # retouch：這台有沒有開修容（和 /api/share 同一個格式；app 用它決定要不要出現「修容」）
        return {**album_json(con, a), "photos": photos, "cameras": camera_names(con),
                "retouch": {"vendor": f"/vendor/{RETOUCH_VENDOR_PATH}"} if RETOUCH else None}


@app.patch("/api/manage/albums/{slug}")
def manage_patch_album(slug: str, body: AlbumPatch, request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        con.execute("UPDATE albums SET title=COALESCE(?, title), shoot_date=COALESCE(?, shoot_date), notes=COALESCE(?, notes), updated_at=? WHERE id=?",
                    (body.title, body.shoot_date, body.notes, time.time(), a["id"]))
        return album_json(con, album_by_slug(con, slug))


# ---------- 人臉分群完整同步 ----------
# 手機各自掃臉會分出不一樣的群，所以一張照片只分群一次：第一支送上來的算數，其他手機拉下來直接用。
# 紀錄只增不刪（刪除是留一筆 deleted 的記號），手機記著拉到哪個 seq，下次只拿之後變的。

FACE_PAGE = 500            # 一次最多回幾筆（一張臉連向量約 1.5KB）
FACE_PUSH_MAX = 5000       # 一次最多收幾筆
FACE_VECTOR_MAX = 4096     # base64 後的長度上限（512 維 16-bit 是 1368）


def face_meta(con, key: str, default: str = "") -> str:
    row = con.execute("SELECT value FROM face_sync_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def face_set_meta(con, key: str, value: str):
    con.execute("INSERT INTO face_sync_meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


class FaceWriter:
    """一次寫入裡發 seq、寫紀錄。要在 BEGIN IMMEDIATE 的交易裡用。"""

    def __init__(self, con, source: str):
        self.con, self.source = con, source
        self.seq = int(face_meta(con, "seq", "0"))

    def put(self, kind: str, rid: str, data: dict, photo_id: Optional[str] = None, deleted: bool = False):
        self.seq += 1
        self.con.execute(
            """INSERT INTO face_sync (kind, id, photo_id, data, deleted, seq, source) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(kind, id) DO UPDATE SET photo_id=excluded.photo_id, data=excluded.data, deleted=excluded.deleted,
                                                   seq=excluded.seq, source=excluded.source""",
            (kind, rid, photo_id, "{}" if deleted else json.dumps(data, ensure_ascii=False, separators=(",", ":")), int(deleted), self.seq, self.source))

    def close(self):
        face_set_meta(self.con, "seq", str(self.seq))


def face_forget_photo(con, photo_id: str):
    """照片從伺服器上完全刪掉了：那張的臉和「分群過」的記號都留下刪除記號，向量清掉。"""
    rows = con.execute("SELECT kind, id FROM face_sync WHERE deleted=0 AND ((kind='face' AND photo_id=?) OR (kind='photo' AND id=?))",
                       (photo_id, photo_id)).fetchall()
    if not rows:
        return
    w = FaceWriter(con, "")
    for r in rows:
        w.put(r["kind"], r["id"], {}, photo_id if r["kind"] == "face" else None, deleted=True)
    w.close()


def _face_fields(f) -> Optional[dict]:
    """檢查一張臉：person 要是 UUID；vector 是 base64 字串（手動標的沒有）；box 是四個數字。"""
    if not isinstance(f, dict) or not isinstance(f.get("person"), str) or not UUID_RE.match(f["person"]):
        return None
    out = {"person": f["person"].upper()}
    v = f.get("vector")
    if isinstance(v, str) and v and len(v) <= FACE_VECTOR_MAX and re.fullmatch(r"[A-Za-z0-9+/=]+", v):
        out["vector"] = v
    b = f.get("box")
    if isinstance(b, list) and len(b) == 4 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in b):
        out["box"] = [round(float(x), 5) for x in b]
    return out


def face_record_json(r) -> dict:
    out = {"kind": r["kind"], "id": r["id"], "seq": r["seq"]}
    if r["deleted"]:
        out["deleted"] = True
        return out
    if r["kind"] == "face":
        out["photo"] = r["photo_id"]
    out.update(json.loads(r["data"]))
    return out


@app.get("/api/manage/faces")
def manage_faces(request: Request, since: int = 0, limit: int = FACE_PAGE, source: str = "", authorization: Optional[str] = Header(None)):
    """since 之後變過的紀錄，照 seq 排。more = 還有下一頁，用回傳的 seq 接著拉。source 給了就不回自己寫的。"""
    require_device(request, authorization)
    limit = max(1, min(limit, FACE_PAGE))
    since = max(0, since)
    with db() as con:
        # 先讀最大的 seq 再查紀錄：中間有人寫入的話，那幾筆下次會再拿到一次，不會漏
        top = int(face_meta(con, "seq", "0"))
        rows = con.execute("SELECT * FROM face_sync WHERE seq > ? ORDER BY seq LIMIT ?", (since, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        # 沒有下一頁時游標直接到最大的 seq：被 source 濾掉的那些也算拉過了
        cursor = rows[-1]["seq"] if more else max(top, since)
        return {"epoch": face_meta(con, "epoch"), "seq": cursor, "more": more,
                "records": [face_record_json(r) for r in rows if not (source and r["source"] == source)]}


@app.post("/api/manage/faces")
def manage_post_faces(body: FaceSyncIn, request: Request, authorization: Optional[str] = Header(None)):
    """寫入。epoch 要和伺服器的一樣（伺服器還沒有資料時是空字串）：不一樣表示伺服器被清過，回 409，手機重來。"""
    require_device(request, authorization)
    nested = sum(len(s["faces"]) for s in body.scans if isinstance(s, dict) and isinstance(s.get("faces"), list))
    if len(body.scans) + len(body.people) + len(body.faces) + nested > FACE_PUSH_MAX:
        raise HTTPException(413, "人物資料太多")
    source = body.source[:64]
    skipped, unknown = [], []
    with db() as con:
        con.execute("BEGIN IMMEDIATE")   # 發 seq 和「這張照片有沒有人送過」都要在同一個交易裡
        epoch = face_meta(con, "epoch")
        if body.epoch != epoch:
            return JSONResponse({"epoch": epoch, "seq": int(face_meta(con, "seq", "0"))}, status_code=409)
        w = FaceWriter(con, source)
        for p in body.people:
            if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not UUID_RE.match(p["id"]):
                continue
            data = {}
            if isinstance(p.get("name"), str) and p["name"].strip():
                data["name"] = p["name"].strip()[:80]
            if isinstance(p.get("created"), (int, float)) and not isinstance(p.get("created"), bool):
                data["created"] = float(p["created"])
            w.put("person", p["id"].upper(), data, deleted=bool(p.get("deleted")))
        for scan in body.scans:
            sha = scan.get("photo") if isinstance(scan, dict) else None
            if not isinstance(sha, str) or not SHA_RE.match(sha):
                continue
            if not con.execute("SELECT 1 FROM photos WHERE photo_id=? LIMIT 1", (sha,)).fetchone():
                unknown.append(sha)      # 照片還沒傳上來：之後再送
                continue
            if con.execute("SELECT 1 FROM face_sync WHERE kind='photo' AND id=? AND deleted=0", (sha,)).fetchone():
                skipped.append(sha)      # 別支手機先分群過了：用那一份
                continue
            w.put("photo", sha, {})
            for f in scan.get("faces", []) if isinstance(scan.get("faces"), list) else []:
                fields = _face_fields(f)
                if fields and isinstance(f.get("id"), str) and UUID_RE.match(f["id"]):
                    w.put("face", f["id"].upper(), fields, sha)
        for f in body.faces:
            if not isinstance(f, dict) or not isinstance(f.get("id"), str) or not UUID_RE.match(f["id"]):
                continue
            fid = f["id"].upper()
            if f.get("deleted"):
                if con.execute("SELECT 1 FROM face_sync WHERE kind='face' AND id=? AND deleted=0", (fid,)).fetchone():
                    old = con.execute("SELECT photo_id FROM face_sync WHERE kind='face' AND id=?", (fid,)).fetchone()
                    w.put("face", fid, {}, old["photo_id"], deleted=True)
                continue
            sha, fields = f.get("photo"), _face_fields(f)
            if not fields or not isinstance(sha, str) or not SHA_RE.match(sha):
                continue
            if not con.execute("SELECT 1 FROM photos WHERE photo_id=? LIMIT 1", (sha,)).fetchone():
                continue
            w.put("face", fid, fields, sha)
        if w.seq > 0 and not epoch:
            epoch = secrets.token_hex(8)
            face_set_meta(con, "epoch", epoch)
        w.close()
        return {"epoch": epoch, "seq": w.seq, "skipped": skipped, "unknown": unknown}


@app.delete("/api/manage/faces")
def manage_delete_faces(request: Request, authorization: Optional[str] = Header(None)):
    """清掉所有人臉分群資料（含向量），epoch 作廢。其他還開著同步的手機下次會把自己的再送上來。"""
    require_device(request, authorization)
    with db() as con:
        n = con.execute("DELETE FROM face_sync").rowcount
        con.execute("DELETE FROM face_sync_meta")
    return {"removed": n}


# 某一本相簿裡某一張照片算出來的檔案，檔名都是 <photo_id>_<album_id>_…，放在這幾個資料夾的 <photo_id 前兩碼>/ 底下
PHOTO_FILE_RE = re.compile(r"^([0-9a-f]{64})_(\d+)_")


def photo_file_roots() -> tuple:
    return DATA_DIR / "looks", DATA_DIR / "retouch", render_dir(), render_dir() / "shaped"


def photo_files_forget(album_id: int, photo_ids) -> bool:
    """這幾張如果已經不在這本相簿裡，把算出來的檔案（預覽、修容、調色版、照輸出設定做的、失敗和排隊的記號）全部刪掉。
    回傳有沒有哪一張不在了。

    刪照片的時候可能正好有人在算這一張，算完會再寫檔。所以兩邊都呼叫：刪的那邊在交易 commit 之後，
    寫檔的那邊在寫完之後。不管誰先誰後，後做的那個一定看得到照片不在、也看得到檔案。
    還在相簿裡的不動；同一張照片在別本相簿的檔名不一樣，也不會碰到。"""
    ids = list(dict.fromkeys(photo_ids))
    with db() as con:
        gone = [i for i in ids if not con.execute("SELECT 1 FROM photos WHERE album_id=? AND photo_id=? LIMIT 1", (album_id, i)).fetchone()]
    for i in gone:
        for root in photo_file_roots():
            folder = root / i[:2]
            for p in folder.glob(f"{i}_{album_id}_*") if folder.is_dir() else ():
                _unlink(p)
    return bool(gone)


def still_here(album_id: int, photo_id: str):
    """寫完檔之後呼叫：照片在這段時間被刪了就把剛寫的清掉，回 404"""
    if photo_files_forget(album_id, [photo_id]):
        raise HTTPException(404, "沒有這張照片")


def delete_photo_rows(con, album_id: int, rows) -> int:
    """刪資料列和原檔。呼叫的人在 commit 之後要再呼叫 photo_files_forget 清掉算出來的檔案"""
    deleted = 0
    for r in rows:
        pk, photo_id, raw_sha, raw_name = r["id"], r["photo_id"], r["raw_sha"], r["raw_name"]
        con.execute("DELETE FROM photos WHERE id=?", (pk,))
        con.execute("DELETE FROM retouch_commits WHERE album_id=? AND photo_id=?", (album_id, photo_id))
        con.execute("DELETE FROM retouch_heads WHERE album_id=? AND photo_id=?", (album_id, photo_id))
        con.execute("DELETE FROM develop_commits WHERE album_id=? AND photo_id=?", (album_id, photo_id))
        con.execute("DELETE FROM retouch_landmarks WHERE album_id=? AND photo_id=?", (album_id, photo_id))
        deleted += 1
        # 還沒備份就刪的不用備了；已經在 NAS 的留著
        slug = con.execute("SELECT slug FROM albums WHERE id=?", (album_id,)).fetchone()["slug"]
        con.execute("DELETE FROM nas_files WHERE album=? AND sha IN (?, ?) AND done_at IS NULL", (slug, photo_id, raw_sha))
        if not con.execute("SELECT 1 FROM photos WHERE photo_id=? LIMIT 1", (photo_id,)).fetchone():
            for kind in ("s", "t", "p"):
                _unlink(derived_path(photo_id, kind))
            for og in og_path(photo_id).parent.glob(f"{photo_id}_og*.jpg"):     # 連結預覽圖（每個版本一張）
                _unlink(og)
            _unlink(original_path(photo_id))
            con.execute("DELETE FROM uploads WHERE photo_id=?", (photo_id,))   # 之後可以重傳同一張
            face_forget_photo(con, photo_id)
        if raw_sha and raw_name and not con.execute("SELECT 1 FROM photos WHERE raw_sha=? LIMIT 1", (raw_sha,)).fetchone():
            _unlink(raw_path(raw_sha, raw_name))
            con.execute("DELETE FROM uploads WHERE photo_id=?", (raw_sha,))
    if deleted:
        con.execute("UPDATE albums SET updated_at=? WHERE id=?", (time.time(), album_id))
    return deleted


@app.post("/api/manage/albums/{slug}/delete-photos")
def manage_delete_photos(slug: str, body: DeleteIn, request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    if body.photo_ids is None and body.max_stars is None:
        raise HTTPException(400, "要給 photo_ids 或 max_stars")
    with db() as con:
        a = album_by_slug(con, slug)
        rows = []
        if body.photo_ids:
            ids = [i for i in body.photo_ids if isinstance(i, str) and SHA_RE.match(i)]
            if ids:
                q = ",".join("?" * len(ids))
                rows += con.execute(f"SELECT * FROM photos WHERE album_id=? AND photo_id IN ({q})", (a["id"], *ids)).fetchall()
        if body.max_stars is not None:
            if not 1 <= body.max_stars <= 5:
                raise HTTPException(400, "max_stars 要在 1～5")
            cond = "stars <= ?" + (" OR stars IS NULL" if body.include_unrated else "")
            rows += con.execute(f"SELECT * FROM photos WHERE album_id=? AND ({cond})", (a["id"], body.max_stars)).fetchall()
        seen, uniq = set(), []
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                uniq.append(r)
        n = delete_photo_rows(con, a["id"], uniq)
        remaining = con.execute("SELECT COUNT(*) FROM photos WHERE album_id=?", (a["id"],)).fetchone()[0]
    photo_files_forget(a["id"], [r["photo_id"] for r in uniq])
    return {"deleted": n, "remaining": remaining, "deleted_ids": [r["photo_id"] for r in uniq]}


@app.put("/api/manage/albums/{slug}/people/{person_id}")
def manage_put_person(slug: str, person_id: str, body: PersonIn, request: Request, authorization: Optional[str] = Header(None)):
    """建立或更新一個人的分享連結：照片清單整份取代，分享碼不變。"""
    require_device(request, authorization)
    if not PERSON_RE.match(person_id):
        raise HTTPException(400, "人物 id 格式錯誤")
    name = body.name.strip()[:80]
    if not name:
        raise HTTPException(400, "要有名字")
    ids = {i for i in body.photo_ids if isinstance(i, str) and SHA_RE.match(i)}
    now = time.time()
    with db() as con:
        a = album_by_slug(con, slug)
        con.execute("""INSERT INTO album_people (album_id, person_id, name, share_key, updated_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(album_id, person_id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at""",
                    (a["id"], person_id, name, new_key(), now))
        p = con.execute("SELECT * FROM album_people WHERE album_id=? AND person_id=?", (a["id"], person_id)).fetchone()
        con.execute("DELETE FROM album_people_photos WHERE person_pk=?", (p["id"],))
        con.executemany("INSERT INTO album_people_photos (person_pk, photo_id) VALUES (?,?)", [(p["id"], i) for i in ids])
    return {"person_id": person_id, "name": name, "share_key": p["share_key"], "share_url": share_url(p["share_key"]), "photos": len(ids)}


@app.delete("/api/manage/albums/{slug}/people/{person_id}")
def manage_delete_person(slug: str, person_id: str, request: Request, authorization: Optional[str] = Header(None)):
    """停止分享：連結立刻失效。"""
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        n = con.execute("DELETE FROM album_people WHERE album_id=? AND person_id=?", (a["id"], person_id)).rowcount
    return {"removed": n > 0}


# ---------- 人物同步 ----------

FACE_TAG_NAMES = 2000      # 一本相簿最多幾個名字
FACE_TAG_PAIRS = 200000    # 最多幾筆「照片 × 名字」


def face_tags_json(con, album_id: int) -> dict:
    row = con.execute("SELECT rev, epoch FROM album_face_revs WHERE album_id=?", (album_id,)).fetchone()
    people: dict = {}
    for r in con.execute("SELECT name, photo_id FROM album_face_tags WHERE album_id=? ORDER BY name, photo_id", (album_id,)):
        people.setdefault(r["name"], []).append(r["photo_id"])
    return {"rev": row["rev"] if row else 0, "epoch": row["epoch"] if row else "", "people": people}


@app.get("/api/manage/albums/{slug}/face-tags")
def manage_face_tags(slug: str, request: Request, authorization: Optional[str] = Header(None)):
    """這本相簿取過名字的人物：名字 → 照片。rev 0 = 還沒有人寫過（或被清掉了）；epoch 清空後會換。"""
    require_device(request, authorization)
    with db() as con:
        return face_tags_json(con, album_by_slug(con, slug)["id"])


@app.put("/api/manage/albums/{slug}/face-tags")
def manage_put_face_tags(slug: str, body: FaceTagsIn, request: Request, authorization: Optional[str] = Header(None)):
    """整份取代。base_rev 要等於現在的 rev：不等表示別支手機先寫了，回 409 和現在的內容，手機合併後再送。"""
    device = require_device(request, authorization)
    pairs = set()
    for raw_name, ids in body.people.items():
        name = raw_name.strip()[:80] if isinstance(raw_name, str) else ""
        if not name or not isinstance(ids, list):
            continue
        pairs |= {(name, i) for i in ids if isinstance(i, str) and SHA_RE.match(i)}
    if len({n for n, _ in pairs}) > FACE_TAG_NAMES or len(pairs) > FACE_TAG_PAIRS:
        raise HTTPException(413, "人物資料太多")
    with db() as con:
        con.execute("BEGIN IMMEDIATE")   # 讀版本和寫入要在同一個交易裡，兩支手機同時寫才不會互蓋
        a = album_by_slug(con, slug)
        current = face_tags_json(con, a["id"])
        if body.base_rev != current["rev"]:
            return JSONResponse(current, status_code=409)
        rev = current["rev"] + 1
        con.execute("DELETE FROM album_face_tags WHERE album_id=?", (a["id"],))
        con.executemany("INSERT INTO album_face_tags (album_id, name, photo_id) VALUES (?,?,?)", [(a["id"], n, i) for n, i in pairs])
        con.execute("""INSERT INTO album_face_revs (album_id, rev, epoch, device, updated_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(album_id) DO UPDATE SET rev=excluded.rev, device=excluded.device, updated_at=excluded.updated_at""",
                    (a["id"], rev, secrets.token_hex(8), device, time.time()))
        return face_tags_json(con, a["id"])


@app.delete("/api/manage/albums/{slug}/face-tags")
def manage_delete_face_tags(slug: str, request: Request, authorization: Optional[str] = Header(None)):
    """清掉這本相簿的人物資料，版本歸零。其他還開著同步的手機下次會把自己的再送上來。"""
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        n = con.execute("DELETE FROM album_face_tags WHERE album_id=?", (a["id"],)).rowcount
        con.execute("DELETE FROM album_face_revs WHERE album_id=?", (a["id"],))
    return {"removed": n}


@app.delete("/api/manage/albums/{slug}")
def manage_delete_album(slug: str, request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        rows = con.execute("SELECT * FROM photos WHERE album_id=?", (a["id"],)).fetchall()
        n = delete_photo_rows(con, a["id"], rows)
        for r in con.execute("SELECT * FROM raw_pending WHERE album=?", (slug,)).fetchall():
            _unlink(raw_path(r["sha256"], r["filename"]))
        con.execute("DELETE FROM raw_pending WHERE album=?", (slug,))
        con.execute("DELETE FROM uploads WHERE album=? AND finished_at IS NULL", (slug,))
        con.execute("DELETE FROM albums WHERE id=?", (a["id"],))
    photo_files_forget(a["id"], [r["photo_id"] for r in rows])
    return {"deleted_photos": n, "album_removed": True}


def _apply_rating(con, row, body: RatingIn) -> dict:
    if body.stars is not None and not 1 <= body.stars <= 5:
        raise HTTPException(400, "stars 要在 1～5")
    tags = json.dumps([str(t)[:80] for t in body.tags][:40], ensure_ascii=False) if body.tags is not None else None
    now = time.time()
    con.execute("UPDATE photos SET stars=COALESCE(?, stars), tags=COALESCE(?, tags), updated_at=? WHERE id=?",
                (body.stars, tags, now, row["id"]))
    con.execute("UPDATE albums SET updated_at=? WHERE id=?", (now, row["album_id"]))
    nas_touch(con, row["photo_id"], row["raw_sha"])
    return photo_json(con.execute("SELECT * FROM photos WHERE id=?", (row["id"],)).fetchone())


@app.post("/api/manage/albums/{slug}/photos/{photo_id}/rating")
def manage_rating(slug: str, photo_id: str, body: RatingIn, request: Request, authorization: Optional[str] = Header(None)):
    require_device(request, authorization)
    with db() as con:
        a = album_by_slug(con, slug)
        row = con.execute("SELECT * FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
        if not row:
            raise HTTPException(404, "沒有這張照片")
        return _apply_rating(con, row, body)


@app.post("/api/photos/{photo_id}/rating")
def photo_rating(photo_id: str, body: RatingIn, request: Request, authorization: Optional[str] = Header(None)):
    """不指定相簿：同一個 photo_id 在多本相簿時全部一起改。"""
    require_device(request, authorization)
    with db() as con:
        rows = con.execute("SELECT * FROM photos WHERE photo_id=?", (photo_id,)).fetchall()
        if not rows:
            raise HTTPException(404, "沒有這張照片")
        out = [_apply_rating(con, r, body) for r in rows]
        return out[0] if len(out) == 1 else {"updated": len(out), "photos": out}


@app.put("/api/manage/cameras")
def manage_cameras(body: CamerasIn, request: Request, authorization: Optional[str] = Header(None)):
    """手機端把相機顯示名稱 / 署名同步上來，返圖頁的相機 chip 才有人看得懂的名字。"""
    require_device(request, authorization)
    now = time.time()
    with db() as con:
        for key, v in body.cameras.items():
            if not key or len(key) > 120:
                continue
            name = v.get("name") if isinstance(v, dict) else str(v)
            creator = v.get("creator") if isinstance(v, dict) else None
            if not name:
                continue
            con.execute("INSERT INTO cameras (key, name, creator, updated_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET name=excluded.name, creator=excluded.creator, updated_at=excluded.updated_at",
                        (key, str(name)[:60], (str(creator)[:60] if creator else None), now))
        return {"cameras": camera_names(con)}


# ---------- 公開：分享 API、媒體、下載（不用 token）----------

IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}


@app.get("/api/share/{key}")
def share_album(key: str):
    with db() as con:
        a, visible, title = share_view(con, key)
        rows = con.execute(f"SELECT * FROM photos WHERE album_id=? {ORDER}", (a["id"],)).fetchall()
        cams = camera_names(con)
        heads, looks = retouch_active(con, a["id"]), looks_current(con, a["id"])
    photos = [photo_json(r) for r in rows if visible is None or r["photo_id"] in visible]
    for p in photos:
        p.pop("creator", None)
        if p["id"] in heads:
            p["retouch"] = heads[p["id"]]      # 修過：返圖頁改顯示 /media/<key>/retouch/<這筆>/…
        if p["id"] in looks:
            p["develop"] = True                # 在 app 調過色（app 的相簿上標示用）
            p["look"] = looks[p["id"]][0]      # 編輯後的預覽（app 用）：該用哪一份、傳上來了沒
            # 調色版的算圖狀態（none|queued|rendering|done|failed）：返圖頁一打開就知道哪幾張做不出來，下載數量才算得對
            p["render_state"] = render_state(a["id"], p["id"], p["look"])[0]
            if p["render_state"] == "done":
                p["render_ready"] = True       # 伺服器的調色版做好了（返圖頁用 /media/<key>/render/<look>/…?v=<render_v>）
                p["render_v"] = render_tag(a["id"], p["id"], p["look"])
            if looks[p["id"]][1]:
                p["look_ready"] = True
                p["look_w"], p["look_h"] = looks[p["id"]][2], looks[p["id"]][3]
    used = {p["camera"] for p in photos}
    return {"title": title, "shoot_date": a["shoot_date"], "photos": photos, "people": [],
            "cameras": {k: v["name"] for k, v in cams.items() if k in used}, "live": False, "pending": 0, "updated_at": a["updated_at"],
            "retouch": {"vendor": f"/vendor/{RETOUCH_VENDOR_PATH}"} if RETOUCH else None}


@app.api_route("/media/{key}/{kind}/{photo_id}", methods=["GET", "HEAD"])
def album_media(key: str, kind: str, photo_id: str):
    if kind not in ("s", "t", "p", "o", "raw") or not SHA_RE.match(photo_id):
        raise HTTPException(404)
    with db() as con:
        a, visible, _ = share_view(con, key)
        r = con.execute("SELECT * FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
    if not r or (visible is not None and photo_id not in visible):
        raise HTTPException(404)
    if kind == "o":
        return FileResponse(original_path(photo_id), media_type="image/jpeg", headers=IMMUTABLE, filename=r["filename"])
    if kind == "raw":
        if not r["raw_sha"]:
            raise HTTPException(404, "這張沒有 RAW")
        return FileResponse(raw_path(r["raw_sha"], r["raw_name"]), media_type="application/octet-stream", headers=IMMUTABLE, filename=r["raw_name"])
    p = derived_path(photo_id, kind)
    if not p.exists():
        try:
            make_derivatives(original_path(photo_id), photo_id)
        except Exception:
            raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg" if kind == "p" else "image/webp", headers=IMMUTABLE)


class _ZipBuffer:
    """zipfile 寫到這裡，寫多少就吐多少，不把整包放記憶體。"""
    def __init__(self):
        self.buf = bytearray()
        self.pos = 0

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def take(self):
        out = bytes(self.buf)
        self.buf = bytearray()
        return out


def _zip_stream(items):
    buf = _ZipBuffer()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for name, path in items:
            if callable(path):      # 修容後的檔：還沒輸出過的現在才做
                try:
                    path = path()
                except Exception:
                    continue
            if not path.exists():
                continue
            with zf.open(zipfile.ZipInfo.from_file(path, arcname=name), "w", force_zip64=True) as dst, open(path, "rb") as src:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    dst.write(chunk)
                    yield buf.take()
    yield buf.take()


@app.get("/api/share/{key}/zip")
def share_zip(key: str, min_stars: int = 0, fmt: str = "jpg"):
    with db() as con:
        a, visible, title = share_view(con, key)
        rows = con.execute(f"SELECT * FROM photos WHERE album_id=? {ORDER}", (a["id"],)).fetchall()
        heads = retouch_active(con, a["id"], with_state=True)
        looks = looks_current(con, a["id"])
    rows = [r for r in rows if (r["stars"] or 0) >= min_stars and (visible is None or r["photo_id"] in visible)]
    if fmt not in ("jpg", "raw", "all"):
        raise HTTPException(400, "fmt 要是 jpg、raw 或 all")
    items, seen = [], set()
    for r in rows:
        if fmt != "raw":
            name = r["filename"]
            items.append((name if name not in seen else f"{r['photo_id'][:8]}_{name}", original_path(r["photo_id"])))
            seen.add(name)
            done = render_path(a["id"], r["photo_id"], looks[r["photo_id"]][0], "o") if r["photo_id"] in looks else None
            if done and done.exists():      # 伺服器已經做好的調色版（含修容）：多一張 _edit。這裡不現做，要等做好用 /export
                name = edit_name(r["filename"])
                items.append((name if name not in seen else f"{r['photo_id'][:8]}_{name}", done))
                seen.add(name)
            elif r["photo_id"] in heads:      # 修過的：原圖之外多一張 _retouch
                commit, state = heads[r["photo_id"]]
                name = retouch_name(r["filename"])
                items.append((name if name not in seen else f"{r['photo_id'][:8]}_{name}",
                              lambda a=a["id"], p=r["photo_id"], c=commit, s=state: retouch_files(a, p, c, s)["o"]))
                seen.add(name)
        if fmt != "jpg" and r["raw_sha"]:
            name = r["raw_name"]
            items.append((name if name not in seen else f"{r['raw_sha'][:8]}_{name}", raw_path(r["raw_sha"], r["raw_name"])))
            seen.add(name)
    if not items:
        raise HTTPException(404, "沒有可下載的檔案")
    zipname = title + (f"_{min_stars}star" if min_stars else "") + {"raw": "_raw", "all": "_jpg_raw"}.get(fmt, "") + ".zip"
    return StreamingResponse(_zip_stream(items), media_type="application/zip",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(zipname)}"})


def _quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ---------------------------------------------------------------- 伺服器端調色（返圖頁的調色版）
# app 存的調色紀錄在伺服器上照 JPG 重做一份（develop.py；有修容就用修容後的圖），給返圖頁顯示和下載。
# 一份成品對應 look_id(調色最新那一筆, 修容最新那一筆) + 演算法版本：任何一邊有新的就是新的一份，舊的等清理。
# 狀態都放在檔案上（多個 uvicorn worker 看到的一樣）：<base>.queued 排隊中、<base>.lock 做到一半、
# <base>_o.jpg 做好了、<base>.err 失敗（內容是原因代碼）。同時渲染的張數用 slot 檔鎖限制，跨 worker 算。

RENDER_WORKERS = max(1, int(os.environ.get("CULLDROP_RENDER_WORKERS", "1")))                # 整台同時渲染幾張（一張 60MP 約 1 GB）
# 調色版是成品，不是可以隨時丟的快取：現在這份編輯的調色版一直留著（照片刪了、編輯改了才跟著走）。
RENDER_CACHE_BYTES = int(float(os.environ.get("CULLDROP_RENDER_CACHE_GB", "0")) * 1024**3)   # 總量上限；0 = 不限（預設）。設了才會在超過時刪
RENDER_CACHE_DAYS = float(os.environ.get("CULLDROP_RENDER_CACHE_DAYS", "30"))              # 已經用不到的（編輯改過之前的那一份）留多久
RENDER_BACKFILL = float(os.environ.get("CULLDROP_RENDER_BACKFILL", "60"))                  # 背景補算多久巡一次（秒）；0 = 不補
BACKFILL_GRACE = 120                # 剛存的調色先等 app 的預覽傳上來（校正要用），等這麼久還沒有就直接算
RENDER_ERR_HOURS = 1                # 失敗紀錄留多久（過了再要就重做）
EXPORT_KEEP_HOURS = 24              # 打包工作留多久
RENDER_KINDS = {"o": 0, "p": PREVIEW_EDGE}
RENDER_LATER_EVERY = 4              # 每算幾張現在用的版本，就讓一張舊版本（只有打包工作還要的）插進來


class RenderQueue:
    """排隊等算的。現在用的版本先算；打包工作要的舊版本排後面，但每 RENDER_LATER_EVERY 張會輪到一張，不會一直等不到"""

    def __init__(self):
        self.cond = threading.Condition()
        self.now, self.later = deque(), deque()
        self.streak = 0              # 上一張舊版本之後，連續算了幾張現在用的

    def put(self, item, later: bool = False):
        with self.cond:
            (self.later if later else self.now).append(item)
            self.cond.notify()

    def get(self) -> tuple:
        """回傳 (排隊的東西, 是不是從後面那一排拿的)"""
        with self.cond:
            while not self.now and not self.later:
                self.cond.wait()
            if self.later and (not self.now or self.streak >= RENDER_LATER_EVERY):
                self.streak = 0
                return self.later.popleft(), True
            return self.now.popleft(), False

    def ran_current(self):
        with self.cond:
            self.streak += 1


_render_q = RenderQueue()
_render_threads: list = []
_render_guard = threading.Lock()
_render_swept = [0.0]


def render_dir() -> Path:
    return DATA_DIR / "render"


def render_reference(album_id: int, photo_id: str, look: str) -> Optional[Path]:
    """app 傳上來的同一份編輯的預覽（有才回傳）：對著 RAW 調的紀錄照它校正白平衡和曝光（develop.match_look）"""
    path = look_path(album_id, photo_id, look, "p")
    return path if path.exists() else None


FINAL_TAG = "app"                    # app 自己算好傳上來的全尺寸成品
FINAL_MAX_BODY = 200 * 1024 * 1024   # 6100 萬像素、品質 95 的 JPG 大約 30～60 MB，留寬一點


def final_path(album_id: int, photo_id: str, look: str, kind: str = "o") -> Path:
    return render_dir() / photo_id[:2] / f"{photo_id}_{album_id}_{look}_{FINAL_TAG}_{kind}.jpg"


def render_tag(album_id: int, photo_id: str, look: str) -> str:
    """調色版的版本標記。"app" = app 自己算好傳上來的成品（有它就用它，伺服器不另外算）；
    不然是管線版本，有 app 的預覽可以校正再加 m。檔名和網址（?v=）都帶著它：
    標記一變（預覽晚到、成品傳上來），之前那一份（和瀏覽器快取的）就不會再被用到。"""
    if final_path(album_id, photo_id, look).exists():
        return FINAL_TAG
    return f"v{dev_render.VERSION}" + ("m" if render_reference(album_id, photo_id, look) else "")


def render_base(album_id: int, photo_id: str, look: str) -> Path:
    return render_dir() / photo_id[:2] / f"{photo_id}_{album_id}_{look}_{render_tag(album_id, photo_id, look)}"


def _sib(base: Path, suffix: str) -> Path:
    return base.with_name(base.name + suffix)


def render_path(album_id: int, photo_id: str, look: str, kind: str) -> Path:
    return _sib(render_base(album_id, photo_id, look), f"_{kind}.jpg")


def edit_name(filename: str) -> str:
    return f"{Path(filename).stem}_edit.jpg"


def _pid_alive(path: Path) -> bool:
    try:
        os.kill(int(path.read_text().strip() or 0), 0)
        return True
    except (OSError, ValueError):
        return False


def _file_state(done: Path, base: Path):
    """(none|queued|rendering|done|failed, 原因)。程序當掉留下的 .lock / .queued 會認出來當作沒做。"""
    if done.exists():
        return "done", None
    err = _sib(base, ".err")
    if err.exists():
        if time.time() - err.stat().st_mtime < RENDER_ERR_HOURS * 3600:
            return "failed", err.read_text().strip() or "render_failed"
        _unlink(err)
    lock = _sib(base, ".lock")
    if lock.exists():
        try:
            with open(lock, "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
            _unlink(lock)
        except OSError:
            return "rendering", None
    q = _sib(base, ".queued")
    if q.exists():
        if _pid_alive(q):
            return "queued", None
        _unlink(q)
    return "none", None


def render_state(album_id: int, photo_id: str, look: str):
    return _file_state(render_path(album_id, photo_id, look, "o"), render_base(album_id, photo_id, look))


def retouch_state_file(album_id: int, photo_id: str, commit: str):
    o = retouch_path(album_id, photo_id, commit, "o")
    return _file_state(o, o.with_suffix(""))


@contextmanager
def _render_slot():
    """跨 worker 的同時渲染上限：搶得到 slot 檔鎖才做"""
    render_dir().mkdir(parents=True, exist_ok=True)
    while True:
        for i in range(RENDER_WORKERS):
            f = open(render_dir() / f"slot{i}.lock", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                f.close()
                continue
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
                f.close()
            return
        time.sleep(0.2)


def _run_job(base: Path, done: Path, work):
    lock_path = _sib(base, ".lock")
    reason = None
    try:
        with _render_slot(), open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if not done.exists():
                    _unlink(_sib(base, ".err"))
                    work()
            finally:
                _unlink(lock_path)
    except (FileNotFoundError, HTTPException):      # HTTPException：做修容輸出時照片被刪了（still_here）
        reason = "source_missing"
    except MemoryError:
        reason = "out_of_memory"
    except Image.DecompressionBombError:
        reason = "too_large"
    except (OSError, SyntaxError) as e:      # PIL 讀不出來
        reason = "decode_failed"
        print(f"render: {base.name} 讀檔失敗：{e}", flush=True)
    except Exception as e:
        reason = "render_failed"
        print(f"render: {base.name} 失敗：{e!r}", flush=True)
    if reason:
        try:
            _sib(base, ".err").write_text(reason)
        except OSError:
            pass
    _unlink(_sib(base, ".queued"))
    m = PHOTO_FILE_RE.match(base.name)
    if m:                    # 算的時候照片被刪了：剛寫出來的（成品或失敗記號）沒有人會再用到
        photo_files_forget(int(m[2]), [m[1]])
    render_sweep()


def _render_work(album_id, photo_id, look, recipe, rtouch):
    # 排隊的當下就決定：有沒有預覽可以校正、成品放哪（檔名帶著有沒有校正）。輪到的時候才看的話，中間預覽傳上來會對不上
    reference = render_reference(album_id, photo_id, look)
    paths = {k: render_path(album_id, photo_id, look, k) for k in RENDER_KINDS}

    def work():
        src = retouch_files(album_id, photo_id, rtouch[0], rtouch[1])["o"] if rtouch else original_path(photo_id)
        if not src.exists():
            raise FileNotFoundError(src)
        tmps = {k: _sib(paths[k], ".tmp") for k in RENDER_KINDS}
        dev_render.render_file(str(src), recipe, [(tmps[k], RENDER_KINDS[k], 92 if k == "o" else 88) for k in RENDER_KINDS],
                               reference=str(reference) if reference else None)
        for k in ("p", "o"):                 # o 最後換上：o 在就代表整份做好了
            os.replace(tmps[k], paths[k])
    return work


_export_wants: dict = {}      # 打包工作的檔名 → 它要的 {(album_id, photo_id, look 或修容紀錄)}；檔名是內容算出來的，不會變


def _wanted_by_export(album_id: int, photo_id: str, version: str) -> bool:
    now, seen, found = time.time(), set(), False
    for p in (render_dir() / "jobs").glob("*.json"):
        try:
            if now - p.stat().st_mtime > EXPORT_KEEP_HOURS * 3600:
                continue
            seen.add(p.name)
            wants = _export_wants.get(p.name)
            if wants is None:
                data = json.loads(p.read_text())
                wants = _export_wants[p.name] = {(data["album"], e["id"], e.get("look") or e.get("retouch")) for e in data["entries"]}
            found = found or (album_id, photo_id, version) in wants
        except FileNotFoundError:
            continue
    for name in [n for n in list(_export_wants) if n not in seen]:
        _export_wants.pop(name, None)
    return found


def _render_wanted(album_id: int, photo_id: str, base: Path, look: Optional[str] = None, commit: Optional[str] = None) -> str:
    """排到的時候這一份還要不要算："now" 是現在用的版本；"later" 舊版本，但有打包工作要；"drop" 沒有人會用到。
    連續存很多次調色、每次都要求算的話，排隊的大部分是已經被蓋掉的版本，全部算完最新的那一版要等好幾分鐘"""
    with db() as con:
        if not con.execute("SELECT 1 FROM photos WHERE album_id=? AND photo_id=?", (album_id, photo_id)).fetchone():
            return "drop"
        head = con.execute("SELECT commit_id FROM retouch_heads WHERE album_id=? AND photo_id=? AND active=1", (album_id, photo_id)).fetchone()
        dev = con.execute("SELECT id, recipe FROM develop_commits WHERE album_id=? AND photo_id=? ORDER BY seq DESC LIMIT 1",
                          (album_id, photo_id)).fetchone() if look else None
    head = head["commit_id"] if head and RETOUCH else ""
    if look:
        if render_base(album_id, photo_id, look).name != base.name:     # 排隊的時候預覽或 app 的成品傳上來了：這個檔名不會再被用到
            return "drop"
        if dev and develop_edits(dev["recipe"]) and look_id(dev["id"], head) == look:
            return "now"
    elif head == commit:
        return "now"
    return "later" if _wanted_by_export(album_id, photo_id, look or commit) else "drop"


def _render_loop():
    def check(wanted) -> str:
        try:
            return wanted()
        except Exception as e:           # 查不出來就照算，不要因此漏掉
            print(f"render: {e!r}", flush=True)
            return "now"

    while True:
        item, second = _render_q.get()
        base, job, wanted = item
        try:
            want = check(wanted)
            if want == "drop":
                _unlink(_sib(base, ".queued"))
                # 刪記號之前，可能正好有人又要這一份（還原修容、開打包），看到記號以為排著就沒再排：刪完再看一次
                want = check(wanted)
                if want == "drop":
                    continue
                _sib(base, ".queued").write_text(str(os.getpid()))
            if want == "later" and not second:
                _render_q.put(item, later=True)
                continue
            if want == "now":
                _render_q.ran_current()
            job()
        except Exception as e:
            print(f"render: {e!r}", flush=True)


def _enqueue(base: Path, job, wanted):
    """wanted()：輪到的時候才問還要不要算（見 _render_wanted）"""
    base.parent.mkdir(parents=True, exist_ok=True)
    _sib(base, ".queued").write_text(str(os.getpid()))
    _render_q.put((base, job, wanted))
    with _render_guard:
        while len(_render_threads) < RENDER_WORKERS:
            t = threading.Thread(target=_render_loop, daemon=True, name="render")
            t.start()
            _render_threads.append(t)


def render_enqueue(album_id: int, photo_id: str, info: dict, retry: bool = False):
    look, base = info["look"], render_base(album_id, photo_id, info["look"])
    st, _ = render_state(album_id, photo_id, look)
    if st == "failed" and retry:
        _unlink(_sib(base, ".err"))
        st = "none"
    if st != "none":
        return
    rtouch = (info["retouch"], info["retouch_state"]) if info.get("retouch") else None
    done = render_path(album_id, photo_id, look, "o")
    work = _render_work(album_id, photo_id, look, info["recipe"], rtouch)      # 檔名在排隊的當下就決定，和 base、done 是同一份
    _enqueue(base, lambda: _run_job(base, done, work), lambda: _render_wanted(album_id, photo_id, base, look=look))


# ---------- 背景補算 ----------
# 調色版原本是有人點開（或按打包）才算：舊相簿裡調過色的照片，要一張一張點開等才下載得到。
# 這裡在背景把「現在這份編輯還沒有調色版」的照片補上。規則：
# - 整台只有一個行程在補（uvicorn 開兩個 worker，搶 backfill.lock），一次一張，不進排隊。
# - 有人在等（點開照片、打包、修容輸出都會留 .queued）就先讓：補算只在沒人排隊的時候拿下一張。
# - 磁碟快滿就停（有設總量上限的話，快到上限也停：再算下去清理會把別的刪掉，等於白算）。
# - 剛存的調色先等一下 app 的預覽（照它校正白平衡），不然算完預覽才到又要重算一次。

_backfill_failed: set = set()      # 這次開機補算失敗過的（照片太大、讀不出來…），不要每小時再撞一次


def _someone_waiting() -> bool:
    """有沒有別人排著要算（調色版或修容輸出）。行程已經不在的 .queued 是當掉留下的，順手清掉"""
    for folder in (render_dir(), DATA_DIR / "retouch"):
        for q in folder.glob("*/*.queued") if folder.is_dir() else ():
            if _pid_alive(q):
                return True
            _unlink(q)
    return False


def render_cache_bytes() -> int:
    total = 0
    for f in render_dir().glob("*/*.jpg") if render_dir().is_dir() else ():
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total


def backfill_pending(grace: float = BACKFILL_GRACE) -> list:
    """還沒有調色版的照片：[(album_id, photo_id, info)]"""
    now, out = time.time(), []
    with db() as con:
        albums = [r["id"] for r in con.execute("SELECT id FROM albums ORDER BY id DESC")]     # 新的相簿先
        for album_id in albums:
            present = {r["photo_id"] for r in con.execute("SELECT photo_id FROM photos WHERE album_id=?", (album_id,))}
            for photo_id, info in render_infos(con, album_id).items():
                if photo_id not in present:
                    continue
                look = info["look"]
                done = render_path(album_id, photo_id, look, "o")
                if done.exists():
                    continue
                if (album_id, photo_id, done.name) in _backfill_failed:
                    continue
                if not render_reference(album_id, photo_id, look) and now - (info.get("at") or 0) < grace:
                    continue
                if render_state(album_id, photo_id, look)[0] != "none":
                    continue
                out.append((album_id, photo_id, info))
    return out


def backfill_blocked() -> Optional[str]:
    """現在不該補算的原因（沒有就回 None）"""
    if RENDER_CACHE_BYTES and render_cache_bytes() > RENDER_CACHE_BYTES * 0.85:
        return f"調色版快到設定的上限了（CULLDROP_RENDER_CACHE_GB={RENDER_CACHE_BYTES / 1024**3:g}；拿掉或設 0 就不限）"
    if shutil.disk_usage(DATA_DIR).free < MIN_FREE + (1 << 30):
        return "磁碟空間快不夠了"
    return None


def backfill_one(album_id: int, photo_id: str, info: dict) -> str:
    """算一張（已經有別人在算、算好了就不重做）。回傳做完的狀態"""
    look, base = info["look"], render_base(album_id, photo_id, info["look"])
    done = render_path(album_id, photo_id, look, "o")
    rtouch = (info["retouch"], info["retouch_state"]) if info.get("retouch") else None
    base.parent.mkdir(parents=True, exist_ok=True)
    _run_job(base, done, _render_work(album_id, photo_id, look, info["recipe"], rtouch))
    st, reason = _file_state(done, base)
    if st == "failed" and reason != "source_missing":
        _backfill_failed.add((album_id, photo_id, done.name))
    return st


def backfill_once(grace: float = BACKFILL_GRACE, limit: Optional[int] = None, wait=None, started=None) -> dict:
    """巡一遍：把還沒有調色版的補上。wait()：輪到下一張之前先等沒人排隊；started(幾張)：有東西要補時先說一聲（背景執行緒用）。
    回傳 {"pending": 巡的時候還缺幾張, "done": 這次算好幾張, "failed": 幾張失敗, "blocked": 停下來的原因或 None}"""
    todo = backfill_pending(grace)
    out = {"pending": len(todo), "done": 0, "failed": 0, "blocked": None}
    if todo and started:
        started(len(todo))
    for album_id, photo_id, info in todo[:limit]:
        if wait:
            wait()
        out["blocked"] = backfill_blocked()
        if out["blocked"]:
            break
        # 排到的時候編輯可能又改了、照片可能刪了：重查一次，不是原本那一份就跳過（下一輪會看到新的）
        with db() as con:
            now = render_infos(con, album_id).get(photo_id)
        if not now or now["look"] != info["look"] or render_state(album_id, photo_id, info["look"])[0] != "none":
            continue
        st = backfill_one(album_id, photo_id, now)
        if st in ("done", "failed"):        # 算到一半照片被刪的不算失敗
            out[st] += 1
    return out


def backfill_worker():
    render_dir().mkdir(parents=True, exist_ok=True)
    lock = open(render_dir() / "backfill.lock", "w")
    while True:                         # 整台只要一個行程補；拿著鎖的行程不在了，另一個會接手
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            time.sleep(30)

    def wait_idle():
        time.sleep(0.5)                 # 剛算完一張：先讓在等的人搶到位子
        while _someone_waiting():
            time.sleep(1)

    time.sleep(min(RENDER_BACKFILL, 20))
    said = None
    while True:
        try:
            r = backfill_once(wait=wait_idle, started=lambda n: said or print(f"backfill: 有 {n} 張調色版要補算", flush=True))
            note = r["blocked"] or (f"補算了 {r['done']} 張調色版" + (f"，{r['failed']} 張做不出來" if r["failed"] else "") if r["done"] or r["failed"] else None)
            if note and note != said:
                print(f"backfill: {note}", flush=True)
            said = note if r["blocked"] else None
            render_sweep()                  # 沒有人要求算圖的時候也要定期清（自己會看間隔）
        except Exception as e:
            print(f"backfill: {e!r}", flush=True)
        time.sleep(RENDER_BACKFILL)


def retouch_enqueue(album_id: int, photo_id: str, commit: str, state: dict):
    o = retouch_path(album_id, photo_id, commit, "o")
    if retouch_state_file(album_id, photo_id, commit)[0] != "none":
        return
    base = o.with_suffix("")
    _enqueue(base, lambda: _run_job(base, o, lambda: retouch_files(album_id, photo_id, commit, state)),
             lambda: _render_wanted(album_id, photo_id, base, commit=commit))


def render_infos(con, album_id: int) -> dict:
    """有調色的照片 → 這一份要做的東西（調色最新那一筆、配方、修容最新那一筆和它的狀態、look）"""
    heads = develop_heads(con, album_id)
    rheads = retouch_active(con, album_id, with_state=True)
    out = {}
    for photo_id, dev in heads.items():
        row = con.execute("SELECT recipe, created_at FROM develop_commits WHERE album_id=? AND id=?", (album_id, dev)).fetchone()
        rt = rheads.get(photo_id)
        out[photo_id] = {"develop": dev, "recipe": json.loads(row["recipe"]), "retouch": rt[0] if rt else None,
                         "retouch_state": rt[1] if rt else None, "look": look_id(dev, rt[0] if rt else ""), "at": row["created_at"]}
    return out


def render_json(key: str, album_id: int, photo_id: str, info: Optional[dict]) -> dict:
    if not info:
        return {"photo_id": photo_id, "develop": None, "state": "none"}
    st, reason = render_state(album_id, photo_id, info["look"])
    tag = render_tag(album_id, photo_id, info["look"])
    out = {"photo_id": photo_id, "develop": info["develop"], "retouch": info["retouch"], "look": info["look"],
           "version": dev_render.VERSION, "tag": tag, "recipe": info["recipe"],
           **dev_render.analyze(info["recipe"], matched=tag.endswith("m")), "state": st}
    if tag == FINAL_TAG:
        out["skipped"] = []      # app 自己算的：所有效果都在
    if reason:
        out["reason"] = reason
    if st == "done":
        out["urls"] = {k: f"/media/{key}/render/{info['look']}/{k}/{photo_id}?v={tag}" for k in RENDER_KINDS}
    return out


def _render_info_one(key: str, photo_id: str):
    with db() as con:
        a = develop_photo(con, key, photo_id)
        if photo_id not in develop_heads(con, a["id"]):
            return a, None
        return a, render_infos(con, a["id"]).get(photo_id)


@app.get("/api/share/{key}/render/{photo_id}")
def render_get(key: str, photo_id: str):
    """不用 token：這張照片現在的調色配方、網頁上做不到的項目（skipped）、調色版的狀態。只看不排隊。"""
    a, info = _render_info_one(key, photo_id)
    return render_json(key, a["id"], photo_id, info)


@app.post("/api/share/{key}/render/{photo_id}")
def render_post(key: str, photo_id: str):
    """排隊做這張的調色版（已經在做、做好了就不會重做；失敗過的會重試）。回傳和 GET 一樣。"""
    a, info = _render_info_one(key, photo_id)
    if not info:
        raise HTTPException(404, "這張照片沒有調色")
    render_enqueue(a["id"], photo_id, info, retry=True)
    return render_json(key, a["id"], photo_id, info)


@app.api_route("/media/{key}/render/{look}/{kind}/{photo_id}", methods=["GET", "HEAD"])
def render_media(key: str, look: str, kind: str, photo_id: str, v: str = ""):
    """調色版（o 原尺寸 JPG，下載檔名 <原檔名>_edit.jpg；p 長邊 2048）。網址帶 look，內容不變。
    ?v=app：只要 app 傳上來的成品，沒有就 404（app 用：有成品才抓，不然自己算，不拿伺服器的近似版）。"""
    if kind not in RENDER_KINDS or not COMMIT_RE.match(look) or not SHA_RE.match(photo_id):
        raise HTTPException(404)
    with db() as con:
        a = develop_photo(con, key, photo_id)
        r = con.execute("SELECT filename FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
    path = final_path(a["id"], photo_id, look, kind) if v == FINAL_TAG else render_path(a["id"], photo_id, look, kind)
    if not path.exists():
        raise HTTPException(404, "調色版還沒做好")
    try:
        os.utime(path)          # 清理照最後使用時間
    except OSError:
        pass
    return FileResponse(path, media_type="image/jpeg", headers=IMMUTABLE, filename=edit_name(r["filename"]) if kind == "o" else None)


def render_current() -> Optional[set]:
    """現在這份編輯對應的調色版（檔名不含 _o.jpg / _p.jpg 的那一段）。查不出來回 None"""
    try:
        with db() as con:
            out = set()
            for r in con.execute("SELECT id FROM albums"):
                present = {x["photo_id"] for x in con.execute("SELECT photo_id FROM photos WHERE album_id=?", (r["id"],))}
                for photo_id, info in render_infos(con, r["id"]).items():
                    if photo_id in present:
                        out.add(render_base(r["id"], photo_id, info["look"]).name)
            return out
    except Exception as e:
        print(f"render sweep: {e!r}", flush=True)
        return None


def photo_files_sweep():
    """定期清：照片已經刪掉的檔案（舊版刪照片時漏掉的、程序當掉沒清到的）、過期的失敗記號、當掉時留下的記號和暫存檔。
    先列檔案再查資料庫：列的時候在、查的時候照片不在，才算沒人要。查不出來就什麼都不刪；檔名不認得的不碰"""
    now, found = time.time(), []
    for root in photo_file_roots():
        for p in root.glob("[0-9a-f][0-9a-f]/*") if root.is_dir() else ():
            m = PHOTO_FILE_RE.match(p.name)
            if m:
                found.append((p, m[1], int(m[2])))
    try:
        with db() as con:
            present = {(r["photo_id"], r["album_id"]) for r in con.execute("SELECT photo_id, album_id FROM photos")}
    except Exception as e:
        print(f"render sweep: {e!r}", flush=True)
        return
    gone: dict = {}
    for p, photo_id, album_id in found:
        if (photo_id, album_id) not in present:
            gone.setdefault(album_id, set()).add(photo_id)
            continue
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue
        if ((p.suffix == ".err" and age > RENDER_ERR_HOURS * 3600) or (p.suffix in (".tmp", ".up", ".lock") and age > 86400)
                or (p.suffix == ".queued" and age > 60 and not _pid_alive(p))):
            _unlink(p)
    for album_id, ids in gone.items():
        photo_files_forget(album_id, ids)


def render_sweep(force: bool = False):
    """清理調色版。現在這份編輯的調色版是成品，一直留著；已經用不到的（編輯改過、管線改版、補上校正之前的那一份）
    超過 RENDER_CACHE_DAYS 沒人拿就刪。有設 RENDER_CACHE_BYTES 才看總量：超過就刪到 90%，先刪用不到的，再從最久沒用的刪。
    打包工作留 EXPORT_KEEP_HOURS。"""
    now = time.time()
    if not force and now - _render_swept[0] < 600:
        return
    _render_swept[0] = now
    photo_files_sweep()
    root = render_dir()
    if not root.is_dir():
        return
    current = render_current()
    items = []
    for o in root.glob("*/*_o.jpg") if current is not None else ():      # 查不出哪些還在用就什麼都不刪
        base = o.with_name(o.name[:-6])
        try:
            st = o.stat()
            size = st.st_size + sum(p.stat().st_size for p in (_sib(base, "_p.jpg"),) if p.exists())
        except OSError:
            continue
        items.append((base.name in current, st.st_mtime, size, base))
    total = sum(i[2] for i in items)
    trimming = bool(RENDER_CACHE_BYTES) and total > RENDER_CACHE_BYTES
    for keep, mtime, size, base in sorted(items, key=lambda i: i[:2]):   # 用不到的排前面，再照最後使用時間
        if trimming and total <= RENDER_CACHE_BYTES * 0.9:
            trimming = False
        if trimming or (not keep and now - mtime > RENDER_CACHE_DAYS * 86400):
            for k in RENDER_KINDS:
                _unlink(_sib(base, f"_{k}.jpg"))
            total -= size
    shaped_sweep()
    for j in (root / "jobs").glob("*.json") if (root / "jobs").is_dir() else ():
        try:
            if now - j.stat().st_mtime > EXPORT_KEEP_HOURS * 3600:
                _unlink(j)
        except OSError:
            pass


# 打包下載（調色版）：先 POST 開一個打包工作，伺服器把要調色/修容的照片全部排隊做好，
# 頁面輪詢 GET 看進度，全部做完（成功或失敗）才下載 zip。失敗的照片只放原圖，清單在 failed 裡。

def export_path(job: str) -> Path:
    return render_dir() / "jobs" / f"{job}.json"


def export_ensure(album_id: int, data: dict):
    """還沒做也沒在排隊的（重開機、快取被清掉）補排"""
    for e in data["entries"]:
        if e.get("gone"):
            continue
        if e.get("look"):
            render_enqueue(album_id, e["id"], e)
        elif e.get("retouch"):
            retouch_enqueue(album_id, e["id"], e["retouch"], e["retouch_state"])


def export_json(key: str, job: str, album_id: int, data: dict) -> dict:
    done, pending, failed, edited = 0, 0, [], 0
    for e in data["entries"]:
        if e.get("gone"):
            st, reason = "failed", "source_missing"
        elif e.get("look"):
            st, reason = render_state(album_id, e["id"], e["look"])
        elif e.get("retouch"):
            st, reason = retouch_state_file(album_id, e["id"], e["retouch"])
        else:
            st, reason = "done", None
        if st == "done":
            done += 1
            edited += bool(e.get("look") or e.get("retouch"))
        elif st == "failed":
            failed.append({"id": e["id"], "filename": e["filename"], "reason": reason})
        else:
            pending += 1
    out = {"job": job, "state": "rendering" if pending else "done", "total": len(data["entries"]), "done": done,
           "pending": pending, "edited": edited, "failed": failed}
    if not pending:
        out["zip"] = f"/api/share/{key}/export/{job}/zip"
    return out


def _export_load(con, key: str, job: str):
    a, visible, title = share_view(con, key)
    if not re.fullmatch(r"[0-9a-f]{16}", job) or not export_path(job).exists():
        raise HTTPException(404, "沒有這個打包工作")
    data = json.loads(export_path(job).read_text())
    if data["album"] != a["id"]:
        raise HTTPException(404, "沒有這個打包工作")
    # 人物連結只看得到自己的照片：別的連結（整本相簿）開的工作 id 不能拿來查進度或下載
    if visible is not None and any(e["id"] not in visible for e in data["entries"]):
        raise HTTPException(404, "沒有這個打包工作")
    # 開了打包之後才被刪的照片：算不出來、檔案也清掉了，記成失敗，不然會一直補排，進度永遠到不了
    present = {r["photo_id"] for r in con.execute("SELECT photo_id FROM photos WHERE album_id=?", (a["id"],))}
    for e in data["entries"]:
        e["gone"] = e["id"] not in present
    return a, title, data


@app.post("/api/share/{key}/export")
def export_start(key: str, min_stars: int = 0, src: str = "edit", size: str = "original", aspect: str = "original",
                 frame: str = "none", lens: str = "1", date: str = "1"):
    """開打包工作（JPG：原圖＋調色版 _edit.jpg／只有修容的 _retouch.jpg）。同樣的照片和版本拿到同一個 job。
    有給輸出設定（size／aspect／frame，見 shape.py）：每張只放一個檔，照設定裁、加框、縮（src=edit 用編輯後的、orig 用原圖）"""
    opts = shape_params(src, size, aspect, frame, lens, date)
    orig_only = src == "orig" and not opts.plain
    with db() as con:
        a, visible, _ = share_view(con, key)
        rows = con.execute(f"SELECT * FROM photos WHERE album_id=? {ORDER}", (a["id"],)).fetchall()
        infos = render_infos(con, a["id"])
        rheads = retouch_active(con, a["id"], with_state=True)
    rows = [r for r in rows if (r["stars"] or 0) >= min_stars and (visible is None or r["photo_id"] in visible)]
    if not rows:
        raise HTTPException(404, "沒有可下載的檔案")
    entries = []
    for r in rows:
        e = {"id": r["photo_id"], "filename": r["filename"]}
        if orig_only:
            pass
        elif r["photo_id"] in infos:
            e.update(infos[r["photo_id"]])
        elif r["photo_id"] in rheads:
            e["retouch"], e["retouch_state"] = rheads[r["photo_id"]]
        entries.append(e)
    shape_q = None if opts.plain else opts.query() + f"&src={'orig' if orig_only else 'edit'}"
    sig = json.dumps([a["id"], min_stars, [(e["id"], e.get("look"), e.get("retouch")) for e in entries], shape_q])
    job = hashlib.sha256(sig.encode()).hexdigest()[:16]
    data = {"album": a["id"], "min_stars": min_stars, "entries": entries, "created": time.time(), "shape": shape_q}
    p = export_path(job)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = _sib(p, ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, p)
    export_ensure(a["id"], data)
    return export_json(key, job, a["id"], data)


@app.get("/api/share/{key}/export/{job}")
def export_status(key: str, job: str):
    with db() as con:
        a, _, data = _export_load(con, key, job)
    export_ensure(a["id"], data)
    return export_json(key, job, a["id"], data)


@app.get("/api/share/{key}/export/{job}/zip")
def export_zip(key: str, job: str):
    with db() as con:
        a, title, data = _export_load(con, key, job)
    if export_json(key, job, a["id"], data)["pending"]:
        raise HTTPException(409, "打包還沒準備好")
    items, seen = [], set()

    def add(name, path):
        items.append((name if name not in seen else f"{e['id'][:8]}_{name}", path))
        seen.add(name)
    opts = _shape_opts(data.get("shape"))
    for e in data["entries"]:
        if e.get("gone"):
            continue
        if opts:
            # 有輸出設定：每張一個檔（編輯後的做好了就用它，做不出來用原圖），打包到這張時才裁、加框、縮
            if e.get("look") and render_path(a["id"], e["id"], e["look"], "o").exists():
                source, tag = render_path(a["id"], e["id"], e["look"], "o"), "r" + e["look"]
            elif e.get("retouch") and retouch_path(a["id"], e["id"], e["retouch"], "o").exists():
                source, tag = retouch_path(a["id"], e["id"], e["retouch"], "o"), "t" + e["retouch"]
            else:
                source, tag = original_path(e["id"]), "o"
            # 檔名：真的是調色版／修容版才叫 _edit.jpg；用原圖做的（沒編輯過、或調色版做不出來）維持原檔名，
            # 不然客戶會把算圖失敗那張當成調色版
            name = e["filename"] if tag == "o" else edit_name(e["filename"])
            add(name, lambda a=a["id"], p=e["id"], s=source, t=tag: shaped_file(a, p, s, t, opts))
            continue
        add(e["filename"], original_path(e["id"]))
        if e.get("look"):
            add(edit_name(e["filename"]), render_path(a["id"], e["id"], e["look"], "o"))       # 失敗的不存在，_zip_stream 會略過
        elif e.get("retouch"):
            add(retouch_name(e["filename"]), retouch_path(a["id"], e["id"], e["retouch"], "o"))
    zipname = title + (f"_{data['min_stars']}star" if data["min_stars"] else "") + ".zip"
    return StreamingResponse(_zip_stream(items), media_type="application/zip",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(zipname)}"})


# ---------- 輸出設定（下載前選尺寸、比例、相機資訊邊框）----------
# 和 app 的「輸出」同一套（shape.py）。成品放 render/shaped/，同一份來源＋設定只做一次，SHAPED_KEEP_HOURS 沒人拿就刪。

SHAPE_WORKERS = max(1, int(os.environ.get("CULLDROP_SHAPE_WORKERS", "1")))   # 整台同時做幾張原尺寸的（60MP 約 600 MB；跨 worker 算）
SHAPE_SLOTS = threading.BoundedSemaphore(2)    # FB 優化輸出、預覽（約 150 MB 以下）：每個 worker 同時兩張
SHAPED_KEEP_HOURS = 72
SHAPE_PREVIEW_EDGE = 1000


def shape_params(src: str, size: str, aspect: str, frame: str, lens: str, date: str) -> shaping.Options:
    """網址上的輸出設定。寫錯的（size=xx）回 400：當成預設的話，對方以為拿到縮過的，其實是原尺寸"""
    if src not in ("edit", "orig"):
        raise HTTPException(400, "輸出設定不正確（src）")
    try:
        return shaping.Options.parse(size, aspect, frame, lens, date, strict=True)
    except ValueError as e:
        raise HTTPException(400, f"輸出設定不正確（{e}）")


def _shape_opts(q: Optional[str]) -> Optional[shaping.Options]:
    if not q:
        return None
    from urllib.parse import parse_qs
    d = {k: v[0] for k, v in parse_qs(q).items()}
    o = shaping.Options.parse(d.get("size", "original"), d.get("aspect", "original"), d.get("frame", "none"), d.get("lens", "1"), d.get("date", "1"))
    return None if o.plain else o


@contextmanager
def _shape_slot(opts: shaping.Options, preview: bool = False):
    """原尺寸的要搶整台共用的 slot 檔鎖（和調色版的渲染一樣跨 worker 算，2 GB 的 LXC 才不會被一起做的幾張撐爆）；
    FB 優化輸出和預覽很小，每個 worker 限兩張就好"""
    with SHAPE_SLOTS:
        if preview or opts.size != "original":
            yield
            return
        d = render_dir() / "shaped"
        d.mkdir(parents=True, exist_ok=True)
        while True:
            for i in range(SHAPE_WORKERS):
                f = open(d / f"slot{i}.lock", "w")
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    f.close()
                    continue
                try:
                    yield
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
                    f.close()
                return
            time.sleep(0.2)


def shaped_file(album_id: int, photo_id: str, source: Path, src_tag: str, opts: shaping.Options) -> Path:
    """照設定做好的檔（已經有就直接用）。拍攝資訊一律讀原圖的 EXIF（調色版、修容版的可能不完整）"""
    out = render_dir() / "shaped" / photo_id[:2] / f"{photo_id}_{album_id}_{src_tag}_{opts.tag}.jpg"
    if out.exists():
        try:
            os.utime(out)
        except OSError:
            pass
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _shape_slot(opts):
            if not out.exists():
                data = shaping.shape(source, opts, shaping.ShotInfo.read(original_path(photo_id)))
                tmp = _sib(out, f".{secrets.token_hex(4)}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, out)
    except FileNotFoundError:
        still_here(album_id, photo_id)
        raise
    still_here(album_id, photo_id)
    return out


def shaped_sweep():
    root = render_dir() / "shaped"
    if not root.is_dir():
        return
    now = time.time()
    for f in root.glob("*/*.jpg"):
        try:
            if now - f.stat().st_mtime > SHAPED_KEEP_HOURS * 3600:
                _unlink(f)
        except OSError:
            pass


def shape_source(con, album_id: int, photo_id: str, src: str, kind: str = "o"):
    """要拿來輸出的那一張：(檔案, 版本代號, 是不是編輯後的)。src=edit：調色版（做好的）→ 修容版 → 原圖；orig：原圖。
    kind=p 給預覽用的小圖。調色版還沒做好回 409（頁面要先等 /render 做好）"""
    if src != "orig":
        info = render_infos(con, album_id).get(photo_id)
        if info:
            if kind == "p":
                look = look_path(album_id, photo_id, info["look"], "p")       # app 算的預覽：顏色一定對
                if look.exists():
                    return look, "l" + info["look"], True
            st, _ = render_state(album_id, photo_id, info["look"])
            if st == "done":
                return render_path(album_id, photo_id, info["look"], kind), "r" + info["look"], True
            if st != "failed":
                raise HTTPException(409, "調色版還沒做好")
        rheads = retouch_active(con, album_id, with_state=True)
        if photo_id in rheads:
            commit, state = rheads[photo_id]
            return retouch_files(album_id, photo_id, commit, state)[kind], "t" + commit, True
    if kind == "p":
        p = derived_path(photo_id, "p")
        if not p.exists():
            make_derivatives(original_path(photo_id), photo_id)
        return p, "op", False
    return original_path(photo_id), "o", False


@app.api_route("/shaped/{key}/{photo_id}", methods=["GET", "HEAD"])
def shaped_media(key: str, photo_id: str, src: str = "edit", size: str = "original", aspect: str = "original",
                 frame: str = "none", lens: str = "1", date: str = "1", preview: int = 0):
    """下載用：照輸出設定做好的 JPG（來源是調色版／修容版時檔名 <原檔名>_edit.jpg，來源是原圖時用原檔名）。設定什麼都沒動就直接給那張原檔。
    preview=1：設定畫面的預覽（小圖、不留快取）"""
    if not SHA_RE.match(photo_id):
        raise HTTPException(404)
    opts = shape_params(src, size, aspect, frame, lens, date)
    with db() as con:
        a, visible, _ = share_view(con, key)
        r = con.execute("SELECT filename FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
        if not r or (visible is not None and photo_id not in visible):
            raise HTTPException(404)
        source, tag, edited = shape_source(con, a["id"], photo_id, src, "p" if preview else "o")
    if not source.exists():
        raise HTTPException(404)
    no_store = {"Cache-Control": "no-store"}
    if preview:
        info = shaping.ShotInfo.read(original_path(photo_id))
        with _shape_slot(opts, preview=True):
            data = shaping.shape(source, opts, info, max_edge=SHAPE_PREVIEW_EDGE)
        # 邊框上沒字可寫（截圖、EXIF 被清掉）：頁面要說一聲
        return Response(data, media_type="image/jpeg", headers={**no_store, "X-Culldrop-Shot-Info": "0" if info.empty else "1"})
    name = edit_name(r["filename"]) if edited else r["filename"]     # 用原圖做的（含調色版做不出來）維持原檔名，和打包一致
    if not opts.plain:
        source = shaped_file(a["id"], photo_id, source, tag, opts)
    return FileResponse(source, media_type="image/jpeg", headers=no_store, filename=name)


# ---------- 修容（捏臉）----------
# 給 cos 團照接力修容用：每個人在返圖頁挑自己的臉微調，存一次就是一筆紀錄，下一個人接著改。
# 不用 token（拿得到分享連結的人都能改），所以要設 CULLDROP_RETOUCH=1 才開。原圖永遠不動，隨時能還原到任何一筆。

RETOUCH_KINDS = {"o": ("jpg", 0, "JPEG"), "p": ("jpg", PREVIEW_EDGE, "JPEG"), "t": ("webp", THUMB_EDGE, "WEBP"), "s": ("webp", SMALL_EDGE, "WEBP")}
RETOUCH_MAX_BODY = 512 * 1024
RETOUCH_KEEP = 500             # 每張照片留最近幾筆紀錄
RETOUCH_RATE = (30, 60.0)      # 每個 IP 多久內最多存幾次（存檔、還原）
# 補特徵點是返圖頁打開照片時自動送的，使用者沒按任何東西：另外計，不能吃掉使用者存檔的額度。
# 每次最多 3 張臉、不產生紀錄，所以給寬一點。
RETOUCH_LANDMARKS_RATE = (120, 60.0)
COMMIT_RE = re.compile(r"^[0-9a-f]{12}$")
_retouch_hits: dict = {}
_retouch_render = threading.Semaphore(1)   # 原尺寸輸出吃記憶體，一次一張

# 瀏覽器端找臉、抓特徵點、分割人像用的 MediaPipe（Apache-2.0）。檔案大（約 45MB）不放進 repo：第一次用到時下載到資料目錄，用 SHA-256 核對。
# 照片不會離開瀏覽器與這台伺服器；下載的只有程式和模型。離線安裝可以自己把檔案放到 <資料目錄>/vendor/<版本>/。
RETOUCH_VENDOR_VERSION = "mediapipe-1.2.3"
_NPM = "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@1.2.3"
_MODELS = "https://storage.googleapis.com/mediapipe-models"
RETOUCH_VENDOR = {
    "vision_bundle.mjs": (f"{_NPM}/vision_bundle.mjs", "fb0c02c296f44ce0cc324ba16bd646d8773eb4a7847db4019cc4d0430db7a9b5", "text/javascript"),
    "vision_wasm_internal.js": (f"{_NPM}/wasm/vision_wasm_internal.js", "2aa5fd3fdd3d8208cd7587df0bb19fb6925c4ea16a76dd025aedc1f64d6a6309", "text/javascript"),
    "vision_wasm_internal.wasm": (f"{_NPM}/wasm/vision_wasm_internal.wasm", "225bc06c0f51a9cf31fea0e9e0b0243e9e01fb5ef332cc1a7fa6656dbdfdaabf", "application/wasm"),
    "face_landmarker.task": (f"{_MODELS}/face_landmarker/face_landmarker/float16/1/face_landmarker.task", "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff", "application/octet-stream"),
    "blaze_face_short_range.tflite": (f"{_MODELS}/face_detector/blaze_face_short_range/float16/1/blaze_face_short_range.tflite", "b4578f35940bf5a1a655214a1cce5cab13eba73c1297cd78e1a04c2380b0152f", "application/octet-stream"),
    # 人像分割（哪裡是身體的皮膚）：身體膚色用。16MB，瀏覽器要用到身體的滑桿才會來拿
    # 人體骨架（肩膀、手肘、髖、膝在哪）：定出脖子的位置，以及身體那一組滑桿要動哪裡。9MB，調脖子或身體才會來拿
    "pose_landmarker_full.task": (f"{_MODELS}/pose_landmarker/pose_landmarker_full/float16/1/pose_landmarker_full.task", "5134a3aad27a58b93da0088d431f366da362b44e3ccfbe3462b3827a839011b1", "application/octet-stream"),
    "selfie_multiclass_256x256.tflite": (f"{_MODELS}/image_segmenter/selfie_multiclass_256x256/float32/1/selfie_multiclass_256x256.tflite", "c6748b1253a99067ef71f7e26ca71096cd449baefa8f101900ea23016507e0e0", "application/octet-stream"),
}

# MediaPipe 的 JS 會把使用紀錄（哪個 task、跑了幾次、花多久；不含照片）每 60 秒 POST 到 Google（odml.pa.googleapis.com/v1/log），
# 沒有選項可以關。我們給瀏覽器的是改過的版本：送紀錄的 flush() 直接清空不送，網址也拿掉。
# 改法是固定的字串替換，前後都核對 SHA-256；MediaPipe 換版本時要重新確認這兩段字串還在、重算 sha。
# 網址多一段 -nolog1：瀏覽器把舊網址的原版當 immutable 快取著，換網址才會重新來拿。舊網址（app 可能記著）也給改過的版本。
RETOUCH_VENDOR_PATH = f"{RETOUCH_VENDOR_VERSION}-nolog1"
RETOUCH_VENDOR_PATCH = {
    "vision_bundle.mjs": (
        [("flush(t,e){if(this.error)", "flush(t,e){this.i=[];t?.();return;if(this.error)"),
         ('url:"https://odml.pa.googleapis.com/v1/log"', 'url:""')],
        "8e6882ef75bc82d26ab2773b6bc5dceae5300f657c0515b2781024a8f6f7ce00",
    ),
}


def retouch_vendor(name: str) -> Path:
    url, sha, _ = RETOUCH_VENDOR[name]
    dst = DATA_DIR / "vendor" / RETOUCH_VENDOR_VERSION / name
    if dst.exists():
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dst.parent / f"{name}.lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)       # 兩個 worker 不要同時下載同一個檔
        try:
            if dst.exists():
                return dst
            tmp, h, size = dst.with_name(f"{name}.part"), hashlib.sha256(), 0
            req = urllib.request.Request(url, headers={"User-Agent": "culldrop-server"})
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as f:
                for chunk in iter(lambda: resp.read(1 << 16), b""):
                    size += len(chunk)
                    if size > 64 << 20:
                        raise ValueError(f"{name} 太大")
                    h.update(chunk)
                    f.write(chunk)
            if h.hexdigest() != sha:
                _unlink(tmp)
                raise ValueError(f"{name} 的 SHA-256 不符")
            os.replace(tmp, dst)
        finally:
            _unlink(lock_path)
    return dst


def retouch_vendor_served(name: str) -> Path:
    """給瀏覽器的檔案：大部分就是原檔；RETOUCH_VENDOR_PATCH 裡的用原檔改出一份 <名字>.nolog（拿掉送去 Google 的使用紀錄）。"""
    src = retouch_vendor(name)
    if name not in RETOUCH_VENDOR_PATCH:
        return src
    edits, sha = RETOUCH_VENDOR_PATCH[name]
    dst = src.with_name(f"{name}.nolog")
    if dst.exists():
        return dst
    text = src.read_text(encoding="utf-8")
    for old, new in edits:
        if text.count(old) != 1:
            raise ValueError(f"{name} 找不到要改的地方（MediaPipe 換版本了？）")
        text = text.replace(old, new)
    data = text.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError(f"{name} 改完的 SHA-256 不符")
    tmp = dst.with_name(f"{dst.name}.{secrets.token_hex(4)}.part")
    tmp.write_bytes(data)
    os.replace(tmp, dst)
    return dst


_retouch_vendor_warmed = threading.Event()


def retouch_vendor_warm():
    """第一次有人開修容時，在背景把全部的檔案抓好：瀏覽器是一個一個來要的，先抓起來後面就不用等。"""
    for name in RETOUCH_VENDOR:
        try:
            retouch_vendor(name)
        except Exception as e:
            print(f"retouch: 下載 {name} 失敗：{e}", flush=True)


@app.api_route("/vendor/{version}/{name}", methods=["GET", "HEAD"])
def vendor_file(version: str, name: str):
    # 舊網址（RETOUCH_VENDOR_VERSION）也收：舊版返圖頁、app 記著的 vendor 還是這個
    if not RETOUCH or version not in (RETOUCH_VENDOR_PATH, RETOUCH_VENDOR_VERSION) or name not in RETOUCH_VENDOR:
        raise HTTPException(404)
    if not _retouch_vendor_warmed.is_set():
        _retouch_vendor_warmed.set()
        threading.Thread(target=retouch_vendor_warm, daemon=True, name="retouch-vendor").start()
    try:
        path = retouch_vendor_served(name)
    except Exception:
        raise HTTPException(503, "臉部模型下載失敗，伺服器要能連外網")
    return FileResponse(path, media_type=RETOUCH_VENDOR[name][2], headers=IMMUTABLE)


def retouch_path(album_id: int, photo_id: str, commit: str, kind: str) -> Path:
    return DATA_DIR / "retouch" / photo_id[:2] / f"{photo_id}_{album_id}_{commit}_{kind}.{RETOUCH_KINDS[kind][0]}"


def retouch_name(filename: str) -> str:
    return f"{Path(filename).stem}_retouch.jpg"


def retouch_forget(album_id: int, photo_id: str, keep=()):
    """刪掉這張照片輸出過的修容檔；keep 裡的那幾筆留著。"""
    folder = DATA_DIR / "retouch" / photo_id[:2]
    if not folder.is_dir():
        return
    kept = tuple(f"{photo_id}_{album_id}_{c}_" for c in keep if c)
    for p in folder.glob(f"{photo_id}_{album_id}_*"):
        if not p.name.startswith(kept or ("\0",)):
            _unlink(p)


def retouch_files(album_id: int, photo_id: str, commit: str, state: dict) -> dict:
    """這一筆修容後的檔案（原尺寸 o、預覽 p、縮圖 t / s）；還沒輸出過就現在做。"""
    paths = {k: retouch_path(album_id, photo_id, commit, k) for k in RETOUCH_KINDS}
    if paths["o"].exists():
        return paths
    paths["o"].parent.mkdir(parents=True, exist_ok=True)
    lock_path = paths["o"].with_suffix(".lock")
    try:
        with _retouch_render, open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)       # 兩個 worker 不要同時做同一張
            try:
                if not paths["o"].exists():
                    retouch.render(original_path(photo_id), state, paths["o"],
                                   [(paths[k], RETOUCH_KINDS[k][1], RETOUCH_KINDS[k][2]) for k in ("p", "t", "s")])
            finally:
                _unlink(lock_path)
    except FileNotFoundError:
        still_here(album_id, photo_id)
        raise
    still_here(album_id, photo_id)
    return paths


def retouch_warm(album_id: int, photo_id: str, commit: str, state: dict):
    try:
        retouch_files(album_id, photo_id, commit, state)
        with db() as con:
            head, _ = retouch_head(con, album_id, photo_id)
        if head != commit:      # 做的時候又有人存了新的（或照片刪了）：這份沒人要了
            retouch_forget(album_id, photo_id, keep=(head,))
    except Exception as e:
        print(f"retouch: 輸出 {photo_id[:12]} {commit} 失敗：{e}", flush=True)


def retouch_active(con, album_id: int, with_state: bool = False) -> dict:
    """這本相簿裡修過的照片 → 現在用的那一筆（with_state 時是 (id, 狀態)）。沒開修容就是空的。"""
    if not RETOUCH:
        return {}
    if not with_state:
        return {r["photo_id"]: r["commit_id"] for r in
                con.execute("SELECT photo_id, commit_id FROM retouch_heads WHERE album_id=? AND active=1", (album_id,))}
    return {r["photo_id"]: (r["id"], json.loads(r["state"])) for r in
            con.execute("SELECT h.photo_id, c.id, c.state FROM retouch_heads h JOIN retouch_commits c ON c.id=h.commit_id "
                        "WHERE h.album_id=? AND h.active=1", (album_id,))}


def retouch_photo(con, key: str, photo_id: str):
    """分享碼 + 照片 → (相簿, 照片)。沒開修容、這個連結看不到這張，都是 404。"""
    if not RETOUCH:
        raise HTTPException(404, "修容沒有開啟")
    if not SHA_RE.match(photo_id):
        raise HTTPException(404, "沒有這張照片")
    a, visible, _ = share_view(con, key)
    r = con.execute("SELECT * FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
    if not r or (visible is not None and photo_id not in visible):
        raise HTTPException(404, "沒有這張照片")
    return a, r


def retouch_head(con, album_id: int, photo_id: str):
    """(最新一筆的 id, 狀態)；沒修過是 (None, {})。"""
    row = con.execute("SELECT c.id, c.state FROM retouch_heads h JOIN retouch_commits c ON c.id=h.commit_id "
                      "WHERE h.album_id=? AND h.photo_id=?", (album_id, photo_id)).fetchone()
    return (row["id"], json.loads(row["state"])) if row else (None, {})


def retouch_state(con, album_id: int, photo_id: str, commit: str) -> dict:
    row = con.execute("SELECT state FROM retouch_commits WHERE id=? AND album_id=? AND photo_id=?", (commit, album_id, photo_id)).fetchone()
    if not row:
        raise HTTPException(404, "找不到這筆修容紀錄")
    return json.loads(row["state"])


def retouch_json(con, album_id: int, photo_id: str) -> dict:
    head, state = retouch_head(con, album_id, photo_id)
    rows = con.execute("SELECT id, parent, seq, author, message, kind, ref, changed, summary, created_at FROM retouch_commits "
                       "WHERE album_id=? AND photo_id=? ORDER BY seq DESC", (album_id, photo_id)).fetchall()
    commits = []
    for r in rows:
        summary = json.loads(r["summary"])
        # boxes：這一筆裡每張臉的位置。臉後來被重設、不在最新狀態裡了，返圖頁還是認得出紀錄講的是哪一張
        commits.append({"id": r["id"], "parent": r["parent"], "seq": r["seq"], "author": r["author"], "message": r["message"], "kind": r["kind"],
                        "ref": r["ref"], "changed": json.loads(r["changed"]), "params": summary.get("p", {}), "boxes": summary.get("b", {}), "at": r["created_at"]})
    # 特徵點：只回現在還修著的臉的。別台裝置拿到就能直接調那張臉，不用自己再找一次
    landmarks = {r["face_id"]: json.loads(r["points"]) for r in
                 con.execute("SELECT face_id, points FROM retouch_landmarks WHERE album_id=? AND photo_id=?", (album_id, photo_id)) if r["face_id"] in state}
    return {"head": head, "state": state, "commits": commits, "landmarks": landmarks}


RETOUCH_LANDMARKS = 478            # MediaPipe Face Landmarker 的點數（含虹膜）


def retouch_landmarks_clean(raw, aspect: float) -> dict:
    """存檔時帶來的特徵點：{臉 id: [x0, y0, …]}。格式不對的那幾張直接略過（不因為它讓整次存檔失敗）。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for fid, pts in list(raw.items())[:retouch.MAX_FACES]:
        if not isinstance(fid, str) or not retouch.FACE_ID_RE.match(fid) or not isinstance(pts, list) or len(pts) != RETOUCH_LANDMARKS * 2:
            continue
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in pts):
            continue
        if not all(-1 <= pts[i] <= 2 and -1 <= pts[i + 1] <= aspect + 1 for i in range(0, len(pts), 2)):
            continue
        out[fid] = [round(float(v), 6) for v in pts]
    return out


def retouch_landmarks_check(raw, aspect: float) -> dict:
    """補特徵點端點用：格式不對就 400 並說明哪裡不對（存檔帶的特徵點仍用上面那個寬鬆的，不因為它讓存檔失敗）。"""
    if not isinstance(raw, dict) or not raw:
        raise HTTPException(400, "特徵點資料要是「臉 id → 座標」的物件")
    if len(raw) > retouch.MAX_FACES:
        raise HTTPException(400, f"一次最多 {retouch.MAX_FACES} 張臉的特徵點")
    for fid, pts in raw.items():
        if not retouch.FACE_ID_RE.match(fid):
            raise HTTPException(400, f"臉的 id 格式不對：{fid[:40]}")
        if not isinstance(pts, list) or len(pts) != RETOUCH_LANDMARKS * 2:
            raise HTTPException(400, f"每張臉要有 {RETOUCH_LANDMARKS} 個特徵點（{RETOUCH_LANDMARKS * 2} 個數字）")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in pts):
            raise HTTPException(400, "特徵點座標要是數字")
        if not all(-1 <= pts[i] <= 2 and -1 <= pts[i + 1] <= aspect + 1 for i in range(0, len(pts), 2)):
            raise HTTPException(400, "特徵點超出照片範圍")
    return retouch_landmarks_clean(raw, aspect)


def retouch_landmarks_put(con, album_id: int, photo_id: str, landmarks: dict, state: dict, only_missing: bool = False) -> int:
    """記下這幾張臉的特徵點，回傳記了幾張。only_missing：已經有的不蓋（補舊資料用，存檔的人那一份才算數）。"""
    now, n = time.time(), 0
    tail = "DO NOTHING" if only_missing else "DO UPDATE SET points=excluded.points, updated_at=excluded.updated_at"
    for fid, pts in landmarks.items():
        if fid in state:          # 只記現在有修的臉
            cur = con.execute("INSERT INTO retouch_landmarks (album_id, photo_id, face_id, points, updated_at) VALUES (?,?,?,?,?) "
                              f"ON CONFLICT(album_id, photo_id, face_id) {tail}",
                              (album_id, photo_id, fid, json.dumps(pts, separators=(",", ":")), now))
            n += cur.rowcount if cur.rowcount > 0 else 0
    return n


def retouch_add(con, album_id: int, photo_id: str, parent, author: str, message: str, kind: str, ref, changed: list, state: dict) -> str:
    now = time.time()
    seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM retouch_commits WHERE album_id=? AND photo_id=?", (album_id, photo_id)).fetchone()[0]
    body = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    commit = hashlib.sha256(f"{album_id}\n{photo_id}\n{parent}\n{author}\n{message}\n{now}\n{body}".encode()).hexdigest()[:12]
    summary = json.dumps({"p": {fid: f["params"] for fid, f in state.items()}, "b": {fid: f["box"] for fid, f in state.items()}},
                         ensure_ascii=False, separators=(",", ":"))
    con.execute("INSERT INTO retouch_commits (id, album_id, photo_id, parent, seq, author, message, kind, ref, changed, summary, state, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (commit, album_id, photo_id, parent, seq, author, message, kind, ref, json.dumps(changed), summary, body, now))
    con.execute("INSERT INTO retouch_heads (album_id, photo_id, commit_id, active) VALUES (?,?,?,?) "
                "ON CONFLICT(album_id, photo_id) DO UPDATE SET commit_id=excluded.commit_id, active=excluded.active",
                (album_id, photo_id, commit, 1 if state else 0))
    con.execute("DELETE FROM retouch_commits WHERE album_id=? AND photo_id=? AND seq<=?", (album_id, photo_id, seq - RETOUCH_KEEP))
    con.execute("UPDATE albums SET updated_at=? WHERE id=?", (now, album_id))
    return commit


def retouch_author(value) -> str:
    name = " ".join("".join(ch for ch in str(value or "") if ch.isprintable()).split())
    if not 1 <= len(name) <= 24:
        raise HTTPException(400, "名字要 1～24 個字")
    return name


def retouch_throttle(request: Request, bucket: str = "save"):
    """bucket：save（存檔、還原）／landmarks（自動補特徵點），各算各的。"""
    limit, window = RETOUCH_LANDMARKS_RATE if bucket == "landmarks" else RETOUCH_RATE
    ip, now = client_ip(request), time.time()
    if len(_retouch_hits) > 10000:
        _retouch_hits.clear()
    rec = _retouch_hits.setdefault((bucket, ip), [0, now])
    if now - rec[1] > window:
        rec[0], rec[1] = 0, now
    rec[0] += 1
    if rec[0] > limit:
        raise HTTPException(429, "存得太頻繁，等一下再試", headers={"Retry-After": str(int(window))})


async def retouch_body(request: Request) -> dict:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > RETOUCH_MAX_BODY:
        raise HTTPException(413, "資料太大")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > RETOUCH_MAX_BODY:
            raise HTTPException(413, "資料太大")
    try:
        body = json.loads(bytes(buf) or b"{}")
    except ValueError:
        raise HTTPException(400, "修容資料格式錯誤")
    if not isinstance(body, dict):
        raise HTTPException(400, "修容資料格式錯誤")
    return body


def _retouch_commit_id(value):
    if value is not None and not (isinstance(value, str) and COMMIT_RE.match(value)):
        raise HTTPException(400, "修容資料格式錯誤")
    return value


@app.get("/api/share/{key}/retouch/{photo_id}")
def retouch_get(key: str, photo_id: str, head: str = ""):
    """這張照片的修容：最新狀態 + 紀錄。帶 ?head=<手上那筆> 而且沒變時只回 unchanged（返圖頁用來輪詢）。"""
    with db() as con:
        a, _ = retouch_photo(con, key, photo_id)
        if head:
            cur = con.execute("SELECT commit_id FROM retouch_heads WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
            if cur and cur["commit_id"] == head:
                return {"head": head, "unchanged": True}
        return retouch_json(con, a["id"], photo_id)


@app.get("/api/share/{key}/retouch/{photo_id}/commits/{commit}")
def retouch_get_commit(key: str, photo_id: str, commit: str):
    if not COMMIT_RE.match(commit):
        raise HTTPException(404, "找不到這筆修容紀錄")
    with db() as con:
        a, _ = retouch_photo(con, key, photo_id)
        return {"id": commit, "state": retouch_state(con, a["id"], photo_id, commit)}


def _retouch_save(key: str, photo_id: str, body: dict):
    author = retouch_author(body.get("author"))
    message = " ".join("".join(ch for ch in str(body.get("message") or "") if ch.isprintable()).split())[:120]
    parent = _retouch_commit_id(body.get("parent"))
    raw = body.get("faces")
    if not isinstance(raw, dict) or not raw or len(raw) > retouch.MAX_FACES:
        raise HTTPException(400, "修容資料格式錯誤")
    with db() as con:
        con.execute("BEGIN IMMEDIATE")     # 兩個人同時存：一個一個來，後到的接在先到的後面
        a, r = retouch_photo(con, key, photo_id)
        if not r["width"] or not r["height"]:
            raise HTTPException(400, "修容資料格式錯誤")
        now, changes = round(time.time(), 3), {}
        try:
            for fid, face in raw.items():
                if not isinstance(fid, str) or not retouch.FACE_ID_RE.match(fid):
                    raise retouch.Invalid("id")
                clean = None if face is None else retouch.clean_face(face, r["height"] / r["width"])
                if clean:
                    clean["by"], clean["at"] = author, now
                changes[fid] = clean
        except retouch.Invalid:
            raise HTTPException(400, "修容資料格式錯誤")
        head, head_state = retouch_head(con, a["id"], photo_id)
        if parent == head:
            base = head_state
        elif parent:
            row = con.execute("SELECT state FROM retouch_commits WHERE id=? AND album_id=? AND photo_id=?", (parent, a["id"], photo_id)).fetchone()
            # 開始改時的那一筆已經被清掉（每張只留 RETOUCH_KEEP 筆）：不知道他當時看到什麼，當作從空白開始合併。
            # 他動的臉現在有別人的版本而且不一樣就算撞到（409，讓他選），沒人動過的臉照常存；不回 404 讓他的修改整個存不進去。
            base = json.loads(row["state"]) if row else {}
        else:
            base = {}
        state, changed, conflicts = retouch.merge(base, head_state, changes, bool(body.get("force")))
        if conflicts:
            return 409, {"code": "retouch_conflict", "conflicts": conflicts, **retouch_json(con, a["id"], photo_id)}
        if len(state) > retouch.MAX_FACES:
            raise HTTPException(400, "修容資料格式錯誤")
        if changed:
            head = retouch_add(con, a["id"], photo_id, head, author, message, "edit", None, changed, state)
        retouch_landmarks_put(con, a["id"], photo_id, retouch_landmarks_clean(body.get("landmarks"), r["height"] / r["width"]), state)
        out = retouch_json(con, a["id"], photo_id)
        album_id = a["id"]
    if changed:
        retouch_published(album_id, photo_id, head, state)
    return 200, out


def _retouch_restore(key: str, photo_id: str, body: dict):
    author = retouch_author(body.get("author"))
    target = _retouch_commit_id(body.get("commit"))
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        a, _ = retouch_photo(con, key, photo_id)
        state = retouch_state(con, a["id"], photo_id, target) if target else {}
        head, head_state = retouch_head(con, a["id"], photo_id)
        changed = [fid for fid in sorted(set(state) | set(head_state)) if not retouch.same(state.get(fid), head_state.get(fid))]
        if changed:
            head = retouch_add(con, a["id"], photo_id, head, author, "", "restore", target, changed, state)
        out = retouch_json(con, a["id"], photo_id)
        album_id = a["id"]
    if changed:
        retouch_published(album_id, photo_id, head, state)
    return 200, out


def retouch_published(album_id: int, photo_id: str, head: str, state: dict):
    """換了一筆：舊的輸出檔清掉，新的在背景先做好（返圖頁馬上會來要縮圖）。"""
    retouch_forget(album_id, photo_id, keep=(head,))
    if state:
        threading.Thread(target=retouch_warm, args=(album_id, photo_id, head, state), daemon=True, name="retouch").start()


async def _retouch_write(handler, key: str, photo_id: str, request: Request, bucket: str = "save"):
    if not RETOUCH:
        raise HTTPException(404, "修容沒有開啟")
    retouch_throttle(request, bucket)
    body = await retouch_body(request)
    status, out = await run_in_threadpool(handler, key, photo_id, body)
    if status == 409:
        out["detail"] = i18n.tr("這張臉剛被別人改過", request_lang(request))
    return JSONResponse(out, status_code=status)


@app.post("/api/share/{key}/retouch/{photo_id}")
async def retouch_save(key: str, photo_id: str, request: Request):
    """存一筆。body：{"parent": 開始改時的那一筆, "author": 名字, "message": 說明, "faces": {臉 id: 臉 或 null}, "force": 撞到時用我的}。
    faces 只放這次動的臉；別人在這段時間改的其他臉會自動併進來。同一張臉兩邊都改了回 409，讓使用者決定。
    可以多帶 "landmarks": {臉 id: [x0, y0, …（478 點）]}：這幾張臉的特徵點，之後讀紀錄時原樣回來。"""
    return await _retouch_write(_retouch_save, key, photo_id, request)


def _retouch_landmarks(key: str, photo_id: str, body: dict):
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        a, r = retouch_photo(con, key, photo_id)
        if not r["width"] or not r["height"]:
            raise HTTPException(400, "修容資料格式錯誤")
        landmarks = retouch_landmarks_check(body.get("landmarks"), r["height"] / r["width"])
        _, state = retouch_head(con, a["id"], photo_id)
        added = retouch_landmarks_put(con, a["id"], photo_id, landmarks, state, only_missing=True)
        rows = con.execute("SELECT face_id FROM retouch_landmarks WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchall()
    return 200, {"added": added, "known": sorted(x["face_id"] for x in rows if x["face_id"] in state)}


@app.post("/api/share/{key}/retouch/{photo_id}/landmarks")
async def retouch_landmarks(key: str, photo_id: str, request: Request):
    """補特徵點，不多一筆紀錄。body：{"landmarks": {臉 id: [x0, y0, …（478 點）]}}。
    只收現在有修、而且還沒有特徵點的臉（有這個功能之前存的）：誰打開照片、認得那張臉，就順手補上，之後別台裝置不用再找。"""
    return await _retouch_write(_retouch_landmarks, key, photo_id, request, "landmarks")


@app.post("/api/share/{key}/retouch/{photo_id}/restore")
async def retouch_restore(key: str, photo_id: str, request: Request):
    """還原到某一筆（commit: null = 原圖）。不刪紀錄：還原本身也是一筆，之後還能再還原回來。"""
    return await _retouch_write(_retouch_restore, key, photo_id, request)


# ---------------------------------------------------------------- 調色紀錄（app 用）
# 調色只在 app 上做；伺服器只幫忙保管「配方」的紀錄，讓換一台裝置、重裝 app 之後還在，也能看舊的版本、還原。
# 只有拿裝置 token 的 app 能讀寫（拿分享連結的人碰不到）。配方的內容伺服器不解讀，只限制大小。

DEVELOP_MAX_BODY = 768 * 1024      # 筆刷遮罩的筆畫會讓配方變大
LOOK_MAX_BODY = 12 * 1024 * 1024   # 編輯後的預覽（長邊 2048 的 JPG）
LOOK_KINDS = {"p": ("jpg", PREVIEW_EDGE, "JPEG"), "t": ("webp", THUMB_EDGE, "WEBP"), "s": ("webp", SMALL_EDGE, "WEBP")}


# ---------------------------------------------------------------- 編輯後的預覽（app 用）
# 調色只在手機上算，伺服器做不出來；所以 app 存完編輯後，把算好的樣子（調色＋修容＋裁切，長邊 2048）傳上來，
# 其他裝置的相簿縮圖、單張大圖就能顯示編輯後的樣子。
# 一份預覽對應「調色最新那一筆 + 修容最新那一筆」：任何一邊又存了新的，舊的預覽就不算數（清單不再給），等有人重新傳。

def look_id(develop: str, retouch_head: str) -> str:
    """app 用同一個算法：編輯的狀態一樣，id 就一樣"""
    return hashlib.sha256(f"develop:{develop}|retouch:{retouch_head}".encode()).hexdigest()[:12]


def look_path(album_id: int, photo_id: str, look: str, kind: str) -> Path:
    return DATA_DIR / "looks" / photo_id[:2] / f"{photo_id}_{album_id}_{look}_{kind}.{LOOK_KINDS[kind][0]}"


def look_forget(album_id: int, photo_id: str, keep: str):
    """刪掉這張照片舊的預覽，只留 keep 那一份（整張照片刪掉時用 photo_files_forget）"""
    folder = DATA_DIR / "looks" / photo_id[:2]
    for p in folder.glob(f"{photo_id}_{album_id}_*") if folder.is_dir() else ():
        if not p.name.startswith(f"{photo_id}_{album_id}_{keep}_"):
            _unlink(p)


def looks_current(con, album_id: int) -> dict:
    """這本相簿裡有調色的照片 → (現在該用的預覽 id, 傳上來了沒, 預覽的寬, 高)。
    裁過的照片比例和原圖不一樣：app 的相簿格子照預覽的比例排，才不會把裁好的圖又切掉一塊"""
    heads = retouch_active(con, album_id)
    out = {}
    for photo_id, dev in develop_heads(con, album_id).items():
        look = look_id(dev, heads.get(photo_id) or "")
        path, size = look_path(album_id, photo_id, look, "p"), None
        if path.exists():
            try:
                with Image.open(path) as im:      # 只讀檔頭
                    size = im.size
            except Exception:
                size = None
        out[photo_id] = (look, size is not None, *(size or (0, 0)))
    return out


@app.post("/api/share/{key}/look/{photo_id}")
async def look_upload(key: str, photo_id: str, request: Request, develop: str = "", retouch_head: str = Query("", alias="retouch"),
                      authorization: Optional[str] = Header(None)):
    """傳編輯後的預覽（JPG，長邊 2048 以內）。?develop=<調色最新那一筆>&retouch=<修容最新那一筆，沒有就空的>：
    要和伺服器現在的一樣，不然是舊的，回 409（別台裝置在這段時間又存了）。"""
    require_device(request, authorization)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > LOOK_MAX_BODY:
        raise HTTPException(413, "資料太大")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > LOOK_MAX_BODY:
            raise HTTPException(413, "資料太大")
    with db() as con:
        a = develop_photo(con, key, photo_id)
        dev = develop_heads(con, a["id"]).get(photo_id)
        cur = retouch_active(con, a["id"]).get(photo_id) or ""
    if not dev or dev != develop or cur != retouch_head:
        raise HTTPException(409, "編輯已經有新的版本")
    look = look_id(dev, cur)

    def save():
        import io
        try:
            with Image.open(io.BytesIO(bytes(buf))) as im:
                im.load()
                if im.format != "JPEG":
                    raise ValueError("not jpeg")
                im = im.convert("RGB")
                for kind, (_, edge, fmt) in LOOK_KINDS.items():
                    dst = look_path(a["id"], photo_id, look, kind)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    copy = im.copy()
                    copy.thumbnail((edge, edge), Image.LANCZOS)
                    tmp = dst.with_name(dst.name + ".tmp")
                    if fmt == "JPEG":
                        copy.save(tmp, "JPEG", quality=88, optimize=True, progressive=True)
                    else:
                        copy.save(tmp, "WEBP", quality=80, method=4)
                    os.replace(tmp, dst)
        except Exception:
            raise HTTPException(400, "預覽圖讀不出來")
        look_forget(a["id"], photo_id, keep=look)
        still_here(a["id"], photo_id)

    await run_in_threadpool(save)
    return {"look": look}


@app.post("/api/share/{key}/final/{photo_id}")
async def final_upload(key: str, photo_id: str, request: Request, develop: str = "", retouch_head: str = Query("", alias="retouch"),
                       authorization: Optional[str] = Header(None)):
    """app 算好的全尺寸成品（調色＋修容＋裁切的 JPG）。?develop=、?retouch= 是算這張時用的那兩筆，
    要和伺服器現在的一樣，不然是舊的，回 409。收下之後這張照片的調色版就是它（tag = "app"），伺服器不再另外算。"""
    require_device(request, authorization)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > FINAL_MAX_BODY:
        raise HTTPException(413, "資料太大")

    def current():
        with db() as con:
            a = develop_photo(con, key, photo_id)
            return a, develop_heads(con, a["id"]).get(photo_id), retouch_active(con, a["id"]).get(photo_id) or ""

    a, dev, cur = current()
    if not dev or dev != develop or cur != retouch_head:
        raise HTTPException(409, "編輯已經有新的版本")
    if shutil.disk_usage(DATA_DIR).free - int(declared or 0) < MIN_FREE:
        raise HTTPException(507, "伺服器磁碟空間不足")
    look = look_id(dev, cur)
    dst = final_path(a["id"], photo_id, look)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.{secrets.token_hex(4)}.up")
    ptmp = tmp.with_suffix(".tmp")
    size = 0
    try:
        with open(tmp, "wb") as f:           # 幾十 MB：邊收邊寫檔，不整份放記憶體
            async for chunk in request.stream():
                size += len(chunk)
                if size > FINAL_MAX_BODY:
                    raise HTTPException(413, "資料太大")
                f.write(chunk)

        def save():
            try:
                with Image.open(tmp) as im:
                    if im.format != "JPEG":
                        raise ValueError("not jpeg")
                    im.draft("RGB", (PREVIEW_EDGE, PREVIEW_EDGE))     # 預覽用縮小解碼就好，不用把 6100 萬像素整張解開
                    small = ImageOps.exif_transpose(im).convert("RGB")
                    small.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.LANCZOS)
                    small.save(ptmp, "JPEG", quality=88)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(400, "成品圖讀不出來")
            # 收檔的這段時間編輯可能又改了：再對一次，不是現在這一份就不要
            _, dev2, cur2 = current()
            if dev2 != dev or cur2 != cur:
                raise HTTPException(409, "編輯已經有新的版本")
            try:
                os.replace(ptmp, final_path(a["id"], photo_id, look, "p"))
                os.replace(tmp, dst)             # o 最後換上：o 在就代表整份收好了
            except FileNotFoundError:            # 照片剛好在這時候被刪，暫存檔一起清掉了
                still_here(a["id"], photo_id)
                raise
            still_here(a["id"], photo_id)

        await run_in_threadpool(save)
    finally:
        _unlink(tmp)
        _unlink(ptmp)
    return {"look": look, "tag": FINAL_TAG, "bytes": size}


@app.api_route("/media/{key}/look/{look}/{kind}/{photo_id}", methods=["GET", "HEAD"])
def look_media(key: str, look: str, kind: str, photo_id: str):
    """編輯後的預覽（p / t / s）。網址帶那一份的 id，內容永遠不變，可以放心快取。"""
    if kind not in LOOK_KINDS or not COMMIT_RE.match(look) or not SHA_RE.match(photo_id):
        raise HTTPException(404)
    with db() as con:
        a = develop_photo(con, key, photo_id)
    path = look_path(a["id"], photo_id, look, kind)
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg" if kind == "p" else "image/webp", headers=IMMUTABLE)
DEVELOP_KEEP = 100                 # 每張照片留最近幾筆


def develop_photo(con, key: str, photo_id: str):
    if not SHA_RE.match(photo_id):
        raise HTTPException(404, "沒有這張照片")
    a, visible, _ = share_view(con, key)
    r = con.execute("SELECT id FROM photos WHERE album_id=? AND photo_id=?", (a["id"], photo_id)).fetchone()
    if not r or (visible is not None and photo_id not in visible):
        raise HTTPException(404, "沒有這張照片")
    return a


def develop_edits(text: str) -> bool:
    """這份配方有沒有調東西（空的配方 = 還原成原圖）"""
    try:
        recipe = json.loads(text)
    except ValueError:
        return False
    return isinstance(recipe, dict) and any(k not in ("version", "source") for k in recipe)


def develop_heads(con, album_id: int) -> dict:
    """這本相簿裡現在有調色的照片 → 最新那一筆的 id（最新那一筆是空的配方就不算：還原成原圖了）。"""
    rows = con.execute("SELECT d.id, d.photo_id, d.recipe FROM develop_commits d JOIN (SELECT photo_id, MAX(seq) AS m FROM develop_commits "
                       "WHERE album_id=? GROUP BY photo_id) x ON d.photo_id=x.photo_id AND d.seq=x.m WHERE d.album_id=?", (album_id, album_id))
    return {r["photo_id"]: r["id"] for r in rows if develop_edits(r["recipe"])}


def develop_active(con, album_id: int) -> set:
    return set(develop_heads(con, album_id))


def develop_json(con, album_id: int, photo_id: str) -> dict:
    rows = con.execute("SELECT id, kind, ref, recipe, device, created_at FROM develop_commits WHERE album_id=? AND photo_id=? ORDER BY seq DESC",
                       (album_id, photo_id)).fetchall()
    return {"commits": [{"id": r["id"], "at": r["created_at"], "kind": r["kind"], "ref": r["ref"], "device": r["device"],
                         "recipe": json.loads(r["recipe"])} for r in rows]}


def develop_add(con, album_id: int, photo_id: str, device: str, kind: str, ref, recipe: dict) -> bool:
    """加一筆。和現在那一筆的配方一樣就不加，回傳有沒有加。"""
    body = json.dumps(recipe, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    last = con.execute("SELECT seq, recipe FROM develop_commits WHERE album_id=? AND photo_id=? ORDER BY seq DESC LIMIT 1", (album_id, photo_id)).fetchone()
    if last and last["recipe"] == body:
        return False
    now, seq = time.time(), (last["seq"] if last else 0) + 1
    commit = hashlib.sha256(f"{album_id}\n{photo_id}\n{seq}\n{now}\n{body}".encode()).hexdigest()[:12]
    con.execute("INSERT INTO develop_commits (id, album_id, photo_id, seq, device, kind, ref, recipe, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (commit, album_id, photo_id, seq, device, kind, ref, body, now))
    con.execute("DELETE FROM develop_commits WHERE album_id=? AND photo_id=? AND seq<=?", (album_id, photo_id, seq - DEVELOP_KEEP))
    return True


async def develop_body(request: Request) -> dict:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > DEVELOP_MAX_BODY:
        raise HTTPException(413, "資料太大")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > DEVELOP_MAX_BODY:
            raise HTTPException(413, "資料太大")
    try:
        body = json.loads(bytes(buf) or b"{}")
    except ValueError:
        raise HTTPException(400, "調色資料格式錯誤")
    if not isinstance(body, dict):
        raise HTTPException(400, "調色資料格式錯誤")
    return body


@app.get("/api/share/{key}/develop/{photo_id}")
def develop_get(key: str, photo_id: str, request: Request, authorization: Optional[str] = Header(None)):
    """這張照片的調色紀錄，新的在前；第一筆就是現在用的配方。沒存過是空的。"""
    require_device(request, authorization)
    with db() as con:
        a = develop_photo(con, key, photo_id)
        return develop_json(con, a["id"], photo_id)


@app.post("/api/share/{key}/develop/{photo_id}")
async def develop_save(key: str, photo_id: str, request: Request, authorization: Optional[str] = Header(None)):
    """存一筆。body：{"recipe": 整份配方}。和現在存著的一樣就不會多一筆。回傳存完的紀錄。"""
    device = require_device(request, authorization)
    body = await develop_body(request)
    recipe = body.get("recipe")
    if not isinstance(recipe, dict):
        raise HTTPException(400, "調色資料格式錯誤")
    if not dev_render.crop_ok(recipe.get("crop")):
        raise HTTPException(400, "裁切範圍不正確")
    with db() as con:
        a = develop_photo(con, key, photo_id)
        develop_add(con, a["id"], photo_id, device, "edit", None, recipe)
        return develop_json(con, a["id"], photo_id)


@app.post("/api/share/{key}/develop/{photo_id}/restore")
async def develop_restore(key: str, photo_id: str, request: Request, authorization: Optional[str] = Header(None)):
    """還原到某一筆（commit: null = 原圖，也就是空的配方）。不刪紀錄：還原本身也是一筆。"""
    device = require_device(request, authorization)
    body = await develop_body(request)
    commit = _retouch_commit_id(body.get("commit"))
    with db() as con:
        a = develop_photo(con, key, photo_id)
        recipe = {}
        if commit is not None:
            row = con.execute("SELECT recipe FROM develop_commits WHERE id=? AND album_id=? AND photo_id=?", (commit, a["id"], photo_id)).fetchone()
            if not row:
                raise HTTPException(404, "找不到這筆調色紀錄")
            recipe = json.loads(row["recipe"])
        develop_add(con, a["id"], photo_id, device, "restore", commit, recipe)
        return develop_json(con, a["id"], photo_id)


@app.api_route("/media/{key}/retouch/{commit}/{kind}/{photo_id}", methods=["GET", "HEAD"])
def retouch_media(key: str, commit: str, kind: str, photo_id: str):
    """修容後的圖。網址帶那一筆的 id，內容永遠不變，可以放心快取。"""
    if kind not in RETOUCH_KINDS or not COMMIT_RE.match(commit):
        raise HTTPException(404)
    with db() as con:
        a, r = retouch_photo(con, key, photo_id)
        state = retouch_state(con, a["id"], photo_id, commit)
        head, _ = retouch_head(con, a["id"], photo_id)
    if not state:
        raise HTTPException(404)       # 這一筆是原圖：用 /media/<key>/<kind>/<photo_id>
    if commit != head and not retouch_path(a["id"], photo_id, commit, "o").exists():
        retouch_forget(a["id"], photo_id, keep=(head,))     # 舊的紀錄最多留一份輸出，不讓磁碟被翻舊帳塞滿
    try:
        paths = retouch_files(a["id"], photo_id, commit, state)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(500, "修容輸出失敗")
    if kind == "o":
        return FileResponse(paths["o"], media_type="image/jpeg", headers=IMMUTABLE, filename=retouch_name(r["filename"]))
    return FileResponse(paths[kind], media_type="image/jpeg" if kind == "p" else "image/webp", headers=IMMUTABLE)


# ---------- 返圖頁 ----------

def _static_version() -> str:
    """返圖頁的 CSS / JS 網址帶這個：檔案一換網址就跟著變，瀏覽器不會拿舊的快取來配新的頁面。
    每次出頁面都現算（只是看幾個檔的大小和時間），不用重啟也會跟上。"""
    h = hashlib.sha256()
    for p in sorted((WEB_DIR / "static").glob("*.*")):
        st = p.stat()
        h.update(f"{p.name}:{st.st_size}:{st.st_mtime_ns}\n".encode())
    return h.hexdigest()[:10]


def _page(title: str, description: str, og: str, lang: str) -> str:
    index = WEB_DIR / "index.html"
    if not index.exists():
        raise HTTPException(500, f"返圖頁檔案不存在：{index}")
    page = index.read_text(encoding="utf-8")
    name = site_name(lang)
    full = f"{title} · {name}"
    return (page.replace("{{OG}}", og).replace("{{TITLE}}", html.escape(full))
                .replace("{{DESCRIPTION}}", html.escape(description))
                .replace("{{LANG}}", lang).replace("{{V}}", _static_version())
                .replace("{{SITE_NAME}}", html.escape(name)))


def _gone_page(lang: str) -> HTMLResponse:
    """相簿連結、個人連結不存在時的頁面（web/error.html，文字由 i18n.js 照 <html lang> 翻）。狀態碼維持 404"""
    page = WEB_DIR / "error.html"
    if not page.exists():
        raise HTTPException(404, "沒有這本相簿")
    text = (page.read_text(encoding="utf-8").replace("{{LANG}}", lang).replace("{{V}}", _static_version())
            .replace("{{SITE_NAME}}", html.escape(site_name(lang))))
    return HTMLResponse(text, status_code=404, headers={"Cache-Control": "no-store", "Vary": "Accept-Language"})


@app.api_route("/a/{key}", methods=["GET", "HEAD"])
def album_page(key: str, request: Request):
    lang = request_lang(request)
    with db() as con:
        try:
            a, visible, title = share_view(con, key)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            return _gone_page(lang)      # 客戶開到不存在／已停止分享的連結：給頁面，不是 JSON（/api 的回應不變）
        n = con.execute("SELECT COUNT(*) FROM photos WHERE album_id=?", (a["id"],)).fetchone()[0] if visible is None else len(visible)
        cover = cover_photo(con, a["id"], visible)
        ver = og_ver_tag(og_version(con, a["id"], cover)) if cover else ""
    description = f"{a['shoot_date'] or ''} · {i18n.photo_count(n, lang)}"
    return HTMLResponse(_page(title, description, og_tags(key, title, description, cover, lang, ver), lang),
                        headers={"Cache-Control": "no-cache", "Vary": "Accept-Language"})


@app.api_route("/og/{key}/{cover}.jpg", methods=["GET", "HEAD"])
def og_image(key: str, cover: str):
    """網址帶封面 id（和版本）：換封面、編輯改了就是新網址，通訊軟體才會重抓；刪掉、停止分享後舊網址都 404。
    預覽圖用和返圖頁格子一樣的那一版（調色、修容後的）。版本對不上（編輯又改了）就給現在這一版，不讓預覽破圖"""
    cover_id, _, want = cover.partition("-")
    with db() as con:
        a, visible, _ = share_view(con, key)
        current = cover_photo(con, a["id"], visible)
        if not current or current[:20] != cover_id:
            raise HTTPException(404)
        ver = og_version(con, a["id"], current)
        try:
            src = og_source(con, a["id"], current, ver)
        except Exception:
            src, ver = None, "o"
    try:
        path = make_og(current, src if src and src.exists() else None, og_ver_tag(ver) if src and src.exists() else "")
    except Exception:
        raise HTTPException(404)
    if want != og_ver_tag(ver):
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})
    return FileResponse(path, media_type="image/jpeg", headers=IMMUTABLE)


@app.api_route("/", methods=["GET", "HEAD"])
def home(request: Request):
    lang = request_lang(request)
    return HTMLResponse(f"<!doctype html><html lang={lang}><meta charset=utf-8><title>{html.escape(site_name(lang))}</title>"
                        "<body style='background:#141416;color:#9A9AA3;font-family:system-ui;padding:40px'>"
                        f"{i18n.HOME_TEXT[lang]}</body>", headers={"Vary": "Accept-Language"})


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
def favicon():
    return FileResponse(WEB_DIR / "static/icons/favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


if (WEB_DIR / "static").is_dir():
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
