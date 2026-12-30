// Culldrop 返圖頁的修容（捏臉）：給 cos 團照接力用。每個人挑自己的臉微調，存一次是一筆紀錄，下一個人接著改。
// 非破壞式：這裡只算「每張臉的變形元件」送給伺服器，原圖不動；伺服器用同一套公式輸出原尺寸。
// 找臉與特徵點用 MediaPipe（在瀏覽器裡跑，照片不會送到別的地方），模型由自己的伺服器提供。
// 座標：照片寬 = 1 的等比座標（x ∈ [0, 1]、y ∈ [0, 高 / 寬]）。元件格式與公式見 server/app/retouch.py，兩邊要一起改。
(() => {
  // [組名, [[滑桿名, 標籤, 最小值], …]]；一組是面板上的一個分頁。正的方向就是標籤說的方向，最小值 0 的只能往一邊調。
  // 臉型到嘴巴這幾組是搬動內容（buildPrims）；皮膚、膚色、妝感是改顏色（buildLook）；身體也是搬動內容，但位置看骨架（buildBody）
  const GROUPS = [
    ["臉型", [["face", "臉部大小", -100], ["slim", "瘦臉", -100], ["vface", "V 臉", -100], ["cheek", "收顴骨", -100], ["jaw", "收下顎", -100], ["chin", "下巴長度", -100],
      ["chinW", "下巴寬度", -100], ["temple", "太陽穴", -100], ["forehead", "額頭高度", -100], ["foreheadW", "額頭寬度", -100], ["head", "頭部大小", -100], ["neck", "瘦脖子", -100]]],
    ["眼眉", [["eye", "眼睛大小", -100], ["eyeH", "眼睛高度", -100], ["eyeW", "眼睛寬度", -100], ["eyeGap", "眼距", -100],
      ["eyePos", "眼睛位置", -100], ["eyeTilt", "眼尾上揚", -100], ["browH", "眉毛高度", -100]]],
    ["鼻子", [["noseSize", "鼻子大小", -100], ["nose", "瘦鼻翼", -100], ["bridge", "瘦鼻樑", -100], ["noseLen", "鼻子長度", -100], ["noseTip", "鼻尖上提", -100]]],
    ["嘴巴", [["mouth", "嘴巴大小", -100], ["mouthW", "嘴巴寬度", -100], ["lipUp", "上唇厚度", -100], ["lipLow", "下唇厚度", -100],
      ["philtrum", "人中長度", -100], ["philtrumW", "人中寬度", -100], ["smile", "嘴角上揚", -100]]],
    ["皮膚", [["smooth", "磨皮", 0], ["blemish", "去瑕疵", 0], ["even", "均勻膚色", 0], ["shine", "去油光", 0], ["darkCircle", "淡化黑眼圈", 0], ["fold", "淡化法令紋", 0]]],
    ["膚色", [["whiten", "美白", -100], ["warm", "冷暖", -100], ["tint", "綠紫", -100], ["rosy", "紅潤", -100], ["bodyMatch", "身體膚色統一", 0], ["bodyWhiten", "身體美白", -100]]],
    ["妝感", [["eyeBright", "亮眼", 0], ["irisBright", "瞳孔亮度", -100], ["iris", "瞳色", 0], ["irisHue", "瞳色色相", -100], ["irisL", "照片左邊的眼睛", -100, "eye"], ["irisR", "照片右邊的眼睛", -100, "eye"], ["teeth", "美牙", 0], ["lip", "唇色", -100], ["blush", "腮紅", 0]]],
    ["身體", [["bodySlim", "瘦身", -100], ["shoulder", "肩膀寬度", -100], ["arm", "瘦手臂", -100], ["bust", "胸部大小", -100], ["waist", "瘦腰", -100],
      ["hip", "臀部大小", -100], ["thigh", "瘦大腿", -100], ["calf", "瘦小腿", -100], ["legLen", "腿長", -100]]],
  ];
  const SLIDERS = GROUPS.flatMap((g) => g[1]);
  // 第四欄是 "eye" 的（irisL、irisR）：瞳色要不要上到這隻眼睛。0 自動（看得到虹膜才上）、正的一定上、負的不上。介面是三段開關，不是滑桿
  /** 一條滑桿的值寫成字：三段開關寫「自動／上色／不上色」，其他寫 +35 */
  const valueText = (item, v) => (item[3] === "eye" ? t(v > 0 ? "上色" : v < 0 ? "不上色" : "自動") : signed(v));
  // 調顏色的滑桿：軌道直接畫出往左、往右會變成什麼顏色（style.css 的 .rt-color 用 --track 畫）
  const SKIN_LIGHT = "linear-gradient(to right, #7A4E33, #C99A78 50%, #FFF1E6)";
  const COLOR_TRACKS = {
    whiten: SKIN_LIGHT,
    warm: "linear-gradient(to right, #4F8BE0, #CDBFB2 50%, #EE9A2E)",
    tint: "linear-gradient(to right, #3FA84A, #CDBFB2 50%, #D24DB4)",
    rosy: "linear-gradient(to right, #D8C79E, #DDB7A2 50%, #EC5F72)",
    bodyWhiten: SKIN_LIGHT,
    lip: "linear-gradient(to right, #C7AEA8, #D7837F 50%, #D8233F)",
    blush: "linear-gradient(to right, #D9BBAA, #F2708F)",
  };
  const BODY_SLIDERS = ["bodyMatch", "bodyWhiten"];      // 要先知道哪裡是身體的皮膚才能用的
  const SHAPE_TAB = GROUPS.findIndex((g) => g[0] === "身體") + 1;      // 身體那一頁是第幾個分頁（第 0 頁是一鍵美顏）
  const SHAPE_SLIDERS = GROUPS[SHAPE_TAB - 1][1].map((item) => item[0]);      // 要先找到骨架才能用的
  // 一鍵美顏：[名字, 滑桿值]。套用時整組換掉這張臉的數值，再用「強度」等比例加減
  const PRESETS = [
    ["自然", { smooth: 30, blemish: 30, even: 20, darkCircle: 30, eyeBright: 20, slim: 10 }],
    ["白皙", { smooth: 45, blemish: 40, even: 35, shine: 30, darkCircle: 40, whiten: 35, eyeBright: 30, teeth: 30, bodyMatch: 70 }],
    ["小臉", { slim: 35, vface: 30, jaw: 20, cheek: 15, eye: 15, smooth: 30, blemish: 30 }],
    ["精緻", { eye: 20, eyeH: 10, nose: 20, bridge: 15, noseTip: 10, vface: 20, smile: 15, smooth: 35, blemish: 35, darkCircle: 40, fold: 30, eyeBright: 30, lip: 20 }],
    ["好氣色", { rosy: 30, blush: 35, lip: 30, eyeBright: 35, teeth: 30, smooth: 30, blemish: 30, smile: 15 }],
  ];
  const CLIP_KEY = "culldrop.retouch.clip";           // 複製的數值：{params, from}，換一張照片還在
  const stored = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) || fallback; } catch { return fallback; } };
  const store = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch {} };
  const GRID = 40;            // 每張臉的預覽格子數
  const GRID_BODY = 72;       // 身體的範圍大，格子多切一點
  const POLL_MS = 8000;       // 多久看一次別人有沒有存新的
  const NAME_KEY = "culldrop.retouch.name";

  // ---------- 向量 ----------
  const sub = (a, b) => [a[0] - b[0], a[1] - b[1]];
  const mid = (a, b) => [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1];
  const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  const unit = (a) => { const n = Math.hypot(a[0], a[1]) || 1; return [a[0] / n, a[1] / n]; };
  const r6 = (v) => Math.round(v * 1e6) / 1e6;
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

  /** 臉的中線：給一個點，回傳它在中線的哪一側（1 = 照片右邊那一側，-1 = 左邊）。
   *  「往內 / 往外」要相對於這條線：轉頭的時候鼻子、嘴、下巴不在兩眼中點的正下方，拿兩眼中點當準的話，
   *  靠近中線的點（鼻翼、嘴角）會被當成在另一側，往反方向推。中線取 額頭 → 兩眼中點 → 鼻底 → 上唇 → 下巴，中間用直線連。 */
  function sideOf(lm, eyeMid, u, v) {
    const local = (p) => { const d = sub(p, eyeMid); return [dot(d, u), dot(d, v)]; };      // [沿兩眼連線, 沿臉的縱向]
    const spine = [lm[10], eyeMid, lm[2], lm[0], lm[152]].map(local);
    const midAt = (b) => {
      for (let i = 0; i + 1 < spine.length; i++) {
        const [a0, b0] = spine[i], [a1, b1] = spine[i + 1];
        if (b1 !== b0 && (b - b0) * (b - b1) <= 0) return a0 + (a1 - a0) * (b - b0) / (b1 - b0);
      }
      return b < spine[0][1] ? spine[0][0] : spine[spine.length - 1][0];      // 比額頭高、比下巴低：照最近的那一端
    };
    return (p) => { const [a, b] = local(p); return a > midAt(b) ? 1 : -1; };
  }

  // ---------- 滑桿 → 變形元件 ----------
  // lm 是 MediaPipe 的 478 個特徵點（等比座標）。左右是照片上的左右。
  /** neck：analyseNeck() 找到的脖子（沒有就用估的） */
  function buildPrims(lm, params, neck) {
    const P = (i) => lm[i], out = [];
    const amount = (k) => clamp(params[k] || 0, -100, 100) / 100;
    const eyeA = mid(P(33), P(133)), eyeB = mid(P(362), P(263)), eyeMid = mid(eyeA, eyeB);
    const u = unit(sub(eyeB, eyeA));                       // 沿兩眼連線往照片右邊
    let v = [-u[1], u[0]];                                 // 垂直兩眼連線、往下巴
    if (dot(v, sub(P(152), eyeMid)) < 0) v = [-v[0], -v[1]];
    const s = dist(P(234), P(454));                        // 臉寬
    const sideAt = sideOf(lm, eyeMid, u, v);
    const inward = (p) => (sideAt(p) > 0 ? [-u[0], -u[1]] : u);
    const outward = (p) => { const d = inward(p); return [-d[0], -d[1]]; };
    const top = P(10), chin = P(152), tall = Math.max(dist(top, chin), s), up = [-v[0], -v[1]];
    const lerp = (p, q, t) => [p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t];
    const along = (p, d, len) => [p[0] + d[0] * len, p[1] + d[1] * len];
    const move = (c, r, d, len) => { if (len) out.push(["m", r6(c[0]), r6(c[1]), r6(r), r6(d[0] * len), r6(d[1] * len)]); };
    const scale = (c, rx, ry, k) => { if (k) out.push(["s", r6(c[0]), r6(c[1]), r6(u[0]), r6(u[1]), r6(rx), r6(ry), r6(k)]); };
    /** 夾：以 a→b 為軸，兩側 r 以內的內容往軸靠（k < 0）或推開；寬度、粗細類的用它，軸放在中線上 */
    const pinch = (a, b, r, k, ea, eb) => { if (k && dist(a, b) > 1e-3) out.push(["c", r6(a[0]), r6(a[1]), r6(b[0]), r6(b[1]), r6(r), r6(k), r6(ea), r6(eb)]); };
    /** 沿線推：pts 是線上的點，dirs、lens 是每個點推的方向和距離。一條邊（輪廓、眼皮、嘴唇的邊）整條一起動，力道沿線一致。
     *  線的端點只有一半的力道；ext > 0 時兩端各沿線多延長 ext，原本的端點就幾乎是全部（整條都要動的：眉毛、脖子） */
    const line = (pts, r, dirs, lens, ext) => {
      if (!lens.some((len) => len)) return;
      let moves = pts.map((_, i) => [dirs[i][0] * lens[i], dirs[i][1] * lens[i]]);
      if (ext) {
        const n = pts.length;
        pts = [along(pts[0], unit(sub(pts[0], pts[1])), ext), ...pts, along(pts[n - 1], unit(sub(pts[n - 1], pts[n - 2])), ext)];
        moves = [moves[0], ...moves, moves[n - 1]];
      }
      const p = ["l", r6(r)];
      pts.forEach((q, i) => p.push(r6(q[0]), r6(q[1]), r6(moves[i][0]), r6(moves[i][1])));
      out.push(p);
    };
    // 臉的輪廓，從頭頂往下到下巴尖：A 是照片左邊那一側，B 是右邊
    const SIDES = [[10, 109, 67, 103, 54, 21, 162, 127, 234, 93, 132, 58, 172, 136, 150, 149, 176, 148, 152], [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152]];
    // 輪廓這一圈繞的方向（面積的正負）。知道它，沿輪廓走的時候臉的裡面在哪一側就確定了；這裡不看中線：
    // 下巴尖、頭頂就在中線上，分不出左右，頭轉很多的時候鼻子那條中線還會超出遠側的輪廓
    const loop = [...SIDES[1], ...SIDES[0].slice(1, -1).reverse()].map(P);
    let turn = 0;
    loop.forEach((p, i) => { const q = loop[(i + 1) % loop.length]; turn += p[0] * q[1] - q[0] * p[1]; });
    /** 輪廓上第 i 個點的法線，朝臉的裡面。flip：這一段是順著那一圈走（1）還是反著走（-1） */
    const normalIn = (pts, i, flip) => {
      const t = unit(sub(pts[Math.min(i + 1, pts.length - 1)], pts[Math.max(i - 1, 0)])), k = turn < 0 ? -flip : flip;
      return [-t[1] * k, t[0] * k];
    };
    /** 輪廓的一段（兩側各一條）：從第 from 個點開始、每個點的權重是 weights，垂直輪廓往臉裡面推 len（負的往外） */
    const contour = (from, weights, r, len) => {
      if (!len) return;
      SIDES.forEach((side, n) => {
        const pts = side.slice(from, from + weights.length).map(P);
        line(pts, r, pts.map((_, i) => normalIn(pts, i, n ? 1 : -1)), weights.map((w) => w * len));
      });
    };

    // 臉的輪廓：內收、外推都是沿著輪廓線、垂直輪廓推，同一段輪廓的力道才會一致（用一個個點推的話，點和點之間會凹凸、靠下巴的地方方向也不對）
    contour(7, [0.2, 0.65, 1, 1, 1, 1, 0.65, 0.2], 0.30 * s, amount("slim") * 0.075 * s);       // 耳朵高度 → 下顎角
    contour(6, [0.15, 0.6, 1, 1, 0.6, 0.15], 0.24 * s, amount("cheek") * 0.059 * s);              // 顴骨
    contour(10, [0.15, 0.6, 1, 1, 1, 0.6, 0.15], 0.22 * s, amount("jaw") * 0.073 * s);           // 下顎角
    // V 臉：下顎到下巴兩側往裡收，越靠近下巴收越多，下巴尖不動
    contour(12, [0.15, 0.5, 0.9, 1, 0.75, 0.35, 0], 0.20 * s, amount("vface") * 0.08 * s);
    contour(14, [0.2, 0.7, 1, 0.8, 0], 0.16 * s, -amount("chinW") * 0.049 * s);                  // 下巴兩側，下巴尖不動
    contour(4, [0.15, 0.6, 1, 1, 0.6, 0.15], 0.22 * s, -amount("temple") * 0.046 * s);
    move(P(152), 0.30 * s, v, amount("chin") * 0.07 * s);
    // 額頭高度：髮際那一段弧整條往上
    const hairline = [54, 103, 67, 109, 10, 338, 297, 332, 284].map(P);
    line(hairline, 0.34 * s, hairline.map(() => up), [0.25, 0.6, 0.9, 1, 1, 1, 0.9, 0.6, 0.25].map((w) => w * amount("forehead") * 0.063 * s));
    // 額頭寬度：以中線為軸、沿臉的縱向，把眉毛上緣以上的那一帶往兩側推開（正）或夾窄；眉毛以下不動
    const browTop = Math.max(...[63, 105, 66, 293, 334, 296].map((i) => dot(sub(P(i), eyeMid), up)));      // 眉毛上緣比兩眼連線高多少
    const high = dot(sub(top, eyeMid), up);                                                                 // 額頭最上面比兩眼連線高多少
    pinch(along(top, up, browTop + 0.1 * high - high), along(top, up, 0.3 * high), 0.8 * s, amount("foreheadW") * 0.14, 0.1 * high, 0.3 * high);
    // 脖子：臉部模型沒有脖子的點。找得到脖子（findNeck）就沿它兩側的邊往裡推；
    // 找不到（還沒找、沒露出來也找不到肩膀）就用下巴往下、臉寬的比例估，頭歪的時候方向取臉的縱向和畫面正下方的中間
    if (neck && amount("neck")) {
      const sides = [];         // 同一側的點（往裡的方向一樣）連成一條線
      for (const e of neck.edges) {
        let g = sides.find((list) => list[0][2] * e[2] + list[0][3] * e[3] > 0);
        if (!g) sides.push(g = []);
        g.push(e);
      }
      for (const g of sides) {
        if (g.length < 2) { const [x, y, nx, ny, reach] = g[0]; move([x, y], reach, [nx, ny], amount("neck") * 0.2 * reach); continue; }
        const r = g.reduce((sum, e) => sum + e[4], 0) / g.length;
        line(g.map((e) => [e[0], e[1]]), r, g.map((e) => [e[2], e[3]]), g.map((e) => amount("neck") * 0.22 * e[4]), 0.5 * r);
      }
    } else {
      const down = v[1] > 0 ? unit([v[0], v[1] + 1]) : v;
      for (const side of [-1, 1]) {
        const a = along(along(chin, down, 0.08 * tall), u, side * 0.34 * s), b = along(along(chin, down, 0.52 * tall), u, side * 0.34 * s), d = [-u[0] * side, -u[1] * side];
        line([a, b], 0.30 * s, [d, d], [amount("neck") * 0.051 * s, amount("neck") * 0.051 * s]);
      }
    }
    // 臉部大小：只縮放臉的範圍
    scale(mid(top, chin), 0.85 * s, 0.85 * tall, amount("face") * 0.2);
    // 頭部大小：整顆頭（頭髮、耳朵、外輪廓）一起縮放。特徵點的 top 只到額頭頂，頭頂和頭髮還在它上面約 0.3 個臉長，
    // 所以中心放在臉的中心再往上 0.15 個臉長（下巴到頭頂的正中間）。縮放的力道從中心往外遞減到 0，
    // 範圍要比頭大一倍，頭的外輪廓才落在力道還有一半以上的地方、看得出跟著動；脖子、肩膀在範圍的外圈，只被輕輕帶到、不會斷開
    scale(along(mid(top, chin), up, 0.15 * tall), 1.15 * tall, 1.3 * tall, amount("head") * 0.2);
    // 眼睛：[瞳孔, 外眼角, 內眼角]
    for (const [iris, outer, inner] of [[468, 33, 133], [473, 263, 362]]) {
      const c = lm[iris] || mid(P(outer), P(inner)), w = dist(P(outer), P(inner));
      scale(c, 1.0 * w, 0.8 * w, amount("eye") * 0.22);
      move(c, 1.1 * w, outward(c), amount("eyeGap") * 0.10 * w);
      move(c, 1.2 * w, up, amount("eyePos") * 0.08 * w);
    }
    // 眼睛的細項：[外眼角, 內眼角]
    for (const [outer, inner] of [[33, 133], [263, 362]]) {
      const w = dist(P(outer), P(inner));
      move(P(outer), 0.45 * w, outward(P(outer)), amount("eyeW") * 0.08 * w);
      move(P(inner), 0.40 * w, inward(P(inner)), amount("eyeW") * 0.04 * w);
      move(P(outer), 0.5 * w, up, amount("eyeTilt") * 0.08 * w);
    }
    // 眼睛高度：上眼皮整條往上、下眼皮整條往下，眼角不動。[外眼角, 上眼皮三點…, 內眼角]、[外眼角, 下眼皮三點…, 內眼角]
    for (const [upper, lower] of [[[33, 161, 159, 157, 133], [33, 163, 145, 154, 133]], [[263, 388, 386, 384, 362], [263, 390, 374, 381, 362]]]) {
      const w = dist(P(upper[0]), P(upper[4])), lid = [0, 0.75, 1, 0.75, 0];
      line(upper.map(P), 0.45 * w, upper.map(() => up), lid.map((k) => k * amount("eyeH") * 0.08 * w));
      line(lower.map(P), 0.45 * w, lower.map(() => v), lid.map((k) => k * amount("eyeH") * 0.057 * w));
    }
    // 眉毛高度：沿眉毛的中線整條一起動。[上緣外 → 內]、[下緣外 → 內]、外眼角、內眼角
    for (const [upper, lower, outer, inner] of [[[70, 63, 105, 66, 107], [46, 53, 52, 65, 55], 33, 133], [[300, 293, 334, 296, 336], [276, 283, 282, 295, 285], 263, 362]]) {
      const w = dist(P(outer), P(inner)), pts = upper.map((i, n) => mid(P(i), P(lower[n])));
      line(pts, 0.8 * w, pts.map(() => up), pts.map(() => amount("browH") * 0.095 * w), 0.4 * w);
    }
    // 鼻翼
    // 鼻子的尺度：左右鼻翼在畫面上的距離。頭轉成側臉時兩個鼻翼幾乎疊在一起，這個距離會縮到剩一半，
    // 鼻子的每一條滑桿作用範圍跟著縮成一小圈、看不出效果；所以用臉長（轉頭不會變）給它一個下限。
    // 正臉的鼻翼距離大約是臉長的 0.19～0.27，下限不會碰到，結果和原本一樣
    const alaW = dist(P(64), P(294)), noseW = Math.max(alaW, 0.19 * tall);
    // 側了多少：0 是正臉（下限沒有作用），1 是鼻翼距離只剩下限的三分之二以下
    const turned = clamp((noseW / alaW - 1) * 2, 0, 1);
    for (const i of [64, 294]) move(P(i), 0.6 * noseW, inward(P(i)), amount("nose") * 0.14 * noseW);
    move(P(2), 0.8 * noseW, v, amount("noseLen") * 0.12 * noseW);
    // 鼻子大小：正臉以鼻尖為中心。側臉的鼻尖在輪廓最外面，以它為中心的話鼻尖不會動、只是把周圍的背景拉過來；
    // 所以側臉時中心沿兩眼連線的方向移回兩個鼻翼中間（鼻子貼著臉的地方），鼻尖才會跟著縮回來或凸出去
    const noseC = along(P(4), u, dot(sub(mid(P(64), P(294)), P(4)), u) * turned);
    scale(noseC, 0.95 * noseW, 1.1 * noseW, amount("noseSize") * 0.18);
    // 瘦鼻樑：以鼻樑為軸往中間夾，從兩眼之間到鼻樑下段，鼻尖不動
    pinch(lerp(P(197), P(4), -0.6), lerp(P(197), P(4), 0.5), 0.6 * noseW, -amount("bridge") * 0.44, 0.3 * noseW, 0.3 * noseW);
    move(P(1), 0.45 * noseW, up, amount("noseTip") * 0.08 * noseW);
    // 嘴
    const mouthW = dist(P(61), P(291));
    scale(mid(P(61), P(291)), 0.85 * mouthW, 0.6 * mouthW, amount("mouth") * 0.20);
    move(mid(P(61), P(291)), 0.9 * mouthW, v, amount("philtrum") * 0.08 * mouthW);
    // 人中寬度：以中線（鼻底 → 上唇頂）為軸往兩側推開（正）或夾窄，鼻底不動
    const philtrum = dist(P(2), P(0));
    pinch(lerp(P(2), P(0), 0.2), P(0), 0.45 * noseW, amount("philtrumW") * 0.4, 0.2 * philtrum, 0.25 * philtrum);
    // 嘴唇厚度：上唇的上緣整條往上、下唇的下緣整條往下，嘴角不動
    const lipEdge = [0, 0.6, 0.95, 1, 0.95, 0.6, 0], upperLip = [61, 40, 37, 0, 267, 270, 291].map(P), lowerLip = [61, 91, 84, 17, 314, 321, 291].map(P);
    line(upperLip, 0.32 * mouthW, upperLip.map(() => up), lipEdge.map((k) => k * amount("lipUp") * 0.061 * mouthW));
    line(lowerLip, 0.35 * mouthW, lowerLip.map(() => v), lipEdge.map((k) => k * amount("lipLow") * 0.078 * mouthW));
    for (const i of [61, 291]) move(P(i), 0.45 * mouthW, outward(P(i)), amount("mouthW") * 0.09 * mouthW);
    for (const i of [61, 291]) {
      const o = outward(P(i));
      move(P(i), 0.42 * mouthW, unit([o[0] * 0.35 - v[0] * 0.9, o[1] * 0.35 - v[1] * 0.9]), amount("smile") * 0.10 * mouthW);
    }
    // 伺服器只收臉附近的元件（位置、半徑、推的距離都有上限）；這裡先收進範圍，免得臉的比例特殊時整筆存不進去
    const bb = boxOf(lm), bw = bb[2] - bb[0], bh = bb[3] - bb[1], reach = Math.min(0.5, Math.max(bw, bh));
    const fx = (x) => r6(clamp(x, bb[0] - 0.48 * bw, bb[2] + 0.48 * bw)), fy = (y) => r6(clamp(y, bb[1] - 0.48 * bh, bb[3] + 0.98 * bh));
    const short = (r) => r6(Math.min(r, reach));
    return out.filter((p) => {
      if (p[0] === "l") {
        p[1] = short(p[1]);
        let length = 0;
        for (let i = 2; i < p.length; i += 4) {
          p[i] = fx(p[i]); p[i + 1] = fy(p[i + 1]);
          const len = Math.hypot(p[i + 2], p[i + 3]), max = 0.49 * p[1];
          if (len > max) { p[i + 2] = r6(p[i + 2] * max / len); p[i + 3] = r6(p[i + 3] * max / len); }
          if (i > 2) length += Math.hypot(p[i] - p[i - 4], p[i + 1] - p[i - 3]);
        }
        return length > 1e-3;
      }
      p[1] = fx(p[1]); p[2] = fy(p[2]);
      if (p[0] === "m") {
        p[3] = short(p[3]);
        const len = Math.hypot(p[4], p[5]), max = 0.49 * p[3];
        if (len > max) { p[4] = r6(p[4] * max / len); p[5] = r6(p[5] * max / len); }
      } else if (p[0] === "c") {
        p[3] = fx(p[3]); p[4] = fy(p[4]); p[5] = short(p[5]); p[7] = short(p[7]); p[8] = short(p[8]);
        return Math.hypot(p[3] - p[1], p[4] - p[2]) > 1e-3;
      } else { p[5] = short(p[5]); p[6] = short(p[6]); }
      return true;
    });
  }

  // ---------- 滑桿 → 身體的變形元件 ----------
  // pose 是 bodyOf() 找到的骨架：MediaPipe Pose 的 33 個關節，[x, y, 看得到的程度]（等比座標）。左右是這個人自己的左右。
  // 身體沒有輪廓的特徵點，所以不去推邊緣，改用「夾」：以骨頭為軸，把軸兩側的內容往軸靠（元件 "c"），不用知道邊緣在哪也不會改長度。
  // 看不到的部位（腿在畫面外、手被擋住）不出元件，那一條滑桿就沒有效果。
  const POSE = { shoulders: [11, 12], elbows: [13, 14], wrists: [15, 16], hips: [23, 24], knees: [25, 26], ankles: [27, 28] };
  const lerp = (a, b, k) => [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k];
  /** asp = 照片的高 / 寬（伺服器只收照片範圍內、這個人附近的元件，超出去的這裡先丟掉） */
  function buildBody(lm, params, pose, asp) {
    const out = [];
    if (!pose) return out;
    const amount = (k) => clamp(params[k] || 0, -100, 100) / 100;
    const J = (i) => (pose[i] && pose[i][2] >= 0.5 ? pose[i] : null);
    const fw = dist(lm[234], lm[454]);
    const bb = boxOf(lm), reach = Math.max(bb[2] - bb[0], bb[3] - bb[1]), far = 12 * reach, maxR = Math.min(1, 6 * reach);
    const ok = (p) => p[0] >= Math.max(-0.5, bb[0] - far) && p[0] <= Math.min(1.5, bb[2] + far) && p[1] >= Math.max(-0.5, bb[1] - far) && p[1] <= Math.min(asp + 0.5, bb[3] + far);
    const size = (v) => clamp(v, 1e-4, maxR);
    const pinch = (a, b, r, k, ea, eb) => {
      if (k && dist(a, b) > 1e-3 && ok(a) && ok(b)) out.push(["c", r6(a[0]), r6(a[1]), r6(b[0]), r6(b[1]), r6(size(r)), r6(clamp(k, -0.5, 0.5)), r6(size(ea)), r6(size(eb))]);
    };
    const [sA, sB] = POSE.shoulders.map(J);
    // 軀幹：兩肩中點 → 兩髖中點。半身照看不到髖：模型還是會猜一個位置，不太可信的時候改用肩寬往下估
    let torso = null;
    if (sA && sB) {
      const top = mid(sA, sB), width = Math.max(dist(sA, sB), 1.5 * fw);        // 側身時兩肩疊在一起：寬度至少一個半臉寬
      const hips = POSE.hips.map((i) => (pose[i] && pose[i][2] >= 0.2 ? pose[i] : null));
      let bottom = hips[0] && hips[1] ? mid(hips[0], hips[1]) : null;
      if (!bottom || dist(top, bottom) < 0.6 * width) {
        const across = unit(sub(sB, sA)), eyes = mid(mid(lm[33], lm[133]), mid(lm[362], lm[263]));
        let down = [-across[1], across[0]];
        if (dot(down, sub(eyes, top)) > 0) down = [-down[0], -down[1]];           // 往遠離頭的方向
        bottom = [top[0] + down[0] * 1.45 * width, top[1] + down[1] * 1.45 * width];
      }
      torso = { top, bottom, width, length: dist(top, bottom), axis: unit(sub(bottom, top)) };
    }
    if (torso) {
      const { top, bottom, width, length, axis } = torso, at = (k) => lerp(top, bottom, k);
      pinch(at(0.15), at(1.05), 0.8 * width, -0.22 * amount("bodySlim"), 0.2 * length, 0.25 * length);
      // 腰：軀幹六成的高度最細，往上往下漸漸沒有
      pinch(at(0.48), at(0.76), 0.72 * width, -0.3 * amount("waist"), 0.16 * length, 0.16 * length);
      pinch(at(0.88), at(1.22), 0.95 * width, 0.2 * amount("hip"), 0.14 * length, 0.14 * length);
      // 肩膀：兩個肩頭沿肩線往外（正）或往內
      for (const s of [sA, sB]) {
        const outward = unit(sub(s, top)), len = amount("shoulder") * 0.05 * width, r = size(0.42 * width);
        if (len && ok(s)) out.push(["m", r6(s[0]), r6(s[1]), r6(r), r6(outward[0] * len), r6(outward[1] * len)]);
      }
      // 胸：軀幹三成的高度，左右各一個圓放大或縮小。側身時兩個圓疊在一起，只放一個
      const bust = amount("bust"), chest = at(0.3), gap = dist(sA, sB), across = unit(sub(sB, sA));
      if (bust) {
        const centers = gap > 0.9 * fw ? [-1, 1].map((side) => [chest[0] + across[0] * side * 0.24 * gap, chest[1] + across[1] * side * 0.24 * gap]) : [chest];
        for (const c of centers) if (ok(c)) out.push(["s", r6(c[0]), r6(c[1]), r6(across[0]), r6(across[1]), r6(size(0.26 * width)), r6(size(0.26 * width)), r6(bust * 0.22)]);
      }
    }
    // 四肢：上臂 + 前臂、大腿 + 小腿。兩段在關節的漸變長度一樣，一起調的時候接縫處的效果剛好接起來
    const limb = (root, joint, end, kRoot, kEnd, wide) => {
      if (!root || !joint) return;
      const a = dist(root, joint), b = end ? dist(joint, end) : 0, seam = end ? 0.12 * Math.min(a, b) : 0;
      if (end) pinch(lerp(root, joint, wide.start), joint, clamp(wide.root[0] * a, wide.root[1] * fw, wide.root[2] * fw), kRoot, 0.13 * a, seam);
      else pinch(lerp(root, joint, wide.start), lerp(root, joint, 0.93), clamp(wide.root[0] * a, wide.root[1] * fw, wide.root[2] * fw), kRoot, 0.13 * a, 0.08 * a);
      if (end) pinch(joint, lerp(joint, end, 0.9), clamp(wide.end[0] * b, wide.end[1] * fw, wide.end[2] * fw), kEnd, seam, 0.1 * b);
    };
    for (const n of [0, 1]) {
      limb(J(POSE.shoulders[n]), J(POSE.elbows[n]), J(POSE.wrists[n]), -0.24 * amount("arm"), -0.24 * amount("arm"),
        { start: 0.22, root: [0.34, 0.5, 0.85], end: [0.28, 0.42, 0.72] });
      limb(J(POSE.hips[n]), J(POSE.knees[n]), J(POSE.ankles[n]), -0.22 * amount("thigh"), -0.22 * amount("calf"),
        { start: 0.14, root: [0.36, 0.7, 1.25], end: [0.27, 0.45, 0.9] });
    }
    // 腿長：把腰線（兩髖中點）往頭的方向提。往下一路帶到腳（腿被拉長），往上只到肩膀（軀幹短一點），頭和肩不動
    const legLen = amount("legLen"), [hA, hB] = POSE.hips.map(J);
    if (legLen && torso && hA && hB) {
      let leg = 0;
      for (const n of [0, 1]) {
        const hip = J(POSE.hips[n]), knee = J(POSE.knees[n]), ankle = J(POSE.ankles[n]);
        if (hip && knee) leg = Math.max(leg, dist(hip, knee) + (ankle ? dist(knee, ankle) : 0.95 * dist(hip, knee)));
      }
      const c = mid(hA, hB), up = unit(sub(torso.top, c)), ra = size(0.95 * dist(torso.top, c)), rb = size(1.02 * leg), rs = size(1.4 * torso.width);
      const len = clamp(legLen * 0.06 * leg, -0.49 * Math.min(ra, rb, rs), 0.49 * Math.min(ra, rb, rs));
      if (leg > 0 && ok(c)) out.push(["e", r6(c[0]), r6(c[1]), r6(up[0]), r6(up[1]), r6(ra), r6(rb), r6(rs), r6(up[0] * len), r6(up[1] * len)]);
    }
    return out;
  }
  /** 這個骨架調得了哪幾條身體的滑桿（看不到的部位調不了） */
  const bodyKeys = (lm, pose, asp) => new Set(SHAPE_SLIDERS.filter((k) => buildBody(lm, { [k]: 100 }, pose, asp).length));

  // ---------- 滑桿 → 圖層（皮膚、膚色、妝感）----------
  // 形狀用的特徵點編號（MediaPipe Face Mesh）。A 是照片左邊那一側，B 是右邊
  const RING = {
    oval: [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109],
    eyeA: [33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246],
    eyeB: [263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466],
    browA: [70, 63, 105, 66, 107, 55, 65, 52, 53, 46],
    browB: [300, 293, 334, 296, 336, 285, 295, 282, 283, 276],
    lips: [61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 409, 270, 269, 267, 0, 37, 39, 40, 185],
    mouth: [78, 95, 88, 178, 87, 14, 317, 402, 318, 324, 308, 415, 310, 311, 312, 13, 82, 81, 80, 191],
  };
  const r5 = (v) => Math.round(v * 1e5) / 1e5;

  /** 身體膚色統一的調色：[gamma, [r, g, b 倍率]]。match 是統一的程度（0～1），whiten 是身體美白的 gamma，疊在統一後面。
   *  有 tone（臉和身體的代表色）時：代表色往臉的顏色線性走 match 那麼多。亮度差三成用倍率、七成用 gamma 拉：
   *  全用倍率的話亮部一下就爆白，全用 gamma 的話暗部被提太多、皮膚變平；剩下的色調差也放進倍率，
   *  所以拉滿時身體的代表色剛好等於臉的。舊的分析結果只有 gains，照舊直接乘。 */
  function bodyTone(body, match, whiten) {
    if (!body.tone || body.tone.length !== 6 || match <= 0) return [whiten, body.gains.map((g) => 1 + (g - 1) * match)];
    const face = body.tone.slice(0, 3), skin = body.tone.slice(3, 6);
    const luma = (c) => c[0] * 0.299 + c[1] * 0.587 + c[2] * 0.114;
    const target = skin.map((v, i) => v + (face[i] - v) * match);
    const from = clamp(luma(skin), 0.02, 0.98), to = clamp(luma(target), 0.02, 0.98);
    const g = clamp(Math.log(to / Math.pow(to / from, 0.3)) / Math.log(from), 0.5, 2);
    const mul = target.map((v, i) => clamp(v / Math.max(0.02, Math.pow(skin[i], g)), 0.7, 1.4));
    return [clamp(g * whiten, 0.4, 2.5), mul.map((m) => clamp(Math.pow(m, whiten), 0.5, 1.6))];
  }

  /** 虹膜：MediaPipe 的 468（A）、473（B）是虹膜中心，後面四個點是虹膜的上下左右邊。回傳 [中心, 半徑]。
   *  半徑取四個邊到中心的平均，收在眼睛寬度的 0.12～0.32 倍；沒有那四個點（手機內建找臉的那種）用眼睛寬度的 0.2 倍 */
  function irisOf(lm, center, outer, inner) {
    const c = lm[center], w = dist(lm[outer], lm[inner]), edge = [1, 2, 3, 4].map((k) => lm[center + k]);
    const r = edge.every(Boolean) ? edge.reduce((a, p) => a + dist(p, c), 0) / 4 : 0.2 * w;
    return [c, clamp(r, 0.12 * w, 0.32 * w)];
  }

  /** 多邊形 pts 裁到凸多邊形 clip 裡面（Sutherland–Hodgman）：虹膜被眼皮蓋住的那一截不要上色 */
  function clipConvex(pts, clip) {
    const cc = clip.reduce((a, p) => [a[0] + p[0] / clip.length, a[1] + p[1] / clip.length], [0, 0]);
    let out = pts;
    for (let i = 0; i < clip.length && out.length; i++) {
      const a = clip[i], b = clip[(i + 1) % clip.length];
      const side = (p) => (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]);
      const inward = side(cc) >= 0 ? 1 : -1, input = out;
      out = [];
      for (let j = 0; j < input.length; j++) {
        const p = input[j], q = input[(j + 1) % input.length], sp = side(p) * inward, sq = side(q) * inward;
        if (sp >= 0) out.push(p);
        if ((sp >= 0) !== (sq >= 0)) { const t = sp / (sp - sq); out.push([p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t]); }
      }
    }
    return out;
  }

  /** 點在不在多邊形裡（射線法） */
  function inPoly(poly, x, y) {
    let inside = false;
    for (let i = 0; i < poly.length; i++) {
      const a = poly[i], b = poly[(i + poly.length - 1) % poly.length];
      if ((a[1] > y) !== (b[1] > y) && x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]) inside = !inside;
    }
    return inside;
  }
  /** 排好序後第 q 的位置（0～1）的值 */
  const quantile = (values, q) => { const v = Float64Array.from(values).sort(); return v[Math.min(v.length - 1, Math.floor(q * v.length))]; };

  /** 每隻眼睛的虹膜看不看得到（瞳色、瞳孔亮度的自動判斷；使用者可以用 irisL / irisR 的開關蓋過）。
   *  MediaPipe 在閉眼、往下看的照片上常把眼睛的開口描得比實際大，光看特徵點會把睫毛當成虹膜上色，所以要看照片。
   *  三個條件都要過才算看得到（拿 42 張臉、84 隻眼睛人工標過調的門檻）：
   *  - 開口高度（159–145、386–374）至少是虹膜直徑的 0.63 倍：真正閉著的眼睛大多在 0.62 以下
   *  - 不能暗到幾乎全黑（虹膜或兩側的亮度至少 0.15）：暗成這樣上色只會變成一團發光
   *  - 虹膜和兩側的眼白分得開：顏色差 ≥ 0.065（放大片），或亮度差 ≥ 六成（深色的虹膜）。閉眼時那一條全是睫毛，兩樣都很小
   *  取樣：沿兩眼連線的方向，虹膜中間 ±0.75r、兩側 1.15～2.2r，各取一條 ±0.2r 高的帶子，只算眼睛開口裡面的點。
   *  source 是原圖的 canvas，lm 是等比座標的特徵點。回傳 {A, B, detail}：A / B 是 true（看得到）或 false */
  function eyesVisible(source, lm) {
    const iw = source.width, ih = source.height, ctx = source.getContext("2d", { willReadFrequently: true });
    const out = { detail: {} }, luma = (p) => p[0] * LUMA[0] + p[1] * LUMA[1] + p[2] * LUMA[2];
    for (const [side, center, outer, inner, up, low] of [["A", 468, 33, 133, 159, 145], ["B", 473, 263, 362, 386, 374]]) {
      const [c0, r0] = irisOf(lm, center, outer, inner), C = [c0[0] * iw, c0[1] * iw], r = r0 * iw;
      const o = [lm[outer][0] * iw, lm[outer][1] * iw], e = [lm[inner][0] * iw, lm[inner][1] * iw], ew = dist(o, e);
      const u = ew > 0 ? [(e[0] - o[0]) / ew, (e[1] - o[1]) / ew] : [1, 0], v = [-u[1], u[0]];
      const poly = RING["eye" + side].map((k) => [lm[k][0] * iw, lm[k][1] * iw]);
      const reach = 2.45 * r, x0 = Math.max(0, Math.floor(C[0] - reach)), y0 = Math.max(0, Math.floor(C[1] - reach));
      const x1 = Math.min(iw, Math.ceil(C[0] + reach)), y1 = Math.min(ih, Math.ceil(C[1] + reach)), w = x1 - x0;
      if (!(r > 0) || w < 2 || y1 - y0 < 2) { out[side] = false; continue; }
      const data = ctx.getImageData(x0, y0, w, y1 - y0).data;
      const band = (a0, a1, b0, b1) => {
        const pts = [];
        for (let j = 0; j < 8; j++) for (let k = 0; k < 5; k++) {
          const a = (a0 + (a1 - a0) * (j + 0.5) / 8) * r, b = (b0 + (b1 - b0) * (k + 0.5) / 5) * r;
          const x = C[0] + u[0] * a + v[0] * b, y = C[1] + u[1] * a + v[1] * b;
          if (!inPoly(poly, x, y)) continue;
          const q = ((clamp(Math.floor(y), y0, y1 - 1) - y0) * w + clamp(Math.floor(x), x0, x1 - 1) - x0) * 4;
          pts.push([data[q] / 255, data[q + 1] / 255, data[q + 2] / 255]);
        }
        return pts;
      };
      const middle = band(-0.75, 0.75, -0.25, 0.25);
      const iris = middle.length ? quantile(middle.map(luma), 0.5) : 0;
      const ci = middle.length ? [0, 1, 2].map((k) => quantile(middle.map((p) => p[k]), 0.5)) : null;
      let white = 0, chroma = 0;
      for (const pts of [band(-2.2, -1.15, -0.2, 0.2), band(1.15, 2.2, -0.2, 0.2)]) {
        if (pts.length < 4 || !ci) continue;
        white = Math.max(white, quantile(pts.map(luma), 0.75));
        const cs = [0, 1, 2].map((k) => quantile(pts.map((p) => p[k]), 0.5)), li = luma(ci), ls = luma(cs);
        chroma = Math.max(chroma, Math.hypot(ci[0] - li - (cs[0] - ls), ci[1] - li - (cs[1] - ls), ci[2] - li - (cs[2] - ls)));
      }
      const contrast = (white - iris) / Math.max(0.04, white), open = dist(lm[up], lm[low]) / (2 * r0);
      out[side] = open >= 0.63 && Math.max(iris, white) >= 0.15 && (chroma >= 0.065 || contrast >= 0.6);
      out.detail[side] = { open: r5(open), light: r5(Math.max(iris, white)), chroma: r5(chroma), contrast: r5(contrast) };
    }
    return out;
  }

  /** 多邊形的面積（鞋帶公式） */
  const areaOf = (pts) => Math.abs(pts.reduce((a, p, i) => { const q = pts[(i + 1) % pts.length]; return a + p[0] * q[1] - q[0] * p[1]; }, 0)) / 2;

  /** 色相（度）→ 最鮮豔的那個顏色 [r, g, b]（0～1） */
  const hueRGB = (deg) => [0, 8, 4].map((n) => { const k = (n + deg / 30) % 12; return 0.5 - 0.5 * Math.max(-1, Math.min(k - 3, 9 - k, 1)); });

  /** body：analyseBody() 找到的身體皮膚（沒有就不做身體的圖層）；eyes：eyesVisible() 的結果（虹膜看不看得到，沒有就當看得到） */
  function buildLook(lm, params, body, eyes) {
    const P = (i) => lm[i], shapes = {}, layers = [];
    const amount = (k) => clamp(params[k] || 0, -100, 100) / 100;
    const eyeA = mid(P(33), P(133)), eyeB = mid(P(362), P(263)), eyeMid = mid(eyeA, eyeB);
    const u = unit(sub(eyeB, eyeA));
    let v = [-u[1], u[0]];
    if (dot(v, sub(P(152), eyeMid)) < 0) v = [-v[0], -v[1]];
    const s = dist(P(234), P(454));
    const sideAt = sideOf(lm, eyeMid, u, v);
    const at = (p, a, b) => [p[0] + u[0] * a + v[0] * b, p[1] + u[1] * a + v[1] * b];      // 從 p 沿臉的橫向走 a、縱向走 b
    const flat = (pts) => pts.flatMap((p) => [r5(p[0]), r5(p[1])]);
    /** 用到才放進 shapes，回傳名字 */
    const use = (name, make) => { if (!shapes[name]) shapes[name] = flat(make()); return name; };
    const ring = (name) => use(name, () => RING[name].map(P));
    /** 以中心放大的多邊形（橫向 fx 倍、縱向 fy 倍） */
    const grown = (name, from, fx, fy) => use(name, () => {
      const pts = RING[from].map(P), c = pts.reduce((a, p) => [a[0] + p[0] / pts.length, a[1] + p[1] / pts.length], [0, 0]);
      return pts.map((p) => { const d = sub(p, c); return at(c, dot(d, u) * fx, dot(d, v) * fy); });
    });
    const ellipse = (name, c, rx, ry) => use(name, () => Array.from({ length: 20 }, (_, i) => at(c, Math.cos(i / 20 * 2 * Math.PI) * rx, Math.sin(i / 20 * 2 * Math.PI) * ry)));
    const R = (...values) => values.map(r5);

    const eyesOut = () => [grown("eyeAx", "eyeA", 1.35, 2.2), grown("eyeBx", "eyeB", 1.35, 2.2)];
    const skin = () => [[ring("oval")], [...eyesOut(), grown("browAx", "browA", 1.15, 1.5), grown("browBx", "browB", 1.15, 1.5), grown("lipsX", "lips", 1.12, 1.2)]];

    // 磨皮、去瑕疵：同一個圖層。磨皮決定去多少，去瑕疵決定多明顯的斑點也算進來
    const smooth = amount("smooth"), blemish = amount("blemish");
    if (smooth > 0 || blemish > 0) {
      const [inc, exc] = skin();
      layers.push(["band", inc, exc, ...R(0.03 * s, 0.004 * s, (0.03 + 0.015 * blemish) * s, 0.9 * Math.max(smooth, blemish), 0.02 + 0.08 * blemish, 0.07 + 0.2 * blemish)]);
    }
    // 法令紋：鼻翼外側到嘴角外側的一條帶子
    const fold = amount("fold");
    if (fold > 0) {
      const noseW = dist(P(64), P(294)), mouthW = dist(P(61), P(291)), names = [];
      for (const [name, ala, corner] of [["foldA", 64, 61], ["foldB", 294, 291]]) {
        const side = sideAt(P(ala));
        const a = at(P(ala), side * 0.2 * noseW, -0.05 * noseW), b = at(P(corner), side * 0.3 * mouthW, 0.15 * mouthW), half = 0.07 * s;
        names.push(use(name, () => [at(a, -half, 0), at(a, half, 0), at(b, half, 0), at(b, -half, 0)]));
      }
      layers.push(["band", names, [grown("lipsX", "lips", 1.12, 1.2)], ...R(0.025 * s, 0.008 * s, 0.06 * s, 0.85 * fold, 0.5, 1)]);
    }
    // 黑眼圈：眼睛正下方的橢圓，抹平加提亮
    const dark = amount("darkCircle");
    if (dark > 0) {
      const names = [];
      for (const [name, outer, inner] of [["underA", 33, 133], ["underB", 263, 362]]) {
        const w = dist(P(outer), P(inner));
        names.push(ellipse(name, at(mid(P(outer), P(inner)), 0, 0.42 * w), 0.72 * w, 0.3 * w));
      }
      const exc = [grown("eyeAl", "eyeA", 1.1, 1.25), grown("eyeBl", "eyeB", 1.1, 1.25)];
      layers.push(["band", names, exc, ...R(0.02 * s, 0.01 * s, 0.07 * s, 0.75 * dark, 0.5, 1)]);
      layers.push(["color", names, exc, ...R(0.03 * s, 1 / (1 + 0.16 * dark)), [1, 1, 1], [0, 0, 0], ...R(1 - 0.1 * dark, 0, 0)]);
    }
    const even = amount("even");
    if (even > 0) { const [inc, exc] = skin(); layers.push(["even", inc, exc, ...R(0.03 * s, Math.min(0.1, 0.1 * s), 0.6 * even)]); }
    const shine = amount("shine");
    if (shine > 0) { const [inc, exc] = skin(); layers.push(["shine", inc, exc, ...R(0.03 * s, Math.min(0.1, 0.12 * s), 0.85 * shine, 0.55)]); }
    // 膚色：美白、冷暖、綠紫、紅潤合成一個調色圖層
    const whiten = amount("whiten"), warm = amount("warm"), tint = amount("tint"), rosy = amount("rosy");
    // 綠紫（Lightroom 的 Tint）：負的偏綠、正的偏紫（洋紅）。係數和 iOS RetouchBuilder 一樣，要改兩邊一起改
    const tintMul = [1 + 0.05 * tint, 1 - 0.10 * tint, 1 + 0.05 * tint];
    // 臉的調色：[亮度曲線, RGB 倍率, 飽和度]。身體要跟著臉走的時候也用這一組
    const tone = [whiten >= 0 ? 1 / (1 + 0.4 * whiten) : 1 - 0.3 * whiten,
      [(1 + 0.06 * warm) * (1 + 0.05 * rosy), 1 - 0.025 * rosy, (1 - 0.06 * warm) * (1 + 0.01 * rosy)].map((v, i) => v * tintMul[i]),
      1 - 0.06 * Math.max(whiten, 0) + 0.1 * rosy];
    if (whiten || warm || tint || rosy) {
      const [inc, exc] = skin();
      // 臉的輪廓在下巴底下沒有天然的邊（脖子也是皮膚），調得越重色差越明顯：羽化跟著強度放寬，最重時約 2 倍
      const strong = Math.max(Math.abs(whiten), Math.abs(warm), Math.abs(tint), Math.abs(rosy));
      layers.push(["color", inc, exc, ...R(Math.min(0.1, 0.06 * s * (1 + strong)), tone[0]), R(...tone[1]), [0, 0, 0], ...R(tone[2], 0, 0)]);
    }
    // 身體：把露出來的皮膚拉到和臉一樣的顏色（統一），或整個調亮調暗（美白）
    const match = amount("bodyMatch"), bodyWhiten = amount("bodyWhiten");
    if (body && (match > 0 || bodyWhiten)) {
      shapes.body = body.shape;
      const [bodyGamma, bodyMul] = bodyTone(body, match, bodyWhiten >= 0 ? 1 / (1 + 0.4 * bodyWhiten) : 1 - 0.3 * bodyWhiten);
      layers.push(["color", ["body"], [], ...R(0.012 * s, bodyGamma), R(...bodyMul), [0, 0, 0], ...R(1 - 0.06 * Math.max(bodyWhiten, 0), 0, 0)]);
      // 統一是對齊「調過之後」的臉：臉有美白、冷暖、綠紫、紅潤的話，身體照統一的程度跟著調，不然臉調白了身體還停在原本的膚色
      if (match > 0 && (whiten || warm || tint || rosy)) {
        const follow = (v) => 1 + (v - 1) * match;
        layers.push(["color", ["body"], [], ...R(0.012 * s, follow(tone[0])), R(...tone[1].map(follow)), [0, 0, 0], ...R(follow(tone[2]), 0, 0)]);
      }
    }
    const blush = amount("blush");
    if (blush > 0) {
      const names = [ellipse("cheekA", P(50), 0.15 * s, 0.1 * s), ellipse("cheekB", P(280), 0.15 * s, 0.1 * s)];
      layers.push(["color", names, [], ...R(0.05 * s, 1), R(1 + 0.06 * blush, 1 - 0.07 * blush, 1 - 0.03 * blush), [0, 0, 0], ...R(1 + 0.2 * blush, 0, 0)]);
    }
    const lip = amount("lip");
    if (lip) layers.push(["color", [ring("lips")], [ring("mouth")], ...R(0.008 * s, 1), R(1 + 0.1 * lip, 1 - 0.04 * lip, 1 - 0.02 * lip), [0, 0, 0], ...R(1 + 0.6 * lip, 0, 0)]);
    const bright = amount("eyeBright");
    if (bright > 0) {
      const m = r5(1 + 0.08 * bright), d = r5(-0.02 * bright);
      layers.push(["color", [ring("eyeA"), ring("eyeB")], [], ...R(0.006 * s, 1 / (1 + 0.3 * bright)), [m, m, m], [d, d, d], ...R(1 + 0.2 * bright, 0, 0)]);
    }
    // 瞳色、瞳孔亮度：只動虹膜露出來的那一塊（虹膜的圓裁到眼睛的開口裡），中間的瞳孔挖掉、保持黑的
    const iris = amount("iris"), irisLight = amount("irisBright");
    if (iris > 0 || irisLight) {
      const inc = [], exc = [];
      let feather = 0;
      for (const [side, key, center, outer, inner] of [["A", "irisL", 468, 33, 133], ["B", "irisR", 473, 263, 362]]) {
        // 使用者的開關優先；自動的話，判斷看不到虹膜（閉眼、只有睫毛）就不上
        const want = amount(key);
        if (want < 0 || (want === 0 && eyes && eyes[side] === false)) continue;
        const [c, r] = irisOf(lm, center, outer, inner);
        const circle = (k, n) => Array.from({ length: n }, (_, i) => [c[0] + Math.cos(i / n * 2 * Math.PI) * r * k, c[1] + Math.sin(i / n * 2 * Math.PI) * r * k]);
        const open = clipConvex(RING["eye" + side].map(P), circle(1, 20));
        if (!(r > 0) || open.length < 3 || areaOf(open) < (want > 0 ? 1e-12 : 0.05 * Math.PI * r * r)) continue;      // 露出來的虹膜不到 5%（閉眼）；開關打開的話只要有一點就上
        inc.push(use("iris" + side, () => open));
        exc.push(use("pupil" + side, () => circle(0.38, 12)));
        feather = Math.max(feather, 0.15 * r);
      }
      if (inc.length) {
        // 瞳色：往色相的方向加顏色。深色的虹膜（黑、深咖啡）光用倍率染不上色，所以先用 gamma 提亮一點，再加上色差、拉飽和度。
        // 色相 0 是藍色，往兩邊各轉半圈，兩端都是琥珀色（滑桿的底色照這個畫，style.css 的 .rt-hue）
        if (iris > 0) {
          const rgb = hueRGB(210 + 180 * amount("irisHue")), l = rgb[0] * 0.299 + rgb[1] * 0.587 + rgb[2] * 0.114;
          const n = Math.hypot(rgb[0] - l, rgb[1] - l, rgb[2] - l), d = rgb.map((c) => (c - l) / n);      // 色差統一成長度 1：每個色相一樣濃
          layers.push(["color", inc, exc, ...R(feather, 1 / (1 + 0.45 * iris)), R(...d.map((c) => 1 + 0.2 * iris * c)), R(...d.map((c) => 0.13 * iris * c)), ...R(1 + 0.25 * iris, 0, 0)]);
        }
        // 瞳孔亮度：虹膜整塊提亮（清透）或壓暗（深邃）
        if (irisLight) {
          const m = 1 + 0.1 * irisLight;
          layers.push(["color", inc, exc, ...R(feather, irisLight >= 0 ? 1 / (1 + 0.7 * irisLight) : 1 - 0.6 * irisLight), R(m, m, m), [0, 0, 0], ...R(1 + 0.15 * irisLight, 0, 0)]);
        }
      }
    }
    // 美牙：嘴唇裡面夠亮的地方（牙齒）去黃提亮；舌頭和陰影不夠亮，不會被動到
    const teeth = amount("teeth");
    if (teeth > 0) layers.push(["color", [ring("mouth")], [], ...R(0.005 * s, 1 / (1 + 0.35 * teeth)), R(1, 1, 1 + 0.06 * teeth), [0, 0, 0], ...R(1 - 0.65 * teeth, 0.28, 0.5)]);
    return { shapes, layers };
  }

  // ---------- 圖層運算（和 server/app/retouch.py 的 paint_crop 相同；這裡用在預覽圖上）----------
  const LUMA = [0.299, 0.587, 0.114];
  const smoothstep = (x, lo, hi) => { const t = clamp((x - lo) / (hi - lo), 0, 1); return t * t * (3 - 2 * t); };
  function boxBlur(src, dst, w, h, r, vertical) {
    const lines = vertical ? w : h, len = vertical ? h : w, step = vertical ? w : 1, norm = 1 / (2 * r + 1);
    for (let n = 0; n < lines; n++) {
      const base = vertical ? n : n * w;
      let sum = src[base] * (r + 1);
      for (let i = 1; i <= r; i++) sum += src[base + Math.min(i, len - 1) * step];
      for (let i = 0; i < len; i++) {
        dst[base + i * step] = sum * norm;
        sum += src[base + Math.min(i + r + 1, len - 1) * step] - src[base + Math.max(i - r, 0) * step];
      }
    }
  }
  /** 高斯模糊（三次方框模糊逼近），邊緣延伸 */
  function gauss(src, w, h, sigma) {
    if (sigma < 0.3) return src;
    const ideal = Math.sqrt(12 * sigma * sigma / 3 + 1);
    let lower = Math.floor(ideal); if (lower % 2 === 0) lower--;
    const m = Math.round((12 * sigma * sigma - 3 * lower * lower - 12 * lower - 9) / (-4 * lower - 4));
    let a = Float32Array.from(src), b = new Float32Array(src.length);
    for (let i = 0; i < 3; i++) {
      const r = ((i < m ? lower : lower + 2) - 1) / 2;
      if (r < 1) continue;
      boxBlur(a, b, w, h, r, false); boxBlur(b, a, w, h, r, true);
    }
    return a;
  }
  const lumaOf = (p, n) => { const out = new Float32Array(n); for (let i = 0; i < n; i++) out[i] = p[0][i] * LUMA[0] + p[1][i] * LUMA[1] + p[2][i] * LUMA[2]; return out; };

  const maskCanvas = document.createElement("canvas");
  // 點陣遮罩（身體的皮膚）：PNG 的 base64 → 能畫的圖。自己算的直接放畫布；別人存的要先解碼，好了會叫 onMaskReady 重畫
  const maskImages = new Map();
  let onMaskReady = null;
  function maskSource(png) {
    let entry = maskImages.get(png);
    if (!entry) {
      entry = { src: new Image(), ready: false };
      maskImages.set(png, entry);
      entry.src.src = `data:image/png;base64,${png}`;
      entry.src.decode().then(() => { entry.ready = true; if (onMaskReady) onMaskReady(); }).catch(() => {});
    }
    return entry.ready ? entry.src : null;
  }
  const isRaster = (shape) => !Array.isArray(shape);
  /** 多邊形 → [實心遮罩, 羽化過的遮罩]（0～1）。toPx 把等比座標換成這塊的像素 */
  function rasterMask(shapes, include, exclude, featherPx, w, h, toPx) {
    maskCanvas.width = w; maskCanvas.height = h;
    const ctx = maskCanvas.getContext("2d", { willReadFrequently: true });
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, w, h);
    for (const [names, color] of [[include, "#fff"], [exclude, "#000"]]) {
      ctx.fillStyle = color;
      for (const name of names) {
        const pts = shapes[name];
        if (isRaster(pts)) {
          const src = maskSource(pts.png), a = toPx(pts.box[0], pts.box[1]), b = toPx(pts.box[2], pts.box[3]);
          if (src) { ctx.globalCompositeOperation = "lighter"; ctx.drawImage(src, a[0], a[1], b[0] - a[0], b[1] - a[1]); ctx.globalCompositeOperation = "source-over"; }
          continue;
        }
        ctx.beginPath();
        for (let i = 0; i < pts.length; i += 2) { const p = toPx(pts[i], pts[i + 1]); if (i) ctx.lineTo(p[0], p[1]); else ctx.moveTo(p[0], p[1]); }
        ctx.closePath(); ctx.fill();
      }
    }
    const data = ctx.getImageData(0, 0, w, h).data, hard = new Float32Array(w * h);
    for (let i = 0; i < hard.length; i++) hard[i] = data[i * 4] / 255;
    return [hard, gauss(hard, w, h, featherPx)];
  }

  /** 對一塊（planes：R、G、B 三個 0～255 的 Float32Array）做完一張臉的所有圖層。scale = 這塊的像素 / 等比座標 */
  function paintCrop(planes, w, h, face, toPx, scale) {
    const n = w * h, masks = {}, touched = new Uint8Array(n);
    let cur = planes;
    for (const layer of face.layers) {
      const key = JSON.stringify([layer[1], layer[2], layer[3]]);
      masks[key] = masks[key] || rasterMask(face.shapes, layer[1], layer[2], layer[3] * scale, w, h, toPx);
      const [hard, mask] = masks[key], out = [new Float32Array(n), new Float32Array(n), new Float32Array(n)];
      if (layer[0] === "band") {
        const [s1, s2, gain, lo, hi] = layer.slice(4);
        const g1 = cur.map((p) => gauss(p, w, h, s1 * scale)), g2 = cur.map((p) => gauss(p, w, h, s2 * scale)), l1 = lumaOf(g1, n), l2 = lumaOf(g2, n);
        for (let i = 0; i < n; i++) {
          const k = gain * (1 - smoothstep(Math.abs(l1[i] - l2[i]) / 255, lo, hi)) * mask[i];
          for (let c = 0; c < 3; c++) out[c][i] = cur[c][i] - (g1[c][i] - g2[c][i]) * k;
        }
      } else if (layer[0] === "color") {
        const [gamma, mul, add, sat, lo, hi] = layer.slice(4);
        const lut = [0, 1, 2].map((c) => Float32Array.from({ length: 256 }, (_, x) => clamp(Math.round((Math.pow(x / 255, gamma) * mul[c] + add[c]) * 255), 0, 255)));
        for (let i = 0; i < n; i++) {
          const src = [cur[0][i], cur[1][i], cur[2][i]];
          let r = lut[0][Math.round(src[0])], g = lut[1][Math.round(src[1])], b = lut[2][Math.round(src[2])];
          if (sat !== 1) { const l = r * LUMA[0] + g * LUMA[1] + b * LUMA[2]; r = clamp(l + (r - l) * sat, 0, 255); g = clamp(l + (g - l) * sat, 0, 255); b = clamp(l + (b - l) * sat, 0, 255); }
          let k = mask[i];
          if (lo < hi) k *= smoothstep((src[0] * LUMA[0] + src[1] * LUMA[1] + src[2] * LUMA[2]) / 255, lo, hi);
          out[0][i] = src[0] + (r - src[0]) * k; out[1][i] = src[1] + (g - src[1]) * k; out[2][i] = src[2] + (b - src[2]) * k;
        }
      } else if (layer[0] === "even") {
        const [sigma, k] = layer.slice(4), low = cur.map((p) => gauss(p, w, h, sigma * scale)), lowL = lumaOf(low, n), mean = [0, 0, 0];
        let count = 0;
        for (let i = 0; i < n; i++) if (hard[i] > 0.5) { count++; for (let c = 0; c < 3; c++) mean[c] += cur[c][i]; }
        if (!count) continue;
        for (let c = 0; c < 3; c++) mean[c] /= count;
        const meanL = mean[0] * LUMA[0] + mean[1] * LUMA[1] + mean[2] * LUMA[2];
        for (let i = 0; i < n; i++) for (let c = 0; c < 3; c++) out[c][i] = cur[c][i] - ((low[c][i] - lowL[i]) - (mean[c] - meanL)) * k * mask[i];
      } else {
        const [sigma, k, thr] = layer.slice(4), lum = lumaOf(cur, n), lowL = lumaOf(cur.map((p) => gauss(p, w, h, sigma * scale)), n);
        for (let i = 0; i < n; i++) {
          const drop = Math.max(lum[i] - lowL[i], 0) * smoothstep(lum[i] / 255, thr, 1) * k * mask[i];
          for (let c = 0; c < 3; c++) out[c][i] = cur[c][i] - drop;
        }
      }
      for (let i = 0; i < n; i++) if (mask[i] > 0.002) touched[i] = 1;
      cur = out;
    }
    return [cur, touched];
  }

  /** 一張臉的圖層會動到的範圍（預覽圖的像素）；和 server 的 paint_region 相同 */
  function paintRegion(face, iw, ih) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, pad = 0;
    for (const layer of face.layers) {
      for (const name of layer[1]) {
        const pts = isRaster(face.shapes[name]) ? [face.shapes[name].box[0], face.shapes[name].box[1], face.shapes[name].box[2], face.shapes[name].box[3]] : face.shapes[name];
        for (let i = 0; i < pts.length; i += 2) { x0 = Math.min(x0, pts[i]); x1 = Math.max(x1, pts[i]); y0 = Math.min(y0, pts[i + 1]); y1 = Math.max(y1, pts[i + 1]); }
      }
      pad = Math.max(pad, layer[3], layer[0] === "band" ? layer[5] : layer[0] === "color" ? 0 : layer[4]);
    }
    pad = pad * 3 * iw + 2;
    const r = [Math.max(0, Math.floor(x0 * iw - pad)), Math.max(0, Math.floor(y0 * iw - pad)), Math.min(iw, Math.ceil(x1 * iw + pad)), Math.min(ih, Math.ceil(y1 * iw + pad))];
    return r[2] - r[0] >= 2 && r[3] - r[1] >= 2 ? r : null;
  }

  const PAINT_PIXELS = 160000;      // 預覽時一張臉最多算這麼多像素；臉太大就縮小算，再把「改了多少」放大加回去
  const paintCanvas = document.createElement("canvas");
  /** 算出一張臉調色後的樣子。source 是整張預覽圖的畫布。回傳 {region, rgba, touched}（region 大小、原解析度） */
  function paintFace(face, source, iw, ih) {
    const region = paintRegion(face, iw, ih);
    if (!region) return null;
    const [x0, y0, x1, y1] = region, rw = x1 - x0, rh = y1 - y0;
    const f = Math.min(1, Math.sqrt(PAINT_PIXELS / (rw * rh))), w = Math.max(2, Math.round(rw * f)), h = Math.max(2, Math.round(rh * f));
    const full = source.getContext("2d", { willReadFrequently: true }).getImageData(x0, y0, rw, rh).data;
    let small = full;
    if (w !== rw || h !== rh) {
      paintCanvas.width = w; paintCanvas.height = h;
      const ctx = paintCanvas.getContext("2d", { willReadFrequently: true });
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(source, x0, y0, rw, rh, 0, 0, w, h);
      small = ctx.getImageData(0, 0, w, h).data;
    }
    const n = w * h, planes = [new Float32Array(n), new Float32Array(n), new Float32Array(n)];
    for (let i = 0; i < n; i++) { planes[0][i] = small[i * 4]; planes[1][i] = small[i * 4 + 1]; planes[2][i] = small[i * 4 + 2]; }
    const kx = w / rw, ky = h / rh;
    const [out, touched] = paintCrop(planes, w, h, face, (x, y) => [(x * iw - x0) * kx, (y * iw - y0) * ky], iw * kx);
    const rgba = new Uint8ClampedArray(full), mark = new Uint8Array(rw * rh);
    for (let y = 0; y < rh; y++) {
      // 把縮小算出來的「改了多少」用雙線性放大，加回原解析度
      const fy = Math.min(h - 1, Math.max(0, (y + 0.5) * ky - 0.5)), ya = Math.floor(fy), yb = Math.min(h - 1, ya + 1), ty = fy - ya;
      for (let x = 0; x < rw; x++) {
        const fx = Math.min(w - 1, Math.max(0, (x + 0.5) * kx - 0.5)), xa = Math.floor(fx), xb = Math.min(w - 1, xa + 1), tx = fx - xa;
        const a = ya * w + xa, b = ya * w + xb, c = yb * w + xa, d = yb * w + xb;
        if (!(touched[a] || touched[b] || touched[c] || touched[d])) continue;
        const i = (y * rw + x) * 4, wa = (1 - tx) * (1 - ty), wb = tx * (1 - ty), wc = (1 - tx) * ty, wd = tx * ty;
        for (let ch = 0; ch < 3; ch++) {
          const p = planes[ch], o = out[ch];
          rgba[i + ch] = full[i + ch] + (o[a] - p[a]) * wa + (o[b] - p[b]) * wb + (o[c] - p[c]) * wc + (o[d] - p[d]) * wd;
        }
        mark[y * rw + x] = 1;
      }
    }
    return { region, rgba, touched: mark };
  }

  // ---------- 變形（和 server/app/retouch.py 的 _one / displace 相同）----------
  const ramp = (v) => v * v * (3 - 2 * v);
  function displace(prims, x, y, out) {
    let dx = 0, dy = 0;
    for (const p of prims) {
      const ex = x - p[1], ey = y - p[2];
      if (p[0] === "m") {
        const t2 = (ex * ex + ey * ey) / (p[3] * p[3]);
        if (t2 < 1) { const w = (1 - t2) * (1 - t2); dx -= p[4] * w; dy -= p[5] * w; }
      } else if (p[0] === "s") {
        const a = (ex * p[3] + ey * p[4]) / p[5], b = (ey * p[3] - ex * p[4]) / p[6], t2 = a * a + b * b;
        if (t2 < 1) { const w = p[7] * (1 - t2) * (1 - t2); dx -= w * ex; dy -= w * ey; }
      } else if (p[0] === "c") {
        const length = Math.hypot(p[3] - p[1], p[4] - p[2]), ux = (p[3] - p[1]) / length, uy = (p[4] - p[2]) / length, along = ex * ux + ey * uy;
        if (along <= -p[7] || along >= length + p[8]) continue;
        const px = ex - along * ux, py = ey - along * uy, t2 = (px * px + py * py) / (p[5] * p[5]);
        if (t2 >= 1) continue;
        let w = p[6] * (1 - t2) * (1 - t2);
        if (along < p[7]) w *= ramp((along + p[7]) / (2 * p[7]));
        if (along > length - p[8]) w *= ramp((length + p[8] - along) / (2 * p[8]));
        dx -= w * px; dy -= w * py;
      } else if (p[0] === "l") {
        // 沿線推：每一段的閉式，和 server 的 _line 相同
        const r = p[1], q = 1 / (r * r), gain = 15 / (16 * r);
        for (let i = 2; i + 7 < p.length; i += 4) {
          const sx = p[i + 4] - p[i], sy = p[i + 5] - p[i + 1], length = Math.hypot(sx, sy);
          if (length < 1e-9) continue;
          const fx = x - p[i], fy = y - p[i + 1], t = (fx * sx + fy * sy) / length, c = 1 - (fx * fx + fy * fy - t * t) * q;
          if (c <= 0) continue;
          const h = r * Math.sqrt(c), lo = Math.max(-t, -h), hi = Math.min(length - t, h);
          if (lo >= hi) continue;
          const lo2 = lo * lo, hi2 = hi * hi;
          const i0 = hi * (c * c - 2 * c * q * hi2 / 3 + q * q * hi2 * hi2 / 5) - lo * (c * c - 2 * c * q * lo2 / 3 + q * q * lo2 * lo2 / 5);
          const i1 = hi2 * (c * c / 2 - c * q * hi2 / 2 + q * q * hi2 * hi2 / 6) - lo2 * (c * c / 2 - c * q * lo2 / 2 + q * q * lo2 * lo2 / 6);
          const bx = (p[i + 6] - p[i + 2]) / length, by = (p[i + 7] - p[i + 3]) / length;
          dx -= gain * ((p[i + 2] + bx * t) * i0 + bx * i1); dy -= gain * ((p[i + 3] + by * t) * i0 + by * i1);
        }
      } else {
        let a = ex * p[3] + ey * p[4];
        a /= a >= 0 ? p[5] : p[6];
        const b = (ey * p[3] - ex * p[4]) / p[7], t2 = a * a + b * b;
        if (t2 < 1) { const w = (1 - t2) * (1 - t2); dx -= p[8] * w; dy -= p[9] * w; }
      }
    }
    out[0] = dx; out[1] = dy;
  }
  /** 一個元件會動到的範圍；和 server 的 _extent 相同 */
  function extentOf(p) {
    if (p[0] === "c") {
      const length = Math.hypot(p[3] - p[1], p[4] - p[2]), ux = (p[3] - p[1]) / length, uy = (p[4] - p[2]) / length;
      const ax = p[1] - ux * p[7], ay = p[2] - uy * p[7], bx = p[3] + ux * p[8], by = p[4] + uy * p[8];
      return [Math.min(ax, bx) - p[5], Math.min(ay, by) - p[5], Math.max(ax, bx) + p[5], Math.max(ay, by) + p[5]];
    }
    if (p[0] === "e") {
      const xs = [], ys = [];
      for (const a of [-p[6], p[5]]) for (const b of [-p[7], p[7]]) { xs.push(p[1] + p[3] * a - p[4] * b); ys.push(p[2] + p[4] * a + p[3] * b); }
      return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
    }
    if (p[0] === "l") {
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (let i = 2; i < p.length; i += 4) { x0 = Math.min(x0, p[i]); y0 = Math.min(y0, p[i + 1]); x1 = Math.max(x1, p[i]); y1 = Math.max(y1, p[i + 1]); }
      return [x0 - p[1], y0 - p[1], x1 + p[1], y1 + p[1]];
    }
    const r = p[0] === "m" ? p[3] : Math.max(p[5], p[6]);
    return [p[1] - r, p[2] - r, p[1] + r, p[2] + r];
  }
  function extent(prims) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const p of prims) { const e = extentOf(p); x0 = Math.min(x0, e[0]); y0 = Math.min(y0, e[1]); x1 = Math.max(x1, e[2]); y1 = Math.max(y1, e[3]); }
    return [x0, y0, x1, y1];
  }

  /** 畫面要畫的三角形：[x, y, 取樣 x, 取樣 y]。前 6 個點是整張原圖，後面每一組元件一塊格子蓋上去。
   *  groups：[{prims, grid}]，照順序畫，後面的蓋前面的：身體的（範圍大、格子粗）排前面，臉的（格子細）排後面。 */
  function buildMesh(groups, asp) {
    groups = groups.filter((g) => g.prims.length);
    const all = groups.flatMap((g) => g.prims), d = [0, 0];
    const data = new Float32Array(24 + groups.reduce((sum, g) => sum + g.grid * g.grid * 24, 0));
    data.set([0, 0, 0, 0, 1, 0, 1, 0, 0, asp, 0, asp, 1, 0, 1, 0, 1, asp, 1, asp, 0, asp, 0, asp]);
    let o = 24;
    for (const { prims, grid } of groups) {
      const n = grid + 1, sx = new Float32Array(n * n), sy = new Float32Array(n * n);
      let [x0, y0, x1, y1] = extent(prims);
      x0 = clamp(x0, 0, 1); x1 = clamp(x1, 0, 1); y0 = clamp(y0, 0, asp); y1 = clamp(y1, 0, asp);
      // 別組的元件伸進這一塊的也要算：重疊的地方兩塊畫出來才會一樣
      const near = all.filter((p) => { const e = extentOf(p); return e[2] > x0 && e[0] < x1 && e[3] > y0 && e[1] < y1; });
      for (let j = 0; j < n; j++) for (let i = 0; i < n; i++) {
        const x = x0 + (x1 - x0) * i / grid, y = y0 + (y1 - y0) * j / grid;
        displace(near, x, y, d);
        sx[j * n + i] = clamp(x + d[0], 0, 1); sy[j * n + i] = clamp(y + d[1], 0, asp);
      }
      const put = (i, j) => { data[o++] = x0 + (x1 - x0) * i / grid; data[o++] = y0 + (y1 - y0) * j / grid; data[o++] = sx[j * n + i]; data[o++] = sy[j * n + i]; };
      for (let j = 0; j < grid; j++) for (let i = 0; i < grid; i++) { put(i, j); put(i + 1, j); put(i, j + 1); put(i + 1, j); put(i + 1, j + 1); put(i, j + 1); }
    }
    return data;
  }

  // ---------- WebGL ----------
  function createRenderer(canvas, img, asp) {
    const opts = { alpha: false, antialias: true };
    const gl2 = canvas.getContext("webgl2", opts), gl = gl2 || canvas.getContext("webgl", opts);
    if (!gl) return null;
    const shader = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
    const prog = gl.createProgram();
    gl.attachShader(prog, shader(gl.VERTEX_SHADER,
      "attribute vec2 a_pos; attribute vec2 a_src; uniform vec4 u_view; uniform float u_asp; varying vec2 v_uv;" +
      "void main() { v_uv = vec2(a_src.x, a_src.y / u_asp); vec2 p = a_pos * u_view.xy + u_view.zw; gl_Position = vec4(p.x, -p.y, 0.0, 1.0); }"));
    gl.attachShader(prog, shader(gl.FRAGMENT_SHADER,
      "precision mediump float; uniform sampler2D u_tex; varying vec2 v_uv; void main() { gl_FragColor = texture2D(u_tex, v_uv); }"));
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return null;
    gl.useProgram(prog);
    const texture = () => {
      const tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      if (gl2) { gl.generateMipmap(gl.TEXTURE_2D); gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR); }
      else gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);     // WebGL1 的非 2 次方貼圖不能用 mipmap
      return tex;
    };
    const texOriginal = texture(), texPainted = texture();      // 原圖；調過顏色（圖層）的圖。變形都是拿後者來搬
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    const aPos = gl.getAttribLocation(prog, "a_pos"), aSrc = gl.getAttribLocation(prog, "a_src");
    gl.enableVertexAttribArray(aPos); gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 16, 0);
    gl.enableVertexAttribArray(aSrc); gl.vertexAttribPointer(aSrc, 2, gl.FLOAT, false, 16, 8);
    gl.uniform1f(gl.getUniformLocation(prog, "u_asp"), asp);
    const uView = gl.getUniformLocation(prog, "u_view");
    let count = 6;
    return {
      setMesh(data) { gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW); count = data.length / 4; },
      /** 換掉調色圖的一塊（data 是 w × h 的 RGBA） */
      setPixels(x, y, w, h, data) {
        gl.bindTexture(gl.TEXTURE_2D, texPainted);
        gl.texSubImage2D(gl.TEXTURE_2D, 0, x, y, w, h, gl.RGBA, gl.UNSIGNED_BYTE, data);
        if (gl2) gl.generateMipmap(gl.TEXTURE_2D);
      },
      /** view：畫面座標（CSS px）= 等比座標 × s + (x, y) */
      draw(view, cssW, cssH, original) {
        gl.viewport(0, 0, canvas.width, canvas.height);
        gl.clearColor(0.047, 0.047, 0.055, 1); gl.clear(gl.COLOR_BUFFER_BIT);
        gl.uniform4f(uView, 2 * view.s / cssW, 2 * view.s / cssH, 2 * view.x / cssW - 1, 2 * view.y / cssH - 1);
        gl.bindTexture(gl.TEXTURE_2D, original ? texOriginal : texPainted);
        gl.drawArrays(gl.TRIANGLES, 0, original ? 6 : count);
      },
      destroy() { const ext = gl.getExtension("WEBGL_lose_context"); if (ext) ext.loseContext(); },
    };
  }

  // ---------- 找臉 ----------
  let visionPromise = null;
  function loadVision(vendor) {
    visionPromise = visionPromise || (async () => {
      const mp = await import(`${vendor}/vision_bundle.mjs`);
      const files = { wasmLoaderPath: `${vendor}/vision_wasm_internal.js`, wasmBinaryPath: `${vendor}/vision_wasm_internal.wasm` };
      const detector = await mp.FaceDetector.createFromOptions(files, {
        baseOptions: { modelAssetPath: `${vendor}/blaze_face_short_range.tflite`, delegate: "CPU" }, runningMode: "IMAGE", minDetectionConfidence: 0.5 });
      const landmarker = (confidence) => mp.FaceLandmarker.createFromOptions(files, {
        baseOptions: { modelAssetPath: `${vendor}/face_landmarker.task`, delegate: "CPU" }, runningMode: "IMAGE", numFaces: 3,
        minFaceDetectionConfidence: confidence, minFacePresenceConfidence: confidence });
      // 自動找臉用嚴格的（衣服上的圓形配件、背景圖案常被當成臉）；使用者自己指的位置用寬鬆的（濃妝、假髮、面具）
      return { detector, strict: await landmarker(0.65), loose: await landmarker(0.3) };
    })();
    visionPromise.catch(() => { visionPromise = null; });
    return visionPromise;
  }

  const boxOf = (lm) => {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const p of lm) { x0 = Math.min(x0, p[0]); y0 = Math.min(y0, p[1]); x1 = Math.max(x1, p[0]); y1 = Math.max(y1, p[1]); }
    return [r6(x0), r6(y0), r6(x1), r6(y1)];
  };
  function iou(a, b) {
    const w = Math.min(a[2], b[2]) - Math.max(a[0], b[0]), h = Math.min(a[3], b[3]) - Math.max(a[1], b[1]);
    if (w <= 0 || h <= 0) return 0;
    return w * h / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h);
  }
  const inBox = (b, x, y) => x >= b[0] && x <= b[2] && y >= b[1] && y <= b[3];
  const tick = () => new Promise((r) => setTimeout(r, 0));

  /** 把圖的一塊正方形畫到畫布上（超出圖的部分留黑），回傳那塊的像素（ImageData）。
   * 不直接把畫布交給模型：同一個畫布連續重畫後馬上交給 MediaPipe，保險起見先讀成像素，確定模型拿到的是這次畫的內容
   * （查 Safari 誤抓時加的；實測 Safari 送進模型的裁切是對的，誤抓的原因不是這個，見 findAt）。 */
  const scratch = document.createElement("canvas");
  const scratchCtx = () => scratch.getContext("2d", { willReadFrequently: true });
  const pixels = (size) => scratchCtx().getImageData(0, 0, size, size);
  function cropTo(img, x, y, side, size) {
    scratch.width = scratch.height = size;
    const ctx = scratchCtx();
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, size, size);
    const sx0 = Math.max(0, x), sy0 = Math.max(0, y), sx1 = Math.min(img.naturalWidth, x + side), sy1 = Math.min(img.naturalHeight, y + side);
    if (sx1 > sx0 && sy1 > sy0) {
      const k = size / side;
      ctx.drawImage(img, sx0, sy0, sx1 - sx0, sy1 - sy0, (sx0 - x) * k, (sy0 - y) * k, (sx1 - sx0) * k, (sy1 - sy0) * k);
    }
    return pixels(size);
  }

  /** 以 (cx, cy) 為中心、轉 a 弧度切一塊正方形（轉正給模型看），回傳像素 */
  function cropTurned(img, cx, cy, side, size, a) {
    scratch.width = scratch.height = size;
    const ctx = scratchCtx();
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, size, size);
    ctx.save();
    ctx.translate(size / 2, size / 2); ctx.rotate(-a); ctx.scale(size / side, size / side); ctx.translate(-cx, -cy);
    ctx.drawImage(img, 0, 0);
    ctx.restore();
    return pixels(size);
  }

  /** 在 (cx, cy) 附近 side 大小的範圍找特徵點（px）；a 是先把這塊轉幾度再找（歪頭、低頭、躺姿）。回傳等比座標的 478 個點，找不到是 null */
  function landmarksAt(img, landmarker, cx, cy, side, a = 0, maxSize = 512) {
    const x = cx - side / 2, y = cy - side / 2, size = Math.round(clamp(side, 192, maxSize));
    const res = landmarker.detect(a ? cropTurned(img, cx, cy, side, size, a) : cropTo(img, x, y, side, size));
    const cos = Math.cos(a), sin = Math.sin(a);
    let best = null, bestD = Infinity;
    for (const pts of res.faceLandmarks || []) {
      const lm = pts.map((p) => {
        const u = (p.x - 0.5) * side, v = (p.y - 0.5) * side;
        return [(cx + u * cos - v * sin) / img.naturalWidth, (cy + u * sin + v * cos) / img.naturalWidth];
      });
      const b = boxOf(lm), d = Math.hypot((b[0] + b[2]) / 2 * img.naturalWidth - cx, (b[1] + b[3]) / 2 * img.naturalWidth - cy);
      if (d < bestD) { best = lm; bestD = d; }
    }
    return best && bestD < side * 0.35 ? best : null;
  }

  /** 偵測器在點的附近找臉框：各種大小、各種偏移的裁切都看一次，同一張臉被幾個裁切看到算「票數」。
   * 一次只看一個角度 deg。回傳合併後的臉框 [{cx, cy, w, a, score, votes, kp}]（px，a 是弧度），只留點的位置落在框附近的。
   * kp 是偵測器的 6 個關鍵點（右眼、左眼、鼻尖、嘴、兩耳），每個是 [裁切裡的左右位置, x, y]（x、y 是 px）。 */
  function boxesAt(img, vision, px, py, deg) {
    const short = Math.min(img.naturalWidth, img.naturalHeight), hits = [];
    {
      const a = deg * Math.PI / 180, cos = Math.cos(a), sin = Math.sin(a);
      for (const f of [0.06, 0.09, 0.13, 0.18, 0.25, 0.35, 0.5, 0.7]) {
        const side = short * f, size = 192;
        for (const [ox, oy] of [[0, 0], [0, -0.2], [0, 0.2], [-0.2, 0], [0.2, 0], [0, -0.35]]) {
          const cx = px + (ox * cos - oy * sin) * side, cy = py + (ox * sin + oy * cos) * side;
          const crop = a ? cropTurned(img, cx, cy, side, size, a) : cropTo(img, cx - side / 2, cy - side / 2, side, size);
          for (const det of vision.detector.detect(crop).detections || []) {
            const r = det.boundingBox; if (!r) continue;
            const u = (r.originX + r.width / 2) / size - 0.5, v = (r.originY + r.height / 2) / size - 0.5;
            const w = r.width / size * side, h = r.height / size * side;
            // 點的位置換到臉的座標（轉正）：左右放寬 0.4 個臉寬，上面 0.5、下面 0.3 個臉高
            const bx = cx + (u * cos - v * sin) * side, by = cy + (u * sin + v * cos) * side;
            const tu = (px - bx) * cos + (py - by) * sin, tv = -(px - bx) * sin + (py - by) * cos;
            if (Math.abs(tu) > w * 0.9 || tv < -h * 1.0 || tv > h * 0.8) continue;
            const kp = (det.keypoints || []).map((k) => {
              const s = k.x > 1.5 || k.y > 1.5 ? 1 / size : 1, ku = k.x * s - 0.5, kv = k.y * s - 0.5;
              return [ku, cx + (ku * cos - kv * sin) * side, cy + (ku * sin + kv * cos) * side];
            });
            hits.push({ cx: bx, cy: by, w: Math.max(w, h), a, score: (det.categories[0] || {}).score || 0, kp });
          }
        }
      }
    }
    const groups = [];
    for (const h of hits.sort((p, q) => q.score - p.score)) {
      const g = groups.find((g) => Math.hypot(g.cx - h.cx, g.cy - h.cy) < g.w * 0.5 && h.w < g.w * 1.6 && h.w > g.w / 1.6);
      if (g) g.votes++; else groups.push({ ...h, votes: 1 });
    }
    return groups;
  }

  /** 使用者點 (x, y)（等比座標）的地方找臉，回傳等比座標的 478 個特徵點，找不到是 null。
   * 先讓偵測器在點的附近、七個角度（0、±30°、±60°、±90°：歪頭、低頭、躺姿）各種大小和偏移的裁切找臉框，
   * 再對「分數夠高、而且很多裁切都看到」的臉框跑特徵點模型。點在瀏海、額頭、下巴也算。
   * 以前直接用寬鬆的特徵點模型在點的位置找：它一定會輸出一張臉，白花也會被看成臉；
   * 又很挑落點，相簿 1 第 16 張那種小側臉只有點在額頭才抓得到，點臉的正中間反而找不到（Chrome、Safari 都一樣）。 */
  function findAt(img, vision, x, y) {
    const iw = img.naturalWidth, px = x * iw, py = y * iw, groups = [];
    const tried = new Set();
    let first = null;
    // 一個角度一個角度看，找到特徵點就停：正面的臉通常第一個角度（0°）就夠，Safari 上不用把 7 個角度都跑完
    for (const deg of [0, 30, -30, 60, -60, 90, -90]) {
      groups.push(...boxesAt(img, vision, px, py, deg));
      for (const g of sureFaces(groups)) {
        if (tried.has(g)) continue;
        tried.add(g);
        first = first || g;
        // 臉被手臂遮掉一半時，特徵點模型不管怎麼裁都給不出點（試過 4.5 倍、不轉角度、往上偏都一樣），只試這三種
        for (const k of [2.2, 3, 1.6]) {
          // 裁切最多縮成 256px：iOS Safari 上相簿 1 第 16 張用 512px 抓不到、256px 抓得到
          const lm = landmarksAt(img, vision.loose, g.cx, g.cy, g.w * k, g.a, 256);
          if (!lm) continue;
          // 特徵點的臉要和偵測器的臉框對得上（中心差不到 0.6 個臉寬），不然是框到旁邊的東西
          const b = boxOf(lm);
          if (Math.hypot((b[0] + b[2]) / 2 * iw - g.cx, (b[1] + b[3]) / 2 * iw - g.cy) > g.w * 0.6) continue;
          // 兩眼的距離要和偵測器的關鍵點對得上：相簿 4 第 6 張被遮住的臉，特徵點模型轉某些角度會整張臉只套在一隻眼睛上。
          // 不能用臉框大小比：極小臉（相簿 1 第 16 張、相簿 3 第 19 張）的特徵點臉本來就只有臉框的 0.4～0.5 倍
          const ke = eyeGap(g), le = Math.hypot(lm[33][0] - lm[263][0], lm[33][1] - lm[263][1]) * iw;
          if (ke && le < ke * 0.6) continue;
          return lm;
        }
      }
    }
    // 7 個角度都給不出特徵點（相簿 4 第 6 張被手臂遮住下半臉）：用偵測器的關鍵點把平均臉型擺上去，讓修容還是能用
    return first ? fromKeypoints(first, groups, iw, px, py) : null;
  }

  /** 哪些臉框夠確定是臉，最確定的排前面。兩種情況算：
   * 1. 單一角度：分數 ≥ FACE_MIN，而且把握度（分數 × 票數，票數是這個角度 48 個裁切裡有幾個看到同一張臉）≥ FACE_SURE。
   * 2. 跨角度：分數 ≥ FACE_MIN_ALL，而且各角度在同一個位置的最好把握度加起來 ≥ FACE_ALL。
   *    戴面罩的暗臉（相簿 3 第 11 張）每個角度都只有 6～9，單一角度過不了，但 5～6 個角度都看得到它。 */
  function sureFaces(groups) {
    const out = [];
    for (const g of groups) {
      if (g.score < FACE_MIN_ALL) continue;
      const per = new Map();
      for (const h of groups) {
        if (Math.hypot(h.cx - g.cx, h.cy - g.cy) < g.w * 0.5 && h.w < g.w * 1.6 && h.w > g.w / 1.6) per.set(h.a, Math.max(per.get(h.a) || 0, h.score * h.votes));
      }
      let all = 0;
      for (const s of per.values()) all += s;
      if ((g.score >= FACE_MIN && g.score * g.votes >= FACE_SURE) || all >= FACE_ALL) out.push({ g, all });
    }
    return out.sort((p, q) => q.all - p.all).map((o) => o.g);
  }
  /** 手動加臉的門檻。只看偵測器分數不夠：白花最高到 0.71，真的臉最低 0.77，差太少。
   * 實測（Chrome，f8f699c 之後）：
   *   單一角度：真的臉最好的把握度 12.8～31；白花最高 8.5（Chrome 0.71×12），Safari 最高 7.6。
   *   跨角度：戴面罩的臉約 30（6 個角度），相簿 4 第 6 張點眼睛 57；白花最高約 16（4 個角度），燈、手、鐵鍊都在 5 以下。 */
  const FACE_MIN = 0.7, FACE_SURE = 10.5, FACE_MIN_ALL = 0.65, FACE_ALL = 24;

  /** 平均的正面臉（478 點），從測試照片裡 4 張正面的臉平均出來。
   * 座標以兩眼中點為原點、右眼到左眼（畫面上左到右）是 x 軸、兩眼距離 = 200。 */
  const FACE_TEMPLATE = "2,187,-4,133,-2,149,-19,68,-4,114,-4,88,-2,20,-134,1,-2,-38,-2,-66,-4,-160,2,194,3,201,3,206,3,223,3,232,3,244,3,255,3,270,-3,143,-21,142,-200,-77,-81,18,-99,20,-117,20,-142,9,-67,16,-111,-39,-89,-36,-131,-35,-144,-27,-156,23,-64,290,-141,-5,-206,8,-177,8,-96,108,-24,182,-21,200,-47,187,-62,192,-40,200,-55,200,-86,223,-19,133,-22,114,-167,-42,-57,59,-60,123,-62,111,-151,103,-21,89,-125,-64,-150,-57,-185,-109,-43,-46,-70,-26,-100,202,-172,188,-46,134,-32,140,-81,201,-77,202,-159,-69,-61,129,-90,-62,-93,-78,-114,-150,-173,-88,-103,-113,-178,-52,-190,-62,-23,191,-44,194,-58,196,-42,138,-79,202,-70,212,-74,203,-38,131,-51,203,-37,203,-18,205,-24,268,-22,252,-22,241,-21,230,-18,221,-51,214,-54,217,-59,222,-61,228,-81,175,-198,89,-2,147,-61,209,-66,211,-27,147,-55,139,-30,144,-76,69,-108,82,-64,119,-158,-134,-146,-105,-131,-79,-70,241,-49,-72,-57,-112,-65,-158,-132,16,-175,37,-58,11,-160,-17,-45,47,-50,118,-193,50,-163,52,-139,61,-104,58,-78,49,-60,41,-20,25,-189,92,-174,-19,-13,142,-56,79,-207,1,-45,32,-66,119,-151,-4,-51,104,-188,137,-59,5,-37,95,-136,241,-131,259,-201,92,-159,214,-199,-30,-66,308,-10,146,-72,93,-192,11,-115,7,-99,8,-73,215,-182,131,-32,334,-83,303,-104,285,-3,-112,6,339,-85,7,-72,6,-62,5,-186,-24,-74,-10,-90,-18,-106,-20,-121,-17,-131,-13,-207,-42,-125,5,-1,162,-63,166,-46,132,-28,162,-2,-9,-112,266,-89,286,-35,323,-153,229,-64,-1,-33,57,4,328,-60,321,-192,135,-36,218,-40,224,-43,233,-45,243,-50,257,-66,201,-70,199,-73,197,-93,187,-161,144,-32,35,-44,-10,-56,-8,-62,203,-157,189,-26,-8,-58,273,-3,65,-20,48,-3,44,-45,86,3,311,3,289,-29,286,-99,231,-82,133,-80,254,-125,130,-99,152,-137,160,-34,307,-56,95,-111,246,-87,269,-115,206,-174,164,-135,210,-179,176,-111,174,-44,68,-44,127,-55,130,-37,115,-58,-31,-89,-45,-116,-48,-139,-43,-154,-33,-162,2,-206,50,-146,32,-126,38,-102,38,-79,33,-62,28,-50,23,-202,44,-54,133,-33,76,-32,130,-22,139,-32,132,-49,139,-19,141,-16,144,-52,6,-41,12,-35,17,-137,-8,-151,-17,13,67,134,0,17,141,212,-86,82,18,99,19,118,18,143,7,67,15,111,-41,89,-37,132,-37,145,-29,160,18,76,288,142,-6,221,-1,184,2,99,104,27,181,26,199,52,185,69,190,46,198,62,198,96,221,12,133,14,114,171,-47,57,56,58,121,59,109,158,96,13,88,125,-67,152,-60,191,-117,41,-47,70,-27,110,199,204,179,43,133,30,139,91,199,86,199,162,-73,60,127,88,-64,91,-81,110,-155,176,-95,99,-117,182,-57,197,-70,27,191,49,192,66,194,40,136,89,199,78,210,84,200,33,130,59,201,44,202,25,204,31,267,30,251,29,240,27,229,24,221,58,212,62,215,66,221,70,226,86,172,228,79,70,207,74,208,24,146,55,138,27,143,78,65,111,77,64,117,159,-140,145,-111,131,-82,79,239,46,-73,51,-114,57,-161,134,14,182,31,58,12,163,-21,43,46,45,116,204,42,168,46,143,55,106,54,78,47,59,40,17,24,202,83,179,-24,7,142,55,77,230,-9,44,31,66,116,152,-5,47,102,220,128,58,6,31,93,158,235,158,254,222,82,183,206,210,-39,79,306,5,146,74,90,201,4,114,6,100,7,82,212,199,122,45,334,103,301,128,282,85,6,72,6,63,6,194,-30,74,-10,90,-18,106,-20,121,-18,131,-13,224,-52,126,4,65,164,43,131,27,161,131,262,106,283,45,323,183,222,64,-1,29,56,76,320,215,126,43,216,46,223,50,232,52,241,58,256,75,199,78,196,81,194,102,184,174,136,30,34,43,-10,55,-8,71,200,175,181,23,-9,68,271,15,47,43,84,37,285,112,228,85,130,92,251,131,125,105,148,148,153,43,306,54,93,126,242,102,266,128,201,193,155,151,204,204,167,120,169,42,66,38,126,51,128,31,114,58,-32,88,-47,116,-50,139,-46,155,-36,165,-2,224,40,149,28,129,34,103,35,79,31,62,27,49,22,230,34,52,132,28,74,25,129,17,138,26,132,48,137,13,140,12,144,51,6,40,12,33,17,137,-9,153,-19,-100,-7,-80,-7,-100,-25,-120,-7,-100,11,101,-7,121,-8,101,-25,81,-7,102,10";
  let faceTemplate = null;
  /** 偵測器關鍵點的兩眼距離（px）；兩眼擠在一起或分太開（不可靠）是 0 */
  function eyeGap(g) {
    const kp = g.kp;
    if (!kp || kp.length < 2) return 0;
    const d = Math.hypot(kp[1][1] - kp[0][1], kp[1][2] - kp[0][2]);
    return d > g.w * 0.25 && d < g.w * 0.7 ? d : 0;
  }
  /** 用偵測器的關鍵點（兩眼、嘴）把平均臉型擺到臉 first 上，回傳等比座標的 478 點；關鍵點不夠是 null。
   * 不只看 first 一個角度：同一個位置、各角度的臉框（groups 裡和 first 重疊的）用「分數 × 票數」加權平均。
   * 只看一個角度時框會被那個角度的誤差帶偏（相簿 3 第 19 張偏上包到頭髮；相簿 4 第 6 張在 app 裡偏左）。
   * 兩眼決定位置、大小、角度；眼到嘴的距離決定臉的長短（限制在平均的 0.8～1.25 倍）。
   * 最後確保使用者點的位置 (px, py) 在框裡：點的地方一定是臉。 */
  function fromKeypoints(first, groups, iw, px, py) {
    if (!first.kp || first.kp.length < 4) return null;
    if (!faceTemplate) {
      const n = FACE_TEMPLATE.split(",").map((s) => Number(s) / 200);
      faceTemplate = [];
      for (let i = 0; i < n.length; i += 2) faceTemplate.push([n[i], n[i + 1]]);
    }
    const T = faceTemplate, mouthY = (T[13][1] + T[14][1]) / 2;
    const near = groups.filter((h) => h.score >= 0.6 && h.kp && h.kp.length >= 4 &&
      Math.hypot(h.cx - first.cx, h.cy - first.cy) < first.w * 0.6 && h.w < first.w * 1.6 && h.w > first.w / 1.6);
    if (!near.includes(first)) near.push(first);
    // 關鍵點可靠的（兩眼分得開）：兩眼、嘴加權平均
    let W = 0, e1x = 0, e1y = 0, e2x = 0, e2y = 0, kx = 0, ky = 0;
    for (const h of near) {
      if (!eyeGap(h)) continue;
      const k = h.kp, wt = h.score * h.votes, [a, b] = k[0][0] < k[1][0] ? [k[0], k[1]] : [k[1], k[0]];   // 裁切（已轉正）裡左邊那隻眼
      W += wt; e1x += a[1] * wt; e1y += a[2] * wt; e2x += b[1] * wt; e2y += b[2] * wt; kx += k[3][1] * wt; ky += k[3][2] * wt;
    }
    let d, ex, mx, my, sy = 1;
    if (W > 0) {
      e1x /= W; e1y /= W; e2x /= W; e2y /= W; kx /= W; ky /= W;
      d = Math.hypot(e2x - e1x, e2y - e1y);
      ex = [(e2x - e1x) / d, (e2y - e1y) / d];
      mx = (e1x + e2x) / 2; my = (e1y + e2y) / 2;
      sy = clamp(((kx - mx) * -ex[1] + (ky - my) * ex[0]) / d / mouthY, 0.8, 1.25);
    } else {
      // 每個角度的兩眼關鍵點都擠在一起：戴面罩的暗臉（相簿 3 第 11 張）。偵測器把面罩當成臉，框的中心落在面罩上，
      // 真正的眼睛在框中心往上約 0.55 個框寬（實測 0.53）。臉當成正的，眼距取框寬的 0.48 倍
      let cx = 0, cy = 0, w = 0;
      for (const h of near) { const wt = h.score * h.votes; W += wt; cx += h.cx * wt; cy += h.cy * wt; w += h.w * wt; }
      cx /= W; cy /= W; w /= W;
      d = w * 0.48; ex = [1, 0]; mx = cx; my = cy - w * 0.55;
    }
    const ey = [-ex[1], ex[0]];
    const lm = T.map(([u, v]) => [(mx + (u * ex[0] + v * sy * ey[0]) * d) / iw, (my + (u * ex[1] + v * sy * ey[1]) * d) / iw]);
    // 點的位置跑到框外：整張臉平移到點的位置剛好在框邊上（點在瀏海、下巴時只挪最少，不把框拖離臉）
    const [x0, y0, x1, y1] = boxOf(lm), x = px / iw, y = py / iw, m = 0;
    const dx = x < x0 + m ? x - x0 - m : x > x1 - m ? x - x1 + m : 0;
    const dy = y < y0 + m ? y - y0 - m : y > y1 - m ? y - y1 + m : 0;
    return dx || dy ? lm.map(([u, v]) => [u + dx, v + dy]) : lm;
  }

  /** 整張圖找臉。偵測模型的輸入只有 128px，團照裡的臉太小會漏，所以切成大中小三種格子各找一次，再合併。 */
  const AUTO_MIN = 0.6;
  async function detectFaces(img, vision, onProgress, alive) {
    const iw = img.naturalWidth, ih = img.naturalHeight, short = Math.min(iw, ih), tiles = [];
    for (const f of [1, 0.5, 0.25]) {
      const T = Math.round(short * f), step = T / 2;
      const nx = Math.max(1, Math.ceil((iw - T) / step) + 1), ny = Math.max(1, Math.ceil((ih - T) / step) + 1);
      for (let j = 0; j < ny; j++) for (let i = 0; i < nx; i++) tiles.push([Math.round(Math.min(i * step, iw - T)), Math.round(Math.min(j * step, ih - T)), T]);
    }
    const found = [];
    for (let n = 0; n < tiles.length; n++) {
      const [x, y, T] = tiles[n], size = Math.min(T, 256), k = T / size, edge = T * 0.02;
      for (const det of vision.detector.detect(cropTo(img, x, y, T, size)).detections || []) {
        const b = det.boundingBox;
        if (!b) continue;
        const bx = x + b.originX * k, by = y + b.originY * k, bw = b.width * k, bh = b.height * k;
        // 被格子邊緣切到的臉不準（圖本身的邊緣除外），隔壁格會有完整的
        if ((bx - x < edge && x > 0) || (by - y < edge && y > 0) || (x + T - bx - bw < edge && x + T < iw) || (y + T - by - bh < edge && y + T < ih)) continue;
        found.push({ box: [bx, by, bx + bw, by + bh], score: (det.categories[0] || {}).score || 0 });
      }
      if (n % 6 === 5) { onProgress(n + 1, tiles.length); await tick(); if (!alive()) return []; }
    }
    found.sort((a, b) => b.score - a.score);
    const keep = [];
    for (const c of found) {
      const cx = (c.box[0] + c.box[2]) / 2, cy = (c.box[1] + c.box[3]) / 2;
      if (!keep.some((k) => iou(k.box, c.box) > 0.3 || inBox(k.box, cx, cy))) keep.push(c);
    }
    const faces = [];
    for (const c of keep) {
      // 偵測器分數太低的不算：相簿 3 第 11 張牆上的影子 0.52，測試照片裡真的臉最低 0.70
      if (c.score < AUTO_MIN) continue;
      const bw = c.box[2] - c.box[0], cx = (c.box[0] + c.box[2]) / 2, cy = (c.box[1] + c.box[3]) / 2;
      const side = Math.max(bw, c.box[3] - c.box[1]) * 2.4;
      const lm = landmarksAt(img, vision.strict, cx, cy, side);
      if (!lm) continue;
      // 特徵點的臉要和偵測器的臉框對得上：真的臉中心差不到 0.13 個臉寬，對不上的是看錯（實測 0.77）
      const b = boxOf(lm);
      if (Math.hypot((b[0] + b[2]) / 2 * iw - cx, (b[1] + b[3]) / 2 * iw - cy) > bw * 0.4) continue;
      if (!faces.some((f) => iou(boxOf(f), b) > 0.4)) faces.push(lm);
      await tick();
      if (!alive()) return [];
    }
    return faces;
  }

  // ---------- 身體的皮膚 ----------
  // 人像分割模型把畫面分成背景、頭髮、身體皮膚、臉部皮膚、衣服、其他。這裡要「身體皮膚」，再依離誰近分給每張臉的主人。
  let segmenterPromise = null;
  function loadSegmenter(vendor) {
    segmenterPromise = segmenterPromise || (async () => {
      const mp = await import(`${vendor}/vision_bundle.mjs`);
      return mp.ImageSegmenter.createFromOptions(
        { wasmLoaderPath: `${vendor}/vision_wasm_internal.js`, wasmBinaryPath: `${vendor}/vision_wasm_internal.wasm` },
        { baseOptions: { modelAssetPath: `${vendor}/selfie_multiclass_256x256.tflite`, delegate: "CPU" }, runningMode: "IMAGE", outputConfidenceMasks: true, outputCategoryMask: false });
    })();
    segmenterPromise.catch(() => { segmenterPromise = null; });
    return segmenterPromise;
  }

  const SEG = 256, SEG_BODY = 2, SEG_FACE = 3;       // 模型的輸入邊長；身體皮膚、臉部皮膚是第幾類
  const segCanvas = document.createElement("canvas");
  // 膚色的代表色：照亮度排好，取中間偏亮那一段（第 25～95 百分位）的平均。整塊平均會被眼睛、眉毛、嘴唇、鼻孔和陰影拉暗，
  // 白妝的臉尤其明顯，算出來的落差就比實際小，統一拉滿也補不齊。臉和身體用同一段，比的是同一種「受光的皮膚」
  const TONE_LO = 0.25, TONE_HI = 0.95;
  /** hist：每個亮度（0～255）一格 [個數, r 總和, g 總和, b 總和]。回傳代表色 [r, g, b]（0～1） */
  function toneOf(hist) {
    let total = 0;
    for (let b = 0; b < 256; b++) total += hist[b * 4];
    const lo = total * TONE_LO, hi = total * TONE_HI, sum = [0, 0, 0];
    let seen = 0, n = 0;
    for (let b = 0; b < 256 && seen < hi; b++) {
      const count = hist[b * 4];
      if (!count) continue;
      const take = Math.min(seen + count, hi) - Math.max(seen, lo);      // 這一格落在範圍裡的個數
      if (take > 0) { n += take; for (let c = 0; c < 3; c++) sum[c] += hist[b * 4 + 1 + c] * take / count; }
      seen += count;
    }
    return sum.map((v) => (n ? v / n : 0) / 255);
  }
  const addTone = (hist, px, o) => {
    const b = Math.round(px[o] * LUMA[0] + px[o + 1] * LUMA[1] + px[o + 2] * LUMA[2]) * 4;
    hist[b]++; hist[b + 1] += px[o]; hist[b + 2] += px[o + 1]; hist[b + 3] += px[o + 2];
  };
  /** 找出這張臉的主人露出來的身體皮膚，以及它和臉差多少顏色。
   *  回傳 {shape: {box, png}, gains: [r, g, b], tone: [臉的 r, g, b, 身體的 r, g, b]}；找不到皮膚是 null。
   *  gains = 身體要乘多少才會和臉一樣（舊的公式用）；tone 是兩邊的代表色（0～1），新的公式用它分開拉亮度和色調 */
  function analyseBody(img, segmenter, face, faces) {
    const iw = img.naturalWidth, ih = img.naturalHeight, fb = face.box;
    const fw = (fb[2] - fb[0]) * iw, fh = (fb[3] - fb[1]) * iw, cx = (fb[0] + fb[2]) / 2 * iw, top = fb[1] * iw;
    // 這個人大概的範圍：臉的左右各三個臉寬，往下八個臉高
    const x0 = Math.max(0, Math.round(cx - 3.2 * fw)), x1 = Math.min(iw, Math.round(cx + 3.2 * fw));
    const y0 = Math.max(0, Math.round(top - 0.6 * fh)), y1 = Math.min(ih, Math.round(top + 8.5 * fh));
    const rw = x1 - x0, rh = y1 - y0, k = SEG / Math.max(rw, rh), w = Math.max(8, Math.round(rw * k)), h = Math.max(8, Math.round(rh * k));
    segCanvas.width = segCanvas.height = SEG;
    const ctx = segCanvas.getContext("2d", { willReadFrequently: true });
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, SEG, SEG);
    ctx.drawImage(img, x0, y0, rw, rh, 0, 0, w, h);          // 等比縮進去，多的留黑
    const pixels = ctx.getImageData(0, 0, w, h).data;
    const result = segmenter.segment(segCanvas), masks = result.confidenceMasks;
    if (!masks || masks.length <= SEG_FACE) { result.close(); return null; }
    const stride = masks[SEG_BODY].width, skin = Float32Array.from(masks[SEG_BODY].getAsFloat32Array()), faceSkin = Float32Array.from(masks[SEG_FACE].getAsFloat32Array());
    result.close();
    // 每個人的「身體軸線」：臉的中心往下七個臉高。皮膚離誰的軸線近（以臉寬為單位）就先記給誰
    const axes = faces.map((f) => {
      const b = f.box, cy = (b[1] + b[3]) / 2 * iw;
      return { x: (b[0] + b[2]) / 2 * iw, y0: cy, y1: cy + 7 * (b[3] - b[1]) * iw, w: (b[2] - b[0]) * iw };
    });
    const me = faces.indexOf(face), oval = face.lm ? RING.oval.map((i) => [face.lm[i][0] * iw, face.lm[i][1] * iw]) : [];
    const inOval = (X, Y) => {
      let inside = false;
      for (let i = 0, j = oval.length - 1; i < oval.length; j = i++) {
        const a = oval[i], b = oval[j];
        if ((a[1] > Y) !== (b[1] > Y) && X < (b[0] - a[0]) * (Y - a[1]) / (b[1] - a[1]) + a[0]) inside = !inside;
      }
      return inside;
    };
    const owner = new Int16Array(w * h).fill(-1), faceHist = new Float64Array(256 * 4);
    let faceCount = 0;
    for (let py = 0; py < h; py++) for (let px = 0; px < w; px++) {
      const i = py * stride + px, o = (py * w + px) * 4, X = x0 + (px + 0.5) / k, Y = y0 + (py + 0.5) / k, mine = inOval(X, Y);
      if (mine && faceSkin[i] + skin[i] > 0.6) { faceCount++; addTone(faceHist, pixels, o); }
      if (mine || skin[i] < 0.3) continue;       // 自己的臉不算身體：模型有時會把臉的邊緣歸到身體皮膚
      let best = Infinity;
      for (let n = 0; n < axes.length; n++) {
        const a = axes[n], d = Math.hypot(X - a.x, Y < a.y0 ? a.y0 - Y : Y > a.y1 ? Y - a.y1 : 0) / a.w;
        if (d < best) { best = d; owner[py * w + px] = n; }
      }
    }
    // 連在一起的一塊皮膚（一隻手、一條手臂）整塊歸同一個人：看這塊裡多數的點記給誰。不然一隻手會被切成兩半、調成兩種顏色
    const out = document.createElement("canvas");
    out.width = w; out.height = h;
    const octx = out.getContext("2d"), data = octx.createImageData(w, h), bodyHist = new Float64Array(256 * 4), seen = new Uint8Array(w * h), votes = new Int32Array(axes.length);
    for (let i = 3; i < data.data.length; i += 4) data.data[i] = 255;
    let bodyCount = 0;
    for (let start = 0; start < w * h; start++) {
      if (owner[start] < 0 || seen[start]) continue;
      const blob = [start];
      seen[start] = 1; votes.fill(0);
      for (let n = 0; n < blob.length; n++) {
        const q = blob[n], qx = q % w;
        votes[owner[q]]++;
        for (const next of [qx > 0 ? q - 1 : -1, qx < w - 1 ? q + 1 : -1, q - w, q + w]) {
          if (next >= 0 && next < w * h && owner[next] >= 0 && !seen[next]) { seen[next] = 1; blob.push(next); }
        }
      }
      if (votes.indexOf(Math.max(...votes)) !== me) continue;
      for (const q of blob) {
        const conf = skin[Math.floor(q / w) * stride + q % w];
        // 遮罩的濃淡：模型有六成五把握是皮膚的就整個調，0.3～0.65 之間（邊緣）漸弱。直接拿把握度當濃淡的話，
        // 手臂、肩膀大半只調到七八成，拉滿也和臉差一截
        data.data[q * 4] = data.data[q * 4 + 1] = data.data[q * 4 + 2] = Math.round(clamp((conf - 0.3) / 0.35, 0, 1) * 255);
        if (conf > 0.6) { bodyCount++; addTone(bodyHist, pixels, q * 4); }
      }
    }
    if (bodyCount < 12 || faceCount < 12) return null;
    octx.putImageData(data, 0, 0);
    const png = out.toDataURL("image/png").split(",")[1];
    maskImages.set(png, { src: out, ready: true });
    const faceTone = toneOf(faceHist), skinTone = toneOf(bodyHist);
    return {
      shape: { box: [r5(x0 / iw), r5(y0 / iw), r5(x1 / iw), r5(y1 / iw)], png },
      gains: [0, 1, 2].map((c) => r5(clamp(faceTone[c] / Math.max(1 / 255, skinTone[c]), 0.6, 1.5))),
      tone: [...faceTone, ...skinTone].map(r5),
    };
  }

  // ---------- 脖子 ----------
  // 兩種找法，結果都是「脖子邊上的幾個點 + 各自往裡的方向 + 那個點能推的範圍」：{edges: [[x, y, nx, ny, reach], …], how}
  // 一、看皮膚（neckFromSkin）：人像分割模型會把脖子標成「身體皮膚」，貼著臉的那一塊就是，位置和輪廓都是實際的。
  //    脖子的走向（哪兩邊算「兩側」）另外用骨架定：頭的中心到兩肩中點。光看皮膚分不出來，
  //    側身時臉貼在脖子的一側、衣領貼在另一側，兩個都不是上下端。
  // 二、看骨架（neckFromPose）：脖子被衣領、圍巾蓋住時沒有皮膚可看，用肩膀的位置推：下顎到兩肩中點是中線，兩側的邊再從照片上找顏色突然變的地方。

  /** 用分割找這張臉底下露出來的脖子。skeleton 是 skeletonOf() 的結果（沒有就從皮膚猜走向）。沒露出來回傳 null */
  function neckFromSkin(img, segmenter, face, skeleton) {
    const iw = img.naturalWidth, ih = img.naturalHeight, fb = face.box;
    const size = Math.max(fb[2] - fb[0], fb[3] - fb[1]) * iw, cx = (fb[0] + fb[2]) / 2 * iw;
    // 只看頭和脖子附近，脖子在遮罩上才夠大
    const x0 = Math.max(0, Math.round(cx - 1.9 * size)), x1 = Math.min(iw, Math.round(cx + 1.9 * size));
    const y0 = Math.max(0, Math.round(fb[1] * iw - 0.6 * size)), y1 = Math.min(ih, Math.round(fb[3] * iw + 1.7 * size));
    const rw = x1 - x0, rh = y1 - y0, k = SEG / Math.max(rw, rh), w = Math.max(8, Math.round(rw * k)), h = Math.max(8, Math.round(rh * k));
    segCanvas.width = segCanvas.height = SEG;
    const ctx = segCanvas.getContext("2d", { willReadFrequently: true });
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, SEG, SEG);
    ctx.drawImage(img, x0, y0, rw, rh, 0, 0, w, h);
    const result = segmenter.segment(segCanvas), masks = result.confidenceMasks;
    if (!masks || masks.length <= SEG_FACE) { result.close(); return null; }
    const stride = masks[SEG_BODY].width, bodyConf = Float32Array.from(masks[SEG_BODY].getAsFloat32Array()), faceConf = Float32Array.from(masks[SEG_FACE].getAsFloat32Array());
    result.close();
    const n = w * h, isBody = new Uint8Array(n), isFace = new Uint8Array(n);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const i = y * stride + x;
      isBody[y * w + x] = bodyConf[i] > 0.5 ? 1 : 0; isFace[y * w + x] = faceConf[i] > 0.5 ? 1 : 0;
    }
    const around = (q) => { const x = q % w; return [x > 0 ? q - 1 : -1, x < w - 1 ? q + 1 : -1, q - w, q + w].filter((v) => v >= 0 && v < n); };
    // 這張臉的臉部皮膚：這一塊裡可能有別人的臉，取和這張臉的框重疊最多的那一片
    const toMask = (v, origin) => (v * iw - origin) * k;
    const bx0 = toMask(fb[0], x0), bx1 = toMask(fb[2], x0), by0 = toMask(fb[1], y0), by1 = toMask(fb[3], y0);
    const label = new Int32Array(n);
    let mine = 0, mineHits = 0, mineArea = 0, labels = 0;
    for (let start = 0; start < n; start++) {
      if (!isFace[start] || label[start]) continue;
      const blob = [start];
      label[start] = ++labels;
      let hits = 0;
      for (let m = 0; m < blob.length; m++) {
        const q = blob[m], x = q % w, y = Math.floor(q / w);
        if (x >= bx0 && x <= bx1 && y >= by0 && y <= by1) hits++;
        for (const next of around(q)) if (isFace[next] && !label[next]) { label[next] = labels; blob.push(next); }
      }
      if (hits > mineHits) { mine = labels; mineHits = hits; mineArea = blob.length; }
    }
    if (!mine) return null;
    // 脖子 = 貼著這張臉的身體皮膚。從貼著的地方沿著皮膚往外走，最遠走 0.7 個臉的大小：領口開的時候胸口也是皮膚，不能一路算下去
    const faceSize = Math.sqrt(mineArea), limit = 0.7 * faceSize, depth = new Float32Array(n).fill(-1), neckPx = [];
    for (let q = 0; q < n; q++) {
      if (isBody[q] && around(q).some((v) => label[v] === mine)) { depth[q] = 0; neckPx.push(q); }
    }
    for (let m = 0; m < neckPx.length; m++) {
      const q = neckPx[m];
      if (depth[q] >= limit) continue;
      for (const next of around(q)) if (isBody[next] && depth[next] < 0) { depth[next] = depth[q] + 1; neckPx.push(next); }
    }
    const deepest = neckPx.reduce((a, q) => Math.max(a, depth[q]), 0);
    if (neckPx.length < 20 || deepest < 0.12 * faceSize) return null;         // 只露出一條縫：沒有脖子可以調
    // 脖子的走向：有骨架就用頭的中心 → 兩肩中點。沒有的話從皮膚猜：貼著臉的那一端 → 離臉最遠的那一端（正面的照片這樣是對的）
    const centroid = (keep) => {
      let sx = 0, sy = 0, count = 0;
      for (const q of neckPx) if (keep(q)) { sx += q % w; sy += Math.floor(q / w); count++; }
      return [sx / count, sy / count];
    };
    let along = skeleton ? unit(sub(mid(skeleton.shoulders[0], skeleton.shoulders[1]), skeleton.head)) : null;
    if (!along) {
      const start = centroid((q) => depth[q] <= 0.25 * deepest), end = centroid((q) => depth[q] >= 0.6 * deepest);
      if (dist(start, end) < 2) return null;
      along = unit(sub(end, start));
    }
    const across = [along[1], -along[0]];
    // 耳朵、下顎兩側也常被標成身體皮膚，而且一樣貼著臉。只留沿著走向已經過了臉下緣的那一段：
    // 臉部皮膚從頭頂往下排，七成之後的位置才算脖子
    const position = (q) => (q % w) * along[0] + Math.floor(q / w) * along[1], facePositions = [];
    for (let q = 0; q < n; q++) if (label[q] === mine) facePositions.push(position(q));
    facePositions.sort((a, b) => a - b);
    const below = facePositions[Math.floor(facePositions.length * 0.7)];
    for (let m = neckPx.length - 1; m >= 0; m--) if (position(neckPx[m]) < below) neckPx.splice(m, 1);
    if (neckPx.length < 12) return null;
    const near = centroid(() => true);
    // 沿這個方向切成幾段，每段量兩側的邊。邊的外面如果是臉（下顎那一側），那不是脖子的輪廓，不推
    const spots = neckPx.map((q) => { const d = [q % w - near[0], Math.floor(q / w) - near[1]]; return [dot(d, along), dot(d, across)]; });
    const tMin = Math.min(...spots.map((v) => v[0])), tMax = Math.max(...spots.map((v) => v[0]));
    const sAll = spots.map((v) => v[1]).sort((a, b) => a - b), width = sAll[Math.floor(sAll.length * 0.95)] - sAll[Math.floor(sAll.length * 0.05)];
    const bins = clamp(Math.round((tMax - tMin) / Math.max(1, 0.45 * width)), 2, 4), edges = [];
    for (let b = 0; b < bins; b++) {
      const t0 = tMin + (tMax - tMin) * b / bins, t1 = tMin + (tMax - tMin) * (b + 1) / bins, inBin = spots.filter((v) => v[0] >= t0 && v[0] <= t1);
      if (inBin.length < 4) continue;
      const sMin = Math.min(...inBin.map((v) => v[1])), sMax = Math.max(...inBin.map((v) => v[1])), half = (sMax - sMin) / 2, t = (t0 + t1) / 2;
      if (half < 1) continue;
      for (const [side, edge] of [[-1, sMin], [1, sMax]]) {
        const at = (sv) => [near[0] + along[0] * t + across[0] * sv, near[1] + along[1] * t + across[1] * sv];
        const outside = at(edge + side * 2.5), ox = Math.round(outside[0]), oy = Math.round(outside[1]);
        if (ox >= 0 && oy >= 0 && ox < w && oy < h && label[oy * w + ox] === mine) continue;
        const spot = at(edge);
        // 推的範圍：半個脖子寬，但不能碰到臉（下巴高度的脖子兩側緊貼著下顎，範圍太大會連下顎一起收）
        let reach = 0.85 * half;
        const span = Math.ceil(reach), sx = Math.round(spot[0]), sy = Math.round(spot[1]);
        for (let yy = Math.max(0, sy - span); yy <= Math.min(h - 1, sy + span); yy++) for (let xx = Math.max(0, sx - span); xx <= Math.min(w - 1, sx + span); xx++) {
          if (label[yy * w + xx] === mine) reach = Math.min(reach, 0.9 * Math.hypot(xx - spot[0], yy - spot[1]));
        }
        if (reach < 1.5) continue;
        edges.push([r5((x0 + (spot[0] + 0.5) / k) / iw), r5((y0 + (spot[1] + 0.5) / k) / iw), r5(-side * across[0]), r5(-side * across[1]), r5(reach / k / iw)]);
      }
    }
    return edges.length ? { edges, how: "skin" } : null;
  }

  let posePromise = null;
  function loadPose(vendor) {
    posePromise = posePromise || (async () => {
      const mp = await import(`${vendor}/vision_bundle.mjs`);
      return mp.PoseLandmarker.createFromOptions(
        { wasmLoaderPath: `${vendor}/vision_wasm_internal.js`, wasmBinaryPath: `${vendor}/vision_wasm_internal.wasm` },
        { baseOptions: { modelAssetPath: `${vendor}/pose_landmarker_full.task`, delegate: "CPU" }, runningMode: "IMAGE", numPoses: 4,
          minPoseDetectionConfidence: 0.4, minPosePresenceConfidence: 0.4 });
    })();
    posePromise.catch(() => { posePromise = null; });
    return posePromise;
  }

  const POSE_NOSE = 0, POSE_SHOULDERS = [11, 12];
  const poseCanvas = document.createElement("canvas");
  const POSE_EARS = [7, 8];
  /** 這張臉的主人的骨架：兩肩、頭的中心（像素）。找不到肩膀回傳 null */
  function skeletonOf(img, pose, face) {
    const iw = img.naturalWidth, ih = img.naturalHeight, fb = face.box;
    const fw = (fb[2] - fb[0]) * iw, fh = (fb[3] - fb[1]) * iw, cx = (fb[0] + fb[2]) / 2 * iw, cy = (fb[1] + fb[3]) / 2 * iw;
    // 骨架要看得到上半身才抓得準：臉的左右各兩個半臉寬，往下五個半臉高
    const x0 = Math.max(0, Math.round(cx - 2.6 * fw)), x1 = Math.min(iw, Math.round(cx + 2.6 * fw));
    const y0 = Math.max(0, Math.round(fb[1] * iw - 0.8 * fh)), y1 = Math.min(ih, Math.round(fb[1] * iw + 5.5 * fh));
    const rw = x1 - x0, rh = y1 - y0, k = Math.min(1, 512 / Math.max(rw, rh));
    poseCanvas.width = Math.max(8, Math.round(rw * k)); poseCanvas.height = Math.max(8, Math.round(rh * k));
    poseCanvas.getContext("2d").drawImage(img, x0, y0, rw, rh, 0, 0, poseCanvas.width, poseCanvas.height);
    // 這一塊裡可能有好幾個人：鼻子離這張臉最近的那一個才是
    let body = null, best = fw * 0.6;
    for (const points of pose.detect(poseCanvas).landmarks || []) {
      const nose = points[POSE_NOSE], d = Math.hypot(x0 + nose.x * rw - cx, y0 + nose.y * rh - cy);
      if (d < best) { best = d; body = points; }
    }
    if (!body || POSE_SHOULDERS.some((i) => (body[i].visibility ?? 1) < 0.4)) return null;
    const px = (i) => [x0 + body[i].x * rw, y0 + body[i].y * rh];
    const seesEars = POSE_EARS.every((i) => (body[i].visibility ?? 1) >= 0.4);
    return { shoulders: POSE_SHOULDERS.map(px), head: seesEars ? mid(px(POSE_EARS[0]), px(POSE_EARS[1])) : [cx, cy] };
  }

  /** 這張臉的主人的全身骨架：33 個關節 [x, y, 看得到的程度]（等比座標）。找不到回傳 null。
   *  先看大範圍（全身）；團照裡人太多、這個人沒被挑到時，再只看上半身試一次（那樣腿就調不了）。 */
  function bodyOf(img, pose, face) {
    const iw = img.naturalWidth, ih = img.naturalHeight, fb = face.box;
    const size = Math.max(fb[2] - fb[0], fb[3] - fb[1]) * iw, cx = (fb[0] + fb[2]) / 2 * iw, cy = (fb[1] + fb[3]) / 2 * iw;
    for (const [side, up, down] of [[4.5, 2.5, 11], [2.6, 0.8, 5.5]]) {
      const x0 = Math.max(0, Math.round(cx - side * size)), x1 = Math.min(iw, Math.round(cx + side * size));
      const y0 = Math.max(0, Math.round(fb[1] * iw - up * size)), y1 = Math.min(ih, Math.round(fb[1] * iw + down * size));
      const rw = x1 - x0, rh = y1 - y0, k = Math.min(1, 640 / Math.max(rw, rh));
      poseCanvas.width = Math.max(8, Math.round(rw * k)); poseCanvas.height = Math.max(8, Math.round(rh * k));
      poseCanvas.getContext("2d").drawImage(img, x0, y0, rw, rh, 0, 0, poseCanvas.width, poseCanvas.height);
      let body = null, best = size * 0.8;
      for (const points of pose.detect(poseCanvas).landmarks || []) {
        const nose = points[POSE_NOSE], d = Math.hypot(x0 + nose.x * rw - cx, y0 + nose.y * rh - cy);
        if (d < best) { best = d; body = points; }
      }
      if (!body || POSE_SHOULDERS.some((i) => (body[i].visibility ?? 1) < 0.5)) continue;
      // 畫面外的關節模型也會給一個位置，但那是猜的：當作看不到
      return body.map((q) => {
        const x = x0 + q.x * rw, y = y0 + q.y * rh, inside = x >= -0.02 * iw && x <= 1.02 * iw && y >= -0.02 * ih && y <= 1.02 * ih;
        return [r5(x / iw), r5(y / iw), inside ? q.visibility ?? 1 : Math.min(q.visibility ?? 1, 0.3)];
      });
    }
    return null;
  }

  /** 脖子沒露出來時用骨架推。source 是預覽圖的畫布 */
  function neckFromPose(img, skeleton, source, face) {
    const iw = img.naturalWidth, ih = img.naturalHeight, fb = face.box;
    const fw = (fb[2] - fb[0]) * iw, fh = (fb[3] - fb[1]) * iw;
    const chin = [face.lm[152][0] * iw, face.lm[152][1] * iw];
    const middle = mid(skeleton.shoulders[0], skeleton.shoulders[1]);
    // 脖子的中線：從兩邊下顎角的中點（頭的正下方）到兩肩的中點。不能從下巴尖出發：頭一轉，下巴尖就不在脖子的正上方了
    const jaw = mid([face.lm[58][0] * iw, face.lm[58][1] * iw], [face.lm[288][0] * iw, face.lm[288][1] * iw]);
    const along = unit(sub(middle, jaw)), total = dist(jaw, middle);
    const start = Math.max(dot(sub(chin, jaw), along), 0) + 0.04 * fh;       // 沿中線走到下巴的高度：脖子從那裡開始露出來
    if (total - start < 0.15 * fh) return null;                // 肩膀幾乎貼著下巴（低頭、聳肩）：沒有脖子可以調
    const length = (total - start) * 0.85;
    const top = [jaw[0] + along[0] * start, jaw[1] + along[1] * start], base = [top[0] + along[0] * length, top[1] + along[1] * length];
    let across = [along[1], -along[0]];
    if (across[0] < 0) across = [-across[0], -across[1]];
    // 兩側的邊：在脖子的幾個高度，從中線往外一個像素一個像素走。和剛走過的地方比突然變很多（碰到頭髮、衣領、背景），
    // 或和中線的膚色已經差很遠，就是邊。光影造成的漸層是慢慢變的，不會被當成邊
    const reach = Math.ceil(0.75 * fw) + 4, ox = Math.max(0, Math.floor(Math.min(top[0], base[0]) - reach)), oy = Math.max(0, Math.floor(Math.min(top[1], base[1]) - reach));
    const ow = Math.min(iw, Math.ceil(Math.max(top[0], base[0]) + reach)) - ox, oh = Math.min(ih, Math.ceil(Math.max(top[1], base[1]) + reach)) - oy;
    const pixels = source.getContext("2d", { willReadFrequently: true }).getImageData(ox, oy, ow, oh).data;
    const colorAt = (x, y) => {
      const px = Math.round(x) - ox, py = Math.round(y) - oy;
      if (px < 0 || py < 0 || px >= ow || py >= oh) return null;
      const i = (py * ow + px) * 4;
      return [pixels[i], pixels[i + 1], pixels[i + 2]];
    };
    const gap = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
    const edge = (c, side) => {
      const center = colorAt(c[0], c[1]);
      if (!center) return null;
      let recent = center, strikes = 0;
      for (let step = Math.round(0.12 * fw); step <= 0.7 * fw; step++) {
        const here = colorAt(c[0] + across[0] * side * step, c[1] + across[1] * side * step);
        if (!here) return null;
        if (gap(here, recent) > 30 || gap(here, center) > 90) { if (++strikes >= 3) return step - 2; continue; }
        strikes = 0;
        recent = recent.map((v, i) => v * 0.75 + here[i] * 0.25);
      }
      return null;
    };
    const found = [[], []];
    for (const t of [0.25, 0.4, 0.55, 0.7, 0.85]) {
      const c = [top[0] + along[0] * length * t, top[1] + along[1] * length * t];
      [-1, 1].forEach((side, n) => { const e = edge(c, side); if (e !== null) found[n].push(e); });
    }
    // 每一側取各高度的中位數；量不到三個、或離譜（比臉還寬、細得不像脖子）就不算
    const measured = found.map((list) => {
      if (list.length < 3) return null;
      const m = list.sort((a, b) => a - b)[Math.floor(list.length / 2)];
      return m >= 0.2 * fw && m <= 0.65 * fw ? m : null;
    });
    const fallback = measured[0] ?? measured[1] ?? 0.36 * fw;      // 一側量不到用另一側的；兩側都沒有用臉寬估
    const half = measured.map((m) => m ?? fallback), mean = (half[0] + half[1]) / 2;
    const rows = clamp(Math.round(length / (0.63 * mean)), 2, 4), edges = [];
    for (let i = 0; i < rows; i++) {
      const c = [top[0] + along[0] * length * (i + 0.5) / rows, top[1] + along[1] * length * (i + 0.5) / rows];
      [-1, 1].forEach((side, n) => edges.push([r5((c[0] + across[0] * side * half[n]) / iw), r5((c[1] + across[1] * side * half[n]) / iw),
        r5(-side * across[0]), r5(-side * across[1]), r5(0.85 * mean / iw)]));
    }
    return { edges, how: "pose" };
  }

  // ---------- 給 app 用的引擎（沒有畫面）----------
  // Culldrop 的 iOS app 在一個看不見的網頁裡載入這個檔，用同一組模型、同一段程式看懂照片（臉、骨架、脖子、身體皮膚），
  // 所以在手機上調和在返圖頁調，抓到的位置一模一樣。這裡只回傳資料，不碰畫面；滑桿 → 元件的公式 app 有自己的一份。
  // 每個函式的前三個參數都是 (分享碼, 照片 id, 模型的位置)；臉用 {box, lm} 表示，和編輯器裡的一樣。
  const engine = (() => {
    let photo = null;       // 一次只看一張：{key, id, img, source}
    async function load(key, id) {
      if (photo && photo.key === key && photo.id === id) return photo;
      const img = new Image();
      img.src = id.startsWith("data:") ? id : `/media/${key}/p/${id}`;          // 和編輯器一樣：永遠看原圖；app 手機上還沒上傳的照片直接給圖（data:）
      await img.decode();
      const source = document.createElement("canvas");
      source.width = img.naturalWidth; source.height = img.naturalHeight;
      source.getContext("2d", { willReadFrequently: true }).drawImage(img, 0, 0);
      photo = { key, id, img, source };
      return photo;
    }
    const points = (lm) => lm.map((p) => [r6(p[0]), r6(p[1])]);
    return {
      /** 整張圖找臉：{w, h, faces: [478 個點…]} */
      async faces(key, id, vendor) {
        const { img } = await load(key, id), vision = await loadVision(vendor);
        const found = await detectFaces(img, vision, () => {}, () => true);
        return { w: img.naturalWidth, h: img.naturalHeight, faces: found.map(points) };
      },
      /** 使用者點的位置 (x, y) 有沒有臉（手動加臉）：478 個點，沒有是 null */
      async faceAt(key, id, vendor, x, y) {
        const { img } = await load(key, id), vision = await loadVision(vendor);
        const lm = findAt(img, vision, x, y);
        return lm ? points(lm) : null;
      },
      /** 幫只知道位置的臉（別人手動加的）補找特徵點 */
      async locate(key, id, vendor, box) {
        const { img } = await load(key, id), vision = await loadVision(vendor), iw = img.naturalWidth;
        const lm = landmarksAt(img, vision.loose, (box[0] + box[2]) / 2 * iw, (box[1] + box[3]) / 2 * iw, Math.max(box[2] - box[0], box[3] - box[1]) * iw * 2.2);
        return lm && iou(boxOf(lm), box) > 0.3 ? points(lm) : null;
      },
      /** 這張臉的主人的全身骨架：33 個關節 [x, y, 看得到的程度]，找不到是 null */
      async pose(key, id, vendor, face) {
        const { img } = await load(key, id);
        return bodyOf(img, await loadPose(vendor), face);
      },
      /** 脖子：{edges, how}（how 是 "skin" 或 "pose"），找不到是 null */
      async neck(key, id, vendor, face) {
        const { img, source } = await load(key, id), segmenter = await loadSegmenter(vendor), pose = await loadPose(vendor);
        const skeleton = skeletonOf(img, pose, face);
        return neckFromSkin(img, segmenter, face, skeleton) || (skeleton && neckFromPose(img, skeleton, source, face)) || null;
      },
      /** 這張臉兩隻眼睛的虹膜看不看得到（瞳色的自動判斷）：{A, B, detail}，A / B 是 true / false。lm 是 478 個點 */
      async eyes(key, id, vendor, lm) {
        const { source } = await load(key, id);
        return eyesVisible(source, lm);
      },
      /** 第 index 張臉的主人露出來的身體皮膚：{shape: {box, png}, gains, tone}，沒有是 null。faces 是照片上所有的臉（皮膚要分給離得近的人） */
      async skin(key, id, vendor, faces, index) {
        const { img } = await load(key, id);
        return analyseBody(img, await loadSegmenter(vendor), faces[index], faces);
      },
    };
  })();

  // ---------- 介面 ----------
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(10)), (b) => "0123456789abcdefghijklmnopqrstuvwxyz"[b % 36]).join("");
  const sameParams = (a, b) => SLIDERS.every(([k]) => ((a || {})[k] || 0) === ((b || {})[k] || 0));
  const signed = (v) => (v > 0 ? `+${v}` : `${v}`);
  /** 滑桿的軌道：圓鈕左邊那一段亮起來（style.css 用 --p 畫） */
  const fill = (input) => input.style.setProperty("--p", `${(input.value - input.min) / (input.max - input.min) * 100}%`);
  function timeAgo(at) {
    const sec = Date.now() / 1000 - at;
    if (sec < 60) return t("剛剛");
    if (sec < 3600) return t("{n} 分鐘前", { n: Math.floor(sec / 60) });
    if (sec < 86400) return t("{n} 小時前", { n: Math.floor(sec / 3600) });
    return new Date(at * 1000).toLocaleString(document.documentElement.lang, { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  let current = null;     // 一次只開一個

  /** onChange(commit)：這張照片現在用的那一筆換了（null 是原圖）。onSaveFailed({ conflict })：存檔或還原送出後人就離開了，結果沒存成功。
      兩個都可能在面板關掉之後才叫 */
  function open({ key, photo, vendor, onChange, onSaveFailed }) {
    if (current) return;
    const api = `/api/share/${key}/retouch/${photo.id}`;
    const S = {
      alive: true, img: null, asp: 1, renderer: null, view: { s: 1, x: 0, y: 0 }, fitScale: 1,
      faces: [],            // {id, lm, box, params, prims, bprims, shapes, layers, saved, by}；saved 是伺服器上的那一份（沒修過是 null）。bprims 是身體的元件（存檔時叫 body）
      source: null, painted: new Map(),      // 預覽圖的畫布（原圖的像素）；每張臉調色算好的結果
      sel: null, adding: false, finding: false, miss: false, original: false, busy: false, vision: null,
      pending: 0,           // 還在分析身體皮膚的臉有幾張（算完才能存）
      undo: [], redo: [],   // 上一步、下一步
      tab: 1, showLog: false,      // 面板現在在哪個分頁（0 是一鍵美顏）；是不是在看紀錄
      head: null, parent: null, commits: [], preview: null, logOpen: null,     // logOpen：紀錄裡點開的是哪一筆
      boxes: {},            // 紀錄裡出現過的臉 → 位置
      sending: null,        // 存檔或還原送出去、還沒回來時：每張臉送出當時的數值。和它不同的才是「存檔途中又改的」
      leaving: null,        // 正在存的時候按了返回：問要不要離開的那個框
    };
    current = S;

    // DOM。頂列是整張照片的動作（上一步、對比、紀錄、儲存）；面板是選到的那張臉：上面選臉，中間分頁，下面是那一頁的滑桿。
    // 桌面的面板在右邊，名字和儲存固定在面板底；手機的面板在下半，儲存在頂列，第一次存才問名字
    const root = el("div", "rt");
    const top = el("header", "rt-top");
    const back = el("button", "rt-btn", t("‹ 返回"));
    const title = el("span", "rt-title", photo.name);
    /** 頂列的按鈕：手機只顯示符號，桌面多顯示字 */
    const iconButton = (glyph, label, cls = "") => {
      const b = el("button", `rt-btn ${cls}`);
      b.append(el("span", "rt-glyph", glyph), el("span", "rt-wide", label));
      b.setAttribute("aria-label", label);
      return b;
    };
    const undoBtn = iconButton("↶", t("上一步")), redoBtn = iconButton("↷", t("下一步"));
    const compare = el("button", "rt-btn");
    compare.append(el("span", "rt-wide", t("按住看原圖")), el("span", "rt-narrow", t("對比")));
    const logBtn = el("button", "rt-btn rt-wide", t("紀錄"));
    const moreBtn = el("button", "rt-btn", "⋯");
    moreBtn.setAttribute("aria-label", t("更多"));
    const saveTop = el("button", "rt-btn rt-primary rt-narrow", t("儲存"));
    top.append(back, title, undoBtn, redoBtn, compare, logBtn, moreBtn, saveTop);
    // ⋯ 選單：偶爾才用的動作收在這裡
    const menu = el("div", "rt-menu"); menu.hidden = true;
    const menuItem = (label) => { const b = el("button", "", label); menu.append(b); return b; };
    const copyBtn = menuItem(t("複製數值")), pasteBtn = menuItem(t("貼上數值")), allBtn = menuItem(t("套用到全部的臉"));
    const reset = menuItem(t("還原到上次存檔")), zeroBtn = menuItem(t("全部歸零")), logItem = menuItem(t("紀錄"));
    logItem.className = "rt-narrow";          // 桌面的頂列已經有「紀錄」了
    const body = el("div", "rt-body");
    const stage = el("div", "rt-stage");
    const canvas = el("canvas");
    const overlay = el("div", "rt-faces");
    const banner = el("div", "rt-banner"); banner.hidden = true;
    const status = el("div", "rt-status");          // 浮在照片下緣的一行字：找臉的進度、已儲存…
    const fitBtn = el("button", "rt-btn rt-fit", t("看全圖"));
    stage.append(canvas, overlay, banner, status, fitBtn);
    const panel = el("aside", "rt-panel");
    const faceBar = el("div", "rt-facebar");
    const tabBar = el("div", "rt-tabs");
    const hint = el("p", "rt-hint");
    const pane = el("div", "rt-pane");
    const presetBar = el("div", "rt-presets");
    const strengthRow = el("div", "rt-slider"), strengthVal = el("span", "rt-slider-val", "100%");
    const strengthIn = el("input"); strengthIn.type = "range"; strengthIn.min = 0; strengthIn.max = 150; strengthIn.step = 5; strengthIn.value = 100;
    strengthRow.append(el("span", "rt-slider-name", t("強度")), strengthIn, strengthVal);
    const lookBox = el("div", "rt-group");
    lookBox.append(presetBar, strengthRow, el("p", "rt-hint", t("選一個預設，再用強度加減。之後每一項還是可以到各分頁單獨調。")));
    const log = el("div", "rt-pane rt-log"); log.hidden = true;
    const foot = el("div", "rt-foot");
    const nameIn = el("input"); nameIn.maxLength = 24; nameIn.placeholder = t("你的名字");
    const msgIn = el("input"); msgIn.maxLength = 120; msgIn.placeholder = t("這次改了什麼（可不填）");
    try { nameIn.value = localStorage.getItem(NAME_KEY) || ""; } catch {}
    const saveFoot = el("button", "rt-btn rt-primary", t("儲存"));
    foot.append(msgIn, nameIn, saveFoot);
    panel.append(faceBar, tabBar, hint, pane, log, foot);
    body.append(stage, panel);
    const dialog = el("div", "rt-dialog"); dialog.hidden = true;
    root.append(top, menu, body, dialog);
    document.body.append(root);
    document.body.classList.add("rt-open");

    // 分頁：第一頁是一鍵美顏，其餘一組滑桿一頁
    const sliderEls = {}, tabs = [];
    const addTab = (label, box, items) => {
      const button = el("button"), count = el("em"), index = tabs.length;
      button.append(el("span", "", t(label)), count);
      button.onclick = () => {
        const was = S.tab;
        S.tab = index; S.showLog = false;
        button.scrollIntoView({ inline: "nearest", block: "nearest" });      // 分頁多、字長的語言一列放不下，會左右捲
        if ((was === SHAPE_TAB) !== (index === SHAPE_TAB)) showTab();      // 進出身體那一頁才換視野，其他分頁之間不動使用者自己拉的位置
        refresh();
      };
      tabBar.append(button);
      pane.append(box);
      tabs.push({ button, count, box, items });
    };
    addTab("一鍵", lookBox, []);
    for (const [group, items] of GROUPS) {
      const box = el("div", "rt-group");
      for (const [k, label, min, kind] of items) {
        if (kind === "eye") {
          // 三段開關：自動（看得到虹膜才上色）／上色／不上色。右上角顯示自動判斷的結果
          const row = el("div", "rt-slider rt-eye"), name = el("span", "rt-slider-name", t(label)), val = el("span", "rt-slider-val", "");
          const seg = el("div", "rt-seg"), buttons = [];
          for (const [v, text] of [[0, "自動"], [100, "上色"], [-100, "不上色"]]) {
            const b = el("button", "rt-seg-btn", t(text));
            b.onclick = () => setParam(k, v);
            seg.append(b); buttons.push([v, b]);
          }
          seg.setAttribute("role", "group"); seg.setAttribute("aria-label", t(label));
          row.append(name, val, seg);
          box.append(row);
          sliderEls[k] = { eye: true, buttons, val };
          continue;
        }
        // 瞳色色相畫色相環（rt-hue）；其他調顏色的滑桿畫往左右會變成的顏色（rt-color）
        const row = el("div", k === "irisHue" ? "rt-slider rt-hue" : COLOR_TRACKS[k] ? "rt-slider rt-color" : "rt-slider");
        if (COLOR_TRACKS[k]) row.style.setProperty("--track", COLOR_TRACKS[k]);
        const name = el("span", "rt-slider-name", t(label)), val = el("span", "rt-slider-val", "0"), zero = el("button", "rt-zero", "↺");
        const input = el("input"); input.type = "range"; input.min = min; input.max = 100; input.step = 1; input.value = 0;
        input.setAttribute("aria-label", t(label));
        input.addEventListener("input", () => setParam(k, Number(input.value), true));
        input.addEventListener("change", () => { dragging = null; });
        zero.setAttribute("aria-label", t("歸零"));
        zero.onclick = () => setParam(k, 0);
        row.append(name, input, val, zero);
        box.append(row);
        sliderEls[k] = { input, val, zero };
      }
      addTab(group, box, items);
    }
    moreBtn.onclick = () => { menu.hidden = !menu.hidden; };
    menu.addEventListener("click", () => { menu.hidden = true; });
    root.addEventListener("pointerdown", (e) => { if (!menu.hidden && !menu.contains(e.target) && !moreBtn.contains(e.target)) menu.hidden = true; }, true);
    const toggleLog = () => { S.showLog = !S.showLog; refresh(); };
    logBtn.onclick = toggleLog;
    logItem.onclick = toggleLog;

    // ----- 狀態 -----
    const selected = () => S.faces.find((f) => f.id === S.sel) || null;
    const edited = (f) => f.prims.length > 0 || f.bprims.length > 0 || f.layers.length > 0;
    const isDirty = (f) => (f.saved ? !sameParams(f.params, f.saved.params) : edited(f));
    const blank = () => ({ params: {}, prims: [], bprims: [], shapes: {}, layers: [] });
    /** 把伺服器上的那一份放回這張臉 */
    const fromSaved = (f) => { const r = f.saved; Object.assign(f, r ? { params: { ...r.params }, prims: r.prims, bprims: r.body || [], shapes: r.shapes || {}, layers: r.layers || [] } : blank()); f.preset = presetOf(f); };
    /** 存檔只記數值、不記套了哪個一鍵預設：照數值認回來（某個預設乘上某個強度剛好等於現在的數值），重開後預設才會亮著、強度才能接著調 */
    const presetOf = (f) => {
      if (!Object.values(f.params || {}).some(Boolean)) return null;
      const strengths = [100, ...Array.from({ length: 30 }, (_, i) => (i + 1) * 5)];
      for (const [name, values] of PRESETS) for (const strength of strengths) {
        const want = {};
        for (const [k, , min] of SLIDERS) {
          const v = clamp(Math.round((Number(values[k]) || 0) * strength / 100), min, 100);
          if (v && !blocked(f, k)) want[k] = v;
        }
        if (sameParams(want, f.params)) return { name, values, strength };
      }
      return null;
    };
    const dirtyFaces = () => S.faces.filter(isDirty);
    /** 送出之後又改過的臉（sent：S.sending 那一份） */
    const changedSince = (sent) => S.faces.filter((f) => !sameParams(f.params, sent.get(f)));
    const ordered = () => [...S.faces].sort((a, b) => (a.box[0] + a.box[2]) - (b.box[0] + b.box[2]));
    /** 「臉 N」：照片上由左到右數。紀錄裡的臉可能已經被重設、id 對不上了，就用它當時的位置找 */
    const faceLabel = (id) => {
      const list = ordered();
      let i = list.findIndex((f) => f.id === id);
      if (i < 0 && S.boxes[id]) i = list.findIndex((f) => iou(f.box, S.boxes[id]) > 0.4);
      return i < 0 ? t("臉 ?") : t("臉 {n}", { n: i + 1 });
    };
    const setStatus = (text) => { status.textContent = text || ""; };
    let toastTimer;
    function toast(text) { setStatus(text); clearTimeout(toastTimer); toastTimer = setTimeout(() => { if (status.textContent === text) setStatus(""); }, 4000); }

    // 上一步 / 下一步：每一步記下動到的臉在那之前的數值。一次拖動（按下到放開）算一步，不然拉一下要按幾十次才退得回去
    const snapshot = (faces) => faces.map((f) => ({ f, params: { ...f.params }, preset: f.preset ? { ...f.preset } : null }));
    let dragging = null;
    function remember(faces, drag = null) {
      if (drag && dragging === drag) return;
      dragging = drag;
      S.undo.push(snapshot(faces));
      if (S.undo.length > 100) S.undo.shift();
      S.redo.length = 0;
    }
    /** 從 from 拿一步出來套用，現在的樣子放進 to（上一步：undo → redo；下一步反過來） */
    function step(from, to) {
      if (S.preview || !from.length) return;
      const entry = from.pop();
      to.push(snapshot(entry.map((x) => x.f)));
      dragging = null;
      for (const x of entry) { x.f.params = { ...x.params }; x.f.preset = x.preset; rebuild(x.f); }
      if (entry.length === 1) S.sel = entry[0].f.id;        // 讓人看得到退回去的是哪張臉
      remesh(); refresh();
      for (const x of entry) analyse(x.f);
    }
    undoBtn.onclick = () => step(S.undo, S.redo);
    redoBtn.onclick = () => step(S.redo, S.undo);

    /** 照片裡看不到的部位（骨架找過、這條不在可調清單裡）：滑桿停用，程式設值、貼上、預設帶進來的也一律擋掉 */
    const blocked = (f, k) => SHAPE_SLIDERS.includes(k) && !!f.poseKeys && !f.poseKeys.has(k);

    function setParam(k, v, drag = false) {
      const f = selected();
      if (!f || !f.lm || S.preview) return;
      if (v && blocked(f, k)) { refresh(); return; }   // 歸零永遠可以，設值不行
      remember([f], drag ? k : null);
      if (v) f.params[k] = v; else delete f.params[k];
      f.preset = null;          // 手動調過就不算是那個預設了
      changed(f);
    }

    /** 這張臉的數值變了：重算、重畫；動到身體的滑桿而還沒找過皮膚就去找 */
    function changed(f) {
      rebuild(f);
      remesh(); refresh();
      analyse(f);
    }

    /** 有些滑桿要先看懂照片才能用：身體膚色要知道哪裡是皮膚，脖子要知道脖子在哪，身體要知道骨架。第一次動到才去找 */
    function analyse(f) {
      if (f.body === undefined && BODY_SLIDERS.some((name) => f.params[name])) findBody(f);
      if (f.neck === undefined && f.params.neck) findNeck(f);
      if (f.pose === undefined && SHAPE_SLIDERS.some((name) => f.params[name])) findPose(f);
    }

    /** 切到身體那一頁：把整個人放進畫面，順便先把骨架找好（才知道哪幾條調得了） */
    function showTab() {
      const f = selected();
      if (!f || S.preview) return;
      if (S.tab !== SHAPE_TAB) { focusFace(f); return; }
      focusBody(f);
      if (f.lm && f.pose === undefined) findPose(f);
    }

    /** 把這張臉的數值整組換成 values × scale（預設、貼上、套用到全部都走這裡）。元件和圖層會照這張臉自己的特徵點重算 */
    function applyParams(f, values, scale = 1) {
      f.params = {};
      for (const [k, , min] of SLIDERS) {
        const v = clamp(Math.round((Number(values[k]) || 0) * scale), min, 100);
        if (v && !blocked(f, k)) f.params[k] = v;
      }
      changed(f);
    }

    function usePreset(name, values) {
      const f = selected();
      if (!f || !f.lm || S.preview) return;
      remember([f]);
      f.preset = { name, values, strength: 100 };
      applyParams(f, values);
    }
    strengthIn.addEventListener("input", () => {
      const f = selected();
      if (!f || !f.preset || S.preview) return;
      remember([f], "strength");
      f.preset.strength = Number(strengthIn.value);
      applyParams(f, f.preset.values, f.preset.strength / 100);
    });
    strengthIn.addEventListener("change", () => { dragging = null; });
    copyBtn.onclick = () => {
      const f = selected();
      if (!f) return;
      store(CLIP_KEY, { params: f.params, from: `${photo.name} ${faceLabel(f.id)}` });
      toast(t("已複製。到別張照片選一張臉，再按「貼上數值」"));
      refresh();
    };
    pasteBtn.onclick = () => {
      const f = selected(), clip = stored(CLIP_KEY, null);
      if (!f || !f.lm || !clip || S.preview) return;
      remember([f]);
      f.preset = null;
      applyParams(f, clip.params || {});
      toast(t("已貼上 {from} 的數值", { from: clip.from || "" }));
    };
    allBtn.onclick = () => {
      const f = selected(), others = S.faces.filter((x) => x !== f && x.lm);
      if (!f || !others.length || S.preview) return;
      remember(others);
      for (const x of others) { x.preset = f.preset ? { ...f.preset } : null; applyParams(x, f.params); }
      toast(t("已套用到另外 {n} 張臉", { n: others.length }));
    };
    /** 照滑桿重算這張臉的元件和圖層 */
    function rebuild(f) {
      // 調回和存檔時一樣：用存檔那份（可能是別人算的），畫面才會和伺服器輸出的一樣
      if (f.saved && sameParams(f.params, f.saved.params)) fromSaved(f);
      else if (f.lm) {
        f.prims = buildPrims(f.lm, f.params, f.neck || null); f.bprims = buildBody(f.lm, f.params, f.pose || null, S.asp);
        Object.assign(f, buildLook(f.lm, f.params, f.body || null, eyesOf(f)));
      }
    }

    /** 這張臉的虹膜看不看得到（瞳色的自動判斷）。看照片的像素，很快，第一次用到瞳色（或 always：介面要顯示）才算，算過就記在 f.eyes */
    function eyesOf(f, always = false) {
      if (f.eyes === undefined && f.lm && S.source && (always || f.params.iris || f.params.irisBright)) {
        try { f.eyes = eyesVisible(S.source, f.lm); } catch { f.eyes = null; }
      }
      return f.eyes || null;
    }

    /** 第一次用到身體的滑桿：找這個人的骨架。f.pose：undefined 還沒找、null 正在找、false 找不到、其他是 33 個關節 */
    async function findPose(f) {
      f.pose = null; S.pending++;
      setStatus(t("找身體的位置…（第一次要下載模型，比較久）")); refresh();
      try {
        const pose = await loadPose(vendor);
        if (!S.alive) return;
        f.pose = bodyOf(S.img, pose, f) || false;
        f.poseKeys = f.pose ? bodyKeys(f.lm, f.pose, S.asp) : new Set();
        // 骨架還沒找好之前帶進來的值（貼上、預設、套用到全部）：看不到的部位拿掉，存檔裡原本就有的不動
        for (const k of SHAPE_SLIDERS) if (f.params[k] && blocked(f, k) && f.params[k] !== f.saved?.params?.[k]) delete f.params[k];
        if (!f.pose) toast(t("找不到這個人的身體，身體的滑桿調不了"));
        else if (f.poseKeys.size < SHAPE_SLIDERS.length) toast(t("照片裡看不到的部位調不了"));
        else setStatus("");
      } catch { f.pose = undefined; toast(t("身體的位置分析失敗，再調一次試試")); }
      S.pending--;
      rebuild(f); remesh(); refresh();
      if (f.pose && S.sel === f.id && S.tab === SHAPE_TAB) focusBody(f);
    }

    /** 第一次動到脖子：先找露出來的脖子皮膚，沒有再用骨架推。f.neck：undefined 還沒找、null 正在找、false 找不到（用估的）、其他是結果 */
    async function findNeck(f) {
      f.neck = null; S.pending++;
      setStatus(t("找脖子的位置…（第一次要下載模型，比較久）")); refresh();
      try {
        const segmenter = await loadSegmenter(vendor), pose = await loadPose(vendor);
        if (!S.alive) return;
        const skeleton = skeletonOf(S.img, pose, f);
        f.neck = neckFromSkin(S.img, segmenter, f, skeleton) || (skeleton && neckFromPose(S.img, skeleton, S.source, f)) || false;
        if (!S.alive) return;
        if (f.neck && f.neck.how === "skin") setStatus("");
        else toast(f.neck ? t("沒看到露出來的脖子，位置是照肩膀推的") : t("找不到脖子也找不到肩膀，位置先用估的"));
      } catch { f.neck = undefined; toast(t("脖子的位置分析失敗，再調一次試試")); }
      S.pending--;
      rebuild(f); remesh(); refresh();
    }

    /** 第一次動到身體的滑桿：先找出這個人露出來的皮膚。f.body：undefined 還沒找、null 正在找、false 沒有、其他是結果 */
    async function findBody(f) {
      f.body = null; S.pending++;
      setStatus(t("分析身體的皮膚…（第一次要下載模型，比較久）")); refresh();
      try {
        const segmenter = await loadSegmenter(vendor);
        if (!S.alive) return;
        f.body = analyseBody(S.img, segmenter, f, S.faces) || false;
        if (f.body) setStatus(""); else toast(t("這個人沒有找到露出的身體皮膚"));
      } catch { f.body = undefined; toast(t("身體的皮膚分析失敗，再調一次試試")); }
      S.pending--;
      rebuild(f); remesh(); refresh();
    }

    /** 調色（圖層）：只重算設定變了的臉，再把動到的那一塊換進貼圖 */
    function repaint(items) {
      const iw = S.source.width, ih = S.source.height;
      // 身體的圖層範圍大，和臉的分開算（各自縮到算得動的大小）。編號 0: 是身體、1: 是臉，疊的時候照這個順序
      items = items.flatMap((it) => {
        const layers = it.layers || [], body = layers.filter((layer) => layer[1].some((name) => isRaster(it.shapes[name])));
        return [{ id: `0:${it.id}`, shapes: it.shapes, layers: body }, { id: `1:${it.id}`, shapes: it.shapes, layers: layers.filter((layer) => !body.includes(layer)) }];
      });
      let dirty = null;
      const grow = (r) => { dirty = dirty ? [Math.min(dirty[0], r[0]), Math.min(dirty[1], r[1]), Math.max(dirty[2], r[2]), Math.max(dirty[3], r[3])] : r.slice(); };
      const seen = new Set();
      for (const it of items) {
        seen.add(it.id);
        const key = it.layers && it.layers.length ? JSON.stringify([it.shapes, it.layers]) : "", old = S.painted.get(it.id);
        if ((old ? old.key : "") === key) continue;
        if (old) { grow(old.region); S.painted.delete(it.id); }
        const res = key ? paintFace(it, S.source, iw, ih) : null;
        if (res) { res.key = key; S.painted.set(it.id, res); grow(res.region); }
      }
      for (const [id, old] of S.painted) if (!seen.has(id)) { grow(old.region); S.painted.delete(id); }
      if (!dirty) return;
      const [x0, y0, x1, y1] = dirty, w = x1 - x0, h = y1 - y0;
      // 這一塊先還原成原圖，再把每張臉算好的結果（只有動到的點）疊上去：臉和臉的範圍重疊也不會互相蓋掉
      const patch = S.source.getContext("2d", { willReadFrequently: true }).getImageData(x0, y0, w, h).data;
      for (const [, c] of [...S.painted].sort((a, b) => (a[0] < b[0] ? -1 : 1))) {
        const [cx0, cy0, cx1, cy1] = c.region, cw = cx1 - cx0;
        for (let y = Math.max(y0, cy0); y < Math.min(y1, cy1); y++) for (let x = Math.max(x0, cx0); x < Math.min(x1, cx1); x++) {
          const i = (y - cy0) * cw + (x - cx0);
          if (!c.touched[i]) continue;
          const o = ((y - y0) * w + (x - x0)) * 4;
          patch[o] = c.rgba[i * 4]; patch[o + 1] = c.rgba[i * 4 + 1]; patch[o + 2] = c.rgba[i * 4 + 2];
        }
      }
      S.renderer.setPixels(x0, y0, w, h, new Uint8Array(patch.buffer, patch.byteOffset, patch.length));
    }

    function remesh() {
      if (!S.renderer) return;
      const items = S.preview ? Object.entries(S.preview.state).map(([id, f]) => ({ id, prims: f.prims, bprims: f.body || [], shapes: f.shapes, layers: f.layers })) : S.faces;
      repaint(items);
      S.renderer.setMesh(buildMesh([...items.map((f) => ({ prims: f.bprims, grid: GRID_BODY })), ...items.map((f) => ({ prims: f.prims, grid: GRID }))], S.asp));
      draw();
    }

    let drawQueued = false;
    function draw() {
      if (drawQueued) return;
      drawQueued = true;
      requestAnimationFrame(() => {
        drawQueued = false;
        if (!S.alive || !S.renderer) return;
        const w = stage.clientWidth, h = stage.clientHeight, dpr = Math.min(2, window.devicePixelRatio || 1);
        if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr); }
        S.renderer.draw(S.view, w, h, S.original);
        for (const node of overlay.children) {
          const f = S.faces.find((x) => x.id === node.dataset.id);
          if (!f) continue;
          const b = f.box, pad = (b[2] - b[0]) * 0.12;
          node.style.left = `${(b[0] - pad) * S.view.s + S.view.x}px`; node.style.top = `${(b[1] - pad * 1.6) * S.view.s + S.view.y}px`;
          node.style.width = `${(b[2] - b[0] + pad * 2) * S.view.s}px`; node.style.height = `${(b[3] - b[1] + pad * 2.4) * S.view.s}px`;
        }
      });
    }

    /** 把 rect（等比座標）放進畫面；沒給就是整張圖 */
    function fit(rect) {
      const w = stage.clientWidth, h = stage.clientHeight;
      if (!w || !h) return;
      S.fitScale = Math.min(w / 1, h / S.asp) * 0.96;
      const r = rect || [0, 0, 1, S.asp];
      S.view.s = rect ? clamp(Math.min(w / (r[2] - r[0]), h / (r[3] - r[1])), S.fitScale, S.fitScale * 14) : S.fitScale;
      S.view.x = w / 2 - (r[0] + r[2]) / 2 * S.view.s; S.view.y = h / 2 - (r[1] + r[3]) / 2 * S.view.s;
      draw();
    }
    function focusFace(f) {
      const b = f.box, w = b[2] - b[0], h = b[3] - b[1];
      fit([b[0] - w * 0.9, b[1] - h * 0.9, b[2] + w * 0.9, b[3] + h * 0.7]);
    }
    /** 把這個人整個放進畫面：找到骨架就照看得到的關節，還沒有就照臉的大小估 */
    function focusBody(f) {
      const b = f.box, w = b[2] - b[0], h = b[3] - b[1];
      let r = [b[0] - 3 * w, b[1] - h, b[2] + 3 * w, b[3] + 8 * h];
      if (f.pose) {
        const seen = f.pose.filter((q) => q[2] >= 0.5);
        r = [Math.min(b[0], ...seen.map((q) => q[0])) - w, Math.min(b[1], ...seen.map((q) => q[1])) - h, Math.max(b[2], ...seen.map((q) => q[0])) + w, Math.max(b[3], ...seen.map((q) => q[1])) + 0.6 * h];
      }
      fit([Math.max(0, r[0]), Math.max(0, r[1]), Math.min(1, r[2]), Math.min(S.asp, r[3])]);
    }
    function zoomAt(px, py, factor) {
      const s = clamp(S.view.s * factor, S.fitScale * 0.7, S.fitScale * 20), k = s / S.view.s;
      S.view.x = px - (px - S.view.x) * k; S.view.y = py - (py - S.view.y) * k; S.view.s = s;
      draw();
    }

    /** 畫面上所有會變的東西都在這裡更新 */
    function refresh() {
      const f = selected(), dirty = dirtyFaces(), locked = !!S.preview, usable = !!f && !!f.lm && !locked;
      // 頂列與儲存
      for (const save of [saveTop, saveFoot]) save.disabled = S.busy || locked || !dirty.length || S.pending > 0;
      saveFoot.textContent = dirty.length ? t("儲存（{n} 張臉）", { n: dirty.length }) : t("儲存");
      undoBtn.disabled = locked || !S.undo.length; redoBtn.disabled = locked || !S.redo.length;
      const logLabel = S.commits.length ? t("紀錄（{n}）", { n: S.commits.length }) : t("紀錄");
      logBtn.textContent = logLabel; logItem.textContent = logLabel;
      logBtn.classList.toggle("on", S.showLog);
      // ⋯ 選單
      copyBtn.disabled = !f || !Object.keys(f.params).length;
      pasteBtn.disabled = !usable || !stored(CLIP_KEY, null);
      allBtn.disabled = !usable || !Object.keys(f.params).length || S.faces.filter((x) => x.lm).length < 2;
      reset.disabled = locked || !f || !isDirty(f);
      zeroBtn.disabled = locked || !f || (!edited(f) && !Object.keys(f.params).length);
      // 臉的按鈕
      faceBar.textContent = "";
      for (const face of ordered()) {
        const b = el("button", "rt-chip" + (face.id === S.sel ? " on" : "") + (isDirty(face) ? " dirty" : edited(face) ? " done" : ""), faceLabel(face.id));
        if (face.by && edited(face)) b.title = t("{name} 修過", { name: face.by });
        b.onclick = () => select(face.id, true);
        faceBar.append(b);
      }
      const add = el("button", "rt-chip rt-add" + (S.adding ? " on" : ""), S.finding ? t("找臉中…") : S.adding ? t("點照片上的臉…") : t("＋ 手動加臉"));
      add.disabled = !S.vision || locked || S.finding;
      add.onclick = () => { S.adding = !S.adding; S.miss = false; refresh(); };
      faceBar.append(add);
      // 照片上的框
      overlay.textContent = "";
      for (const face of ordered()) {
        const node = el("div", "rt-face" + (face.id === S.sel ? " on" : "") + (isDirty(face) ? " dirty" : edited(face) ? " done" : ""));
        node.dataset.id = face.id;
        // 預覽某一版時，作者照那一版寫（那一版沒修這張臉就不寫），不是最新一版的
        const by = S.preview ? (S.preview.state[face.id] || Object.values(S.preview.state).find((s) => s.box && iou(s.box, face.box) > 0.4) || {}).by
          : face.by && edited(face) && !isDirty(face) ? face.by : "";
        node.append(el("span", "", faceLabel(face.id) + (by ? ` · ${by}` : "")));
        overlay.append(node);
      }
      overlay.hidden = S.original;
      stage.classList.toggle("adding", S.adding);
      // 面板：看紀錄的時候整個換成時間軸；沒選臉的時候只有一句提示
      log.hidden = !S.showLog;
      if (S.showLog) renderLog();
      tabBar.hidden = S.showLog || !f;
      pane.hidden = S.showLog || !f;
      hint.textContent = S.showLog ? ""
        : locked ? t("正在看舊的版本，不能調整")
        // 手動加臉找不到：一直留在面板上，直到下一次點或離開加臉（狀態列的提示 4 秒就消失，使用者常常錯過）
        : S.adding && S.miss && !f ? t("這裡找不到臉。點在臉的正中間再試；臉被頭髮、手或道具遮住太多時抓不到")
        : !S.faces.length ? (S.vision ? t("找不到臉。按「＋ 手動加臉」，再點照片上的臉") : "")
        : !f ? t("點照片上的臉，或上面的按鈕，選一張來調")
        : !f.lm ? t("這張臉抓不到特徵點，只能全部歸零")
        : f.saved && f.by ? t("{name} 修過這張臉，你可以接著調", { name: f.by }) : "";
      hint.hidden = !hint.textContent;
      hint.classList.toggle("rt-empty", !S.showLog && !f);
      // 分頁與滑桿
      tabs.forEach((tab, index) => {
        const n = f ? tab.items.filter(([k]) => f.params[k]).length : 0;
        tab.count.textContent = index === 0 ? (f && f.preset ? "•" : "") : n ? String(n) : "";
        tab.button.classList.toggle("on", index === S.tab);
        tab.box.hidden = index !== S.tab;
      });
      for (const [k] of SLIDERS) {
        const v = f ? f.params[k] || 0 : 0, row = sliderEls[k];
        if (row.eye) {
          const auto = usable ? eyesOf(f, true) : null, seen = auto && auto[k === "irisL" ? "A" : "B"];
          for (const [value, b] of row.buttons) { b.classList.toggle("on", Math.sign(v) === Math.sign(value)); b.disabled = !usable; }
          row.val.textContent = v || !auto ? "" : seen ? t("看得到虹膜") : t("沒看到虹膜，不上色");
          continue;
        }
        // 身體的滑桿：骨架找到之後，照片裡看不到的部位那幾條不能調（已經有值的還是可以歸零）
        const hidden = usable && SHAPE_SLIDERS.includes(k) && f.poseKeys && !f.poseKeys.has(k) && !v;
        row.input.value = v; row.input.disabled = !usable || hidden; fill(row.input);
        row.val.textContent = signed(v); row.val.classList.toggle("set", v !== 0);
        row.zero.classList.toggle("off", v === 0 || !usable);
      }
      presetBar.textContent = "";
      for (const [name, values] of PRESETS) {
        const chip = el("button", "rt-chip" + (f && f.preset && f.preset.name === name ? " on" : ""), t(name));
        chip.disabled = !usable;
        chip.onclick = () => usePreset(name, values);
        presetBar.append(chip);
      }
      strengthRow.hidden = !(usable && f.preset);
      if (f && f.preset) { strengthIn.value = f.preset.strength; strengthVal.textContent = `${f.preset.strength}%`; }
      fill(strengthIn);
      // 舊版本的提示
      banner.hidden = !locked;
      if (locked) {
        banner.textContent = "";
        const c = S.commits.find((x) => x.id === S.preview.id);
        banner.append(el("span", "", S.preview.id ? t("正在看 {who} 的版本 {id}", { who: c ? c.author : "", id: S.preview.id.slice(0, 7) }) : t("正在看原圖")));
        const use = el("button", "rt-btn rt-primary", t("還原到這版")), leave = el("button", "rt-btn", t("回到最新"));
        use.disabled = S.busy || S.preview.id === S.head;
        use.onclick = () => restore(S.preview.id);
        leave.onclick = leavePreview;
        banner.append(use, leave);
      }
      draw();
    }

    function select(id, focus) {
      S.sel = id; S.adding = false;
      const f = selected();
      if (f && focus) { if (S.tab === SHAPE_TAB) showTab(); else focusFace(f); }
      if (f) S.showLog = false;
      refresh();
    }

    // ----- 紀錄 -----
    function describe(c) {
      const parent = S.commits.find((x) => x.id === c.parent), before = parent ? parent.params : {}, lines = [];
      for (const fid of c.changed) {
        const now = c.params[fid], old = before[fid] || {};
        if (!now) { lines.push(t("{face}　{what}", { face: faceLabel(fid), what: t("重設") })); continue; }
        const parts = SLIDERS.filter(([k]) => (now[k] || 0) !== (old[k] || 0)).map((item) => `${t(item[1])} ${valueText(item, now[item[0]] || 0)}`);
        lines.push(t("{face}　{what}", { face: faceLabel(fid), what: parts.join(t("、")) || t("微調") }));
      }
      return lines;
    }
    /** 紀錄：一條時間軸，最新的在上面，最下面是原圖。點一筆才出現能對它做的事 */
    function renderLog() {
      log.textContent = "";
      const head = el("div", "rt-loghead"), close = el("button", "rt-link", t("‹ 回到調整"));
      close.onclick = () => { S.showLog = false; refresh(); };
      head.append(el("b", "", t("紀錄")), close);
      log.append(head);
      if (!S.commits.length) { log.append(el("p", "rt-hint", t("還沒有人修過這張。存一次就會多一筆紀錄，隨時可以還原到任何一筆。"))); return; }
      const line = el("div", "rt-line");
      const node = (c) => {
        const id = c ? c.id : null, key = id || "root", isHead = id === S.head, viewing = !!S.preview && S.preview.id === id;
        const item = el("div", "rt-node" + (isHead ? " head" : "") + (viewing ? " viewing" : "") + (c ? "" : " root"));
        const top = el("button", "rt-node-top");
        if (c) {
          const who = el("span", "rt-node-who", c.author);
          who.append(el("span", "", isHead ? t("{time} · 目前", { time: timeAgo(c.at) }) : timeAgo(c.at)));
          top.append(who, el("code", "", c.id.slice(0, 7)));
        } else top.append(el("span", "rt-node-who", t("原圖")));
        item.append(el("i", "rt-dot"), top);
        if (c) {
          if (c.kind === "restore") item.append(el("p", "", c.ref ? t("還原到 {id}", { id: c.ref.slice(0, 7) }) : t("還原成原圖")));
          for (const text of describe(c)) item.append(el("p", "", text));
          if (c.message) item.append(el("p", "", t("「{text}」", { text: c.message })));
        }
        if (isHead) { top.disabled = true; return item; }
        top.onclick = () => { S.logOpen = S.logOpen === key ? null : key; refresh(); };
        if (S.logOpen === key || viewing) {
          const actions = el("div", "rt-node-actions"), look = el("button", "rt-link", viewing ? t("回到最新") : t("看這版"));
          look.onclick = () => (viewing ? leavePreview() : preview(id));
          actions.append(look);
          if (c || S.faces.some((f) => f.saved)) {       // 已經是原圖就不用再還原成原圖
            const use = el("button", "rt-link", c ? t("還原到這裡") : t("還原成原圖"));
            use.disabled = S.busy;
            use.onclick = () => restore(id);
            actions.append(use);
          }
          item.append(actions);
        }
        return item;
      };
      for (const c of S.commits) line.append(node(c));
      line.append(node(null));
      log.append(line);
    }

    function leavePreview() { S.preview = null; remesh(); refresh(); }

    async function preview(id) {
      try {
        const state = id ? (await getJSON(`${api}/commits/${id}`)).state : {};
        if (!S.alive) return;
        S.preview = { id, state }; S.sel = null;
        fit(); remesh(); refresh();
      } catch { toast(t("讀不到這一版")); }
    }

    // ----- 伺服器 -----
    async function getJSON(url) { const r = await fetch(url); if (!r.ok) throw new Error(r.status); return r.json(); }
    async function post(url, body) {
      const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      let data = {};
      try { data = await r.json(); } catch {}
      return { status: r.status, data };
    }

    // 特徵點跟著修容紀錄存在伺服器（每張臉 478 點，攤平成 [x0, y0, x1, y1, …]）：
    // 別人手動加的臉，這邊自動找不一定找得到；有存就直接拿來用，哪一台都能接著調
    const LANDMARKS = 478;
    const flatten = (lm) => lm.flatMap((p) => [r6(p[0]), r6(p[1])]);
    function unflatten(flat) {
      if (!Array.isArray(flat) || flat.length !== LANDMARKS * 2) return null;
      const lm = [];
      for (let i = 0; i < flat.length; i += 2) lm.push([flat[i], flat[i + 1]]);
      return lm;
    }

    /** 告訴返圖頁這張照片現在用哪一筆 */
    const publish = (data) => onChange(Object.keys(data.state || {}).length ? data.head : null);

    /** 套用伺服器上的最新狀態。keepMine：我正在改、還沒存的臉不要蓋掉（存的時候伺服器會合併，撞到再問）。
        sent：這是我自己剛存好的結果，存檔途中又改過的臉留著現在的數值，底稿換成剛存好的那份 */
    function applyRemote(data, keepMine, sent = null) {
      const mine = sent ? changedSince(sent) : keepMine ? dirtyFaces() : [], known = data.landmarks || {};
      let behind = false;       // 留著的臉裡，有沒有底稿還是舊的（別人也動過）：有就不能把 parent 往前推，下次存檔才比得出撞到
      S.sent = new Set(Object.keys(known));      // 伺服器上已經有特徵點的臉
      S.head = data.head; S.commits = data.commits || [];
      for (const c of S.commits) Object.assign(S.boxes, c.boxes);
      const remote = { ...data.state };
      for (const f of S.faces) {
        // 別人第一次修這張臉時取的 id 和我的不一樣：位置重疊就是同一張，改用伺服器上的 id
        const id = f.id in remote ? f.id : Object.keys(remote).find((k) => !S.faces.some((x) => x.id === k) && iou(remote[k].box, f.box) > 0.4);
        const r = id ? remote[id] : null, keep = mine.includes(f);
        if (keep && !(sent && sameParams(sent.get(f), r && r.params))) { behind = true; delete remote[id]; continue; }
        if (r) {
          if (S.sel === f.id) S.sel = id;
          f.id = id; f.saved = r; f.by = r.by || "";
          if (!f.lm) f.lm = unflatten(known[id]);
          delete remote[id];
        } else { f.saved = null; f.by = ""; }
        if (!keep) fromSaved(f);
      }
      for (const [id, r] of Object.entries(remote)) {     // 我這邊沒找到、別人手動加的臉
        const f = { id, lm: unflatten(known[id]), box: r.box, saved: r, by: r.by || "" };
        fromSaved(f);
        S.faces.push(f);
        if (!f.lm) locate(id);        // 舊紀錄沒存特徵點：照位置補找一次
      }
      if (!behind) S.parent = S.head;
      publish(data);
      remesh(); refresh();
      backfill();
    }

    /** 有這個功能之前存的臉，伺服器上沒有特徵點：這裡認得那張臉就順手補上（不多一筆紀錄），之後別台裝置不用再找 */
    async function backfill() {
      const landmarks = {};
      for (const f of S.faces) if (f.saved && f.lm && f.lm.length === LANDMARKS && !(S.sent && S.sent.has(f.id))) landmarks[f.id] = flatten(f.lm);
      if (!Object.keys(landmarks).length) return;
      for (const id of Object.keys(landmarks)) S.sent.add(id);       // 先記著：失敗也不要一直重送，下次開再補
      try { await post(`${api}/landmarks`, { landmarks }); } catch {}
    }

    /** 幫沒有特徵點的臉（別人手動加的）補找一次 */
    async function locate(id) {
      const vision = S.vision, f = S.faces.find((x) => x.id === id);
      if (!vision || !f || f.lm) return;
      const iw = S.img.naturalWidth, b = f.box;
      const lm = landmarksAt(S.img, vision.loose, (b[0] + b[2]) / 2 * iw, (b[1] + b[3]) / 2 * iw, Math.max(b[2] - b[0], b[3] - b[1]) * iw * 2.2);
      if (lm && iou(boxOf(lm), b) > 0.3) { f.lm = lm; refresh(); }
    }

    /** 存檔、還原要用的名字。還沒填：桌面把游標放到面板底的欄位；手機（那一列收起來了）跳出來問，填好接著做 then */
    function author(then) {
      const name = nameIn.value.trim().replace(/\s+/g, " ");
      if (name) {
        nameIn.classList.remove("need");
        try { localStorage.setItem(NAME_KEY, name); } catch {}
        return name;
      }
      if (foot.offsetParent) { nameIn.focus(); nameIn.classList.add("need"); toast(t("先填你的名字")); return null; }
      dialog.textContent = "";
      const box = el("form", "rt-dialog-box"), field = el("input"), actions = el("div", "rt-dialog-actions");
      const cancel = el("button", "rt-btn", t("取消")), ok = el("button", "rt-btn rt-primary", t("繼續"));
      field.maxLength = 24; field.placeholder = t("你的名字");
      cancel.type = "button";
      cancel.onclick = () => { dialog.hidden = true; };
      box.onsubmit = (e) => {
        e.preventDefault();
        if (!field.value.trim()) { field.focus(); return; }
        nameIn.value = field.value; dialog.hidden = true;
        then();
      };
      actions.append(cancel, ok);
      box.append(el("h3", "", t("你的名字")), el("p", "", t("會記在修容紀錄上，讓其他人知道是誰改的。只問這一次。")), field, actions);
      dialog.append(box); dialog.hidden = false;
      field.focus();
      return null;
    }

    /** 存檔和還原共用：送出去、等伺服器回，回 { ok, status, data, sent }。
        等的時候人離開了就不碰畫面，只把結果交給返圖頁（伺服器存了，頁面就要跟上；沒存成功也要讓人知道），回 null */
    async function send(url, body, label) {
      const sent = S.sending = new Map(S.faces.map((f) => [f, { ...f.params }]));
      S.busy = true; setStatus(label); refresh();
      let r;
      try { r = await post(url, body); } catch { r = { status: 0, data: {} }; }
      S.busy = false; S.sending = null;
      const ok = r.status === 200 && !!r.data.head;
      if (S.alive) return { ...r, ok, sent };
      if (ok) publish(r.data);
      else if (onSaveFailed) onSaveFailed({ conflict: r.status === 409 });
      return null;
    }
    /** 存好或沒存成功時，「正在儲存，要離開嗎」的框還開著：存好了就照他要的離開，沒存成功就收掉框、留在面板裡 */
    function settleLeaving(ok) {
      const box = S.leaving; S.leaving = null;
      if (!box || !box.isConnected || dialog.hidden) return;        // 他按了取消，或現在開著的是別的框
      dialog.hidden = true;
      if (ok) close();
    }

    async function commit(force) {
      const dirty = dirtyFaces();
      if (!dirty.length || S.busy) return;
      const name = author(() => commit(force));
      if (!name) return;
      const faces = {};
      for (const f of dirty) faces[f.id] = edited(f) ? { box: f.box, params: f.params, prims: f.prims, body: f.bprims, shapes: f.shapes, layers: f.layers } : null;
      const landmarks = {};
      for (const f of dirty) if (edited(f) && f.lm && f.lm.length === LANDMARKS) landmarks[f.id] = flatten(f.lm);
      const used = dirty.find((f) => f.preset), note = used ? t("一鍵美顏：{name}", { name: t(used.preset.name) }) : "";
      const r = await send(api, { parent: S.parent, author: name, message: msgIn.value.trim() || note, faces, landmarks, force: !!force }, t("儲存中…"));
      if (!r) return;
      if (r.ok) { msgIn.value = ""; applyRemote(r.data, false, r.sent); toast(t("已儲存")); }
      else if (r.status !== 409 || !r.data.conflicts) { toast(r.data.detail || t("儲存失敗，再試一次")); refresh(); }
      settleLeaving(r.ok);
      if (r.status === 409 && r.data.conflicts) conflict(r.data);
    }

    /** 我改的臉在這段時間也被別人改了：讓使用者選用誰的 */
    function conflict(data) {
      const names = data.conflicts.map((id) => {
        const f = S.faces.find((x) => x.id === id || (data.state[id] && iou(data.state[id].box, x.box) > 0.4));
        const by = (data.state[id] || {}).by;
        const face = f ? faceLabel(f.id) : t("臉 ?");
        return by ? t("{face}（{name}）", { face, name: by }) : face;
      });
      dialog.textContent = "";
      const box = el("div", "rt-dialog-box");
      box.append(el("h3", "", t("有人先改了同一張臉")), el("p", "", t("{faces} 在你調的時候被別人存了新的版本。要用誰的？", { faces: names.join(t("、")) })));
      const mineBtn = el("button", "rt-btn rt-primary", t("用我的")), theirs = el("button", "rt-btn", t("用對方的"));
      mineBtn.onclick = () => { dialog.hidden = true; commit(true); };
      theirs.onclick = () => {
        dialog.hidden = true;
        // 撞到的臉放棄我的修改，其他臉的修改留著
        for (const id of data.conflicts) {
          const f = S.faces.find((x) => x.id === id || (data.state[id] && iou(data.state[id].box, x.box) > 0.4));
          if (f) fromSaved(f);
        }
        applyRemote(data, true);
        if (dirtyFaces().length) commit(false); else toast(t("已改用對方的版本"));
      };
      const actions = el("div", "rt-dialog-actions"); actions.append(theirs, mineBtn);
      box.append(actions); dialog.append(box); dialog.hidden = false;
      setStatus(""); refresh();
    }

    /** 頁內的確認框（不用原生 confirm：iOS WebView、無頭瀏覽器會把整頁卡住，也和其他對話框長得不一樣） */
    function ask(msg, okLabel, then) {
      dialog.textContent = "";
      const box = el("div", "rt-dialog-box"), actions = el("div", "rt-dialog-actions");
      const cancel = el("button", "rt-btn", t("取消")), ok = el("button", "rt-btn rt-primary", okLabel);
      cancel.onclick = () => { dialog.hidden = true; };
      ok.onclick = () => { dialog.hidden = true; then(); };
      actions.append(cancel, ok);
      box.append(el("p", "", msg), actions);
      dialog.append(box); dialog.hidden = false;
      ok.focus();
    }

    async function restore(id, sure = false) {
      if (S.busy) return;
      const name = author(() => restore(id, sure));
      if (!name) return;
      if (!sure && dirtyFaces().length) { ask(t("還沒儲存的修改會不見，確定要還原？"), t("還原到這版"), () => restore(id, true)); return; }
      const r = await send(`${api}/restore`, { commit: id, author: name }, t("還原中…"));
      if (!r) return;
      if (r.ok) { S.preview = null; applyRemote(r.data, false); toast(t("已還原")); }
      else { toast(r.data.detail || t("還原失敗，再試一次")); refresh(); }
      settleLeaving(r.ok);
    }

    async function poll() {
      if (!S.alive || S.busy || document.hidden || !dialog.hidden) return;
      try {
        const data = await getJSON(`${api}?head=${S.head || "none"}`);
        if (!S.alive || S.busy || data.unchanged || data.head === S.head) return;
        const latest = (data.commits || [])[0];
        applyRemote(data, true);
        if (latest) toast(t("{name} 剛存了新的一筆", { name: latest.author }));
      } catch {}
    }
    const pollTimer = setInterval(poll, POLL_MS);

    // ----- 操作 -----
    const toUnit = (px, py) => [(px - S.view.x) / S.view.s, (py - S.view.y) / S.view.s];
    function tap(px, py) {
      if (S.preview) return;
      const [x, y] = toUnit(px, py);
      if (S.adding) { addAt(x, y); return; }
      const hit = S.faces.filter((f) => { const b = f.box, w = b[2] - b[0], h = b[3] - b[1]; return inBox([b[0] - w * 0.12, b[1] - h * 0.25, b[2] + w * 0.12, b[3] + h * 0.1], x, y); })
        .sort((a, b) => (a.box[2] - a.box[0]) - (b.box[2] - b.box[0]))[0];
      if (hit) select(hit.id, hit.id !== S.sel);
      else if (S.sel) { S.sel = null; refresh(); }
    }
    // 找臉是同步的重運算（Safari 上要幾秒），先把「找臉中…」畫出來再算，算的時候別的點擊不收
    const painted = () => new Promise((ok) => requestAnimationFrame(() => setTimeout(ok, 30)));
    async function addAt(x, y) {
      if (S.finding) return;
      // 點在已經有的臉框裡（和平常點臉選取一樣，框外放寬一點）：不再找，直接選那張臉
      const existing = S.faces.filter((f) => { const b = f.box, w = b[2] - b[0], h = b[3] - b[1]; return inBox([b[0] - w * 0.12, b[1] - h * 0.25, b[2] + w * 0.12, b[3] + h * 0.1], x, y); })
        .sort((a, b) => (a.box[2] - a.box[0]) - (b.box[2] - b.box[0]))[0];
      if (existing) { select(existing.id, true); return; }
      S.finding = true; S.miss = false; setStatus(t("找臉中…")); refresh();
      let lm = null;
      try { await painted(); lm = findAt(S.img, S.vision, x, y); }
      catch (err) { console.error("findAt", err); }
      S.finding = false; setStatus("");
      if (lm) {
        // 找到的臉和已經有的臉重疊（框重疊夠多，或新框的中心落在舊框裡）：同一張臉，選它不新增
        const box = boxOf(lm), c = [(box[0] + box[2]) / 2, (box[1] + box[3]) / 2];
        const dup = S.faces.find((f) => iou(f.box, box) > 0.3 || inBox(f.box, c[0], c[1]));
        if (dup) { select(dup.id, true); return; }
        const face = { id: newId(), lm, box, ...blank(), saved: null, by: "" };
        S.faces.push(face);
        select(face.id, true);
        return;
      }
      S.miss = true; refresh();
      toast(t("這裡找不到臉。點在臉的正中間再試；臉被頭髮、手或道具遮住太多時抓不到"));
    }

    const pointers = new Map();
    let gesture = null;
    stage.addEventListener("pointerdown", (e) => {
      if (e.target.closest("button")) return;
      stage.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      const pts = [...pointers.values()];
      gesture = pts.length === 1 ? { kind: "pan", start: pts[0], last: pts[0], moved: false }
        : { kind: "pinch", d: dist(pts[0], pts[1]), c: mid(pts[0], pts[1]) };
    });
    stage.addEventListener("pointermove", (e) => {
      if (!pointers.has(e.pointerId) || !gesture) return;
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      const pts = [...pointers.values()], rect = stage.getBoundingClientRect();
      if (gesture.kind === "pan" && pts.length === 1) {
        if (!gesture.moved && dist(pts[0], gesture.start) < 5) return;
        gesture.moved = true;
        S.view.x += pts[0][0] - gesture.last[0]; S.view.y += pts[0][1] - gesture.last[1]; gesture.last = pts[0];
        draw();
      } else if (gesture.kind === "pinch" && pts.length >= 2) {
        const d = dist(pts[0], pts[1]), c = mid(pts[0], pts[1]);
        S.view.x += c[0] - gesture.c[0]; S.view.y += c[1] - gesture.c[1];
        zoomAt(c[0] - rect.left, c[1] - rect.top, d / (gesture.d || d));
        gesture.d = d; gesture.c = c;
      }
    });
    const release = (e) => {
      if (!pointers.has(e.pointerId)) return;
      pointers.delete(e.pointerId);
      const g = gesture, rect = stage.getBoundingClientRect();
      gesture = pointers.size === 1 ? { kind: "pan", start: [...pointers.values()][0], last: [...pointers.values()][0], moved: true } : null;
      if (e.type === "pointerup" && g && g.kind === "pan" && !g.moved) tap(e.clientX - rect.left, e.clientY - rect.top);
    };
    stage.addEventListener("pointerup", release);
    stage.addEventListener("pointercancel", release);
    stage.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = stage.getBoundingClientRect();
      zoomAt(e.clientX - rect.left, e.clientY - rect.top, Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0015)));
    }, { passive: false });

    const showOriginal = (on) => { if (S.original !== on) { S.original = on; refresh(); } };
    compare.addEventListener("pointerdown", (e) => { e.preventDefault(); showOriginal(true); });
    for (const type of ["pointerup", "pointerleave", "pointercancel"]) compare.addEventListener(type, () => showOriginal(false));
    fitBtn.onclick = () => fit();
    saveTop.onclick = () => commit(false);
    saveFoot.onclick = () => commit(false);
    // 還原這張臉 = 丟掉這次還沒存的修改，回到上次存檔的樣子（沒存過就是原圖）。要連存過的也清掉用「全部歸零」
    reset.onclick = () => { const f = selected(); if (!f || S.preview) return; remember([f]); fromSaved(f); remesh(); refresh(); };
    zeroBtn.onclick = () => { const f = selected(); if (!f || S.preview) return; remember([f]); Object.assign(f, blank()); f.preset = null; remesh(); refresh(); };
    nameIn.addEventListener("input", () => nameIn.classList.remove("need"));

    onMaskReady = () => { if (S.alive) { S.painted.clear(); remesh(); } };      // 別人存的身體遮罩解碼好了：重畫

    function close(sure = false) {
      if (sure !== true) {
        // 正在存的時候，已經送出去的不算沒存；送出之後又改的才會不見
        const lost = S.sending ? changedSince(S.sending) : dirtyFaces();
        if (lost.length) { ask(t("還沒儲存的修改會不見，確定離開？"), t("離開"), () => close(true)); return; }
        if (S.busy) { ask(t("正在儲存。現在離開也會存完，沒存成功會在相簿頁告訴你。"), t("離開"), () => close(true)); S.leaving = dialog.firstChild; return; }
      }
      S.alive = false; current = null; onMaskReady = null;
      clearInterval(pollTimer);
      observer.disconnect();
      document.removeEventListener("keydown", onKey, true);
      if (S.renderer) S.renderer.destroy();
      root.remove();
      document.body.classList.remove("rt-open");
    }
    back.onclick = () => close();
    const onKey = (e) => {
      e.stopPropagation();          // 編輯器開著時，底下燈箱的方向鍵、Esc 不要動
      const typing = e.target instanceof Element && !!e.target.closest("input:not([type=range])");      // 正在打名字或說明
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z" && !typing) {
        e.preventDefault();
        if (e.shiftKey) step(S.redo, S.undo); else step(S.undo, S.redo);
        return;
      }
      if (e.key === "Escape" && !typing) { if (!dialog.hidden) return; if (S.preview) leavePreview(); else close(); }
    };
    document.addEventListener("keydown", onKey, true);
    const observer = new ResizeObserver(() => { const f = selected(); if (f && S.tab === SHAPE_TAB) focusBody(f); else if (f) focusFace(f); else fit(); });

    // ----- 開始 -----
    (async () => {
      setStatus(t("讀取照片…"));
      const img = new Image();
      img.src = `/media/${key}/p/${photo.id}`;        // 永遠從原圖開始變形
      const dataP = getJSON(api);
      const visionP = loadVision(vendor);
      visionP.catch(() => {});
      try { await img.decode(); } catch { setStatus(t("照片讀不到")); return; }
      if (!S.alive) return;
      S.img = img; S.asp = img.naturalHeight / img.naturalWidth;
      S.source = document.createElement("canvas");       // 原圖的像素：調色從這裡取
      S.source.width = img.naturalWidth; S.source.height = img.naturalHeight;
      S.source.getContext("2d", { willReadFrequently: true }).drawImage(img, 0, 0);
      S.renderer = createRenderer(canvas, img, S.asp);
      if (!S.renderer) { setStatus(t("這個瀏覽器不支援修容（需要 WebGL）")); return; }
      observer.observe(stage);
      fit(); remesh();
      let data;
      try { data = await dataP; } catch { setStatus(t("讀不到修容紀錄")); return; }
      if (!S.alive) return;
      applyRemote(data, false);      // 先把別人修好的畫出來
      setStatus(t("載入找臉的模型…（第一次比較久）"));
      let vision;
      try { vision = await visionP; } catch { setStatus(t("找臉的模型載入失敗，重新整理再試")); return; }
      if (!S.alive) return;
      S.vision = vision;
      const found = await detectFaces(img, vision, (i, n) => setStatus(t("找臉中… {p}%", { p: Math.round(i / n * 100) })), () => S.alive);
      if (!S.alive) return;
      for (const lm of found) {
        const box = boxOf(lm), known = S.faces.find((f) => iou(f.box, box) > 0.4);
        if (known) { if (!known.lm) { known.lm = lm; } }
        else S.faces.push({ id: newId(), lm, box, ...blank(), saved: null, by: "" });
      }
      for (const f of S.faces) if (!f.lm) await locate(f.id);
      backfill();
      toast(S.faces.length ? t("找到 {n} 張臉", { n: S.faces.length }) : "");
      refresh();
    })();
    refresh();
  }

  window.CulldropRetouch = { open, engine };
})();
