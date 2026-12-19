"""伺服器端調色渲染：用 PIL + numpy 照 app 的 DevelopPipeline 重做一份 JPG 調色（返圖頁的調色版下載用）。

來源一律是 JPG（有修容就用修容後的）。做的項目：曝光、色溫/色調（近似，只有 source=image 的紀錄）、
亮部/陰影（模糊明暗遮罩）、對比/白色/黑色、點曲線、鮮豔度（近似）、飽和度、混色器、色輪、裁切（含旋轉/拉直）。
清晰度、去朦朧、光暈、暈影、降噪、銳利化、遮罩不做，analyze() 會列在 skipped 裡給前端提示。

手動測：python develop.py <src.jpg> <out.jpg> --recipe r.json [--max 1600]
"""
from __future__ import annotations

import argparse
import json
import math
import resource
import sys
import time

import numpy as np
from PIL import Image, ImageFilter, ImageOps


BANDS = [("red", 0), ("orange", 30), ("yellow", 60), ("green", 120), ("aqua", 180), ("blue", 240), ("purple", 275), ("magenta", 315)]
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)


# ---------- 色彩空間 ----------

def srgb_to_linear(v):
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4).astype(np.float32)


def linear_to_srgb(v):
    a = np.maximum(v, 0)
    return np.where(a <= 0.0031308, a * 12.92, 1.055 * np.power(a, 1 / 2.4) - 0.055).astype(np.float32)


# ---------- 影調曲線（DevelopMath.tone / CurveShape / toneTable）----------

def tone(x, contrast, whites, blacks):
    v = np.clip(x, 0, 1)
    white_in, white_out = 1 - 0.25 * max(0, whites), 1 - 0.2 * max(0, -whites)
    black_in, black_out = 0.12 * max(0, -blacks), 0.12 * max(0, blacks)
    v = np.clip((v - black_in) / (white_in - black_in), 0, 1)
    if contrast:
        p = 2 ** (min(1, max(-1, contrast)) * 0.8)
        v = np.where(v < 0.5, 0.5 * np.power(2 * v, p), 1 - 0.5 * np.power(2 * (1 - v), p))
    return black_out + v * (white_out - black_out)


class CurveShape:
    def __init__(self, flat):
        pts = [(flat[i], flat[i + 1]) for i in range(0, len(flat) - 1, 2)] if flat and len(flat) >= 4 else [(0, 0), (1, 1)]
        self.x = np.array([p[0] for p in pts], float)
        self.y = np.array([p[1] for p in pts], float)
        n = len(pts)
        d = np.array([(self.y[i + 1] - self.y[i]) / max(1e-9, self.x[i + 1] - self.x[i]) for i in range(n - 1)])
        m = np.zeros(n)
        m[0], m[-1] = d[0], d[-1]
        for i in range(1, n - 1):
            m[i] = 0 if d[i - 1] * d[i] <= 0 else (d[i - 1] + d[i]) / 2
        for i in range(n - 1):
            if d[i] == 0:
                m[i] = m[i + 1] = 0
                continue
            a, b = m[i] / d[i], m[i + 1] / d[i]
            s = a * a + b * b
            if s > 9:
                t = 3 / s ** 0.5
                m[i], m[i + 1] = t * a * d[i], t * b * d[i]
        self.m = m

    def value(self, x):
        x = np.clip(np.asarray(x, float), 0, 1)
        i = np.clip(np.searchsorted(self.x, x, side="left") - 1, 0, len(self.x) - 2)
        x0, x1, y0, y1 = self.x[i], self.x[i + 1], self.y[i], self.y[i + 1]
        h = x1 - x0
        t = (x - x0) / h
        t2, t3 = t * t, t * t * t
        v = (2 * t3 - 3 * t2 + 1) * y0 + (t3 - 2 * t2 + t) * h * self.m[i] + (-2 * t3 + 3 * t2) * y1 + (t3 - t2) * h * self.m[i + 1]
        v = np.where(x <= self.x[0], self.y[0], np.where(x >= self.x[-1], self.y[-1], v))
        return np.clip(v, 0, 1)


