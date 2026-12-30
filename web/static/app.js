// Culldrop 返圖頁：只給客戶看圖、下載。依星等分段可收合、無間隙 justified 排版、相機篩選。
(() => {
  const key = location.pathname.split("/").filter(Boolean).pop();
  const api = `/api/share/${key}`;
  const main = document.getElementById("main");
  const chipsEl = document.getElementById("chips");
  const metaEl = document.getElementById("meta");
  const dlAll = document.getElementById("dl-all");
  const rowHeight = () => (window.innerWidth < 640 ? 110 : 240);
  const camColors = ["#5B6CFF", "#F08A3C", "#4CC38A", "#A66CFF", "#FF6CB5", "#3CC7C0", "#F7B500", "#FF5C5C"];

  let album = null, cameraFilter = null, open = { 5: true, 4: true, 3: false, 2: false, 1: false }, visible = [];

  // 無間隙 justified：每格 flex-grow = 長寬比；整列等高、左右滿版；最後一列照片少時靠左不拉伸
  function justify(ratios, width, target) {
    const rows = []; let cur = [], sum = 0;
    const flush = (stretch) => {
      if (!cur.length) return;
      const h = stretch ? width / sum : target;
      rows.push({ h, cells: cur.map(i => ({ i, w: ratios[i] * h })) , stretch });
      cur = []; sum = 0;
    };
    ratios.forEach((r, i) => { cur.push(i); sum += r; if (sum * target >= width) flush(true); });
    flush(sum * target / width >= 0.6);
    return rows;
  }

  // app 傳上來的調色預覽（look）有 p（長邊 2048）和 t/s 縮圖、寬高是裁切後的，是 app 自己算的、顏色一定對：格子和大圖都用它。
  // 伺服器的調色版（render）是照配方另外算的全尺寸，下載用；沒有 look 的照片大圖才用它
  const hasLook = (p) => !!(p.develop && p.look && p.look_ready);
  function ratio(p) {
    if (hasLook(p) && p.look_w && p.look_h) return p.look_w / p.look_h;
    return p.w && p.h ? p.w / p.h : 1.5;
  }
  // 修過的照片（p.retouch = 現在用的那一筆紀錄）顯示修容後的版本；original 時一律給原圖
  function media(p, kind, original) {
    return p.retouch && !original && kind !== "raw" ? `/media/${key}/retouch/${p.retouch}/${kind}/${p.id}` : `/media/${key}/${kind}/${p.id}`;
  }
  const thumb = (p, kind) => hasLook(p) ? `/media/${key}/look/${p.look}/${kind}/${p.id}` : media(p, kind);
  const lookUrl = (p) => `/media/${key}/look/${p.look}/p/${p.id}`;
  // ?v=：調色版重做過（管線改版、照 app 的預覽校正過）網址就不一樣，瀏覽器不會拿舊的快取
  const renderUrl = (p, kind) => `/media/${key}/render/${p.look}/${kind}/${p.id}${p.render_v ? "?v=" + p.render_v : ""}`;

  // 伺服器的調色版：GET 只查、POST 排隊。同時只算一張，所以要排隊等、每 1.5 秒問一次
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const renders = new Map();   // photo id → 最後一次查到的狀態
  // 調色版做不出來的那張，ZIP 裡不會有 _edit.jpg：下載選單的個數要跟著少
  // 相簿 API 每張有調色的照片帶 render_state，一打開就知道；之後查到的狀態（renders）比較新，以它為準
  const renderFailed = (p) => !!p.develop && (renders.get(p.id)?.state || p.render_state) === "failed";
  function noteRender(p, s) {
    const was = renderFailed(p);
    renders.set(p.id, s);
    if (was !== renderFailed(p) && album) renderMenu();
  }
  async function renderStatus(p, queue) {
    const r = await fetch(`${api}/render/${p.id}`, queue ? { method: "POST" } : undefined);
    if (!r.ok) throw new Error(r.status);
    const s = await r.json();
    if (s.look) p.look = s.look;
    if (s.state === "done") { p.render_ready = true; if (s.tag) p.render_v = s.tag; }
    noteRender(p, s);
    return s;
  }
  /** 排隊並等到做好或失敗；alive() 變 false 就不等了（回最後的狀態） */
  async function ensureRender(p, onState, alive = () => true) {
    let s = await renderStatus(p, false);
    if (s.state === "none") s = await renderStatus(p, true);
    onState && onState(s);
    while ((s.state === "queued" || s.state === "rendering") && alive()) {
      await sleep(1500);
      if (!alive()) break;
      s = await renderStatus(p, false);
      onState && onState(s);
    }
    return s;
  }
  const skippedNames = { clarity: "清晰度", dehaze: "去朦朧", glow: "光暈", vignette: "暗角", sharpen: "銳利化",
    luminanceNoise: "明度雜訊", colorNoise: "色彩雜訊", denoise: "AI 降噪", masks: "局部調整", temperature: "色溫", tint: "色調" };
  const skippedText = (list) => t("部分效果（{list}）要在 app 裡才看得到", { list: list.map(k => t(skippedNames[k] || k)).join(t("、")) });
  function camName(k) { return (album.cameras && album.cameras[k]) || (k ? k.slice(-6) : ""); }

  let renderedWidth = 0;
  function render() {
    const photos = album.photos.filter(p => !cameraFilter || p.camera === cameraFilter);
    visible = [];
    metaEl.textContent = `${album.title}${album.shoot_date ? " · " + album.shoot_date.replace(/-/g, "_") : ""} · ${photoCount(photos.length)}`;
    document.title = `${album.title} · ${document.title.split(" · ").pop()}`;
    main.innerHTML = "";
    if (!photos.length) { main.innerHTML = `<div class="empty">${t("還沒有照片")}</div>`; return; }
    const width = main.clientWidth || window.innerWidth;
    renderedWidth = width;
    for (let s = 5; s >= 1; s--) {
      const list = photos.filter(p => Math.min(5, Math.max(1, p.stars || 1)) === s)
        .sort((a, b) => (a.taken_at || "").localeCompare(b.taken_at || "") || a.name.localeCompare(b.name));
      if (!list.length) continue;
      const head = document.createElement("div");
      head.className = "section-head" + (open[s] ? "" : " closed");
      head.innerHTML = `<span class="stars">${"★".repeat(s)}</span><span class="count">${photoCount(list.length)}</span><span class="arrow">⌃</span>`;
      head.onclick = () => { open[s] = !open[s]; render(); };
      main.appendChild(head);
      if (!open[s]) continue;
      const grid = document.createElement("div"); grid.className = "grid";
      const rows = justify(list.map(ratio), width, rowHeight());
      for (const row of rows) {
        const rowEl = document.createElement("div"); rowEl.className = "row" + (row.stretch ? "" : " last");
        rowEl.style.height = row.h + "px";
        for (const c of row.cells) {
          const p = list[c.i]; const idx = visible.push(p) - 1;
          const a = document.createElement("a");
          a.className = "tile" + (p.retouch || p.develop ? " retouched" : ""); a.href = media(p, "p"); a.style.width = c.w + "px"; a.style.height = row.h + "px";
          const img = document.createElement("img"); img.loading = "lazy"; img.decoding = "async";
          img.src = thumb(p, rowHeight() > 200 ? "t" : "s"); img.alt = "";
          img.onload = () => img.classList.add("ok");
          a.appendChild(img);
          a.onclick = (e) => { e.preventDefault(); openLightbox(idx); };
          rowEl.appendChild(a);
        }
        grid.appendChild(rowEl);
      }
      main.appendChild(grid);
    }
  }

  function renderChips() {
    const cams = [];
    for (const p of album.photos) if (p.camera && !cams.includes(p.camera)) cams.push(p.camera);
    chipsEl.innerHTML = "";
    if (cams.length < 2) return;
    const mk = (label, k, color) => {
      const b = document.createElement("button"); b.className = "chip" + (cameraFilter === k ? " on" : "");
      b.innerHTML = (color ? `<span class="dot" style="background:${color}"></span>` : "") + label;
      b.onclick = () => { cameraFilter = k; renderChips(); render(); };
      chipsEl.appendChild(b);
    };
    mk(t("全部"), null, null);
    cams.forEach((k, i) => mk(camName(k), k, camColors[i % camColors.length]));
  }

  // 存到 iOS「照片」：<a download> 只會進「檔案」App，要用分享面板的「儲存影像」。
  // 只有 HTTPS 有 navigator.share；其他情況退回一般下載。
  const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const canSaveToPhotos = (() => {
    if (!isIOS || !navigator.share || !navigator.canShare) return false;
    try { return navigator.canShare({ files: [new File([new Uint8Array(1)], "x.jpg", { type: "image/jpeg" })] }); }
    catch { return false; }
  })();
  const jpgName = (n) => /\.jpe?g$/i.test(n || "") ? n : `${(n || "photo").replace(/\.[^.]+$/, "")}.jpg`;
  const saveName = (p, original) => p.retouch && !original ? `${(p.name || "photo").replace(/\.[^.]+$/, "")}_retouch.jpg` : jpgName(p.name);

  const editName = (n) => `${(n || "photo").replace(/\.[^.]+$/, "")}_edit.jpg`;
  /** 要下載哪個檔：有調色就等伺服器的調色版做好（做不出來退回修容版／原圖） */
  async function fileFor(p, original) {
    if (p.develop && !original) {
      const s = await ensureRender(p);
      if (s.state === "done" && s.urls) return { url: s.urls.o, name: editName(p.name) };
    }
    return { url: media(p, "o", original), name: saveName(p, original) };
  }

  async function fetchFiles(photos, onProgress, o = XP_DEFAULT, src = "edit") {
    const files = [];
    for (const p of photos) {
      let f = await shapedFile(p, o, src), r = await fetch(f.url);
      if (xpRejected(r, o)) { o = XP_DEFAULT; f = await shapedFile(p, o, src); r = await fetch(f.url); }
      if (!r.ok) throw new Error(r.status);
      files.push(new File([await r.blob()], f.name, { type: "image/jpeg" }));
      onProgress && onProgress(files.length);
    }
    return files;
  }

  /** ok / cancel / needTap：下載太久瀏覽器不認這是使用者按的，要再按一次 */
  async function shareFiles(files) {
    try { await navigator.share({ files }); return "ok"; }
    catch (e) {
      if (e.name === "AbortError") return "cancel";
      if (e.name === "NotAllowedError") return "needTap";
      throw e;
    }
  }

  /** 分享面板一次塞太多會失敗：每批最多 20 張、200MB */
  function batches(photos, maxCount = 20, maxBytes = 2e8) {
    const out = []; let cur = [], size = 0;
    for (const p of photos) {
      if (cur.length && (cur.length >= maxCount || size + (p.bytes || 0) > maxBytes)) { out.push(cur); cur = []; size = 0; }
      cur.push(p); size += p.bytes || 0;
    }
    if (cur.length) out.push(cur);
    return out;
  }

  // ---------- 下載前的輸出設定 ----------
  // 尺寸（原尺寸／FB 優化輸出：長邊 2048）、比例（從正中間裁）、相機資訊邊框。和 app 的「輸出」同一套，
  // 伺服器照設定做（/shaped/<key>/<id>），預覽是同一個網址加 preview=1。設定記在這台瀏覽器。
  const XP_KEY = "culldrop.export";
  const XP_DEFAULT = Object.freeze({ size: "original", aspect: "original", frame: "none", lens: true, date: true });
  // 每一組能選的值（要和伺服器 /shaped、/export 認得的一樣；不認得的伺服器回 400）
  const XP_CHOICES = { size: ["original", "fb"], aspect: ["original", "4x5", "1x1", "2x3", "9x16"], frame: ["none", "bar", "barDark", "gallery"] };
  /** 存著的設定可能是舊版或壞掉的：不在選項裡的那一組換回預設 */
  const xpClean = (raw) => {
    const o = { ...XP_DEFAULT };
    if (raw && typeof raw === "object") {
      for (const k in XP_CHOICES) if (XP_CHOICES[k].includes(raw[k])) o[k] = raw[k];
      for (const k of ["lens", "date"]) if (typeof raw[k] === "boolean") o[k] = raw[k];
    }
    return o;
  };
  let xpOpts = (() => {
    let text = null, raw = null;
    try { text = localStorage.getItem(XP_KEY); raw = JSON.parse(text || "null"); } catch {}
    const o = xpClean(raw);
    // 有換掉東西就寫回去，下次不用再修一次
    try { if (text != null && text !== JSON.stringify(o)) localStorage.setItem(XP_KEY, JSON.stringify(o)); } catch {}
    return o;
  })();
  const isPlain = (o) => o.size === "original" && o.aspect === "original" && o.frame === "none";
  /** 伺服器不認得送出去的設定（400，例如頁面比伺服器新）：存著的清掉、回到預設，呼叫的人用預設再送一次 */
  let xpWasReset = false;
  const xpResetNote = () => { const s = document.createElement("span"); s.textContent = t("這組輸出設定現在用不了，已改用預設值。"); return s; };
  function xpRejected(r, o) {
    if (r.status !== 400 || isPlain(o)) return false;
    xpOpts = { ...XP_DEFAULT }; xpWasReset = true;
    try { localStorage.removeItem(XP_KEY); } catch {}
    showNotice([xpResetNote()]);
    return true;
  }
  const shapeQuery = (o) => `size=${o.size}&aspect=${o.aspect}&frame=${o.frame}&lens=${o.lens ? 1 : 0}&date=${o.date ? 1 : 0}`;
  const shapedUrl = (p, src, o, preview) => `/shaped/${key}/${p.id}?src=${src}&${shapeQuery(o)}${preview ? "&preview=1" : ""}`;
  const isEdited = (p) => !!(p.retouch || p.develop);
  /** 要下載的檔：設定沒動就是原本的那一個；有動就要伺服器照設定做的（調色版要先做好才能裁） */
  async function shapedFile(p, o, src) {
    if (isPlain(o)) return fileFor(p, src === "orig");
    if (src !== "orig" && p.develop) await ensureRender(p);
    // 檔名跟伺服器一致：來源是原圖（選原檔、沒編輯過、調色版做不出來又沒修容）用原檔名，其他才是 _edit.jpg
    const fromOriginal = src === "orig" || !isEdited(p) || (renderFailed(p) && !p.retouch);
    return { url: shapedUrl(p, src, o), name: fromOriginal ? p.name : editName(p.name) };
  }

  // 輸出寬高（shape.py output_size 的 JS 版），只拿來顯示
  const XP_ASPECTS = { original: 0, "4x5": 4 / 5, "1x1": 1, "2x3": 2 / 3, "9x16": 9 / 16 };
  function outputSize(w, h, o) {
    const r = XP_ASPECTS[o.aspect];
    if (r) { const target = h >= w ? r : 1 / r; if (w / h > target) w = Math.round(h * target); else h = Math.round(w / target); }
    const u = Math.min(w, h);
    if (o.frame === "bar" || o.frame === "barDark") h += Math.round(u * 0.12);
    else if (o.frame === "gallery") { const side = Math.round(u * 0.045); w += side * 2; h += side + Math.round(u * 0.17); }
    if (o.size === "fb" && Math.max(w, h) > 2048) { const k = 2048 / Math.max(w, h); w = Math.round(w * k); h = Math.round(h * k); }
    return [w, h];
  }

  const xp = document.getElementById("xp"), xpImg = document.getElementById("xp-img"), xpWait = document.getElementById("xp-wait");
  const xpControls = document.getElementById("xp-controls"), xpGo = document.getElementById("xp-go");
  let xpCtx = null, xpSeq = 0, xpTimer = null;
  const xpInfoNote = document.createElement("p"); xpInfoNote.className = "xp-note";
  xpInfoNote.textContent = t("這張照片沒有相機資訊（可能是截圖或被清掉了），邊框上不會有字。"); xpInfoNote.hidden = true;
  /** ctx：{ title, goLabel, photos, src, go(o, src) } */
  function openExport(ctx) {
    xpCtx = { ...ctx, src: ctx.photos.some(isEdited) ? (ctx.src || "edit") : "orig" };
    document.getElementById("xp-title").textContent = ctx.title;
    xpGo.textContent = ctx.goLabel;
    xpImg.removeAttribute("src");
    xpControlsRender();
    xpPreview(0);
    xp.hidden = false;
  }
  function closeExport() { xp.hidden = true; xpCtx = null; xpSeq++; }
  function xpRow(items, cur, pick) {
    const row = document.createElement("div"); row.className = "xp-row";
    for (const [value, label] of items) {
      const b = document.createElement("button"); b.type = "button"; b.textContent = label;
      if (value === cur) { b.className = "on"; b.setAttribute("aria-pressed", "true"); }
      b.onclick = () => pick(value);
      row.append(b);
    }
    return row;
  }
  function xpLabel(text, right) {
    const d = document.createElement("div"); d.className = "xp-label"; d.textContent = text;
    if (right) { const s = document.createElement("span"); s.textContent = right; d.append(s); }
    return d;
  }
  function xpSet(patch) {
    xpOpts = { ...xpOpts, ...patch }; xpWasReset = false;
    try { localStorage.setItem(XP_KEY, JSON.stringify(xpOpts)); } catch {}
    xpControlsRender(); xpPreview(250);
  }
  function xpControlsRender() {
    const c = xpCtx, o = xpOpts, nodes = [];
    if (c.photos.some(isEdited)) {
      nodes.push(xpLabel(t("用哪一種")));
      nodes.push(xpRow([["edit", t("編輯後")], ["orig", t("原圖")]], c.src, (v) => { c.src = v; xpControlsRender(); xpPreview(0); }));
    }
    // 只有一張、而且知道全尺寸多大（原圖，或沒有裁過的編輯）才寫輸出寬高
    const p = c.photos[0];
    let out = "";
    if (c.photos.length === 1 && p.w && p.h && (c.src === "orig" || !hasLook(p) || Math.abs(ratio(p) - p.w / p.h) < 0.01)) {
      const [w, h] = outputSize(p.w, p.h, o); out = t("輸出 {w}×{h}", { w, h });
    }
    nodes.push(xpLabel(t("尺寸"), out));
    nodes.push(xpRow([["original", t("原尺寸")], ["fb", t("FB 優化輸出")]], o.size, (v) => xpSet({ size: v })));
    nodes.push(xpLabel(t("比例")));
    nodes.push(xpRow([["original", t("原比例")], ["4x5", "4:5"], ["1x1", "1:1"], ["2x3", "2:3"], ["9x16", "9:16"]], o.aspect, (v) => xpSet({ aspect: v })));
    nodes.push(xpLabel(t("邊框")));
    nodes.push(xpRow([["none", t("不加")], ["bar", t("白色資訊列")], ["barDark", t("黑色資訊列")], ["gallery", t("白框")]], o.frame, (v) => xpSet({ frame: v })));
    if (o.frame !== "none") {
      const tg = document.createElement("div"); tg.className = "xp-toggles";
      for (const [k, label] of [["lens", t("鏡頭")], ["date", t("日期")]]) {
        const l = document.createElement("label"); const i = document.createElement("input"); i.type = "checkbox"; i.checked = !!o[k];
        i.onchange = () => xpSet({ [k]: i.checked });
        l.append(i, document.createTextNode(label)); tg.append(l);
      }
      nodes.push(tg);
    }
    const notes = [];
    if (xpWasReset) notes.push(t("這組輸出設定現在用不了，已改用預設值。"));
    if (o.size === "fb") notes.push(t("FB 優化輸出：整張（含邊框）長邊 2048，上傳 Facebook 不會再被縮小。"));
    if (c.photos.length > 1) notes.push(t("共 {n} 張，每張都套同一組設定；比例從每張的正中間裁。", { n: c.photos.length }));
    if (c.photos.length > 1 && c.src === "edit" && c.photos.some(isEdited) && !c.photos.every(isEdited)) notes.push(t("「編輯後」：沒編輯過的照片用原圖。"));
    for (const n of notes) { const pEl = document.createElement("p"); pEl.className = "xp-note"; pEl.textContent = n; nodes.push(pEl); }
    xpInfoNote.hidden = true;
    nodes.push(xpInfoNote);
    xpControls.replaceChildren(...nodes);
  }
  /** 預覽用第一張；調色版要先做好（伺服器同時只算一張，可能要等一下） */
  function xpPreview(delay) {
    clearTimeout(xpTimer);
    const seq = ++xpSeq;
    xpTimer = setTimeout(async () => {
      const c = xpCtx; if (!c) return;
      const p = c.photos[0], alive = () => seq === xpSeq;
      let o = { ...xpOpts };
      xpWait.hidden = false; xpWait.textContent = t("預覽產生中…");
      try {
        if (c.src === "edit" && p.develop && !hasLook(p)) {
          xpWait.textContent = t("調色中…");
          await ensureRender(p, null, alive);
          if (!alive()) return;
        }
        let r = await fetch(shapedUrl(p, c.src, o, true));
        if (!alive()) return;
        // 伺服器不認得這組設定：面板換回預設、用預設再出一次預覽
        if (xpRejected(r, o)) { o = { ...xpOpts }; xpControlsRender(); r = await fetch(shapedUrl(p, c.src, o, true)); }
        if (!r.ok) throw new Error(r.status);
        const blob = await r.blob();
        if (!alive()) return;
        if (xpImg.src.startsWith("blob:")) URL.revokeObjectURL(xpImg.src);
        xpImg.src = URL.createObjectURL(blob);
        xpWait.hidden = true;
        // 邊框上沒字可寫：說一聲（只看第一張）
        const noInfo = o.frame !== "none" && r.headers.get("X-Culldrop-Shot-Info") === "0";
        xpInfoNote.hidden = !noInfo;
      } catch { if (alive()) xpWait.textContent = t("預覽產生不出來"); }
    }, delay);
  }
  document.getElementById("xp-cancel").onclick = closeExport;
  xp.onclick = (e) => { if (e.target === xp) closeExport(); };
  xpGo.onclick = () => { const c = xpCtx, o = { ...xpOpts }; if (!c) return; closeExport(); c.go(o, c.src); };

  // 燈箱
  const lb = document.getElementById("lightbox"), lbImg = document.getElementById("lb-img");
  const lbDl = document.getElementById("lb-dl");
  const lbOrig = document.getElementById("lb-orig"), lbRetouch = document.getElementById("lb-retouch");
  const lbNote = document.getElementById("lb-note");
  let cur = -1, lbFiles = null, lbBusy = false, lbOriginal = false;
  // 下載鈕：先開輸出設定（尺寸、比例、邊框），確定了才下載／存到照片
  lbDl.addEventListener("click", async (e) => {
    e.preventDefault();
    if (lbDl.getAttribute("aria-disabled") === "true" || lbBusy) return;   // 調色版還在做、或正在下載
    const photo = visible[cur];
    if (lbFiles) {                // 上次下載好了、瀏覽器要使用者再按一次才能開分享面板
      try {
        const r = await shareFiles(lbFiles);
        if (r === "needTap") return;
        lbFiles = null; lbDl.textContent = dlLabel(visible[cur]);
      } catch { lbFiles = null; lbDl.textContent = t("下載失敗，再試一次"); }
      return;
    }
    openExport({ title: canSaveToPhotos ? t("存到照片") : t("下載"), goLabel: canSaveToPhotos ? t("存到照片") : t("下載"),
                 photos: [photo], src: lbOriginal ? "orig" : "edit", go: (o, src) => downloadOne(photo, o, src) });
  });
  async function downloadOne(photo, o, src) {
    lbBusy = true; lbDl.textContent = t("下載中…");
    try {
      if (canSaveToPhotos) {
        lbFiles = await fetchFiles([photo], null, o, src);
        lbBusy = false;
        if (visible[cur] !== photo) { lbFiles = null; return; }   // 下載時翻到別張了
        const r = await shareFiles(lbFiles);
        if (r === "needTap") { lbDl.textContent = t("點一下存到照片"); return; }
        lbFiles = null;
      } else {
        const f = await shapedFile(photo, o, src);
        const a = document.createElement("a"); a.href = f.url; a.setAttribute("download", f.name);
        document.body.append(a); a.click(); a.remove();
        lbBusy = false;
      }
      if (visible[cur] === photo) lbDl.textContent = dlLabel(photo);
    } catch {
      lbBusy = false; lbFiles = null; lbDl.textContent = t("下載失敗，再試一次");
    }
  }
  const showsEdit = (p) => p.develop && !lbOriginal && renders.get(p.id)?.state === "done";
  const dlLabel = (p) => canSaveToPhotos ? t("存到照片") : showsEdit(p) ? t("下載調色版") : t("下載 JPG");
  function setNote(text, warn) { lbNote.textContent = text || ""; lbNote.hidden = !text; lbNote.classList.toggle("warn", !!warn); }
  // 調色版的狀態套到燈箱：做好換圖和下載、在做顯示進度、失敗退回修容版／原圖
  function applyRender(p, s) {
    if (visible[cur] !== p || lbOriginal) return;
    const pending = s.state === "queued" || s.state === "rendering";
    const exact = hasLook(p);    // 畫面上已經是 app 算的那一張：伺服器的調色版只管下載
    if (s.state === "done" && s.urls) {
      if (!exact && !lbImg.src.endsWith(s.urls.p)) lbImg.src = s.urls.p;
      lbDl.href = s.urls.o;
      const list = s.skipped && s.skipped.length ? s.skipped.map(k => t(skippedNames[k] || k)).join(t("、")) : "";
      setNote(!list ? "" : exact ? t("下載的調色版不含部分效果（{list}），完整的請在 app 輸出", { list }) : skippedText(s.skipped));
    } else if (pending) {
      setNote(exact ? "" : s.state === "queued" ? t("排隊等候調色…") : t("調色中…"));
    } else {
      lbDl.href = media(p, "o");
      setNote(s.state !== "failed" ? "" : exact ? t("全尺寸的調色版做不出來，下載的會是沒調色的")
        : p.retouch ? t("調色版做不出來，先顯示修容版") : t("調色版做不出來，先顯示原圖"), true);
    }
    if (pending) lbDl.setAttribute("aria-disabled", "true"); else lbDl.removeAttribute("aria-disabled");
    lbDl.classList.toggle("busy", pending);
    if (!lbBusy && !lbFiles) lbDl.textContent = pending ? t("調色中…") : dlLabel(p);
  }
  function openLightbox(i, original) {
    cur = i; const p = visible[i];
    lbOriginal = !!original && !!(p.retouch || p.develop);
    const known = renders.get(p.id);
    const ready = p.develop && !lbOriginal && (p.render_ready || known?.state === "done");
    lbImg.src = !lbOriginal && hasLook(p) ? lookUrl(p) : ready ? renderUrl(p, "p") : media(p, "p", lbOriginal);
    document.getElementById("lb-name").textContent = p.name;
    const info = [p.taken_at ? p.taken_at.slice(11, 16) : "", p.camera ? camName(p.camera) : "", p.stars ? "★".repeat(p.stars) : ""].filter(Boolean).join(" · ");
    document.getElementById("lb-info").textContent = info;
    lbDl.href = ready ? renderUrl(p, "o") : media(p, "o", lbOriginal);
    lbOrig.hidden = !(p.retouch || p.develop);
    lbOrig.textContent = lbOriginal ? (p.develop ? t("看調色版") : t("看修容版")) : t("看原圖");
    lbRetouch.hidden = !(album.retouch && window.CulldropRetouch);
    lbFiles = null; lbBusy = false;
    lbDl.removeAttribute("aria-disabled"); lbDl.classList.remove("busy");
    lbDl.textContent = canSaveToPhotos ? t("存到照片") : ready ? t("下載調色版") : t("下載 JPG");
    setNote("");
    const raw = document.getElementById("lb-raw"); raw.hidden = !p.raw_name; raw.href = `/media/${key}/raw/${p.id}`;
    lb.hidden = false;
    if (p.develop && !lbOriginal) {
      if (known && known.look === p.look && (known.state === "done" || known.state === "failed")) applyRender(p, known);
      else ensureRender(p, (s) => applyRender(p, s), () => visible[cur] === p && !lb.hidden && !lbOriginal)
        .catch(() => applyRender(p, { state: "failed" }));
    }
  }
  lbOrig.onclick = (e) => { e.preventDefault(); openLightbox(cur, !lbOriginal); };
  // 修容：存了新的一筆（或還原成原圖）就換成那一版，縮圖和燈箱一起更新
  lbRetouch.onclick = () => {
    const photo = visible[cur];
    window.CulldropRetouch.open({
      key, photo, vendor: album.retouch.vendor,
      onChange: (commit) => {
        if ((photo.retouch || null) === commit) return;
        const wasEdited = isEdited(photo);
        photo.retouch = commit;
        // 調色版做在修容後的圖上：修容換了，伺服器的 look 也換了，舊的調色版和 app 預覽都不能用
        const couldPick = !!xpCtx && xpCtx.photos.some(p => p === photo ? wasEdited : isEdited(p));
        renders.delete(photo.id); delete photo.render_state; photo.render_ready = false; photo.look_ready = false;
        if (unsaved.delete(photo)) showUnsaved();
        // 存檔送出後人就離開的話，這裡會晚幾秒才叫到：客人可能在捲相簿、翻到別張、開著輸出面板，都不能打斷
        const y = window.scrollY;
        render(); renderMenu();
        if (window.scrollY !== y) window.scrollTo(0, y);
        if (!lb.hidden && visible[cur] === photo) openLightbox(cur);
        if (xpCtx && xpCtx.photos.includes(photo)) {
          if (!xpCtx.photos.some(isEdited)) xpCtx.src = "orig";
          else if (!couldPick) xpCtx.src = "edit";       // 剛剛還沒有「編輯後」可以選，不是他自己選原圖的
          xpControlsRender(); xpPreview(0);
        }
      },
      onSaveFailed: ({ conflict }) => { unsaved.set(photo, conflict); showUnsaved(); },
    });
  };
  // 離開修容面板之後才知道沒存成功的照片：提示浮在最上面（這時燈箱多半還開著），按 × 或那張重新存好才收掉
  const unsaved = new Map(), unsavedEl = document.getElementById("unsaved"), unsavedText = document.getElementById("unsaved-text");
  function showUnsaved() {
    const names = (conflict) => [...unsaved].filter(([, c]) => c === conflict).map(([p]) => p.name).join(t("、"));
    const failed = names(false), beaten = names(true);
    unsavedText.textContent = [failed && t("{names} 的修容沒有存成功，請打開再修一次。", { names: failed }),
      beaten && t("{names} 的修容沒有存進去：有人先改了同一張臉。請打開看現在的樣子再修。", { names: beaten })].filter(Boolean).join(" ");
    unsavedEl.hidden = !unsaved.size;
  }
  document.getElementById("unsaved-close").onclick = () => { unsaved.clear(); showUnsaved(); };
  document.getElementById("lb-close").onclick = () => { lb.hidden = true; };
  document.getElementById("lb-prev").onclick = () => openLightbox((cur - 1 + visible.length) % visible.length);
  document.getElementById("lb-next").onclick = () => openLightbox((cur + 1) % visible.length);
  lb.onclick = (e) => { if (e.target === lb) lb.hidden = true; };
  // 手指左右滑換張（和箭頭同一個動作，頭尾會繞回去）。只認單指、快、明顯橫向的一劃：
  // 雙指（縮放）、頁面已放大（在拖畫面）、從底部工具列或修容畫面開始的都不算；不攔預設行為，上下捲動照舊。
  let swipe = null;
  const zoomed = () => (window.visualViewport?.scale || 1) > 1.02;
  lb.addEventListener("touchstart", (e) => {
    const el = e.target;
    const onPhoto = el === lb || ["IMG", "VIDEO", "CANVAS"].includes(el.tagName);
    if (e.touches.length !== 1 || zoomed() || !xp.hidden || !onPhoto || el.closest(".lb-bar, .rt-stage, .rt-panel")) { swipe = null; return; }
    swipe = { x: e.touches[0].clientX, y: e.touches[0].clientY, t: Date.now() };
  }, { passive: true });
  lb.addEventListener("touchmove", (e) => { if (e.touches.length !== 1) swipe = null; }, { passive: true });
  lb.addEventListener("touchcancel", () => { swipe = null; }, { passive: true });
  lb.addEventListener("touchend", (e) => {
    const s = swipe; swipe = null;
    if (!s || e.touches.length || zoomed() || lb.hidden || visible.length < 2) return;
    const dx = e.changedTouches[0].clientX - s.x, dy = e.changedTouches[0].clientY - s.y;
    if (Math.abs(dx) < 48 || Math.abs(dx) < Math.abs(dy) * 1.5 || Date.now() - s.t > 800) return;
    document.getElementById(dx < 0 ? "lb-next" : "lb-prev").click();
  }, { passive: true });
  document.addEventListener("keydown", (e) => {
    if (!xp.hidden) { if (e.key === "Escape") closeExport(); return; }
    if (lb.hidden) return;
    if (e.key === "Escape") lb.hidden = true;
    if (e.key === "ArrowLeft") document.getElementById("lb-prev").click();
    if (e.key === "ArrowRight") document.getElementById("lb-next").click();
  });

  // 右上角的下載選單：全部 JPG / 全部 RAW / 全部，都是一個 ZIP
  const dlMenu = document.getElementById("dl-menu");
  const size = (b) => b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`;
  function closeMenu() { dlMenu.hidden = true; dlAll.setAttribute("aria-expanded", "false"); }
  function renderMenu() {
    const raws = album.photos.filter(p => p.raw_name);
    // ZIP 裡修過的照片原圖和 _retouch.jpg 都有（伺服器 share_zip），張數和大小要算進去；修容版的大小用原圖估
    // 調色版做不出來的只有原圖（已經知道失敗的才扣：開過那張，或打包過一次）
    const fixed = album.photos.filter(p => (p.retouch || p.develop) && !renderFailed(p));
    const jpgBytes = [...album.photos, ...fixed].reduce((s, p) => s + (p.bytes || 0), 0), rawBytes = raws.reduce((s, p) => s + (p.raw_bytes || 0), 0);
    const item = (label, fmt, n, bytes) => {
      const a = document.createElement("a");
      a.href = `/api/share/${key}/zip${fmt === "jpg" ? "" : `?fmt=${fmt}`}`;
      a.setAttribute("download", ""); a.dataset.fmt = fmt;
      a.innerHTML = `${label}<span>${fileCount(n)} · ${size(bytes)}</span>`;
      a.onclick = closeMenu;
      return a;
    };
    dlMenu.innerHTML = "";
    if (canSaveToPhotos) {
      const b = document.createElement("button");
      b.id = "dl-photos";
      b.innerHTML = `${t("存到照片")}<span>${t("{n} 張 JPG", { n: album.photos.length })}</span>`;
      b.onclick = () => {
        closeMenu();
        const photos = album.photos.filter(p => !cameraFilter || p.camera === cameraFilter);
        if (photos.length) openExport({ title: t("存到照片"), goLabel: t("開始"), photos, go: (o, src) => startJob(o, src) });
      };
      dlMenu.append(b);
    }
    // 全部 JPG 走 /export：伺服器先把調色版做好再打包（舊的 /zip 不會臨時算圖）
    const jpgAll = item(t("全部 JPG"), "jpg", album.photos.length + fixed.length, jpgBytes);
    jpgAll.onclick = (e) => {
      e.preventDefault(); closeMenu();
      openExport({ title: t("全部 JPG"), goLabel: t("打包"), photos: album.photos, go: (o, src) => startExport(o, src) });
    };
    dlMenu.append(jpgAll);
    if (raws.length) {
      dlMenu.append(item(t("全部 RAW"), "raw", raws.length, rawBytes));
      dlMenu.append(item(t("全部"), "all", album.photos.length + fixed.length + raws.length, jpgBytes + rawBytes));
    }
    if (isIOS) { const p = document.createElement("p"); p.textContent = t("ZIP 會存到「檔案」App"); dlMenu.append(p); }
  }
  document.addEventListener("click", (e) => { if (!e.target.closest(".dl-wrap")) closeMenu(); });

  // 整本存到照片：下載好一批就等使用者按一次（分享面板一定要使用者自己按）
  const dlCancel = document.getElementById("dl-cancel");
  let job = null, exp = null;
  const allLabel = () => t("下載 ▾");
  function endJob(text) { job = null; exp = null; dlCancel.hidden = true; dlAll.textContent = text || allLabel(); }

  // 頁首下面的提示列（打包結果）
  const notice = document.getElementById("notice");
  function showNotice(nodes) {
    notice.innerHTML = "";
    const close = document.createElement("button"); close.className = "notice-close"; close.textContent = "×";
    close.setAttribute("aria-label", t("關閉")); close.onclick = () => { notice.hidden = true; };
    notice.append(...nodes, close); notice.hidden = false;
  }
  // 打包：POST /export 拿 job，輪詢到 done（伺服器同時只算一張調色版），再下載 zip
  async function startExport(o = XP_DEFAULT, src = "edit") {
    if (job || exp) return;
    const mine = exp = {};
    notice.hidden = true; dlCancel.hidden = false; dlAll.textContent = t("準備打包…");
    try {
      // 有選輸出設定：每張只放一個檔（編輯後或原圖），照設定裁、加框、縮。
      // 設定全是預設：「編輯後」不帶參數（原檔＋編輯版），「原圖」要講明，不然編輯版也會一起放進去
      const post = (o) => fetch(`${api}/export?min_stars=0${isPlain(o) && src !== "orig" ? "" : `&src=${src}&${shapeQuery(o)}`}`, { method: "POST" });
      let r = await post(o);
      const reset = xpRejected(r, o);   // 伺服器不認得這組設定：用預設再送一次，不讓人卡在「再試一次」
      if (reset) { o = XP_DEFAULT; r = await post(o); }   // 後面的提示也照實際送出去的設定寫
      if (!r.ok) throw new Error(r.status);
      let s = await r.json();
      while (s.state !== "done") {
        if (exp !== mine) return;
        dlAll.textContent = t("打包中 {k}/{n}…", { k: s.done + s.failed.length, n: s.total });
        await sleep(1500);
        if (exp !== mine) return;
        r = await fetch(`${api}/export/${s.job}`);
        if (!r.ok) throw new Error(r.status);
        s = await r.json();
      }
      if (exp !== mine) return;
      endJob();
      const link = document.createElement("a"); link.href = s.zip; link.setAttribute("download", "");
      const nodes = [];
      if (s.failed.length) {
        for (const f of s.failed) {       // 記下來，下載選單的個數跟著扣
          const p = album.photos.find(x => x.id === f.id);
          if (p && p.develop) noteRender(p, { state: "failed", reason: f.reason, look: p.look });
        }
        const span = document.createElement("span");
        const names = { n: s.failed.length, names: s.failed.map(f => f.filename).join(t("、")) };
        // 有輸出設定時每張只有一個檔（原圖照設定裁、加框），不是「原檔」
        span.textContent = isPlain(o) ? t("{n} 張調色版做不出來，ZIP 裡只有原檔：{names}", names) : t("{n} 張調色版做不出來，ZIP 裡這幾張沒有調色：{names}", names);
        nodes.push(span);
      }
      if (reset) nodes.unshift(xpResetNote());
      const again = link.cloneNode(); again.textContent = t("沒有開始下載？點這裡"); nodes.push(again);
      showNotice(nodes);
      document.body.append(link); link.click(); link.remove();
    } catch { if (exp === mine) endJob(t("打包失敗，再試一次")); }
  }
  async function prepareBatch(j) {
    const list = j.list[j.i], mine = j;
    j.files = null;
    dlAll.textContent = t("下載第 {i}/{n} 批 {k}/{m}…", { i: j.i + 1, n: j.list.length, k: 0, m: list.length });
    try {
      const files = await fetchFiles(list, (k) => { if (job === mine) dlAll.textContent = t("下載第 {i}/{n} 批 {k}/{m}…", { i: j.i + 1, n: j.list.length, k, m: list.length }); }, j.o, j.src);
      if (job !== mine) return;
      j.files = files;
      dlAll.textContent = t("存第 {i}/{n} 批（{m} 張）", { i: j.i + 1, n: j.list.length, m: list.length });
    } catch { if (job === mine) endJob(t("下載失敗，再試一次")); }
  }
  function startJob(o = XP_DEFAULT, src = "edit") {
    const photos = album.photos.filter(p => !cameraFilter || p.camera === cameraFilter);
    if (!photos.length) return;
    job = { list: batches(photos), i: 0, files: null, total: photos.length, o, src };
    dlCancel.hidden = false;
    prepareBatch(job);
  }
  dlAll.addEventListener("click", async () => {
    if (exp) return;            // 打包中
    if (!job) {
      dlMenu.hidden = !dlMenu.hidden;
      dlAll.setAttribute("aria-expanded", String(!dlMenu.hidden));
      return;
    }
    if (!job.files) return;     // 還在下載
    const j = job;
    try {
      const r = await shareFiles(j.files);
      if (r !== "ok") return;   // 取消或要再按一次：這批留著
      j.i += 1;
      if (j.i >= j.list.length) endJob(t("已處理 {n} 張", { n: j.total }));
      else prepareBatch(j);
    } catch { endJob(t("下載失敗，再試一次")); }
  });
  dlCancel.addEventListener("click", () => endJob());
  // 手機瀏覽器網址列收合／展開也會觸發 resize（只有高度變），那時不必重排；只有寬度真的變了才重畫。
  let resizeTimer;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (album && (main.clientWidth || window.innerWidth) !== renderedWidth) render();
    }, 150);
  });

  fetch(api).then(r => { if (!r.ok) throw new Error(r.status); return r.json(); }).then(a => { album = a; renderChips(); render(); renderMenu(); })
    .catch(() => {     // 頁面開著的時候連結被停掉：和 error.html 同一段話
      main.innerHTML = `<div class="gone"><h1>${t("找不到這本相簿")}</h1><p>${t("這個連結不存在，或是已經停止分享。")}</p><p>${t("請確認網址有沒有貼完整，或請攝影師再傳一次連結。")}</p></div>`;
    });
})();
