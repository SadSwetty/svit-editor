/* Svit Subs — вікно. Логіка: доріжки → слова → перегляд/правка → вигляд → збірка в DaVinci. */
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const api = () => window.pywebview.api;
const PAL = ["#FFFFFF","#F4EBD0","#E2F55C","#FFD23F","#FF8A3D","#E0352B","#FF7AC6","#B79CFF","#2B3BE0","#5CE1E6","#7CE38B","#141414"];
const ACC = ["#E0352B","#FF8A3D","#FFD23F","#E2F55C","#FF7AC6","#B79CFF","#2B3BE0","#5CE1E6","#FFFFFF","#141414"];
const SPEED = {small: 0.10, medium: 0.22, "large-v3": 0.5};          // секунд роботи на секунду звуку
const MSIZE = {small: "0.5 ГБ", medium: "1.5 ГБ", "large-v3": "3 ГБ"};
const DEF_TS = {font:"",size:50,color:"#FFFFFF",outline:0,shadow:40,glow:0,halation:0,pos:"bottom",anim:"fade",anim_strength:50,anim_smooth:50,rap:0,accent:"#E0352B"};

const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function clock(t, tenth){ t = Math.max(0, t||0); const h = Math.floor(t/3600), m = Math.floor(t%3600/60), s = t%60;
  const ss = tenth ? s.toFixed(1).padStart(4,"0") : String(Math.floor(s)).padStart(2,"0");
  return (h ? h+":"+String(m).padStart(2,"0") : m) + ":" + ss }
function mins(sec){ return sec >= 90 ? "~" + Math.max(1, Math.round(sec/60)) + " хв" : "~" + Math.max(5, Math.round(sec)) + " с" }