def tone_table(contrast, whites, blacks, curve, count=256):
    xs = np.linspace(0, 1, count)
    v = CurveShape(curve.get("rgb")).value(tone(xs, contrast, whites, blacks))
    return [CurveShape(curve.get(c)).value(v).astype(np.float32) for c in ("red", "green", "blue")]


# ---------- 混色器 + 色輪（DevelopMath.mix / grade）----------

def rgb_to_hsl(r, g, b):
    mx, mn = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
    l = (mx + mn) / 2
    d = mx - mn
    safe = np.where(d > 1e-9, d, 1)
    s = np.where(d > 1e-9, d / np.maximum(1e-9, 1 - np.abs(2 * l - 1)), 0)
    h = np.where(mx == r, np.fmod((g - b) / safe, 6), np.where(mx == g, (b - r) / safe + 2, (r - g) / safe + 4)) * 60
    h = np.where(h < 0, h + 360, h)
    h = np.where(d > 1e-9, h, 0)
    return h, np.minimum(1, s), l


def hsl_to_rgb(h, s, l):
    c = (1 - np.abs(2 * l - 1)) * s
    hp = np.fmod(np.fmod(h, 360) + 360, 360) / 60
    x = c * (1 - np.abs(np.fmod(hp, 2) - 1))
    m = l - c / 2
    k = np.floor(hp).astype(int)
    z = np.zeros_like(c)
    r = np.select([k == 0, k == 1, k == 2, k == 3, k == 4], [c, x, z, z, x], c)
    g = np.select([k == 0, k == 1, k == 2, k == 3, k == 4], [x, c, c, x, z], z)
    b = np.select([k == 0, k == 1, k == 2, k == 3, k == 4], [z, z, x, c, c], x)
    return r + m, g + m, b + m


def band_weights(h, mixer, channel):
    """每個像素在這個通道（hue/saturation/luminance）上的加權調整量"""
    out = np.zeros_like(h)
    for i, (name, start) in enumerate(BANDS):
        nname, nhue = BANDS[(i + 1) % len(BANDS)]
        end = nhue if nhue > start else nhue + 360
        hh = np.where(h < start, h + 360, h)
        inside = (hh >= start) & (hh < end)
        t = (hh - start) / (end - start)
        out += np.where(inside, (1 - t) * mixer.get(f"{name}.{channel}", 0) + t * mixer.get(f"{nname}.{channel}", 0), 0)
    return out


def mix(rgb, mixer):
    if not mixer:
        return rgb
    r, g, b = (np.clip(rgb[..., i], 0, 1) for i in range(3))
    h, s, l = rgb_to_hsl(r, g, b)
    chroma = np.maximum(np.maximum(rgb[..., 0], rgb[..., 1]), rgb[..., 2]) - np.minimum(np.minimum(rgb[..., 0], rgb[..., 1]), rgb[..., 2])
    t = np.clip((chroma - 0.02) / 0.1, 0, 1)
    strength = t * t * (3 - 2 * t)
    dh, ds, dl = (band_weights(h, mixer, c) for c in ("hue", "saturation", "luminance"))
    h2 = h + dh / 100 * 30 * strength
    s2 = np.clip(s * (1 + ds / 100 * strength), 0, 1)
    room = np.where(dl >= 0, 1 - l, l)
    l2 = np.clip(l + dl / 100 * 0.5 * room * strength * np.minimum(1, s * 1.5), 0, 1)
    out = np.stack(hsl_to_rgb(h2, s2, l2), -1).astype(np.float32)
    return np.where((strength > 0)[..., None], out, rgb)


def grade(rgb, gr):
    if not gr:
        return rgb
    luma = rgb @ LUMA
    bal = min(1, max(-1, gr.get("balance", 0) / 100))
    lw = np.power(np.clip(luma, 0, 1), 2 ** -bal)
    weights = {"shadows": (1 - lw) ** 2, "midtones": 2 * lw * (1 - lw), "highlights": lw * lw, "global": np.ones_like(lw)}
    delta = np.zeros_like(rgb)
    for rng, w in weights.items():
        sat = gr.get(f"{rng}.saturation", 0) / 100
        if sat:
            c = np.array(hsl_to_rgb(np.array(gr.get(f"{rng}.hue", 0.0)), np.array(1.0), np.array(0.5)), np.float32)
            delta += (w * sat * 0.3)[..., None] * (c - c @ LUMA)
        delta += (w * gr.get(f"{rng}.luminance", 0) / 100 * 0.25)[..., None]
    return np.clip(rgb + delta, 0, 1)


