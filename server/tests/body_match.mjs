// 身體膚色統一的量測：用 retouch.js 真正的 analyseBody + buildLook 跑一張合成照片——白妝的臉、比較暗比較黃的身體，
// 照 server/app/retouch.py 的 _color 把圖層套上去，比臉和身體皮膚的平均 L*（ΔL）與色差（ΔE）。
// 瀏覽器的部分（canvas、分割模型）用假的：畫面是程式算出來的，分割模型直接回傳「這裡是不是皮膚」的把握度（身體約 0.8、邊緣漸弱）。
// 用法：node server/tests/body_match.mjs [web/static/retouch.js] [另一份 retouch.js…]
//   給一份：量完檢查拉滿時落差補齊、低檔位只動一點點，不合格結束碼是 1。給兩份以上（例如 git show origin/main:web/static/retouch.js > /tmp/old.js）：逐份印出來比。
import fs from "fs";

const IW = 1000, IH = 1500, FACE = { cx: 500, cy: 300, rx: 90, ry: 120 };
const inEllipse = (x, y, cx, cy, rx, ry) => ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2;
function scene(x, y) {            // → [r, g, b, 身體皮膚把握度, 臉部皮膚把握度]
  const f = inEllipse(x, y, FACE.cx, FACE.cy, FACE.rx, FACE.ry);
  if (f <= 1) {
    const eye = Math.min(inEllipse(x, y, 465, 275, 20, 8), inEllipse(x, y, 535, 275, 20, 8));
    const brow = Math.min(inEllipse(x, y, 465, 250, 26, 5), inEllipse(x, y, 535, 250, 26, 5));
    if (eye <= 1) return [40, 32, 30, 0.05, 0.7];
    if (brow <= 1) return [70, 55, 50, 0.05, 0.7];
    if (inEllipse(x, y, 500, 375, 28, 10) <= 1) return [175, 85, 92, 0.05, 0.75];
    const s = 0.9 + 0.12 * (x - 410) / 180;
    return [236 * s, 214 * s, 203 * s, 0.1, 0.92];
  }
  // 脖子、肩膀、兩條手臂（衣服蓋住軀幹）
  const neck = Math.abs(x - 500) < 55 && y > 380 && y < 470;
  const shoulders = y >= 470 && y < 540 && Math.abs(x - 500) < 230 - (y - 470) * 0.2;
  const arm = y >= 470 && y < 1150 && Math.abs(x - 500) > 180 && Math.abs(x - 500) < 250;
  const dress = y >= 520 && Math.abs(x - 500) < 175 + (y - 520) * 0.1;
  if (dress) return [120, 30, 45, 0, 0];
  if (neck || shoulders || arm) {
    const shade = 0.72 + 0.36 * x / IW + 0.08 * Math.sin(y / 37), spec = Math.max(0, 1 - Math.hypot(x - 700, y - 520) / 30) * 0.8;
    const edge = Math.min(neck ? 55 - Math.abs(x - 500) : 99, arm ? Math.min(Math.abs(x - 500) - 180, 250 - Math.abs(x - 500)) : 99, 20);
    const conf = 0.8 * Math.min(1, 0.4 + edge / 20);          // 模型的把握度：裡面 0.8，邊緣掉到 0.3 左右
    return [196, 146, 120].map((c) => c * shade + (250 - c * shade) * spec).concat([conf, 0.02]);
  }
  return [88, 96, 110, 0, 0];
}

