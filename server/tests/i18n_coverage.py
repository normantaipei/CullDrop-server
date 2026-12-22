"""server/app/*.py 裡每一句 HTTPException 的中文訊息，i18n 表上都要有英文和日文。
印出 {"missing": [...]}；smoke.sh 檢查它是空的，新加端點忘了補翻譯就會在這裡被擋下來。

    python server/tests/i18n_coverage.py
"""
import ast
import glob
import json
import os
import re
import sys

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
import i18n  # noqa: E402

CJK = re.compile(r"[一-鿿]")
KANA = re.compile(r"[぀-ヿ]")
HOLE = "X1"      # f-string 裡會變動的部分，拿一個不含中文的字代進去試翻


def template(node):
    """字串常數或 f-string → 文字（變動的部分換成 HOLE）；其他寫法（變數、函式呼叫）回 None"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else HOLE for v in node.values)
    return None


missing = []
for path in sorted(glob.glob(os.path.join(APP, "*.py"))):
    name = os.path.basename(path)
    if name == "i18n.py":
        continue
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) != "HTTPException":
            continue
        for arg in list(node.args[1:2]) + [k.value for k in node.keywords if k.arg == "detail"]:
            text = template(arg)
            if text is None or not CJK.search(text):
                continue
            en, ja = i18n.tr(text, "en"), i18n.tr(text, "ja")
            # 英文裡不能還有中文；日文要嘛有假名，要嘛至少和中文不一樣（全漢字的句子）
            if en == text or CJK.search(en) or (ja == text and not KANA.search(ja)):
                missing.append("%s:%d %s" % (name, node.lineno, text))

print(json.dumps({"missing": missing}, ensure_ascii=False))