# ---------- 白平衡（CITemperatureAndTint 的近似）----------

def cct_xy(t):
    """CIE daylight / Planckian 近似（Kim et al.）：色溫 → xy"""
    t = float(t)
    if t <= 4000:
        x = -0.2661239e9 / t**3 - 0.2343589e6 / t**2 + 0.8776956e3 / t + 0.179910
    else:
        x = -3.0258469e9 / t**3 + 2.1070379e6 / t**2 + 0.2226347e3 / t + 0.240390
    if t <= 2222:
        y = -1.1063814 * x**3 - 1.34811020 * x**2 + 2.18555832 * x - 0.20219683
    elif t <= 4000:
        y = -0.9549476 * x**3 - 1.37418593 * x**2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x**3 - 5.87338670 * x**2 + 3.75112997 * x - 0.37001483
    return x, y


SRGB_TO_XYZ = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]])
BRADFORD = np.array([[0.8951, 0.2664, -0.1614], [-0.7502, 1.7135, 0.0367], [0.0389, -0.0685, 1.0296]])


# 1 單位色調在 uv 法向量上的位移（×1e-4）。用 app 的 r3_wb（5000K / +10）在三張真實照片上掃出來：
# 3.0 時相簿6第8張 mean ΔE 2.03，4.5 時 1.73（人像 1.04、夜景 0.76），取 4.5
# v2：色溫和色調分開掃（相簿6第8張，T7200／T4800／tint 12 各一張 app 參考）後改成 3.6，另加 WARM_TINT
TINT_SCALE = 3.6
WARM_TINT = 14.0


def white_xyz(t, tint):
    x, y = cct_xy(t)
    # 色調：沿 uv 平面上和黑體軌跡垂直的方向偏（正的偏洋紅）；1 單位 ≈ 0.0001 Δv（Lightroom 的慣例），POC 先這樣估
    u, v = 4 * x / (-2 * x + 12 * y + 3), 6 * y / (-2 * x + 12 * y + 3)
    x2, y2 = cct_xy(t + 50)
    u2, v2 = 4 * x2 / (-2 * x2 + 12 * y2 + 3), 6 * y2 / (-2 * x2 + 12 * y2 + 3)
    du, dv = u2 - u, v2 - v
    n = (du * du + dv * dv) ** 0.5
    nu, nv = -dv / n, du / n
    if nv > 0:
        nu, nv = -nu, -nv
    # 方向用 app 的 neutral→wb 兩張圖反推矩陣校過（poc/fit_wb.py）：CoreImage 的 tint 正值在這個法向量的反方向
    # 色溫低於 6500 時 CoreImage 會比黑體軌跡多偏一點洋紅（T4800 實測），用等效色調補上
    off = tint * TINT_SCALE + WARM_TINT * max(0.0, 6500 - float(t)) / 1700
    u, v = u - nu * off * 1e-4, v - nv * off * 1e-4
    x, y = 3 * u / (2 * u - 8 * v + 4), 2 * v / (2 * u - 8 * v + 4)
    return np.array([x / y, 1.0, (1 - x - y) / y])


def wb_matrix(temperature, tint):
    src, dst = BRADFORD @ white_xyz(temperature, tint), BRADFORD @ white_xyz(6500, 0)
    adapt = np.linalg.inv(BRADFORD) @ np.diag(dst / src) @ BRADFORD
    return (np.linalg.inv(SRGB_TO_XYZ) @ adapt @ SRGB_TO_XYZ).astype(np.float32)


# ---------- 管線 ----------

def ramp(l, lo, hi):
    t = np.clip((l - lo) / (hi - lo), 0, 1)
    return t * t * (3 - 2 * t)


