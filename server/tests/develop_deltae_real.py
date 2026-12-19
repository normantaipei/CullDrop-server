"""調色回歸（真實照片）：照片不進 repo（公開），放在 server/tests/real/（已 gitignore）或 CULLDROP_REAL_DELTAE 指的資料夾。
每組三個檔：<名>.jpg（原圖）、<名>.recipe.json（配方）、<名>.app.jpg（app 用 CulldropCoreChecks --develop --max 1600 做的參考圖）。
做法和 QA 一樣：原圖 LANCZOS 縮到參考圖大小、伺服器整條管線算一次、比 ΔE2000（mean ≤ 2.0、¼ p99 ≤ 4）。
沒有任何一組就印 {"ok": null}（smoke 視為略過）。"""
import glob
import json
import os
import sys

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)
import develop as dp  # noqa: E402
from develop_deltae import compare  # noqa: E402


def main():
    root = os.environ.get("CULLDROP_REAL_DELTAE") or os.path.join(HERE, "real")
    out, ok = {}, None
    for app_path in sorted(glob.glob(os.path.join(root, "*.app.jpg"))):
        name = os.path.basename(app_path)[:-8]
        orig, recipe = os.path.join(root, name + ".jpg"), os.path.join(root, name + ".recipe.json")
        if not (os.path.exists(orig) and os.path.exists(recipe)):
            continue
        app = Image.open(app_path).convert("RGB")
        src = Image.open(orig).convert("RGB").resize(app.size, Image.LANCZOS)
        with open(recipe) as f:
            srv = dp.render(src, json.load(f))
        r = compare(app, srv.resize(app.size, Image.LANCZOS) if srv.size != app.size else srv)
        r["ok"] = r["mean"] <= 2.0 and r["quarter_p99"] <= 4.0
        out[name] = r
        ok = r["ok"] if ok is None else ok and r["ok"]
    print(json.dumps({"ok": ok, "cases": out}))


if __name__ == "__main__":
    main()