function fakeCanvas() {
  const c = { width: 0, height: 0, buf: null, label: null };
  const ensure = () => { if (!c.buf || c.buf.length !== c.width * c.height * 4) { c.buf = new Uint8ClampedArray(c.width * c.height * 4); c.label = new Float32Array(c.width * c.height * 2); } };
  c.getContext = () => ({
    fillRect() { ensure(); c.buf.fill(0); for (let i = 3; i < c.buf.length; i += 4) c.buf[i] = 255; c.label.fill(0); },
    drawImage(img, sx, sy, sw, sh, dx, dy, dw, dh) {
      ensure();
      for (let py = dy; py < dy + dh; py++) for (let px = dx; px < dx + dw; px++) {
        const v = scene(sx + (px - dx + 0.5) * sw / dw, sy + (py - dy + 0.5) * sh / dh), o = (py * c.width + px);
        for (let k = 0; k < 3; k++) c.buf[o * 4 + k] = v[k];
        c.label[o * 2] = v[3]; c.label[o * 2 + 1] = v[4];
      }
    },
    getImageData(x, y, w, h) {
      const data = new Uint8ClampedArray(w * h * 4);
      for (let py = 0; py < h; py++) data.set(c.buf.subarray(py * c.width * 4, py * c.width * 4 + w * 4), py * w * 4);
      return { data };
    },
    createImageData: (w, h) => ({ data: new Uint8ClampedArray(w * h * 4) }),
    putImageData(d) { c.mask = d.data; },
  });
  c.toDataURL = () => "data:image/png;base64,AAAA";
  return c;
}
const segmenter = {
  segment(canvas) {
    const mask = (k) => ({ width: canvas.width, getAsFloat32Array: () => Float32Array.from({ length: canvas.width * canvas.height }, (_, i) => canvas.label[i * 2 + k]) });
    return { confidenceMasks: [mask(0), mask(0), mask(0), mask(1), mask(0), mask(0)].map((m, i) => i === 2 ? mask(0) : i === 3 ? mask(1) : { width: canvas.width, getAsFloat32Array: () => new Float32Array(canvas.width * canvas.height) }), close() {} };
  },
};

function load(path) {
  let src = fs.readFileSync(path, "utf8").replace("window.CulldropRetouch = { open, engine };", "window.CulldropRetouch = { open, engine, analyseBody, buildLook };");
  let made = [];
  const document = { createElement: () => { const c = fakeCanvas(); made.push(c); return c; } };
  const window = {};
  new Function("window", "document", "navigator", "location", src)(window, document, {}, { search: "" });
  return { ...window.CulldropRetouch, lastCanvas: () => made[made.length - 1] };
}

// 478 個特徵點：臉的輪廓那一圈放在橢圓上，其他點放在臉中間（buildLook 用到的距離才有意義）
const RING_OVAL = [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109];
const lm = Array.from({ length: 478 }, () => [FACE.cx / IW, FACE.cy / IW]);
RING_OVAL.forEach((i, n) => { const a = -Math.PI / 2 + 2 * Math.PI * n / RING_OVAL.length; lm[i] = [(FACE.cx + 0.97 * FACE.rx * Math.cos(a)) / IW, (FACE.cy + 0.97 * FACE.ry * Math.sin(a)) / IW]; });
lm[234] = [(FACE.cx - FACE.rx) / IW, FACE.cy / IW]; lm[454] = [(FACE.cx + FACE.rx) / IW, FACE.cy / IW];
lm[33] = [445 / IW, 275 / IW]; lm[133] = [485 / IW, 275 / IW]; lm[362] = [515 / IW, 275 / IW]; lm[263] = [555 / IW, 275 / IW]; lm[152] = [FACE.cx / IW, (FACE.cy + FACE.ry) / IW];
const face = { box: [(FACE.cx - FACE.rx) / IW, (FACE.cy - FACE.ry) / IW, (FACE.cx + FACE.rx) / IW, (FACE.cy + FACE.ry) / IW], lm };
const img = { naturalWidth: IW, naturalHeight: IH };

