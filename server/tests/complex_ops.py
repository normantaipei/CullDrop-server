"""smoke.sh 的一段：同時進行、做到一半中斷、做到一半刪除，這些用 curl 一個一個打測不出來的情況。
smoke.sh 會帶好環境變數、在 server/ 底下跑：complex_ops.py <http://host:port> <token>
每個檢查印一行 got<TAB>want<TAB>說明，由 smoke.sh 的 chk 比對；最後一行是 finished，沒有這行代表中途壞掉。"""
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

sys.path.insert(0, os.getcwd())
import app.main as m      # noqa: E402  直接問伺服器的程式：還要不要算、清理

BASE, TOKEN = urlsplit(sys.argv[1]), sys.argv[2]
DATA = Path(os.environ["CULLDROP_DATA"])
RENDER = DATA / "render"


def chk(got, want, what):
    print(f"{got}\t{want}\t{what}", flush=True)


def call(method, path, body=None, headers=None):
    con = http.client.HTTPConnection(BASE.hostname, BASE.port, timeout=60)
    h = {"Authorization": f"Bearer {TOKEN}", **(headers or {})}
    if isinstance(body, dict):
        body, h["Content-Type"] = json.dumps(body).encode(), "application/json"
    con.request(method, path, body=body, headers=h)
    r = con.getresponse()
    data = r.read()
    con.close()
    return r.status, r.headers, data


def js(method, path, body=None):
    st, _, data = call(method, path, body)
    return json.loads(data) if st == 200 else {"status": st}