# 鮮豔度依色相的權重（對 app 的 CIVibrance 實測擬合；色相是 sRGB HSL 的度數）
VIB_HUE = (np.array([0, 15, 30, 45, 60, 120, 150, 180, 210, 240, 270, 300, 330, 345, 360], np.float32),
           np.array([.2, .22, .3, .5, .75, .72, .75, .95, .9, .9, .78, .65, .22, .2, .2], np.float32))

VIB_GAIN = 1.55

VERSION = 2  # 渲染演算法版本：改了會讓畫面不同的地方就加一，快取會跟著失效
SKIPPABLE = ("clarity", "dehaze", "glow", "vignette", "sharpen", "luminanceNoise", "colorNoise")
RAW_ONLY = ("temperature", "tint", "sharpen", "luminanceNoise", "colorNoise")


def is_raw(recipe: dict) -> bool:
    """app 對著 RAW 調的紀錄（source 不是 image；沒寫＝舊版＝RAW）"""
    return recipe.get("source") != "image"


def analyze(recipe: dict) -> dict:
    """伺服器只照 JPG 做：回傳這份紀錄裡哪些項目在網頁上不會套用，給返圖頁提示"""
    b = recipe.get("basic", {}) or {}
    raw = is_raw(recipe)
    skipped = [k for k in SKIPPABLE if b.get(k)]
    if raw:
        skipped += [k for k in ("temperature", "tint") if b.get(k, 6500 if k == "temperature" else 0) not in (0, 6500)]
    if recipe.get("masks"):
        skipped.append("masks")
    return {"source": "image" if not raw else "raw", "skipped": skipped}


def effective(recipe: dict) -> dict:
    """真正要套的參數：RAW 來的紀錄拿掉色溫/色調（JPG 已經是相機白平衡）"""
    b = dict(recipe.get("basic", {}) or {})
    if is_raw(recipe):
        b.pop("temperature", None)
        b.pop("tint", None)
    return b


def crop_ok(crop) -> bool:
    """存檔時檢查 DevelopCrop：quarter 是整數、angle 是有限數字、x/y/w/h 是 0..1 且框在畫面內、寬高大於 0。
    沒有 crop（null）也算對。容許一點浮點誤差。"""
    if crop is None:
        return True
    if not isinstance(crop, dict):
        return False
    q = crop.get("quarter", 0)
    if isinstance(q, bool) or not isinstance(q, int):
        return False
    vals = {}
    for k, d in (("angle", 0), ("x", 0), ("y", 0), ("w", 1), ("h", 1)):
        v = crop.get(k, d)
        if v is None and k == "angle":
            v = 0
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
        vals[k] = float(v)
    e = 1e-6
    x, y, w, h = vals["x"], vals["y"], vals["w"], vals["h"]
    return x >= -e and y >= -e and w > e and h > e and x + w <= 1 + e and y + h <= 1 + e


def geometry(img: Image.Image, crop: dict | None) -> Image.Image:
    """DevelopCrop：先順時針轉 quarter×90°，再拉直 angle 度（放大填滿畫框），最後裁 x/y/w/h（畫框比例、y 由上往下）"""
    if not crop:
        return img
    for _ in range(int(crop.get("quarter", 0)) % 4):
        img = img.transpose(Image.ROTATE_270)
    angle = float(crop.get("angle", 0) or 0)
    W, H = img.size
    if angle:
        r = math.radians(abs(angle))
        c, s = math.cos(r), math.sin(r)
        scale = max((W * c + H * s) / W, (W * s + H * c) / H)
        # 正的 angle 是順時針；PIL rotate 正值是逆時針。以中心為準放大 scale 倍再轉
        img = img.transform((W, H), Image.AFFINE, _affine(W, H, -angle, scale), Image.BICUBIC)
    x, y, w, h = (float(crop.get(k, d)) for k, d in (("x", 0), ("y", 0), ("w", 1), ("h", 1)))
    if (x, y, w, h) != (0, 0, 1, 1):
        img = img.crop((round(x * W), round(y * H), round((x + w) * W), round((y + h) * H)))
    return img


