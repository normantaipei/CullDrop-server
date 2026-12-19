"""網頁調色可行性原型（POC，不接 API）：用 PIL + numpy 照 app 的 DevelopPipeline 重做一份 JPG 調色。

只做「逐像素」的項目：曝光、色溫/色調（近似）、亮部/陰影（模糊明暗遮罩）、對比/白色/黑色、點曲線、
鮮豔度（近似）、飽和度、混色器、色輪、裁切。清晰度、去朦朧、光暈、暈影、降噪、銳利化、遮罩都還沒做。

用法：python develop_poc.py <src.jpg> <out.jpg> --recipe r.json [--max 1600]
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import numpy as np
from PIL import Image, ImageFilter, ImageOps

Image.MAX_IMAGE_PIXELS = 200_000_000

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
    u, v = u - nu * tint * 1e-4 * 3, v - nv * tint * 1e-4 * 3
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


def render(img: Image.Image, recipe: dict, timings: dict | None = None) -> Image.Image:
    timings = {} if timings is None else timings
    b = recipe.get("basic", {})
    crop = recipe.get("crop")
    if crop:  # {"x","y","w","h"} 0～1 的比例，POC 只做不旋轉的裁切
        W, H = img.size
        img = img.crop((round(crop["x"] * W), round(crop["y"] * H), round((crop["x"] + crop["w"]) * W), round((crop["y"] + crop["h"]) * H)))
    t0 = time.perf_counter()
    lin = srgb_to_linear(np.asarray(img.convert("RGB"), np.float32) / 255)
    timings["decode_linear"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    ev = b.get("exposure", 0)
    if ev:
        lin *= np.float32(2 ** ev)
    temp, tint = b.get("temperature", 6500), b.get("tint", 0)
    if temp != 6500 or tint:
        lin = lin @ wb_matrix(temp, tint).T
    hi, sh = b.get("highlights", 0) / 100, b.get("shadows", 0) / 100
    if hi or sh:
        # app：明暗遮罩先模糊（半徑約短邊 2%），亮部 ±1.2EV、陰影 ±1.5EV 用遮罩混回去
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
    if vib:  # CIVibrance 的近似：越不飽和的顏色加越多
        y = (lin @ LUMA)[..., None]
        mx, mn = lin.max(-1, keepdims=True), lin.min(-1, keepdims=True)
        sat_now = np.clip((mx - mn) / np.maximum(mx, 1e-6), 0, 1)
        lin = y + (lin - y) * (1 + vib * (1 - sat_now))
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
    if a.strip:
        W, H = img.size
        parts = [render(img.crop((0, y, W, min(H, y + a.strip))), recipe, timings) for y in range(0, H, a.strip)]
        out = Image.new("RGB", img.size)
        for n, p in enumerate(parts):
            out.paste(p, (0, n * a.strip))
    else:
        out = render(img, recipe, timings)
    t_render = time.perf_counter() - t1
    t2 = time.perf_counter()
    out.save(a.out, quality=95)
    t_save = time.perf_counter() - t2
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    except Exception:
        rss = -1
    print(json.dumps({"size": img.size, "load": round(t_load, 2), "render": round(t_render, 2), "save": round(t_save, 2),
                      "peak_rss_mb": round(rss), "steps": {k: round(v, 2) for k, v in timings.items()}}))


if __name__ == "__main__":
    main()
