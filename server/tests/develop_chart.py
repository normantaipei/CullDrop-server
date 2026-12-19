"""調色回歸測試用的合成測試圖（不是照片，可以放進公開 repo）：灰階、色相×明度漸層、飽和色塊、柔和的大塊明暗。
python develop_chart.py <out.png>：同樣的程式永遠產生同一張圖。"""
import sys

import numpy as np
from PIL import Image, ImageFilter

W, H = 1600, 1066


def chart() -> Image.Image:
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    img = np.zeros((H, W, 3), np.float32)
    # 上半：色相（橫）× 明度（直）
    top = y < H * 0.5
    h = x / W * 6
    i = np.floor(h) % 6
    f = h - np.floor(h)
    v = 0.15 + 0.85 * (1 - y / (H * 0.5))
    s = 0.75
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    rgb = np.select([i[..., None] == k for k in range(6)],
                    [np.stack(c, -1) for c in ((v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q))])
    img[top] = rgb[top]
    # 中間：灰階
    mid = (y >= H * 0.5) & (y < H * 0.62)
    img[mid] = (x / W)[mid][:, None]
    # 下半：膚色、天空、草地這類常見色塊，加上大面積柔和的明暗（亮部/陰影遮罩會用到）
    bot = y >= H * 0.62
    patches = [(0.85, 0.62, 0.50), (0.62, 0.42, 0.32), (0.45, 0.62, 0.85), (0.30, 0.50, 0.22), (0.92, 0.88, 0.80),
               (0.10, 0.10, 0.14), (0.75, 0.20, 0.25), (0.95, 0.75, 0.20)]
    col = np.minimum((x / W * len(patches)).astype(int), len(patches) - 1)
    base = np.array(patches, np.float32)[col]
    shade = 0.35 + 0.9 * np.exp(-(((x - W * 0.3) / (W * 0.25)) ** 2 + ((y - H * 0.8) / (H * 0.2)) ** 2))
    img[bot] = np.clip(base * shade[..., None], 0, 1)[bot]
    out = Image.fromarray((np.clip(img, 0, 1) * 255 + 0.5).astype(np.uint8))
    return out.filter(ImageFilter.GaussianBlur(1.5))   # 不要銳利邊緣：比的是調色，不是縮圖濾鏡


if __name__ == "__main__":
    chart().save(sys.argv[1])
