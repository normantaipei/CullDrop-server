"""返圖頁下載前的輸出設定：裁切比例 → 相機資訊邊框 → 尺寸（原尺寸／FB 優化輸出）。

和 app 的 ExportOptions / PhotoFrame 同一套規則（Sources/CulldropCore/Develop/ShareSize.swift、PhotoFrame.swift），
排版全部照照片短邊的比例算，所以預覽（縮小）和全尺寸長得一樣。
FB 優化輸出：2026-12 實測 Facebook 網頁版長邊超過 2048 會被縮回 2048、2048 以下只重壓不縮，
所以整張（含邊框）做成長邊 2048；而且不先解全尺寸，只解到夠用的大小（JPEG draft），省記憶體。
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

FB_EDGE = 2048
HEADROOM = 1.25            # 解碼時多留一點，最後再用 Lanczos 縮到 2048
JPEG_QUALITY = 95

SIZES = ("original", "fb")
ASPECTS = {"original": None, "4x5": 4 / 5, "1x1": 1.0, "2x3": 2 / 3, "9x16": 9 / 16}
FRAMES = ("none", "bar", "barDark", "gallery")
SWITCH = ("0", "1", "false", "true")       # lens／date：要不要印鏡頭、日期


@dataclass(frozen=True)
class Options:
    size: str = "original"
    aspect: str = "original"
    frame: str = "none"
    lens: bool = True
    date: bool = True

    @staticmethod
    def parse(size: str = "original", aspect: str = "original", frame: str = "none", lens: str = "1", date: str = "1",
              strict: bool = False) -> "Options":
        """網址參數 → 設定。strict（對外的網址）：不認得的值丟 ValueError(參數名)，不能悄悄給另一種尺寸的檔；
        不 strict（伺服器自己存下來的設定）：不認得的當成預設"""
        if strict:
            for name, value, ok in (("size", size, SIZES), ("aspect", aspect, ASPECTS), ("frame", frame, FRAMES),
                                    ("lens", lens, SWITCH), ("date", date, SWITCH)):
                if value not in ok:
                    raise ValueError(name)
        return Options(size if size in SIZES else "original", aspect if aspect in ASPECTS else "original",
                       frame if frame in FRAMES else "none", lens not in ("0", "false"), date not in ("0", "false"))

    @property
    def plain(self) -> bool:
        """什麼都不動：直接給原檔，不重新壓 JPG"""
        return self.size == "original" and self.aspect == "original" and self.frame == "none"

    @property
    def tag(self) -> str:
        """快取檔名用"""
        return f"{self.size}-{self.aspect}-{self.frame}-{int(self.lens)}{int(self.date)}"

    def query(self) -> str:
        return f"size={self.size}&aspect={self.aspect}&frame={self.frame}&lens={int(self.lens)}&date={int(self.date)}"


# ---------------------------------------------------------------- 版面

def crop_rect(w: int, h: int, aspect: str) -> tuple:
    """從正中間裁成 aspect（照片直的用直的比例、橫的用橫的）；回傳 (x, y, w, h)"""
    r = ASPECTS.get(aspect)
    if not r or w <= 0 or h <= 0:
        return 0, 0, w, h
    target = r if h >= w else 1 / r          # 寬 / 高
    cur = w / h
    if abs(cur - target) < 0.001:
        return 0, 0, w, h
    if cur > target:
        nw = max(1, round(h * target))
        return (w - nw) // 2, 0, nw, h
    nh = max(1, round(w / target))
    return 0, (h - nh) // 2, w, nh


def layout(w: int, h: int, style: str) -> dict:
    """加框後的版面（像素，原點左上）：canvas、photo、info 都是 (x, y, w, h)"""
    u = min(w, h)
    if style in ("bar", "barDark"):
        bar = round(u * 0.12)
        return {"canvas": (w, h + bar), "photo": (0, 0, w, h), "info": (0, h, w, bar)}
    if style == "gallery":
        side, bottom = round(u * 0.045), round(u * 0.17)
        return {"canvas": (w + side * 2, h + side + bottom), "photo": (side, side, w, h), "info": (side, side + h, w, bottom)}
    return {"canvas": (w, h), "photo": (0, 0, w, h), "info": (0, 0, 0, 0)}


def fitted(w: int, h: int, edge: int = FB_EDGE) -> tuple:
    if max(w, h) <= edge:
        return w, h
    k = edge / max(w, h)
    return max(1, round(w * k)), max(1, round(h * k))


def output_size(w: int, h: int, opts: Options) -> tuple:
    """全尺寸 w×h 的照片輸出後的寬高"""
    _, _, cw, ch = crop_rect(w, h, opts.aspect)
    W, H = layout(cw, ch, opts.frame)["canvas"]
    return fitted(W, H) if opts.size == "fb" else (W, H)


def decode_edge(w: int, h: int, opts: Options) -> Optional[int]:
    """FB 優化輸出時來源只要解到多大（長邊）；None = 解全尺寸"""
    if opts.size != "fb":
        return None
    _, _, cw, ch = crop_rect(w, h, opts.aspect)
    W, H = layout(cw, ch, opts.frame)["canvas"]
    k = FB_EDGE / max(W, H) * HEADROOM
    return None if k >= 1 else math.ceil(max(w, h) * k)


# ---------------------------------------------------------------- 拍攝資訊

@dataclass
class ShotInfo:
    make: Optional[str] = None
    model: Optional[str] = None
    lens: Optional[str] = None
    focal: Optional[float] = None
    focal35: Optional[int] = None
    fnumber: Optional[float] = None
    exposure: Optional[float] = None
    iso: Optional[int] = None
    date: Optional[str] = None       # EXIF 原樣「2026:03:14 18:22:05」

    @staticmethod
    def read(path: Path) -> "ShotInfo":
        info = ShotInfo()
        try:
            with Image.open(path) as im:
                ex = im.getexif()
                sub = ex.get_ifd(0x8769)
        except Exception:
            return info

        def text(v):
            if isinstance(v, bytes):
                v = v.decode("utf-8", "ignore")
            v = (v or "").strip().strip("\x00").strip() if isinstance(v, str) else None
            return v or None

        def num(v):
            try:
                if isinstance(v, tuple):
                    v = v[0]
                return float(v) if v is not None else None
            except (TypeError, ValueError, ZeroDivisionError):
                return None
        info.make, info.model = text(ex.get(0x010F)), text(ex.get(0x0110))
        info.lens = text(sub.get(0xA434))
        info.focal = num(sub.get(0x920A))
        f35 = num(sub.get(0xA405))
        info.focal35 = round(f35) if f35 else None
        info.fnumber = num(sub.get(0x829D))
        info.exposure = num(sub.get(0x829A))
        iso = num(sub.get(0x8827))
        info.iso = round(iso) if iso else None
        info.date = text(sub.get(0x9003)) or text(ex.get(0x0132))
        return info

    @property
    def brand(self) -> Optional[str]:
        """「NIKON CORPORATION」→「NIKON」"""
        if not self.make:
            return None
        first = self.make.split(" ")[0]
        return first or None

    @property
    def model_name(self) -> Optional[str]:
        """機型拿掉開頭重複的廠牌：「Canon EOS R5」→「EOS R5」"""
        if not self.model:
            return None
        m = self.model
        b = self.brand
        if b and m.lower().startswith(b.lower() + " "):
            m = m[len(b) + 1:]
        return m.strip() or None

    @property
    def camera_name(self) -> Optional[str]:
        b, m = self.brand, self.model_name
        return f"{b} {m}" if b and m else (b or m)

    @property
    def settings_line(self) -> str:
        parts = []
        if self.focal and self.focal > 0:
            parts.append(f"{self.focal35}mm" if self.focal < 12 and self.focal35 else focal_text(self.focal))
        elif self.focal35:
            parts.append(f"{self.focal35}mm")
        if self.fnumber and self.fnumber > 0:
            parts.append(aperture_text(self.fnumber))
        if self.exposure and self.exposure > 0:
            parts.append(shutter_text(self.exposure))
        if self.iso and self.iso > 0:
            parts.append(f"ISO{self.iso}")
        return "  ".join(parts)

    @property
    def date_text(self) -> Optional[str]:
        """「2026.03.14 18:22」"""
        s = self.date
        if not s or len(s) < 16 or s[4] != ":" or s[7] != ":":
            return None
        return f"{s[0:4]}.{s[5:7]}.{s[8:10]} {s[11:16]}"

    @property
    def empty(self) -> bool:
        return not self.brand and not self.model_name and not self.settings_line


def focal_text(mm: float) -> str:
    return f"{round(mm)}mm" if mm >= 10 or round(mm) == mm else f"{mm:.1f}mm"


def aperture_text(f: float) -> str:
    r = round(f * 10) / 10
    return f"f/{int(r)}" if round(r) == r else f"f/{r:.1f}"


def shutter_text(t: float) -> str:
    if t < 0.3:
        return f"1/{round(1 / t)}s"
    r = round(t * 10) / 10
    return f"{int(r)}s" if round(r) == r else f"{r:.1f}s"


# ---------------------------------------------------------------- 字型

_FONT_PATHS = {
    True: ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
           "/Library/Fonts/Arial Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"],
    False: ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/Library/Fonts/Arial.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf"],
}
_font_cache: dict = {}


def font(size: float, bold: bool):
    """系統有 DejaVu／Arial 就用；都沒有用 Pillow 內建的字型（粗體用描邊模擬）"""
    size = max(1, round(size))
    k = (size, bold)
    if k not in _font_cache:
        f = None
        for p in _FONT_PATHS[bold]:
            if Path(p).exists():
                try:
                    f = ImageFont.truetype(p, size)
                    break
                except OSError:
                    pass
        _font_cache[k] = (f or ImageFont.load_default(size), f is None and bold)
    return _font_cache[k]


def _width(s: str, f) -> float:
    return f[0].getlength(s) if s else 0


def _draw(d: ImageDraw.ImageDraw, s: str, f, color, x: float, baseline: float, align: str):
    if not s:
        return
    w = _width(s, f)
    x0 = x if align == "left" else x - w / 2 if align == "center" else x - w
    fake_bold = f[1]
    d.text((x0, baseline), s, font=f[0], fill=color, anchor="ls",
           stroke_width=max(1, round(f[0].size * 0.04)) if fake_bold else 0, stroke_fill=color if fake_bold else None)


def _scaled(f, k: float, bold: bool):
    return f if k >= 1 else font(f[0].size * k, bold)


def render_frame(img: Image.Image, info: ShotInfo, opts: Options) -> Image.Image:
    """把照片加上邊框（PhotoFrame.render 的 Python 版）。none 原樣回傳"""
    if opts.frame == "none":
        return img
    L = layout(img.width, img.height, opts.frame)
    dark = opts.frame == "barDark"
    canvas = Image.new("RGB", L["canvas"], (18, 18, 18) if dark else (255, 255, 255))
    px, py, _, _ = L["photo"]
    canvas.paste(img, (px, py))
    img.close()                       # 照片已經貼進去了，放掉原本那一份
    d = ImageDraw.Draw(canvas)
    ink = (245, 245, 245) if dark else (20, 20, 20)
    soft = (158, 158, 158) if dark else (133, 133, 133)
    bx, by, bw, bh = L["info"]
    lens = info.lens if opts.lens else None
    date = info.date_text if opts.date else None
    if opts.frame == "gallery":
        size = bh * 0.17
        rows = []
        if info.camera_name:
            rows.append((info.camera_name, font(size, True), ink, True))
        if info.settings_line:
            rows.append((info.settings_line, font(size * 0.78, False), ink, False))
        line3 = "  ·  ".join(x for x in (lens, date) if x)
        if line3:
            rows.append((line3, font(size * 0.62, False), soft, False))
        gaps = [r[1][0].size * 1.45 for r in rows]
        y = by + bh / 2 - sum(gaps) / 2       # 往下排（PIL 的 y 往下）
        for (s, f, c, bold), g in zip(rows, gaps):
            y += g
            w = _width(s, f)
            k = min(1, bw * 0.9 / w) if w else 1
            _draw(d, s, _scaled(f, k, bold), c, bx + bw / 2, y - g * 0.28, "center")
    else:
        pad = bh * 0.42
        big, small = font(bh * 0.22, True), font(bh * 0.15, False)
        l1 = info.model_name or info.brand or ""
        l2 = date or ""
        r1, r2 = info.settings_line, lens or ""
        brand = (info.brand or "") if info.model_name else ""
        left_w = max(_width(l1, big), _width(l2, small))
        right_w = max(_width(r1, big), _width(r2, small))
        brand_w = _width(brand, big) + big[0].size * 1.6 if brand else 0
        room = bw - pad * 2 - big[0].size * 1.5
        k = min(1, room / max(1, left_w + right_w + brand_w))
        B, S = _scaled(big, k, True), _scaled(small, k, False)
        has_sub = bool(l2 or r2)
        # app 的 baseline 是從下往上量：lineA = 底 + 53%、lineB = 底 + 24%
        a = by + bh - bh * (0.53 if has_sub else 0.40)
        b = by + bh - bh * 0.24
        _draw(d, l1, B, ink, bx + pad, a, "left")
        _draw(d, l2, S, soft, bx + pad, b, "left")
        rx = bx + bw - pad
        _draw(d, r1, B, ink, rx, a, "right")
        _draw(d, r2, S, soft, rx, b, "right")
        if brand:
            block = max(_width(r1, B), _width(r2, S))
            lx = rx - block - B[0].size * 0.8
            d.line([(lx, by + bh * 0.22), (lx, by + bh - bh * 0.22)], fill=soft, width=max(1, round(bh * 0.012)))
            cap = B[0].getbbox("H", anchor="ls")
            cap_h = -cap[1] if cap else B[0].size * 0.7
            _draw(d, brand, B, ink, lx - B[0].size * 0.8, by + bh / 2 + cap_h / 2, "right")
    return canvas


# ---------------------------------------------------------------- 套用

def shape(src: Path, opts: Options, info: Optional[ShotInfo] = None, max_edge: Optional[int] = None) -> bytes:
    """讀一張 JPG（轉正），照設定裁、加框、縮，寫成 JPG（帶原本的 EXIF，方向改成 1）。
    `info`：邊框上的拍攝資訊（預設讀 src 的 EXIF；調色版、修容版的 EXIF 可能不完整，呼叫的人可以給原圖的）。
    `max_edge`：預覽用，整張縮到這個長邊"""
    with Image.open(src) as im:
        exif = im.getexif()
        w, h = im.size
        ow, oh = (h, w) if exif.get(0x0112, 1) in (5, 6, 7, 8) else (w, h)
        want = decode_edge(ow, oh, opts)
        if max_edge:
            want = min(want or max(ow, oh), max_edge * 2)
        if want and im.format == "JPEG":
            k = want / max(ow, oh)
            im.draft("RGB", (math.ceil(w * k), math.ceil(h * k)))    # JPEG 縮小解碼（1/2、1/4、1/8），只解需要的
        # 記憶體：60MP 一份 RGB 就 180 MB，全程盡量只留一份（轉正、裁切做在原地或馬上放掉舊的）
        img = im.convert("RGB") if im.mode != "RGB" else (im.load(), im)[1]
        ImageOps.exif_transpose(img, in_place=True)
        if want and max(img.size) > want * 1.05:
            img.thumbnail((want, want), Image.LANCZOS)
        x, y, cw, ch = crop_rect(img.width, img.height, opts.aspect)
        if (cw, ch) != img.size:
            img = img.crop((x, y, x + cw, y + ch))
    img = render_frame(img, info if info is not None else ShotInfo.read(src), opts)
    edge = max_edge or (FB_EDGE if opts.size == "fb" else None)
    if edge and max(img.size) > edge:
        img = img.resize(fitted(img.width, img.height, edge), Image.LANCZOS)
    out = io.BytesIO()
    exif[0x0112] = 1
    for tag in (0x0100, 0x0101):           # 舊的寬高不對了
        exif.pop(tag, None)
    # optimize 要多一份緩衝，大圖不開
    img.save(out, "JPEG", quality=JPEG_QUALITY if not max_edge else 85, optimize=max(img.size) <= FB_EDGE,
             exif=exif.tobytes() if not max_edge else b"")
    return out.getvalue()