def _affine(W, H, deg, scale):
    # 輸出座標 → 來源座標：平移到中心、反向縮放、旋轉、平移回去
    r = math.radians(deg)
    c, s = math.cos(r) / scale, math.sin(r) / scale
    cx, cy = W / 2, H / 2
    return (c, s, cx - c * cx - s * cy, -s, c, cy + s * cx - c * cy)


def zone_mask(img: Image.Image, b: dict, work_edge: int = 1024) -> Image.Image | None:
    """亮部/陰影遮罩：模糊過的亮度（半徑短邊 2%）很平滑，所以在縮小圖上算完再放大回原尺寸，省記憶體也省時間"""
    if not (b.get("highlights") or b.get("shadows")):
        return None
    small = img.copy()
    small.thumbnail((work_edge, work_edge), Image.BILINEAR)
    lin = _exposure_wb(srgb_to_linear(np.asarray(small, np.float32) / 255), b)
    l8 = Image.fromarray((np.clip(linear_to_srgb(lin @ LUMA), 0, 1) * 255 + 0.5).astype(np.uint8))
    l8 = l8.filter(ImageFilter.GaussianBlur(min(small.size) * 0.02))
    return l8.resize(img.size, Image.BILINEAR) if l8.size != img.size else l8


def _exposure_wb(lin, b):
    ev = b.get("exposure", 0)
    if ev:
        lin *= np.float32(2 ** ev)
    temp, tint = b.get("temperature", 6500), b.get("tint", 0)
    if temp != 6500 or tint:
        lin = lin @ wb_matrix(temp, tint).T
    return lin


def render_file(src: str, recipe: dict, outputs: list, strip: int = 128) -> dict:
    """正式用：讀 JPG（照 EXIF 轉正）→ 裁切 → 分條調色 → 存檔。outputs = [(路徑, 長邊或 0, quality)]。
    分條處理讓 60MP 也只要幾百 MB；回傳耗時。"""
    t0 = time.perf_counter()
    img = Image.open(src)
    img.draft("RGB", img.size)
    img = ImageOps.exif_transpose(img).convert("RGB")
    img = geometry(img, recipe.get("crop"))
    b = effective(recipe)
    mask = zone_mask(img, b)
    W, H = img.size
    out = Image.new("RGB", (W, H))
    for y in range(0, H, strip):
        box = (0, y, W, min(H, y + strip))
        lb = np.asarray(mask.crop(box), np.float32) / 255 if mask is not None else None
        out.paste(render(img.crop(box), recipe, lb=lb, basic=b, geometry_done=True), (0, y))
    del img, mask
    for path, edge, q in outputs:
        o = out
        if edge and max(out.size) > edge:
            o = out.copy()
            o.thumbnail((edge, edge), Image.LANCZOS)
        o.save(path, "JPEG", quality=q)
    return {"size": [W, H], "seconds": round(time.perf_counter() - t0, 2)}