// 量測：照 _color 的公式把圖層套到身體上（遮罩用分析出來的濃淡），比臉和身體皮膚的平均 L*
function lab([r, g, b]) {
  const lin = (c) => (c /= 255) <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  const [R, G, B] = [r, g, b].map(lin), f = (t) => t > 216 / 24389 ? Math.cbrt(t) : (24389 / 27 * t + 16) / 116;
  const X = (0.4124 * R + 0.3576 * G + 0.1805 * B) / 0.95047, Y = 0.2126 * R + 0.7152 * G + 0.0722 * B, Z = (0.0193 * R + 0.1192 * G + 0.9505 * B) / 1.08883;
  return [116 * f(Y) - 16, 500 * (f(X) - f(Y)), 200 * (f(Y) - f(Z))];
}
function measure(result, layer, mask) {
  const [x0, y0, x1, y1] = result.shape.box.map((v) => v * IW), mw = mask.w, mh = mask.h;
  const acc = { face: [0, 0, 0, 0], body: [0, 0, 0, 0] }; let clipped = 0;
  for (let y = 0; y < IH; y += 3) for (let x = 0; x < IW; x += 3) {
    const v = scene(x, y);
    const isFace = inEllipse(x, y, FACE.cx, FACE.cy, FACE.rx * 0.85, FACE.ry * 0.85) <= 1 && v[4] > 0.9;
    const isBody = v[3] >= 0.79;     // 身體皮膚的內部
    if (!isFace && !isBody) continue;
    let out = v.slice(0, 3);
    if (isBody && layer) {
      const mx = Math.floor((x - x0) / (x1 - x0) * mw), my = Math.floor((y - y0) / (y1 - y0) * mh);
      const k = mx >= 0 && my >= 0 && mx < mw && my < mh ? mask.data[(my * mw + mx) * 4] / 255 : 0;
      const [, , , , gamma, mul, add] = layer;
      out = out.map((c, i) => { const t = Math.min(255, Math.max(0, Math.round((((c / 255) ** gamma) * mul[i] + add[i]) * 255))); return c + (t - c) * k; });
      if (out.some((c) => c >= 254)) clipped++;
    }
    const L = lab(out), a = acc[isFace ? "face" : "body"];
    for (let i = 0; i < 3; i++) a[i] += L[i]; a[3]++;
  }
  const f = acc.face.slice(0, 3).map((v) => v / acc.face[3]), b = acc.body.slice(0, 3).map((v) => v / acc.body[3]);
  return { dL: f[0] - b[0], dE: Math.hypot(f[0] - b[0], f[1] - b[1], f[2] - b[2]), faceL: f[0], bodyL: b[0], clip: 100 * clipped / acc.body[3] };
}

const paths = process.argv.slice(2).length ? process.argv.slice(2) : [new URL("../../web/static/retouch.js", import.meta.url).pathname];
let failed = false;
for (const path of paths) {
  const R = load(path), name = path;
  const result = R.analyseBody(img, segmenter, face, [face]);
  const c = R.lastCanvas(), mask = { data: c.mask, w: c.width, h: c.height };
  const fmt = (v) => v.toFixed(1).padStart(5);
  console.log(`${name}\n  analyseBody：gains ${JSON.stringify(result.gains.map((v) => +v.toFixed(3)))}${result.tone ? " tone " + JSON.stringify(result.tone.map((v) => +v.toFixed(3))) : ""}`);
  const base = measure(result, null, mask);
  console.log(`  原圖        臉 L* ${fmt(base.faceL)}  身體 L* ${fmt(base.bodyL)}  ΔL ${fmt(base.dL)}  ΔE ${fmt(base.dE)}`);
  for (const v of [10, 30, 50, 100]) {
    const { layers } = R.buildLook(lm, { bodyMatch: v }, result);
    const layer = layers.find((l) => l[0] === "color" && l[1][0] === "body");
    const m = measure(result, layer, mask);
    console.log(`  統一 ${String(v).padStart(3)}    臉 L* ${fmt(m.faceL)}  身體 L* ${fmt(m.bodyL)}  ΔL ${fmt(m.dL)}  ΔE ${fmt(m.dE)}  爆白 ${m.clip.toFixed(2)}%  圖層 gamma ${layer[4]} 倍率 ${JSON.stringify(layer[5])}`);
    if (paths.length === 1) {
      const bad = v === 100 ? (Math.abs(m.dL) > 3 || m.dE > 4 || m.clip > 2) : v === 10 ? (m.dL < 0.8 * base.dL || m.dL > 0.97 * base.dL) : false;
      if (bad) { failed = true; console.log(`  ✘ 統一 ${v} 不合格：拉滿要 ΔL ≤ 3、ΔE ≤ 4、爆白 ≤ 2%；拉 10 只能補一成左右`); }
    }
  }
}
if (paths.length === 1) console.log(failed ? "不合格" : "合格：拉滿時身體的亮度與色調接近臉，低檔位只動一點點");
process.exit(failed ? 1 : 0);
