"""調色回歸：伺服器照 develop_recipe.json 做合成測試圖，和 app（CulldropCoreChecks --develop）做的參考圖比 ΔE2000。
標準（規格 2026-12-19 網頁調色）：1600px mean ≤ 2.0；縮到 1/4 後 p99 ≤ 4。
用法：python develop_deltae.py [參考圖] [配方]；也可以 python develop_deltae.py --render <out.jpg> 只輸出伺服器的版本。
參考圖要重做（app 的管線改了）：python develop_chart.py chart.png，然後
  CulldropCoreChecks --develop chart.png develop_ref.jpg --recipe develop_recipe.json --max 1600"""
import json
import os
import sys

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)
import develop as dp  # noqa: E402
from develop_chart import chart  # noqa: E402


def lab(img):
    a = dp.srgb_to_linear(np.asarray(img.convert("RGB"), np.float32) / 255).reshape(-1, 3).astype(np.float64)
    xyz = a @ dp.SRGB_TO_XYZ.T / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 216 / 24389, np.cbrt(xyz), (24389 / 27 * xyz + 16) / 116)
    return np.stack([116 * f[:, 1] - 16, 500 * (f[:, 0] - f[:, 1]), 200 * (f[:, 1] - f[:, 2])], 1)


def de2000(l1, l2):
    L1, a1, b1 = l1.T
    L2, a2, b2 = l2.T
    C1, C2 = np.hypot(a1, b1), np.hypot(a2, b2)
    Cb = (C1 + C2) / 2
    G = 0.5 * (1 - np.sqrt(Cb**7 / (Cb**7 + 25**7)))
    a1p, a2p = (1 + G) * a1, (1 + G) * a2
    C1p, C2p = np.hypot(a1p, b1), np.hypot(a2p, b2)
    h1p, h2p = np.degrees(np.arctan2(b1, a1p)) % 360, np.degrees(np.arctan2(b2, a2p)) % 360
    dL, dC = L2 - L1, C2p - C1p
    dh = h2p - h1p
    dh = np.where(C1p * C2p == 0, 0, np.where(dh > 180, dh - 360, np.where(dh < -180, dh + 360, dh)))
    dH = 2 * np.sqrt(C1p * C2p) * np.sin(np.radians(dh / 2))
    Lb, Cbp = (L1 + L2) / 2, (C1p + C2p) / 2
    hs = h1p + h2p
    hb = np.where(C1p * C2p == 0, hs, np.where(np.abs(h1p - h2p) <= 180, hs / 2, np.where(hs < 360, (hs + 360) / 2, (hs - 360) / 2)))
    T = (1 - 0.17 * np.cos(np.radians(hb - 30)) + 0.24 * np.cos(np.radians(2 * hb)) + 0.32 * np.cos(np.radians(3 * hb + 6))
         - 0.20 * np.cos(np.radians(4 * hb - 63)))
    dth = 30 * np.exp(-(((hb - 275) / 25) ** 2))
    RC = 2 * np.sqrt(Cbp**7 / (Cbp**7 + 25**7))
    SL = 1 + 0.015 * (Lb - 50) ** 2 / np.sqrt(20 + (Lb - 50) ** 2)
    SC, SH = 1 + 0.045 * Cbp, 1 + 0.015 * Cbp * T
    RT = -np.sin(np.radians(2 * dth)) * RC
    return np.sqrt((dL / SL) ** 2 + (dC / SC) ** 2 + (dH / SH) ** 2 + RT * (dC / SC) * (dH / SH))


def compare(app: Image.Image, srv: Image.Image) -> dict:
    if srv.size != app.size:
        srv = srv.resize(app.size, Image.LANCZOS)
    d = de2000(lab(app), lab(srv))
    q = (app.width // 4, app.height // 4)
    ds = de2000(lab(app.resize(q, Image.BOX)), lab(srv.resize(q, Image.BOX)))
    return {"mean": round(float(d.mean()), 3), "p99": round(float(np.percentile(d, 99)), 3),
            "quarter_p99": round(float(np.percentile(ds, 99)), 3)}


def main():
    args = sys.argv[1:]
    recipe = json.load(open(os.path.join(HERE, "develop_recipe.json")))
    srv = dp.render(chart(), recipe)
    if args[:1] == ["--render"]:
        srv.save(args[1], quality=95)
        return
    ref = args[0] if args else os.path.join(HERE, "develop_ref.jpg")
    r = compare(Image.open(ref).convert("RGB"), srv)
    ok = r["mean"] <= 2.0 and r["quarter_p99"] <= 4.0
    print(json.dumps({**r, "ok": ok}))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