const SV = {
  st: {}, tracks: [], cur: null, _smp: 0, img: {}, cueIdx: -1, v0: 0, dirty: true, saveT: 0, cueT: 0, rerT: 0, hasKey: false,
  ready: {}, recFor: null, queue: [],

  // ================================================================ старт
  async boot(){
    const r = await api().init();
    this.st = Object.assign({format:"9:16",fps:30,mode:"svit",density:"line",lang:"uk",whisper:"medium",kind:"speech",
      source:"auto",upper:false,punct:"keep",polish:false,res:"hd",model:"claude-sonnet-5-5",follow:true,zoom:30}, r.settings||{});
    this.st.text_style = Object.assign({}, DEF_TS, this.st.text_style||{});
    this.hasKey = r.has_key; this.ready = r.ready || {};
    $("#vertag").textContent = "v" + (r.version||"—");
    $("#nobridge").style.display = r.bridge ? "none" : "block";
    $("#lang").innerHTML = Object.entries(r.langs||{}).map(([k,v]) => `<option value="${k}">${esc(v)}</option>`).join("");
    this.tracks = r.tracks || [];
    this.bind();
    this.loadFonts();
    this.paintAll();
    if(this.tracks.length) this.select(this.tracks[0].id);
    this.queue = this.tracks.filter(t => !t.has_words && !(t.cues && t.cues.length) && !t.no_audio).map(t => t.id); this.next();
    if(r.bridge) this.scan(false);
    requestAnimationFrame(() => this.tick());
  },

  ts(){ return this.st.text_style },
  T(){ return this.tracks.find(t => t.id === this.cur) || null },
  save(){ clearTimeout(this.saveT); this.saveT = setTimeout(() => api().save_settings(this.st), 400) },
  toast(msg){ const t = $("#toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(this._tt); this._tt = setTimeout(() => t.classList.remove("on"), 3200) },

  bind(){
    const seg = (id, key, after) => $$(`#${id} button`).forEach(b => b.onclick = () => {
      let v = b.dataset.v; if(key === "fps" || key === "zoom") v = +v;
      this.st[key] = v; this.paintAll(); this.save(); after && after(v) });
    seg("source", "source", () => this.autoResplit());
    seg("kind", "kind"); seg("whisper", "whisper"); seg("fps", "fps"); seg("res", "res");
    seg("mode", "mode", () => this.restyle());
    seg("zoom", "zoom", () => { this.dirty = true });
    $$("#density div").forEach(d => d.onclick = () => { this.st.density = d.dataset.v; this.paintAll(); this.save(); this.autoResplit(); this.estimate() });
    $$("#fmt .fmt").forEach(d => d.onclick = () => { this.st.format = d.dataset.v; this.paintAll(); this.save(); this.restyle(); this.autoResplit() });
    $("#lang").onchange = e => { this.st.lang = e.target.value; this.save() };
    $$(".sw[data-k]").forEach(s => s.onclick = () => {
      const k = s.dataset.k;
      if(k === "punct_drop") this.st.punct = this.st.punct === "drop" ? "keep" : "drop";
      else if(k === "polish"){ if(!this.hasKey){ this.toast("Потрібен ключ Claude — встав його у Svit Editor"); return } this.st.polish = !this.st.polish; this.estimate() }
      else this.st[k] = !this.st[k];
      this.paintAll(); this.save();
      if(k === "upper" || k === "punct_drop") this.restyle();
    });
    $("#lyrics").addEventListener("input", () => { const t = this.T(); if(!t) return; t.lyrics = $("#lyrics").value; this.lyrStat();
      clearTimeout(this._lt); this._lt = setTimeout(() => { api().set_lyrics(t.id, t.lyrics); this.autoResplit() }, 900) });

    // вигляд тексту
    $("#tpal").innerHTML = PAL.map(c => `<b data-c="${c}" style="background:${c}"></b>`).join("") + `<label class="pcustom" title="Свій колір"><input type="color" id="tcolor"><span>+</span></label>`;
    $("#tacc").innerHTML = ACC.map(c => `<b data-c="${c}" style="background:${c}"></b>`).join("") + `<label class="pcustom" title="Свій колір"><input type="color" id="taccc"><span>+</span></label>`;
    $$("#tpal b").forEach(b => b.onclick = () => { this.ts().color = b.dataset.c; this.styleChanged(true) });
    $$("#tacc b").forEach(b => b.onclick = () => { this.ts().accent = b.dataset.c; this.styleChanged(true) });
    $("#tcolor").addEventListener("input", e => { this.ts().color = e.target.value.toUpperCase(); this.styleChanged(false) });
    $("#taccc").addEventListener("input", e => { this.ts().accent = e.target.value.toUpperCase(); this.styleChanged(false) });
    $("#tcolor").addEventListener("change", () => this.save()); $("#taccc").addEventListener("change", () => this.save());
    $("#tfont").onchange = e => { this.ts().font = e.target.value; this.styleChanged(true) };
    $$("[data-ts]").forEach(r => { r.addEventListener("input", e => { this.ts()[r.dataset.ts] = +e.target.value; this.paintStyle();
        if(!r.dataset.ts.startsWith("anim")) this.styleChanged(false) });
      r.addEventListener("change", () => { this.save(); if(r.dataset.ts.startsWith("anim")) this.replayAnim() }) });
    $$("#tpos .tpos").forEach(b => b.onclick = () => { this.ts().pos = b.dataset.p; this.styleChanged(true) });
    $$("#tanim button").forEach(b => b.onclick = () => { this.ts().anim = b.dataset.v; this.paintStyle(); this.save(); this.replayAnim() });

    // субтитри
    const cues = $("#cues");
    cues.addEventListener("click", e => {
      const row = e.target.closest(".cue"); if(!row) return;
      const i = +row.dataset.i, a = e.target.closest("button")?.dataset.a;
      if(a){ this.cueAct(a, i); return }
      if(e.target.closest(".ct")) this.seek(this.T().cues[i].start + 0.01);
    });
    cues.addEventListener("focusin", e => { const row = e.target.closest(".cue"); if(row && !this.playing()) this.seek(this.T().cues[+row.dataset.i].start + 0.01, true) });
    cues.addEventListener("input", e => {
      const row = e.target.closest(".cue"); if(!row) return;
      const c = this.T().cues[+row.dataset.i]; c.text = e.target.innerText.replace(/\s*\n\s*/g, " ");
      this.cuesChanged(false); if(+row.dataset.i === this.cueIdx) this.showCue(this.cueIdx, true);
    });
    cues.addEventListener("keydown", e => {
      const row = e.target.closest(".cue"); if(!row) return;
      const i = +row.dataset.i;
      if(e.key === "Enter"){ e.preventDefault(); const sel = getSelection(); this.splitCue(i, sel.anchorOffset) }
      else if(e.key === "Backspace" && getSelection().anchorOffset === 0 && getSelection().isCollapsed && i > 0){ e.preventDefault(); this.cueAct("merge", i - 1) }
      else if(e.key === "Escape") e.target.blur();
    });

    // програвач і хвиля
    const au = $("#au");
    au.addEventListener("play", () => { $("#play").classList.add("on") });
    au.addEventListener("pause", () => { $("#play").classList.remove("on"); this.paintSample() });
    au.addEventListener("seeked", () => { this.dirty = true });
    au.addEventListener("error", async () => {      // AAC не відкрився — просимо WAV (один раз на доріжку)
      const T = this.T(); if(!T || T._wav || !au.getAttribute("src")) return; T._wav = true;
      const url = await api().audio_url(T.id, true); if(url && this.cur === T.id){ au.src = url; au.load() } });
    const cv = $("#wcv"); let drag = false;
    const at = e => { const r = cv.getBoundingClientRect(); const [a, b] = this.view(); return a + (b - a) * Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) };
    cv.addEventListener("mousedown", e => { drag = true; this.seek(at(e)) });
    window.addEventListener("mousemove", e => { if(drag) this.seek(at(e), true) });
    window.addEventListener("mouseup", () => { drag = false });
    cv.addEventListener("wheel", e => { if(!this.st.zoom) return; e.preventDefault(); const T = this.T(); if(!T) return;
      this.v0 = Math.max(0, Math.min(T.duration - this.st.zoom, this.v0 + (e.deltaX || e.deltaY) * this.st.zoom / 600)); this.manualView = Date.now(); this.dirty = true }, {passive:false});
    window.addEventListener("resize", () => { this.dirty = true });
    document.addEventListener("keydown", e => {
      const tag = (e.target.tagName||"").toLowerCase();
      if(e.target.isContentEditable || tag === "textarea" || tag === "input" || tag === "select") return;
      if(e.code === "Space"){ e.preventDefault(); this.toggle() }
      else if(e.key === "ArrowLeft") this.jump(-2); else if(e.key === "ArrowRight") this.jump(2);
    });
    // перетягування файлів (самі шляхи ловить Python)
    let dc = 0; const ov = $("#dropov");
    document.addEventListener("dragenter", e => { if([...(e.dataTransfer?.types||[])].includes("Files")){ dc++; ov.classList.add("on") } });
    document.addEventListener("dragleave", () => { dc = Math.max(0, dc - 1); if(!dc) ov.classList.remove("on") });
    document.addEventListener("dragover", e => e.preventDefault());
    document.addEventListener("drop", e => { e.preventDefault(); dc = 0; ov.classList.remove("on") });
  },

  async loadFonts(){
    const fl = await api().list_fonts() || [];
    const sel = $("#tfont"), cur = this.ts().font;
    sel.innerHTML = `<option value="">Стандартний (Arial Bold)</option>` + fl.map(f => `<option value="${esc(f.path)}">${esc(f.name)}${f.user ? " ★" : ""}</option>`).join("");
    sel.value = cur && fl.some(f => f.path === cur) ? cur : "";
  },
  async importFont(){ const r = await api().import_font(); if(!r) return; if(r.error){ this.toast(r.error); return }
    this.ts().font = r.path; await this.loadFonts(); this.styleChanged(true) },

  // ================================================================ малювання стану
  paintAll(){
    const s = this.st;
    const on = (sel, v) => $$(sel).forEach(b => b.classList.toggle("on", b.dataset.v == v));
    on("#source button", s.source); on("#kind button", s.kind); on("#whisper button", s.whisper);
    on("#fps button", s.fps); on("#res button", s.res); on("#mode button", s.mode); on("#zoom button", s.zoom);
    on("#density div", s.density); on("#fmt .fmt", s.format);
    $("#lang").value = s.lang ?? "uk";
    $$(".sw[data-k]").forEach(el => { const k = el.dataset.k;
      el.classList.toggle("on", k === "punct_drop" ? s.punct === "drop" : !!s[k]) });
    $("#lyrbox").style.display = s.source === "lyrics" ? "block" : "none";
    if(s.source === "lyrics") this.st.kind = this.st.kind || "song";
    $("#tpstat").style.display = s.mode === "svit" ? "flex" : "none";
    const st = $("#stage"); const [W, H] = {"9:16":[9,16],"4:5":[4,5],"1:1":[1,1],"16:9":[16,9]}[s.format] || [9,16];
    st.style.aspectRatio = W + "/" + H; st.classList.toggle("h", W > H);
    this.paintStyle(); this.paintTracks(); this.paintWords(); this.paintFoot(); this.dirty = true;
  },

  paintStyle(){
    const ts = this.ts();
    ["size","glow","halation","shadow","outline","rap","anim_strength","anim_smooth"].forEach(k => {
      const r = $(`[data-ts="${k}"]`); if(r) r.value = ts[k] ?? 0; const v = $("#tsv_" + k); if(v) v.textContent = ts[k] ?? 0 });
    $$("#tpal b").forEach(b => b.classList.toggle("on", b.dataset.c.toUpperCase() === String(ts.color).toUpperCase()));
    $$("#tacc b").forEach(b => b.classList.toggle("on", b.dataset.c.toUpperCase() === String(ts.accent).toUpperCase()));
    $$("#tpos .tpos").forEach(b => b.classList.toggle("on", b.dataset.p === ts.pos));
    $$("#tanim button").forEach(b => b.classList.toggle("on", b.dataset.v === ts.anim));
    $("#accrow").style.opacity = ts.rap > 2 ? 1 : .4;
    const tp = $("#tpos"); tp.classList.toggle("horiz", this.st.format === "16:9"); tp.classList.toggle("square", this.st.format === "1:1" || this.st.format === "4:5");
  },

  paintTracks(){
    const box = $("#trks");
    box.innerHTML = this.tracks.map((t, i) => {
      let st = `<span class="st">чекає розпізнавання</span>`;
      if(this.queue.includes(t.id)) st = `<span class="st work">у черзі</span>`;
      if(t._err) st = `<span class="st err" title="${esc(t._err)}">помилка — наведи</span>`;
      if(t._loading) st = `<span class="st work">читаю звук…</span>`;
      else if(t._prog != null) st = `<span class="st work">${Math.round(t._prog * 100)}%</span>`;
      else if(t.cues && t.cues.length) st = `<span class="st done">${t.cues.length} субтитрів${t.polished ? " · Claude" : ""}</span>`;
      return `<div class="trk${t.id === this.cur ? " on" : ""}${t._loading ? " loading" : ""}" data-id="${t.id}">
        <span class="n">${String(i + 1).padStart(2, "0")}</span>
        <div class="nm"><b>${esc(t.name)}</b><small>${t.duration ? clock(t.duration) : ""}${t.no_audio ? " · без звуку на цьому компі" : ""}${t.update_tl ? `<span class="tl" title="«Зібрати» оновить цей таймлайн">↻ ${esc(t.update_tl)}</span>` : ""}</small></div>${st}
        ${t._loading ? "" : `<span class="x" data-x="1" title="Прибрати">✕</span>`}
        <i class="mini" style="width:${t._prog != null ? Math.round(t._prog * 100) : 0}%"></i></div>` }).join("");
    $$("#trks .trk").forEach(el => el.onclick = e => {
      const id = el.dataset.id;
      if(e.target.dataset.x){ e.stopPropagation(); this.remove(id); return }
      if(!this.tracks.find(t => t.id === id)?._loading) this.select(id) });
    const tot = this.tracks.reduce((a, t) => a + (t.duration || 0), 0);
    $("#trsum").textContent = this.tracks.length ? `${this.tracks.length} · ${clock(tot)}` : "";
  },

  paintWords(){
    const t = this.T(), s = this.st;
    $("#curname").textContent = t ? t.name : "";
    $("#recgo").disabled = !t || this.busy; $("#recall").disabled = this.tracks.length < 2 || this.busy;
    $("#recall").style.display = this.tracks.length > 1 ? "" : "none";
    $("#recgotx").textContent = t && t.has_words ? "Розпізнати заново" : (s.source === "lyrics" ? "Прив'язати текст до звуку" : "Зробити субтитри");
    $("#polgo").style.display = t && t.has_words && s.polish && s.source !== "lyrics" && !this.busy ? "" : "none";
    $("#reccancel").style.display = this.busy ? "" : "none";
    const dur = t ? t.duration : 0, ready = this.ready[s.whisper];
    let m = dur ? `На цю доріжку ${mins(dur * (SPEED[s.whisper] || .25) + 15)} роботи комп'ютера, безкоштовно. ` : "";
    m += ready ? "Модель уже на комп'ютері." : `Перший раз модель завантажиться (${MSIZE[s.whisper]}).`;
    $("#mnote").textContent = m;
    if(!this.hasKey) $("#polnote").textContent = "Потрібен ключ Claude — встав його у Svit Editor (шестерня вгорі).";
    this.lyrStat();
  },

  lyrStat(){
    const t = this.T(), el = $("#lyrstat"); if(!el) return;
    if(!t){ el.textContent = ""; return }
    if(document.activeElement !== $("#lyrics")) $("#lyrics").value = t.lyrics || "";
    const n = (t.lyrics || "").split("\n").filter(l => l.trim() && !/^\s*[\[(].*[\])]\s*$/.test(l)).length;
    let s = n ? `${n} рядків` : "";
    if(t.ratio != null && this.st.source === "lyrics") s += (s ? " · " : "") + `почув ${Math.round(t.ratio * 100)}% слів` + (t.ratio < .45 ? " — частину рядків розставлено приблизно, перевір у перегляді" : "");
    el.textContent = s; el.classList.toggle("warn2", t.ratio != null && t.ratio < .45);
  },

  paintFoot(){
    const withCues = this.tracks.filter(t => t.cues && t.cues.length);
    const n = withCues.reduce((a, t) => a + t.cues.length, 0);
    $("#ftv").textContent = n ? `${n} субтитрів` : "—";
    $("#fts").textContent = withCues.length ? `${withCues.length} ${withCues.length === 1 ? "доріжка" : "доріжки"} · ${this.st.format} · ${{svit:"Text+",img:"картинкою",srt:"субтитри DaVinci"}[this.st.mode]}` : (this.tracks.length ? "зроби субтитри" : "додай доріжку");
    $("#buildgo").disabled = !n || this.busy;
  },

  paintCues(keepScroll){
    const t = this.T(), box = $("#cues");
    if(!t || !t.cues || !t.cues.length){ box.innerHTML = `<div class="cempty">${t ? (t.has_words ? "Слів не знайшлося." : "Натисни «Зробити субтитри» — Svit послухає доріжку.") : "Додай доріжку і натисни «Зробити субтитри»."}</div>`; $("#cuesum").textContent = ""; $("#stempty").style.display = ""; return }
    const sc = box.scrollTop;
    box.innerHTML = t.cues.map((c, i) => {
      const d = c.end - c.start, cps = c.text.length / Math.max(.3, d);
      return `<div class="cue${i === this.cueIdx ? " act" : ""}${cps > 22 ? " long" : ""}" data-i="${i}"><span class="ct" title="${cps > 22 ? "Задовго читати за цей час" : ""}">${clock(c.start, true)}<br><i>${d.toFixed(1)} с</i></span>
        <div class="cx" contenteditable="true" spellcheck="false">${esc(c.text)}</div>
        <span class="cb"><button data-a="start" title="Початок — зараз">⇤</button><button data-a="end" title="Кінець — зараз">⇥</button><button data-a="merge" title="З'єднати з наступним">⤓</button><button data-a="del" title="Видалити">✕</button></span></div>` }).join("");
    if(keepScroll) box.scrollTop = sc;
    $("#cuesum").textContent = `${t.cues.length} субтитрів` + (t._undo ? "" : "");
    $("#stempty").style.display = "none";
  },

  // ================================================================ доріжки
  async pick(){ await api().pick_files() },
  async fromPool(){ const r = await api().from_media_pool(); if(r && r.error) this.toast(r.error) },
  trackLoading(tid, name){ this.tracks.push({id: tid, name, _loading: true, cues: []}); this.paintTracks() },
  trackAdded(t){
    this.tracks = this.tracks.filter(x => !(x._loading && x.name && t.path.endsWith(x.name)) && x.id !== t.id);
    this.tracks.push(t); this.paintAll(); if(!this.cur || !this.T()) this.select(t.id);
    if(!t.has_words && !(t.cues && t.cues.length) && !t.no_audio){ this.queue.push(t.id); this.next() }        // одразу слухаємо, без зайвої кнопки
  },
  async next(){
    if(this.busy || !this.queue.length) return;
    const id = this.queue.shift(), t = this.tracks.find(x => x.id === id);
    if(!t || t.has_words || (t.cues && t.cues.length)){ this.next(); return }
    const st = Object.assign({}, this.st, {kind: this.st.source === "lyrics" ? "song" : this.st.kind});
    const r = await api().recognize([id], st);
    if(r && r.error){ t._err = r.error; this.paintAll(); this.toast(r.error); return }
    this.busy = true; t._prog = 0; t._err = null; this.recProgress(id, 0, "Починаю слухати «" + t.name + "»"); this.paintAll();
  },
  trackFail(tid, msg){ this.tracks = this.tracks.filter(x => x.id !== tid); this.paintTracks(); this.toast(msg) },
  async remove(id){ await api().remove_track(id); this.tracks = this.tracks.filter(t => t.id !== id);
    if(this.cur === id){ this.cur = null; $("#au").removeAttribute("src"); if(this.tracks[0]) this.select(this.tracks[0].id) }
    this.paintAll(); this.paintCues() },

  async select(id){
    this.cur = id; this.cueIdx = -1; this.v0 = 0;
    const au = $("#au"); au.pause();
    this.paintAll(); this.paintCues(); this.estimate();
    const url = await api().audio_url(id);
    if(this.cur !== id) return;
    if(url){ au.src = url; au.load() } else au.removeAttribute("src");
    this.showCue(-1); this.dirty = true;
  },

  // ================================================================ субтитри з таймлайну
  async scan(manual){
    const r = await api().scan_timeline();
    if(!r || !r.found){ this.hideFound(); if(manual) this.toast((r && r.error) || "На відкритому таймлайні субтитрів не знайшов"); return }
    if(r.already && !manual){ return }
    const src = {passport: "з паспорта Svit Subs: рядки, стиль і налаштування", titles: "з титрів Text+: рядки, шрифт, колір і ефекти",
                 subtitles: "з доріжки субтитрів DaVinci: рядки й час"}[r.source] || "";
    $("#fdt").textContent = `На таймлайні «${r.timeline}» уже є субтитри: ${r.n}`;
    $("#fds").textContent = src + (r.audio ? (r.audio.exists ? ` · звук «${r.audio.name}» на місці` : " · звукового файлу на цьому компі немає") : "")
      + ". «Зібрати» оновить цей самий таймлайн.";
    $("#found").classList.add("on");
  },
  hideFound(){ $("#found").classList.remove("on") },
  async adopt(){
    $("#fdt").textContent = "Підтягую…";
    const r = await api().adopt();
    this.hideFound();
    if(!r || r.error){ this.toast((r && r.error) || "Не вдалося"); return }
    this.st = Object.assign(this.st, r.settings); this.st.text_style = Object.assign({}, DEF_TS, r.settings.text_style || {});
    this.tracks = this.tracks.filter(t => t.update_tl !== r.track.update_tl);
    this.tracks.unshift(r.track);
    await this.loadFonts(); this.img = {};
    await this.select(r.track.id);
    this.toast(`Продовжуємо: ${r.track.cues.length} субтитрів (${r.source})`);
    if(r.notes && r.notes.length){ $("#recprog").classList.add("on"); $("#recbar").style.width = "0%"; $("#recmsg").textContent = r.notes.join(" ") }
  },

  // ================================================================ слова
  async rec(all){
    const T = this.T(); if(!T && !all) return;
    if(T && T.no_audio && !all){ this.toast("Звукового файлу на цьому компі немає — зроби Relink у DaVinci і «Взяти з таймлайну»"); return }
    if(this.st.source === "lyrics" && !all && !(T.lyrics || "").trim()){ this.toast("Встав текст у поле вище"); $("#lyrics").focus(); return }
    const ids = all ? this.tracks.filter(t => !t._loading).map(t => t.id) : [T.id];
    const st = Object.assign({}, this.st, {kind: this.st.source === "lyrics" ? "song" : this.st.kind});
    const r = await api().recognize(ids, st);
    if(r && r.error){ this.toast(r.error); return }
    this.queue = this.queue.filter(q => !ids.includes(q));
    this.busy = true; ids.forEach(id => { const t = this.tracks.find(x => x.id === id); if(t){ t._prog = 0; t._err = null } });
    this.recProgress(ids[0], 0, "Починаю");
    this.paintAll();
  },
  async polishNow(){ const T = this.T(); if(!T) return; const r = await api().polish_now(T.id, this.st);
    if(r && r.error){ this.toast(r.error); return } this.busy = true; T._prog = 0; this.recProgress(T.id, 0, "Claude читає текст"); this.paintAll() },
  cancel(){ api().cancel() },
  recProgress(tid, f, msg){
    const t = this.tracks.find(x => x.id === tid); if(t) t._prog = f;
    $("#recprog").classList.add("on"); $("#recbar").style.width = Math.round(f * 100) + "%";
    $("#recmsg").textContent = (t && this.tracks.length > 1 ? t.name + " · " : "") + (msg || "");
    if(t){ const el = $(`.trk[data-id="${tid}"]`);
      if(el){ el.querySelector(".mini").style.width = Math.round(f * 100) + "%"; const s = el.querySelector(".st"); if(s){ s.className = "st work"; s.textContent = Math.round(f * 100) + "%" } } }
  },
  recDone(t){
    const i = this.tracks.findIndex(x => x.id === t.id);
    if(i >= 0) this.tracks[i] = Object.assign(t, {_prog: null});
    const left = this.tracks.some(x => x._prog != null);
    if(!left){ this.busy = false; $("#recprog").classList.remove("on") }
    this.paintAll(); if(t.id === this.cur){ this.cueIdx = -1; this.paintCues(); this.dirty = true; this.showCue(this.findCue(this.now())) }
    if(!left) this.toast(t.cues && t.cues.length ? `Готово: ${t.cues.length} субтитрів` : "Слів у доріжці не знайшлося — спробуй «Найточніше» або «Спів»");
    if(!left) this.next();
  },
  recFail(msg, cancelled){ this.busy = false; this.tracks.forEach(t => { if(t._prog != null && !cancelled) t._err = msg; t._prog = null });
    $("#recprog").classList.add("on"); $("#recbar").style.width = "0%"; $("#recmsg").textContent = (cancelled ? "" : "Помилка: ") + msg;
    if(cancelled) this.queue = [];
    this.paintAll(); this.toast(msg); if(!cancelled) this.next() },
  recCancelled(){ this.recFail("Скасовано", true) },

  async autoResplit(){
    const T = this.T(); if(!T || !T.has_words || this.busy) return;
    if(this.st.source === "lyrics" && !(T.lyrics || "").trim()) return;
    if(T._edited) T._undo = JSON.parse(JSON.stringify(T.cues));
    const r = await api().resplit(T.id, this.st);
    if(!r || r.error) return;
    Object.assign(T, r, {_edited: false}); this.cueIdx = -1; this.paintAll(); this.paintCues();
    this.showCue(this.findCue(this.now()), true);
    if(T._undo) this.toast("Субтитри перебудовано — ручні правки скинуто");
  },
  async estimate(){
    if(!this.hasKey) return;
    const T = this.T(); if(!T){ $("#polnote").textContent = "Виправить помилки розпізнавання й поділить за змістом. Час слів лишається точним"; return }
    const e = await api().polish_estimate(T.id, this.st.model);
    $("#polnote").textContent = `Виправить помилки розпізнавання й поділить за змістом · ≈ ${(e.usd||0) < 0.01 ? "<$0.01" : "$" + (e.usd||0).toFixed(2)} за «${T.name}»`;
  },

  // ================================================================ правка субтитрів
  cuesChanged(repaint){
    const T = this.T(); if(!T) return; T._edited = true;
    if(repaint){ this.paintCues(true); this.paintFoot(); this.paintTracks() }
    this.dirty = true;
    clearTimeout(this.cueT); this.cueT = setTimeout(() => api().save_cues(T.id, T.cues.map(c => ({start: c.start, end: c.end, text: c.text}))), 600);
  },
  cueAct(a, i){
    const T = this.T(), C = T.cues, c = C[i], t = this.now();
    if(a === "del") C.splice(i, 1);
    else if(a === "merge"){ if(i + 1 >= C.length) return; c.text = (c.text + " " + C[i + 1].text).trim(); c.end = C[i + 1].end; C.splice(i + 1, 1) }
    else if(a === "start"){ c.start = Math.max(i ? C[i - 1].start + .2 : 0, Math.min(t, c.end - .2)); if(i && C[i - 1].end > c.start) C[i - 1].end = Math.max(C[i - 1].start + .2, c.start - .02) }
    else if(a === "end"){ c.end = Math.max(c.start + .2, t); const n = C[i + 1]; if(n && n.start < c.end){ n.start = c.end + .02; n.end = Math.max(n.end, n.start + .2) } }
    this.cueIdx = -1; this.cuesChanged(true); this.showCue(this.findCue(this.now()), true);
  },
  splitCue(i, off){
    const C = this.T().cues, c = C[i], txt = c.text;
    if(off <= 0 || off >= txt.length) return;
    const a = txt.slice(0, off).trim(), b = txt.slice(off).trim(); if(!a || !b) return;
    const mid = c.start + (c.end - c.start) * off / txt.length;
    C.splice(i, 1, {start: c.start, end: mid - .02, text: a}, {start: mid, end: c.end, text: b});
    this.cuesChanged(true);
    setTimeout(() => { const el = $(`.cue[data-i="${i + 1}"] .cx`); if(el){ el.focus(); const r = document.createRange(); r.setStart(el.firstChild || el, 0); r.collapse(true); const s = getSelection(); s.removeAllRanges(); s.addRange(r) } }, 20);
  },
  shift(d){ const T = this.T(); if(!T || !T.cues.length) return;
    if(T.cues[0].start + d < 0) d = -T.cues[0].start;
    T.cues.forEach(c => { c.start = +(c.start + d).toFixed(3); c.end = +(c.end + d).toFixed(3) });
    this.cuesChanged(true); this.toast(`Усі субтитри ${d > 0 ? "пізніше" : "раніше"} на ${Math.abs(d).toFixed(1)} с`) },

  // ================================================================ перегляд
  playing(){ const au = $("#au"); return !!(au.src && !au.paused) },
  now(){ return $("#au").currentTime || 0 },
  toggle(){ const au = $("#au"); if(!au.src){ this.toast("Спершу додай доріжку"); return } au.paused ? au.play().catch(() => this.toast("Не вдалося програти звук")) : au.pause() },
  jump(d){ this.seek(this.now() + d) },
  seek(t, quiet){ const au = $("#au"), T = this.T(); if(!T) return; t = Math.max(0, Math.min(T.duration || 0, t));
    try{ au.currentTime = t }catch(e){} this.dirty = true; this.showCue(this.findCue(t)); if(!quiet) this.followTo(this.cueIdx, true) },
  findCue(t){ const C = this.T()?.cues || []; let lo = 0, hi = C.length - 1;
    while(lo <= hi){ const m = (lo + hi) >> 1; if(C[m].end <= t) lo = m + 1; else if(C[m].start > t) hi = m - 1; else return m } return -1 },
  followTo(i, force){
    if(i < 0 || (!force && !this.st.follow)) return; const box = $("#cues"), el = box.querySelector(`.cue[data-i="${i}"]`); if(!el) return;
    if(box.contains(document.activeElement) && document.activeElement.isContentEditable && !force) return;
    const top = el.offsetTop - box.offsetTop;
    if(top < box.scrollTop + 30 || top > box.scrollTop + box.clientHeight - 70) box.scrollTop = Math.max(0, top - box.clientHeight * .35);
  },
  dispText(text){ let t = String(text || "").replace(/\s+/g, " ").trim();
    if(this.st.punct === "drop") t = t.replace(/(^|\D)[.,;:…]+(?!\d)/g, "$1").replace(/\s+[—–-]\s+/g, " ").replace(/\s+/g, " ").trim();
    return this.st.upper ? t.toUpperCase() : t },
  pvStyle(){ const s = Object.assign({}, this.ts()); if(this.st.mode !== "img") s.rap = 0; return s },
  pvH(){ return Math.min(1100, Math.round($("#stage").clientHeight * Math.min(2, window.devicePixelRatio || 1))) },
  async imgFor(text){
    const key = text + "\u0001" + this.st.format + "\u0001" + JSON.stringify(this.pvStyle());
    if(this.img[key]) return this.img[key];
    const url = await api().render(text, this.pvStyle(), this.st.format, this.pvH());
    if(url) this.img[key] = url; return url;
  },
  async showCue(i, force){
    if(i === this.cueIdx && !force) return;
    const prev = this.cueIdx; this.cueIdx = i;
    const box = $("#cues"); box.querySelector(".cue.act")?.classList.remove("act");
    const row = box.querySelector(`.cue[data-i="${i}"]`); row?.classList.add("act");
    if(this.playing()) this.followTo(i);
    const img = $("#cueimg"), T = this.T();
    if(!this.playing()) this.paintSample();
    if(i < 0 || !T){ img.classList.remove("show"); img.classList.add("out"); return }
    const url = await this.imgFor(this.dispText(T.cues[i].text));
    if(this.cueIdx !== i) return;
    if(url){ img.src = url; img.classList.remove("out"); img.classList.add("show"); if(prev !== i || force === "anim") this.anim() }
    for(let k = 1; k <= 3; k++){ const c = T.cues[i + k]; if(c) this.imgFor(this.dispText(c.text)) }
  },
  anim(img){
    img = img || $("#cueimg");
    const ts = this.ts(), kind = ts.anim || "fade";
    const k = (ts.anim_strength ?? 50) / 100, sm = (ts.anim_smooth ?? 50) / 100, H = img.parentElement.clientHeight;
    img.style.animation = "none"; void img.offsetWidth;
    if(kind === "none") return;
    img.style.setProperty("--dy", (1 + 7 * k) + "%"); img.style.setProperty("--s0", 1 - (.08 + .32 * k));
    img.style.setProperty("--bl", ((4 + 26 * k) * H / 1920).toFixed(1) + "px");
    img.style.animation = `sv-${kind} ${((3 + 20 * sm) / 30).toFixed(2)}s ease-out both`;
  },
  async paintSample(){
    const T = this.T(), C = T?.cues || [];
    const c = C[this.cueIdx] || C[0];
    const text = this.dispText(c ? c.text : "Тут буде твій субтитр");
    $("#smplnote").textContent = c ? (this.cueIdx >= 0 ? "Поточний субтитр" : "Перший субтитр доріжки") : "Приклад — тут буде твій субтитр";
    const st = $("#stage2"), [W, H] = {"9:16":[9,16],"4:5":[4,5],"1:1":[1,1],"16:9":[16,9]}[this.st.format] || [9,16];
    st.style.aspectRatio = W + "/" + H; st.classList.toggle("h", W > H);
    const key = ++this._smp;
    const url = await api().render(text, this.pvStyle(), this.st.format, Math.min(900, Math.round(st.clientHeight * Math.min(2, window.devicePixelRatio || 1))));
    if(url && key === this._smp) $("#cueimg2").src = url;
  },
  sampleAnim(){ this.anim($("#cueimg2")) },
  replayAnim(){ this.anim($("#cueimg2")); if(this.cueIdx >= 0) this.anim() },
  styleChanged(saveNow){ this.paintStyle(); if(saveNow) this.save(); clearTimeout(this.rerT); this.rerT = setTimeout(() => this.restyle(), 140) },
  restyle(){ this.img = {}; this.paintFoot(); this.paintStyle(); this.showCue(this.cueIdx, true); this.paintSample() },

  view(){ const T = this.T(), d = T?.duration || 1, z = this.st.zoom;
    if(!z || z >= d) return [0, d]; return [this.v0, this.v0 + z] },
  tick(){
    const T = this.T(), t = this.now();
    if(T){
      if(this.playing()){ const i = this.findCue(t); if(i !== this.cueIdx) this.showCue(i); this.dirty = true }
      if(this.dirty) this.drawWave(t);
      $("#tclock").textContent = `${clock(t, true)} / ${clock(T.duration)}`; $("#sttime").textContent = clock(t, true);
    }
    requestAnimationFrame(() => this.tick());
  },
  drawWave(t){
    this.dirty = false;
    const cv = $("#wcv"), T = this.T(), dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, h = cv.clientHeight; if(!w) return;
    if(cv.width !== Math.round(w * dpr)){ cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr) }
    const g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
    g.fillStyle = "#FBFAF6"; g.fillRect(0, 0, w, h);
    if(!T || !T.peaks) return;
    const d = T.duration, z = this.st.zoom;
    if(z && z < d && (!this.manualView || Date.now() - this.manualView > 2500 || this.playing())){
      if(t < this.v0 + z * .1 || t > this.v0 + z * .85) this.v0 = Math.max(0, Math.min(d - z, t - z * .25)) }
    const [a, b] = this.view(), span = b - a, P = T.peaks, band = 22, mid = band + (h - band) / 2, amp = (h - band) / 2 - 4;
    $("#wvrange").textContent = `${clock(a)} — ${clock(b)}`;
    g.fillStyle = "#141414";
    for(let x = 0; x < w; x += 2){ const tt = a + span * x / w, i = Math.floor(tt / d * P.length), v = P[Math.min(P.length - 1, Math.max(0, i))] || 0;
      const hh = Math.max(1, v * amp); g.fillRect(x, mid - hh, 1.4, hh * 2) }
    g.fillStyle = "rgba(20,20,20,.08)"; g.fillRect(0, 0, w, band);
    g.font = "10px ui-monospace, Menlo, monospace"; g.textBaseline = "middle";
    (T.cues || []).forEach((c, i) => { if(c.end < a || c.start > b) return;
      const x0 = (c.start - a) / span * w, x1 = (c.end - a) / span * w;
      g.fillStyle = i === this.cueIdx ? "#2F3CFF" : (i % 2 ? "#E2F55C" : "#CFC6F5"); g.fillRect(x0, 3, Math.max(1.5, x1 - x0 - 1), band - 6);
      g.strokeStyle = "#141414"; g.lineWidth = 1; g.strokeRect(x0 + .5, 3.5, Math.max(1, x1 - x0 - 2), band - 7);
      if(x1 - x0 > 34){ g.save(); g.beginPath(); g.rect(x0 + 3, 3, x1 - x0 - 6, band - 6); g.clip(); g.fillStyle = i === this.cueIdx ? "#FBFAF6" : "#141414";
        g.fillText(this.dispText(c.text), x0 + 4, band / 2); g.restore() } });
    const px = (t - a) / span * w; g.fillStyle = "#2F3CFF"; g.fillRect(px - 1, 0, 2, h);
  },

  // ================================================================ збірка
  async tpCheck(){
    const el = $("#tpstat"), tx = $("#tpstxt"); tx.textContent = "Перевіряю…";
    const r = await api().textplus_status();
    if(!r || r.error){ el.className = "tpstat bad"; tx.textContent = (r && r.error) || "DaVinci не відповів"; return }
    el.className = "tpstat " + (r.found ? "ok" : "bad");
    tx.textContent = r.found ? `Text+ у Media Pool є («${r.name}») — субтитри будуть титрами, які правляться в Inspector`
      : "Text+ у Media Pool немає: Effects → Toolbox → Titles → перетягни Text+ у Media Pool (один раз на проект). Без нього ляже звичайна доріжка субтитрів.";
  },
  async srt(){ const ids = this.tracks.filter(t => t.cues && t.cues.length).map(t => t.id);
    if(!ids.length){ this.toast("Ще немає субтитрів"); return }
    const r = await api().export_srt(ids, this.st); if(r && r.error) this.toast(r.error); else this.toast(`Збережено .srt: ${r.files.length} → Фільми / Svit Subs`) },
  async build(){
    const ids = this.tracks.filter(t => t.cues && t.cues.length).map(t => t.id);
    if(!ids.length){ this.toast("Спершу зроби субтитри"); return }
    $("#au").pause();
    const r = await api().build(ids, this.st);
    if(r && r.error){ this.toast(r.error); return }
    this.busy = true; this.paintAll();
    $("#btitle").textContent = "Збираю"; $("#bstage").textContent = "Збираю в DaVinci"; $("#bnotes").style.display = "none"; $("#brow").style.display = "none";
    $("#bbar").style.width = "2%"; $("#bmsg").textContent = "Готую субтитри"; $("#bmodal").classList.add("on");
  },
  buildProgress(f, msg){ $("#bbar").style.width = Math.round(Math.min(1, f) * 100) + "%"; if(msg) $("#bmsg").textContent = msg },
  buildDone(r){
    (r.tracks || []).forEach(nt => { const i = this.tracks.findIndex(x => x.id === nt.id); if(i >= 0) this.tracks[i] = Object.assign(this.tracks[i], nt) });
    this.busy = false; this.paintAll();
    $("#btitle").textContent = "Готово"; $("#bstage").textContent = `Таймлайнів: ${(r.timelines || []).length}`; $("#bbar").style.width = "100%";
    $("#bmsg").textContent = "Відкрий таймлайн у DaVinci — V1 порожня (чорний), клади туди відео під субтитри. Рядки й стиль збережено в самому таймлайні: на іншому компі Svit Subs підхопить їх сам.";
    const notes = (r.timelines || []).map(n => "• " + n).join("\n") + (r.note ? "\n\n" + r.note : "");
    $("#bnotes").textContent = notes; $("#bnotes").style.display = notes.trim() ? "block" : "none"; $("#brow").style.display = "flex";
  },
  buildFail(msg){ this.busy = false; this.paintAll(); $("#btitle").textContent = "Не вийшло"; $("#bstage").textContent = "Не вдалося зібрати";
    $("#bmsg").textContent = msg; $("#brow").style.display = "flex" },
  closeModal(){ $("#bmodal").classList.remove("on") },
  openLog(){ api().open_log() },
  toastPy(m){ this.toast(m) },
};
window.SV = SV;
window.addEventListener("pywebviewready", () => SV.boot());