def jpeg(w=700, h=500) -> bytes:
    """每次內容都不一樣"""
    im = Image.frombytes("RGB", (w // 10, h // 10), secrets.token_bytes((w // 10) * (h // 10) * 3)).resize((w, h))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=92)
    return out.getvalue()


def up_headers(data, album, name, start=0, end=None):
    end = len(data) - 1 if end is None else end
    return {"Content-Range": f"bytes {start}-{end}/{len(data)}", "X-SnapPipe-Album": album, "X-SnapPipe-Filename": name}


def put(uid, data, album, name, start=0):
    st, h, body = call("PUT", f"/api/uploads/{uid}", data[start:], up_headers(data, album, name, start))
    return st, h.get("Upload-Offset"), json.loads(body)


def put_open(uid, data, album, name, send: int):
    """開始傳，只送前 send bytes 就停著（連線還開著）"""
    s = socket.create_connection((BASE.hostname, BASE.port), timeout=60)
    head = {"Host": "x", "Authorization": f"Bearer {TOKEN}", "Content-Length": len(data), **up_headers(data, album, name)}
    s.sendall((f"PUT /api/uploads/{uid} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in head.items()) + "\r\n").encode())
    s.sendall(data[:send])
    return s


def uid():
    return secrets.token_hex(20)


def album(slug):
    return js("POST", "/api/manage/albums", {"slug": slug})["share_key"]


def photos(slug):
    return js("GET", f"/api/manage/albums/{slug}")["photos"]


def original(photo_id) -> bytes:
    p = DATA / "originals" / photo_id[:2] / f"{photo_id}.jpg"
    return p.read_bytes() if p.exists() else b""


def wait(fn, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.05)
    return None


# ---------- 上傳 ----------
album("cx_up")
wrong, added, damaged = [], [], 0
for i in range(10):
    data, u, n0, out = jpeg(), uid(), len(photos("cx_up")), []
    gate = threading.Barrier(2)

    def one():
        gate.wait()
        out.append(put(u, data, "cx_up", f"S{i}.JPG"))
    ts = [threading.Thread(target=one) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    sha = hashlib.sha256(data).hexdigest()
    for st, offset, d in out:
        if not (st == 200 and d.get("photo_id") == sha) and not (st == 409 and offset is not None):
            wrong.append((st, offset, d))
    added.append(len(photos("cx_up")) - n0)
    damaged += original(sha) != data
chk(wrong, [], "same upload id sent twice at once, 10 rounds: 200 with the same photo, or 409 with Upload-Offset")
chk(added, [1] * 10, "…exactly one photo per round")
chk(damaged, 0, "…stored originals are byte-identical")

data, u = jpeg(1500, 1000), uid()
half = len(data) // 2
put_open(u, data, "cx_up", "DROP.JPG", half).close()
head = lambda: int(call("HEAD", f"/api/uploads/{u}")[1].get("Upload-Offset") or 0)      # noqa: E731
wait(lambda: head() == half, 3)
chk(head(), half, "connection dropped mid-upload: HEAD says how much arrived")
st, _, d = put(u, data, "cx_up", "DROP.JPG", start=half)
chk((st, d.get("complete"), original(hashlib.sha256(data).hexdigest()) == data), (200, True, True), "…resuming from there works first time, byte-identical")

data, u = jpeg(1500, 1000), uid()
half = len(data) // 2
old = put_open(u, data, "cx_up", "STALL.JPG", half)         # 換網路：舊連線沒斷也沒資料
wait(lambda: head() == half, 3)
t0 = time.time()
st, offset, _ = put(u, data, "cx_up", "STALL.JPG")
chk((st, offset, time.time() - t0 < 15), (409, str(half), True), "a stalled request makes way for the retry: 409 with the real offset")
st, _, d = put(u, data, "cx_up", "STALL.JPG", start=half)
old.close()
chk((st, d.get("complete"), original(hashlib.sha256(data).hexdigest()) == data), (200, True, True), "…which then completes, byte-identical")

leaks = []
for name, body in (("text", b"hello, not a photo" * 20), ("junk", jpeg()[:20] + b"\0" * 3000), ("cut", jpeg()[:9000])):
    st, _, d = put(uid(), body, "cx_up", "BAD.JPG")
    if st not in (400, 415) or "/" in d["detail"] or "tmp" in d["detail"] or str(DATA) in d["detail"]:
        leaks.append((name, st, d))
chk(leaks, [], "rejected uploads don't reveal server paths")
chk(put(uid(), b"hello, not a photo", "cx_up", "BAD.JPG")[2]["detail"], "只接受 JPEG", "…just the reason")
png = io.BytesIO()
Image.new("RGB", (20, 20)).save(png, "PNG")
chk(put(uid(), png.getvalue(), "cx_up", "BAD.JPG")[2]["detail"], "只接受 JPEG（PNG）", "…and the format, when it is a known one")

st, _, d = put(uid(), jpeg(), "cx_up", "L" * 300 + ".jpg")
put(uid(), b"II*\0\x08\0\0\0" + b"\0" * 5000, "cx_up", "L" * 300 + ".ARW")
mine = [p for p in photos("cx_up") if p["id"] == d.get("photo_id")]
chk((st, [(len(p["name"]), p["name"][-4:], (p["raw_name"] or "")[-4:]) for p in mine]), (200, [(194, ".jpg", ".ARW")]),
    "a 300-character filename is shortened, not refused, and still pairs with its RAW")

# ---------- 算圖：只算最新的 ----------
A, B = album("cx_a"), album("cx_b")
big = [jpeg(2400, 1600) for _ in range(4)]
P = [put(uid(), b, "cx_a", f"P{i}.JPG")[2]["photo_id"] for i, b in enumerate(big)]
put(uid(), big[1], "cx_b", "P1.JPG")


def save(key, pid, exposure):
    js("POST", f"/api/share/{key}/develop/{pid}", {"recipe": {"version": 1, "source": "image", "basic": {"exposure": exposure}}})


def info(key, pid, method="GET"):
    return js(method, f"/api/share/{key}/render/{pid}")


def files(pid, aid=None, root=RENDER):
    return sorted(str(p.relative_to(RENDER)) for p in root.glob(f"**/{pid}_{'*' if aid is None else aid}_*"))


looks = []
for i in range(40):
    save(A, P[0], 0.01 * (i + 1))
    looks.append(info(A, P[0], "POST")["look"])
    if i == 19:
        job = js("POST", f"/api/share/{A}/export")["job"]
t0 = time.time()
state = wait(lambda: info(A, P[0])["state"] == "done", 60)
chk((state, time.time() - t0 < 10), (True, True), "40 edits saved in a row, each asking for a render: the newest is ready soon")
ex = lambda j: js("GET", f"/api/share/{A}/export/{j}")      # noqa: E731
chk(wait(lambda: ex(job)["state"] == "done", 60), True, "…an export started halfway still gets the version it was opened with")
wait(lambda: not list(RENDER.glob(f"*/{P[0]}_*.queued")), 60)
made = [f for f in files(P[0]) if f.endswith("_o.jpg")]
chk((len(made) <= 20, sum(looks[19] in f for f in made), sum(looks[-1] in f for f in made)), (True, 1, 1), "…and replaced versions nobody needs are skipped")
aid = int(m.PHOTO_FILE_RE.match(Path(made[0]).name)[2])
want = lambda look: m._render_wanted(aid, P[0], m.render_base(aid, P[0], look), look=look)      # noqa: E731
chk([want(looks[-1]), want(looks[19]), want(looks[5])], ["now", "later", "drop"], "current version now, exported one later, the rest not at all")
q, order = m.RenderQueue(), []
q.put("export", later=True)
[q.put(i) for i in range(6)]
for _ in range(7):
    item, second = q.get()
    order.append(item)
    second or q.ran_current()
chk(order, [0, 1, 2, 3, "export", 4, 5], "an export's version is not starved by a stream of new edits")

# ---------- 刪除：算出來的檔案一起清 ----------
for k in (A, B):
    save(k, P[1], 0.3)
    info(k, P[1], "POST")
    wait(lambda: info(k, P[1])["state"] == "done")
    for src in ("edit", "orig"):
        call("GET", f"/shaped/{k}/{P[1]}?src={src}&size=fb&frame=bar")
keep, other = files(P[0]), [f for f in files(P[1]) if f not in files(P[1], aid)]
chk((sum("shaped/" in f for f in files(P[1], aid)), sum("shaped/" in f for f in other)), (2, 2), "shaped downloads of a photo that is in two albums")


def delete(*ids):
    return call("POST", "/api/manage/albums/cx_a/delete-photos", {"photo_ids": list(ids)})[0]


chk((delete(P[1]), files(P[1], aid)), (200, []), "delete it from one album: nothing of it is left, shaped ones included")
chk((files(P[1]) == other, call("GET", f"/media/{B}/render/{info(B, P[1])['look']}/o/{P[1]}")[0]), (True, 200), "…the other album keeps its own files")
save(A, P[2], 0.4)
info(A, P[2], "POST")
seen = wait(lambda: list(RENDER.glob(f"*/{P[2]}_*.lock")) or info(A, P[2])["state"] == "done", 20)
delete(P[2])
time.sleep(3)
chk((bool(seen), files(P[2])), (True, []), "delete while it is being rendered: nothing is left afterwards")
save(A, P[3], 0.5)
job = js("POST", f"/api/share/{A}/export")["job"]
delete(P[3])
end = wait(lambda: ex(job)["state"] == "done" and ex(job), 30) or {}
st, _, z = call("GET", end.get("zip", "/none"))
chk(([(f["id"] == P[3], f["reason"]) for f in end.get("failed", [])], st, zipfile.ZipFile(io.BytesIO(z)).testzip() if st == 200 else "no zip"),
    ([(True, "source_missing")], 200, None), "delete while exporting: the export finishes and lists the photo as missing")
time.sleep(1)
chk(files(P[3]), [], "…nothing of it is left")
chk(files(P[0]) == keep, True, "photos that were not deleted keep every file")

# ---------- 定期清理 ----------
ghost, folder, mine = "ab" * 32, RENDER / P[0][:2], f"{P[0]}_{aid}_"
old = time.time() - 60 * 86400
stale = [RENDER / "ab" / f"{ghost}_{aid}_0123456789abcdef_v2.err", RENDER / "ab" / f"{ghost}_{aid}_0123456789abcdef_v2_o.jpg",
         RENDER / "shaped" / "ab" / f"{ghost}_{aid}_orig_fb-original-none-11.jpg", folder / f"{mine}0123456789abcdef_v2.err"]
stay = [folder / f"{mine}fedcba9876543210_v2.err", folder / "something-else.err", RENDER / "slot0.lock"]
for p in stale + stay:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("render_failed")
for p in (stale[-1], stay[1], stay[2]):
    os.utime(p, (old, old))
m.render_sweep(force=True)
chk([p.name for p in stale if p.exists()], [], "periodic cleanup: files of photos that are gone, and old failure marks")
chk([p.name for p in stay if not p.exists()], [], "…recent failure marks, unknown files and the slot locks stay")
chk(set(keep) <= set(files(P[0])), True, "…and so does everything of the photos that are still there")
[p.unlink() for p in stay[:2]]
for slug in ("cx_up", "cx_a", "cx_b"):
    call("DELETE", f"/api/manage/albums/{slug}")
chk([str(f) for i in P for f in files(i)], [], "deleting whole albums leaves none of their files")
chk("finished", "finished", "all complex-operation checks ran")