def render(img: Image.Image, recipe: dict, timings: dict | None = None, lb=None, basic=None, geometry_done=False) -> Image.Image:
    timings = {} if timings is None else timings
    b = effective(recipe) if basic is None else basic
    if not geometry_done:
        img = geometry(img, recipe.get("crop"))
    t0 = time.perf_counter()
    lin = srgb_to_linear(np.asarray(img.convert("RGB"), np.float32) / 255)
    timings["decode_linear"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    lin = _exposure_wb(lin, b)
    hi, sh = b.get("highlights", 0) / 100, b.get("shadows", 0) / 100
    if hi or sh:
        # app：明暗遮罩先模糊（半徑約短邊 2%），亮部 ±1.2EV、陰影 ±1.5EV 用遮罩混回去
        if lb is None:
            l8 = Image.fromarray((np.clip(linear_to_srgb(lin @ LUMA), 0, 1) * 255).astype(np.uint8))
            lb = np.asarray(l8.filter(ImageFilter.GaussianBlur(min(img.size) * 0.02)), np.float32) / 255
        if hi:
            m = ramp(lb, 0.4, 0.95)[..., None]
            lin = lin * (1 - m) + lin * np.float32(2 ** (hi * 1.2)) * m
        if sh:
            m = ramp(lb, 0.5, 0.04)[..., None]
            lin = lin * (1 - m) + lin * np.float32(2 ** (sh * 1.5)) * m
    timings["linear_ops"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    curve = recipe.get("curve", {})
    c, w, k = b.get("contrast", 0) / 100, b.get("whites", 0) / 100, b.get("blacks", 0) / 100
    if c or w or k or curve:
        tables = tone_table(c, w, k, curve, 1024)
        s = np.clip(linear_to_srgb(lin), 0, 1)
        idx = np.rint(s * 1023).astype(np.int32)
        lin = srgb_to_linear(np.stack([tables[i][idx[..., i]] for i in range(3)], -1))
    timings["curve"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    vib, sat = b.get("vibrance", 0) / 100, b.get("saturation", 0) / 100
    if vib:  # CIVibrance 的近似（對 app 實測擬合）：以 RGB 平均為灰點，越不飽和加越多；負值幾乎均勻
        g = lin.mean(-1, keepdims=True)
        if vib > 0:
            s = linear_to_srgb(np.clip(lin, 0, 1))
            mx = s.max(-1, keepdims=True)
            r = (mx - s.min(-1, keepdims=True)) / np.maximum(mx, 1e-4)  # 0..1，已經很飽和的少加
            h = rgb_to_hsl(s[..., 0], s[..., 1], s[..., 2])[0][..., None]
            w = np.interp(h, VIB_HUE[0], VIB_HUE[1]).astype(np.float32)  # 膚色（紅橙）少加，藍最多
            k = 1 + VIB_GAIN * vib * w * np.clip(1 - 1.6 * np.maximum(r - 0.4, 0), 0.1, 1)
        else:
            k = np.float32(1 + 0.645 * vib)
        lin = g + (lin - g) * k
    if sat:
        y = (lin @ LUMA)[..., None]
        lin = y + (lin - y) * np.float32(1 + sat)
    timings["color"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    mixer, gr = recipe.get("mixer", {}), recipe.get("grade", {})
    if mixer or gr:
        s = np.clip(linear_to_srgb(lin), 0, 1)
        s = grade(mix(s, mixer), gr)
        out = s
    else:
        out = np.clip(linear_to_srgb(lin), 0, 1)
    timings["mix_grade"] = time.perf_counter() - t0
    return Image.fromarray((out * 255 + 0.5).astype(np.uint8))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--recipe", required=True)
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--strip", type=int, default=0, help="分條處理（列數），量全尺寸記憶體用；有亮部/陰影時不能分條")
    a = ap.parse_args(argv)
    recipe = json.load(open(a.recipe))
    t0 = time.perf_counter()
    img = Image.open(a.src)
    img.draft("RGB", img.size)
    img = ImageOps.exif_transpose(img).convert("RGB")  # app 會照 EXIF 方向轉正（相簿8第1張就是直的），伺服器也要
    if a.max and max(img.size) > a.max:
        img.thumbnail((a.max, a.max), Image.LANCZOS)
    t_load = time.perf_counter() - t0
    timings: dict = {}
    t1 = time.perf_counter()
    if a.strip:  # 走正式的 render_file（分條＋縮小遮罩），量全尺寸時間與記憶體
        del img
        info = render_file(a.src, recipe, [(a.out, a.max, 95)], a.strip)
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
        print(json.dumps({**info, "load_s": round(t_load, 2), "total_s": round(time.perf_counter() - t0, 2), "peak_rss_mb": round(rss)}))
        return
    else:
        out = render(img, recipe, timings)
    t_render = time.perf_counter() - t1
    t2 = time.perf_counter()
    out.save(a.out, quality=95)
    t_save = time.perf_counter() - t2
    try:
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    except Exception:
        rss = -1
    print(json.dumps({"size": img.size, "load": round(t_load, 2), "render": round(t_render, 2), "save": round(t_save, 2),
                      "peak_rss_mb": round(rss), "steps": {k: round(v, 2) for k, v in timings.items()}}))


if __name__ == "__main__":
    main()
