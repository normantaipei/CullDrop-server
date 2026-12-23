"""伺服器端調色渲染：用 PIL + numpy 照 app 的 DevelopPipeline 重做一份 JPG 調色（返圖頁的調色版下載用）。

來源一律是 JPG（有修容就用修容後的）。做的項目：曝光、色溫/色調（近似，只有 source=image 的紀錄；
對著 RAW 調的紀錄改成照 app 傳上來的預覽校正，見 match_look）、
亮部/陰影（模糊明暗遮罩）、對比/白色/黑色、點曲線、鮮豔度（近似）、飽和度、混色器、色輪、裁切（含旋轉/翻轉/拉直/鏡頭校正/透視校正）。
清晰度、去朦朧、光暈、暈影、降噪（含 AI 降噪）、銳利化、遮罩不做，analyze() 會列在 skipped 裡給前端提示。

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


# 鮮豔度：對 app 的 CIVibrance 用色塊圖（每個頻道 17 階、4913 色）實測出來的行為。
#   · 灰點是線性 RGB 的平均，顏色沿著「灰點 → 原色」這條線移動
#   · s = 離色域邊界的比例（0 是灰、1 是有頻道碰到 0 或 1）；正值時 1 - s' = (1 - s)^p，
#     所以接近灰的加最多、已經貼到邊界的完全不動；p 只看強度和色相
#   · 膚色（紅到橙黃）幾乎不動：p 另有一條很平的曲線，兩條之間用色相混
#   · 負值是線性的：k = 1 + 強度 × f(s)，貼近邊界的減得多一點；膚色只減一小部分
VIB_AMOUNT = np.array([0, .15, .3, .6, 1], np.float32)
VIB_POWER = np.array([1, 1.36, 1.72, 2.30, 2.85], np.float32)
VIB_POWER_SKIN = np.array([1, 1.05, 1.095, 1.13, 1.14], np.float32)
VIB_HUE = (np.array([0, 3, 42, 54, 60, 327, 345, 357, 360], np.float32),   # sRGB HSL 色相 → 0 膚色、1 一般
           np.array([.1, 0, 0, .3, 1, 1, .6, .55, .1], np.float32))
VIB_NEG, VIB_NEG_EDGE, VIB_NEG_SKIN = 0.64, 0.20, 0.18


def vibrance(lin, vib):
    g = lin.mean(-1, keepdims=True)
    c = np.clip(lin, 0, 1)
    gc = c.mean(-1, keepdims=True)
    s = np.clip(np.maximum((gc - c.min(-1, keepdims=True)) / np.maximum(gc, 1e-6),
                           (c.max(-1, keepdims=True) - gc) / np.maximum(1 - gc, 1e-6)), 0, 1)
    e = linear_to_srgb(c)
    u = np.interp(rgb_to_hsl(e[..., 0], e[..., 1], e[..., 2])[0][..., None], VIB_HUE[0], VIB_HUE[1]).astype(np.float32)
    if vib > 0:
        v = min(vib, 1)
        ps = np.float32(np.interp(v, VIB_AMOUNT, VIB_POWER_SKIN))
        p = ps + (np.float32(np.interp(v, VIB_AMOUNT, VIB_POWER)) - ps) * u
        k = np.where(s > 1e-3, (1 - (1 - s) ** p) / np.maximum(s, 1e-3), p)
    else:
        f = VIB_NEG + VIB_NEG_EDGE * np.clip((s - 0.7) / 0.3, 0, 1)
        k = 1 + max(vib, -1) * f * (VIB_NEG_SKIN + (1 - VIB_NEG_SKIN) * u)
    return g + (lin - g) * k.astype(np.float32)


VERSION = 3 # 渲染演算法版本：改了會讓畫面不同的地方就加一，快取會跟著失效
SKIPPABLE = ("clarity", "dehaze", "glow", "vignette", "sharpen", "luminanceNoise", "colorNoise", "denoise")   # denoise：app 的 AI 降噪（模型只在手機上）
RAW_ONLY = ("temperature", "tint", "sharpen", "luminanceNoise", "colorNoise")


def is_raw(recipe: dict) -> bool:
    """app 對著 RAW 調的紀錄（source 不是 image；沒寫＝舊版＝RAW）"""
    return recipe.get("source") != "image"


def analyze(recipe: dict, matched: bool = False) -> dict:
    """伺服器只照 JPG 做：回傳這份紀錄裡哪些項目在網頁上不會套用，給返圖頁提示。
    matched：有 app 的預覽可以校正（match_look），RAW 的色溫 / 色調就不算沒套用"""
    b = recipe.get("basic", {}) or {}
    raw = is_raw(recipe)
    skipped = [k for k in SKIPPABLE if b.get(k)]
    if raw and not matched:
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
    """存檔時檢查 DevelopCrop：quarter 是整數、angle 是有限數字、x/y/w/h 是 0..1 且框在畫面內、寬高大於 0；
    有 flipH / flipV 的話要是布林，有 distortion、perspectiveV、perspectiveH 的話要是 −100..100 的數字。
    沒有 crop（null）也算對。容許一點浮點誤差。"""
    if crop is None:
        return True
    if not isinstance(crop, dict):
        return False
    q = crop.get("quarter", 0)
    if isinstance(q, bool) or not isinstance(q, int):
        return False
    if any(not isinstance(crop.get(k, False), bool) for k in ("flipH", "flipV")):
        return False
    for k in ("distortion", "perspectiveV", "perspectiveH"):
        amount = crop.get(k, 0)
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or abs(amount) > 100:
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
    """DevelopCrop：先做鏡頭校正 distortion，順時針轉 quarter×90°，在轉完的畫面裡左右翻 flipH、上下翻 flipV，
    透視校正 perspectiveV / perspectiveH，再拉直 angle 度（放大填滿畫框），最後裁 x/y/w/h（畫框比例、y 由上往下）。順序和 app 的 DevelopGeometry 一樣"""
    if not crop:
        return img
    img = lens(img, float(crop.get("distortion", 0) or 0))
    for _ in range(int(crop.get("quarter", 0)) % 4):
        img = img.transpose(Image.ROTATE_270)
    if crop.get("flipH"):
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    if crop.get("flipV"):
        img = img.transpose(Image.FLIP_TOP_BOTTOM)
    img = perspective(img, float(crop.get("perspectiveV", 0) or 0), float(crop.get("perspectiveH", 0) or 0))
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


def lens_source(x, y, W, H, amount):
    """鏡頭校正後畫面上的 (x, y)（像素，可以是陣列）是原圖上的哪裡。和 app 的 DevelopLens 同一套算式：
    半徑以半條對角線為 1；正的（修魚眼／桶狀）取 atan(c·s·r)/c、c = 1.5×量，s 讓長邊中點剛好貼邊；
    負的（修枕狀）取 tan(c·s·r)/c、c = 量，s 讓四個角剛好貼邊"""
    a = min(1.0, abs(amount) / 100)
    cx, cy, half = W / 2, H / 2, math.hypot(W, H) / 2
    dx, dy = (np.asarray(x, np.float64) - cx) / half, (np.asarray(y, np.float64) - cy) / half
    r = np.maximum(np.hypot(dx, dy), 1e-9)
    if amount > 0:
        c = 1.5 * a
        edge = min(W, H) / 2 / half
        k = np.arctan(c * math.tan(c * edge) / (c * edge) * r) / (c * r)
    else:
        c = a
        k = np.tan(c * math.atan(c) / c * r) / (c * r)
    return cx + dx * k * half, cy + dy * k * half


def lens(img: Image.Image, amount: float, cells: int = 64) -> Image.Image:
    """鏡頭校正（−100..100，0 = 不動）：把畫面切成小格，每格的四個角照 lens_source 找原圖的位置，格子裡用雙線性帶過去。
    變形很平滑，64 格和逐像素算差不到半個像素"""
    if not amount or not math.isfinite(amount):
        return img
    W, H = img.size
    nx = max(1, min(cells, W // 8))
    ny = max(1, min(cells, H // 8))
    xs = [round(i * W / nx) for i in range(nx + 1)]
    ys = [round(j * H / ny) for j in range(ny + 1)]
    gx, gy = np.meshgrid(np.asarray(xs, np.float64), np.asarray(ys, np.float64))
    sx, sy = lens_source(gx, gy, W, H, amount)
    mesh = []
    for j in range(ny):
        for i in range(nx):
            quad = (sx[j, i], sy[j, i], sx[j + 1, i], sy[j + 1, i], sx[j + 1, i + 1], sy[j + 1, i + 1], sx[j, i + 1], sy[j, i + 1])   # 左上、左下、右下、右上
            mesh.append(((xs[i], ys[j], xs[i + 1], ys[j + 1]), tuple(float(v) for v in quad)))
    return img.transform((W, H), Image.MESH, mesh, Image.BICUBIC)


PERSPECTIVE_TILT = 0.24   # 滑桿拉到底的斜率，和 app 的 DevelopPerspective.maxTilt 一樣


def _tilts(vertical, horizontal):
    v = max(-1.0, min(1.0, vertical / 100)) * PERSPECTIVE_TILT
    h = max(-1.0, min(1.0, horizontal / 100)) * PERSPECTIVE_TILT
    return v, h, 1 - abs(v) - abs(h)


def perspective_source(x, y, W, H, vertical, horizontal):
    """透視校正後畫面上的 (x, y)（像素）是原畫面上的哪裡。和 app 的 DevelopPerspective 同一套算式：
    以中心為原點、X Y 各除以半寬半高，取 k·(X, Y) / (1 − v·Y − h·X)，k = 1 − |v| − |h|（放大到剛好沒有空白）"""
    v, h, k = _tilts(vertical, horizontal)
    hw, hh = W / 2, H / 2
    X, Y = x - hw, y - hh
    s = k / (1 - v * Y / hh - h * X / hw)
    return hw + X * s, hh + Y * s


def perspective(img: Image.Image, vertical: float, horizontal: float) -> Image.Image:
    """透視校正（各 −100..100，都是 0 = 不動）：垂直正的把上面拉寬，水平正的把左邊拉高。尺寸不變"""
    if not (vertical or horizontal) or not (math.isfinite(vertical) and math.isfinite(horizontal)):
        return img
    v, h, k = _tilts(vertical, horizontal)
    W, H = img.size
    hw, hh = W / 2, H / 2
    # PIL 的 PERSPECTIVE：來源 = (a·x + b·y + c, d·x + e·y + f) / (g·x + i·y + 1)，x y 是像素中心（PIL 自己加 0.5）、
    # 算出來的也是連續座標，所以直接把 perspective_source 展開、分母的常數項除成 1 就好
    gx, gy, d0 = -h / hw, -v / hh, 1 + v + h
    coeffs = tuple(t / d0 for t in (k + hw * gx, hw * gy, hw * (d0 - k), hh * gx, k + hh * gy, hh * (d0 - k), gx, gy))
    return img.transform((W, H), Image.PERSPECTIVE, coeffs, Image.BICUBIC)


def _affine(W, H, deg, scale):
    # 輸出座標 → 來源座標：平移到中心、反向縮放、旋轉、平移回去
    r = math.radians(deg)
    c, s = math.cos(r) / scale, math.sin(r) / scale
    cx, cy = W / 2, H / 2
    return (c, s, cx - c * cx - s * cy, -s, c, cy + s * cx - c * cy)


ZONE_BLUR = 0.006   # 遮罩的模糊半徑 = 圖寬 × 0.006（和 app 的 DevelopPipeline.luma 一樣）


def _zone_luma(lin, size) -> Image.Image:
    """app 的明暗遮罩：Rec.709 亮度（上限 1）用 gamma 1/2.2 編碼後做高斯模糊。lin 是曝光、白平衡之後的線性值"""
    l8 = Image.fromarray((np.clip(lin @ LUMA, 0, 1) ** np.float32(1 / 2.2) * 255 + 0.5).astype(np.uint8))
    return l8.filter(ImageFilter.GaussianBlur(size[0] * ZONE_BLUR))


def zone_mask(img: Image.Image, b: dict, work_edge: int = 1024) -> Image.Image | None:
    """亮部/陰影遮罩：模糊過的亮度很平滑，所以在縮小圖上算完再放大回原尺寸，省記憶體也省時間"""
    if not (b.get("highlights") or b.get("shadows")):
        return None
    small = img.copy()
    small.thumbnail((work_edge, work_edge), Image.BILINEAR)
    l8 = _zone_luma(_exposure_wb(srgb_to_linear(np.asarray(small, np.float32) / 255), b), small.size)
    return l8.resize(img.size, Image.BILINEAR) if l8.size != img.size else l8


def _exposure_wb(lin, b):
    m = b.get("_matrix")
    if m is not None:   # 照 app 預覽校正出來的白平衡、曝光、飽和度差（match_look）
        lin = np.maximum(lin @ np.asarray(m, np.float32).T, 0)
    ev = b.get("exposure", 0)
    if ev:
        lin *= np.float32(2 ** ev)
    temp, tint = b.get("temperature", 6500), b.get("tint", 0)
    if temp != 6500 or tint:
        lin = lin @ wb_matrix(temp, tint).T
    return lin


def render_file(src: str, recipe: dict, outputs: list, strip: int = 128, reference: str | None = None) -> dict:
    """正式用：讀 JPG（照 EXIF 轉正）→ 裁切 → 分條調色 → 存檔。outputs = [(路徑, 長邊或 0, quality)]。
    分條處理讓 60MP 也只要幾百 MB；回傳耗時。
    reference：app 傳上來的同一份編輯的預覽。對著 RAW 調的紀錄會照它校正白平衡和曝光（match_look）。"""
    t0 = time.perf_counter()
    img = Image.open(src)
    img.draft("RGB", img.size)
    img = ImageOps.exif_transpose(img).convert("RGB")
    img = geometry(img, recipe.get("crop"))
    b = effective(recipe)
    matched = False
    if reference and is_raw(recipe):
        try:
            with Image.open(reference) as ref:
                m = match_look(img, recipe, ref.convert("RGB"), b)
        except Exception:
            m = None
        if m:
            b.update(m)
            matched = True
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
    return {"size": [W, H], "seconds": round(time.perf_counter() - t0, 2), "matched": matched}


# ---------- 照 app 的預覽校正 ----------
# 對著 RAW 調的紀錄，伺服器只有相機的 JPG 可以當底：RAW 的色溫 / 色調是絕對值（K），不知道拍攝當下是多少就換算不了，
# RAW 解出來的亮度、飽和度和相機 JPG 也不一樣。硬套的結果可以差很遠（室內黃光拍的、在 app 把色溫拉回來的，網頁上還是一片黃又過曝）。
# app 存檔時會傳一張自己算好的預覽（look，長邊 2048），那就是正確答案：拿它當目標，
# 找一個 3×3 的矩陣（線性空間、最前面乘：對角線是白平衡 + 曝光，其餘是飽和度和色偏）讓伺服器的結果最接近它，
# 再用每個色版一條輸出曲線補剩下的影調差。
# 兩張圖不保證對齊到像素（RAW 解碼的邊界、鏡頭校正、修容），所以都縮小、再合併成大格子比平均。

MATCH_EDGE = 256      # 校正時算圖的長邊
MATCH_POOL = 4        # 幾乘幾個像素合成一格再比
MATCH_GAIN = 3.0      # 白平衡 + 曝光最多調幾檔（EV）


def _pooled(img: Image.Image) -> np.ndarray:
    a = np.asarray(img, np.float32)
    h, w = a.shape[0] // MATCH_POOL * MATCH_POOL, a.shape[1] // MATCH_POOL * MATCH_POOL
    return a[:h, :w].reshape(h // MATCH_POOL, MATCH_POOL, w // MATCH_POOL, MATCH_POOL, 3).mean((1, 3))


def _least_squares(residual, x, step=0.05, rounds=12, limit=None):
    """Levenberg–Marquardt，導數用差分。未知數只有幾個、一次算圖幾毫秒，不值得為這個多裝 scipy"""
    n = len(x)
    r = residual(x)
    err, lam = float(r @ r), 1e-2
    for _ in range(rounds):
        J = np.stack([(residual(x + np.eye(n)[i] * step) - r) / step for i in range(n)], 1)
        A, g = J.T @ J, J.T @ r
        gained = 0.0
        for _ in range(6):
            try:
                d = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-6), -g)
            except np.linalg.LinAlgError:
                break
            x2 = x + np.clip(d, -1.5, 1.5)
            if limit is not None:
                x2 = np.clip(x2, -limit, limit)
            r2 = residual(x2)
            e2 = float(r2 @ r2)
            if e2 < err:
                gained, x, r, err, lam = err - e2, x2, r2, e2, lam / 3
                break
            lam *= 4
        if gained <= 1e-4 * err:
            break
    return x, err


def match_look(img: Image.Image, recipe: dict, reference: Image.Image, basic: dict | None = None) -> dict | None:
    """img：轉正、裁切好的來源；reference：app 的預覽。回傳要併進 basic 的 {"_matrix": 3×3, "_curve": 3 條 256 格的表}；
    比例對不上（不是同一份裁切）或圖太小就回 None，不校正。"""
    b = dict(effective(recipe) if basic is None else basic)
    b.pop("_matrix", None)
    b.pop("_curve", None)
    W, H = img.size
    rw, rh = reference.size
    if min(W, H) < 64 or min(rw, rh) < 64 or abs(W / H - rw / rh) > 0.02 * (W / H):
        return None
    small = img.copy()
    small.thumbnail((MATCH_EDGE, MATCH_EDGE), Image.BOX)
    target = _pooled(reference.resize(small.size, Image.BOX))
    # 過曝、死黑的格子資訊是壞的（怎麼調都對不上），比重放低
    weight = np.where((target.max(-1) > 250) | (target.max(-1) < 4), 0.2, 1.0).astype(np.float32)[..., None]

    def shot(matrix):
        return render(small, recipe, basic=dict(b, _matrix=matrix), geometry_done=True)

    def miss(matrix):
        return ((_pooled(shot(matrix)) - target) * weight).ravel()

    # 第一步：R、G、B 各差幾檔（白平衡 + 曝光）。差得遠的時候先把大方向找對，矩陣才收斂得到好的地方
    ev, _ = _least_squares(lambda x: miss(np.diag(np.exp2(x))), np.zeros(3), limit=MATCH_GAIN)
    gains = np.exp2(ev)
    # 第二步：整個矩陣（相對於增益的偏移）。每一列的非對角項限制在 ±0.6，不讓它為了湊數字把顏色翻掉
    def matrix_of(x):
        return (np.eye(3) + np.clip(x.reshape(3, 3), -0.6, 0.6)) * gains[None, :]
    mx, _ = _least_squares(lambda x: miss(matrix_of(x)), np.zeros(9), step=0.02)
    matrix = matrix_of(mx).astype(np.float32)

    # 剩下的影調差：每個色版「伺服器算出來的值 → app 的值」的對照表。相機 JPG 和 RAW 解出來的反差不一樣，矩陣補不了
    out = np.asarray(shot(matrix), np.float32)
    ref = np.asarray(reference.resize(small.size, Image.BOX), np.float32)
    curve = []
    for c in range(3):
        sv, rv = out[..., c].ravel(), ref[..., c].ravel()
        idx = np.clip(np.digitize(sv, np.linspace(0, 255, 25)) - 1, 0, 23)
        count = np.bincount(idx, minlength=24).astype(np.float64)
        mean_s = np.bincount(idx, sv, 24) / np.maximum(count, 1)
        mean_r = np.bincount(idx, rv, 24) / np.maximum(count, 1)
        ok = count >= max(20, sv.size * 0.002)        # 樣本太少的格子不信
        if ok.sum() < 3:
            curve.append(np.arange(256, dtype=np.uint8))
            continue
        xs, ys = mean_s[ok], np.maximum.accumulate(mean_r[ok])   # 單調：不讓亮的變得比暗的暗
        lut = np.interp(np.arange(256), xs, ys)
        # 頭尾沒樣本的地方照最近那一格的差平移，不外插出奇怪的斜率
        lo, hi = int(xs[0]), int(xs[-1])
        lut[:lo] = np.arange(lo) + (ys[0] - xs[0])
        lut[hi + 1:] = np.arange(hi + 1, 256) + (ys[-1] - xs[-1])
        curve.append((np.maximum.accumulate(np.clip(lut, 0, 255)) + 0.5).astype(np.uint8))
    return {"_matrix": matrix, "_curve": curve}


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
        # app：明暗遮罩先模糊，亮部 ±1.2EV、陰影 ±1.5EV 用遮罩混回去
        if lb is None:
            lb = np.asarray(_zone_luma(lin, img.size), np.float32) / 255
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
    if vib:
        lin = vibrance(lin, vib)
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
    px = (out * 255 + 0.5).astype(np.uint8)
    curve = b.get("_curve")
    if curve is not None:   # 校正後剩下的影調差（match_look）
        px = np.stack([curve[i][px[..., i]] for i in range(3)], -1)
    return Image.fromarray(px)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--recipe", required=True)
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--strip", type=int, default=0, help="分條處理（列數），量全尺寸記憶體用；有亮部/陰影時不能分條")
    ap.add_argument("--reference", help="app 的預覽：對著 RAW 調的紀錄照它校正白平衡和曝光")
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
        info = render_file(a.src, recipe, [(a.out, a.max, 95)], a.strip, reference=a.reference)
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
