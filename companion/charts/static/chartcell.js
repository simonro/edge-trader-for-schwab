// One chart cell: candles, study lines, volume, drawn levels and the order lines of an open position.
// Built on TradingView Lightweight Charts 5 (Apache 2.0), served by Edge Trader itself.
// Nothing here places, changes or cancels an order. A cell only draws what the feed sent, and says
// so whenever what it shows is incomplete, built here, delayed or old. A stop or target line can be
// dragged when the page asks for it (hooks.moveDrop): the cell then only holds the proposed price and
// hands it to the page. Sending is the page's own button, never this file.
window.EdgeChart = (() => {
  // The chart's colors. A page can hand over its own (hooks.colors, read again by paint()).
  const BASE = {up: "63,182,139", down: "229,83,75", entry: "#4c8dff", text: "#7f8a97", line: "#2e3a48", grid: "rgba(46,58,72,.35)", shade: "rgba(127,138,151,.10)"};
  const rgb = (c, a) => a == null ? "#" + c.split(",").map(x => (+x).toString(16).padStart(2, "0")).join("") : `rgba(${c},${a})`;
  const TFS = ["1m", "2m", "3m", "5m", "10m", "15m", "30m", "1h", "D", "W"];
  const DAILY = new Set(["D", "W"]);
  const COLORS = ["#d6a52b", "#4c8dff", "#c678dd", "#56b6c2", "#e06c75", "#98c379", "#e5c07b", "#abb2bf"];
  const STALE_MS = 8000;
  const SYMBOL = /^(?:[A-Z]{1,5}(?:[./][A-Z]{1,2})?|\$[A-Z]{1,6}(?:\.[A-Z]{1,2})?)$/;
  let lib = null;

  function loadLib() {
    if (window.LightweightCharts) return Promise.resolve();
    if (!lib) {
      lib = new Promise((ok, bad) => {
        const el = document.createElement("script");
        el.src = "/charts/lightweight-charts.js";
        el.onload = () => (window.LightweightCharts ? ok() : bad(new Error("library")));
        el.onerror = () => bad(new Error("library"));
        setTimeout(() => bad(new Error("library timeout")), 8000);       // never wait forever
        document.head.appendChild(el);
      });
      lib.catch(() => { lib = null; });                                   // a failed load is tried again
    }
    return lib;
  }

  // Intraday times are shown in New York time whatever this computer's zone is: the chart is given
  // times shifted by New York's offset, which only changes on a whole hour.
  const etFmt = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", hourCycle: "h23", year: "numeric", month: "numeric",
    day: "numeric", hour: "numeric", minute: "numeric", second: "numeric"});
  const offsets = new Map();
  function etOffset(t) {
    const hour = Math.floor(t / 3600);
    let off = offsets.get(hour);
    if (off === undefined) {
      const o = {};
      for (const x of etFmt.formatToParts(new Date(hour * 3600000))) o[x.type] = +x.value;
      off = Date.UTC(o.year, o.month - 1, o.day, o.hour, o.minute, o.second) / 1000 - hour * 3600;
      if (offsets.size > 5000) offsets.clear();
      offsets.set(hour, off);
    }
    return off;
  }

  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const fmt = v => v == null || !isFinite(v) ? "-" : Number(v).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: v < 10 ? 4 : 2});
  const snap = v => v >= 1 ? Math.round(v * 100) / 100 : Math.round(v * 10000) / 10000;
  const same = (a, b) => a.o === b.o && a.h === b.h && a.l === b.l && a.c === b.c && a.v === b.v && !!a.approx === !!b.approx;
  const studyKey = s => s.kind === "vwap" ? `vwap:${s.anchor || "rth"}:${(s.bands || []).join(",")}` : `${s.kind}:${s.length}`;
  const studyName = s => s.kind === "vwap" ? `VWAP${s.anchor === "day" ? " from premarket" : ""}${(s.bands || []).length ? " ±" + s.bands.join(",") : ""}`
    : `${s.kind.toUpperCase()} ${s.length}`;

  // create(host, hooks) -> cell. hooks: changed(cell) after the user changed the cell's settings,
  // focus(cell) when the user works in it, level(op, symbol, id, price) -> Promise to save a drawn level.
  // Optional, for a chart of an open position: moveDrop(cell) after a stop or target line was dragged
  // and dropped (cell.move = {kind, from, price, ident}), moveCancel(cell, move) when a proposed move
  // is given up, emptyText for a cell without a symbol.
  function create(host, hooks) {
    const C = {id: Math.random().toString(36).slice(2, 10), spec: {symbol: null, tf: "5m", studies: [], volume: true}, symbol: null,
               key: null, rows: [], lines: new Map(), study: {}, chart: null, candle: null, vol: null, shade: null, ready: false,
               drawnSpec: "", ans: null, okAt: 0, levelLines: new Map(), orders: [], orderKey: "", tool: false, lineEnds: new Map(),
               move: null, pos: null,
               drag: null, follow: null, daily: false};

    const root = el("div", "cc");
    const head = el("div", "cc-h");
    const symBox = el("input", "cc-sym");
    symBox.maxLength = 10; symBox.spellcheck = false; symBox.autocomplete = "off";
    const followBtn = el("button", "cc-btn", "follow");
    followBtn.type = "button"; followBtn.title = "Show the active symbol: the trade you picked or the symbol you typed last";
    const tfSel = el("select", "cc-tf");
    for (const t of TFS) { const o = el("option", null, t); o.value = t; tfSel.appendChild(o); }
    const studyBtn = el("button", "cc-btn", "Studies"); studyBtn.type = "button";
    const levelBtn = el("button", "cc-btn", "Level"); levelBtn.type = "button";
    levelBtn.title = "Click, then click a price on the chart to place a level. Drag a level to move it.";
    const labels = el("span", "cc-lab");
    const status = el("span", "cc-st");
    head.append(symBox, followBtn, tfSel, studyBtn, levelBtn, labels, status);
    const body = el("div", "cc-b");
    const plot = el("div", "cc-plot");
    const note = el("div", "cc-note");
    const chip = el("div", "cc-chip"); chip.hidden = true;
    const mchip = el("div", "cc-move"); mchip.hidden = true;           // a proposed stop or target move: filled by the page
    const menu = el("div", "cc-menu"); menu.hidden = true;
    body.append(plot, note, chip, mchip);
    root.append(head, body, menu);
    host.appendChild(root);

    // ---- settings -------------------------------------------------------------------------------
    function setSpec(spec) {
      C.spec = {symbol: spec.symbol || null, tf: TFS.includes(spec.tf) ? spec.tf : "5m",
                studies: Array.isArray(spec.studies) ? spec.studies.map(s => ({...s})) : [], volume: spec.volume !== false};
      tfSel.value = C.spec.tf;
      C.symbol = undefined;                                             // always start clean
      resolve();
    }
    function resolve() {
      const sym = C.spec.symbol || C.follow || null;
      followBtn.classList.toggle("on", !C.spec.symbol);
      if (document.activeElement !== symBox) symBox.value = sym || "";
      symBox.placeholder = hooks.symbol ? "SYMBOL" : C.spec.symbol ? "symbol" : "follows";
      if (sym !== C.symbol) { C.symbol = sym; fresh(); }
    }
    function fresh() {
      // Another symbol or timeframe: nothing of the old one stays on screen under the new name.
      C.key = null; C.rows = []; C.study = {}; C.ans = null; C.orderKey = "";
      dropMove();                                                       // a proposed move never follows to another symbol
      if (C.ready) {
        C.candle.setData([]);
        if (C.vol) C.vol.setData([]);
        C.shade.setData([]);
        for (const s of C.lines.values()) s.setData([]);
        for (const l of C.levelLines.values()) C.candle.removePriceLine(l.line);
        C.levelLines.clear();
        for (const o of C.orders) C.candle.removePriceLine(o.line);
        C.orders = [];
      }
      C.pos = null;
      setMark(null);
      note.textContent = C.symbol ? "Loading candles..." : (hooks.emptyText || "Follows the active symbol: pick a trade, or type a symbol.");
      labels.textContent = ""; status.textContent = "";
    }
    function changed() { if (hooks.changed) hooks.changed(C); }
    function commitSym() {
      const v = symBox.value.trim().toUpperCase();
      if (hooks.symbol) {                                               // the page decides what this cell shows (the Chart window)
        if (v && !SYMBOL.test(v)) { symBox.value = C.symbol || ""; flash(`${v} is not a stock, ETF or index symbol.`); return; }
        symBox.value = v || C.symbol || "";
        if (v !== (C.symbol || "")) hooks.symbol(C, v || null);
        return;
      }
      if (!v) {                                                         // emptied: back to following
        if (C.spec.symbol) { C.spec.symbol = null; resolve(); changed(); } else symBox.value = C.symbol || "";
        return;
      }
      if (v === C.symbol) { symBox.value = v; return; }
      if (!SYMBOL.test(v)) {                                            // a future, an option, a typo: no chart here
        symBox.value = C.symbol || "";
        flash(`${v} is not a stock, ETF or index symbol.`);
        return;
      }
      C.spec.symbol = v; resolve(); changed();
    }
    symBox.addEventListener("change", commitSym);
    symBox.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); symBox.blur(); } e.stopPropagation(); });
    symBox.addEventListener("focus", () => symBox.select());
    followBtn.addEventListener("click", () => { C.spec.symbol = C.spec.symbol ? null : (C.symbol || null); resolve(); changed(); });
    tfSel.addEventListener("change", () => { C.spec.tf = tfSel.value; fresh(); changed(); });
    levelBtn.addEventListener("click", () => { C.tool = !C.tool; levelBtn.classList.toggle("on", C.tool); plot.classList.toggle("tool", C.tool); });
    root.addEventListener("pointerdown", () => { if (hooks.focus) hooks.focus(C); }, true);

    // ---- studies menu ---------------------------------------------------------------------------
    function studiesChanged() { C.key = null; changed(); drawMenu(); }     // new lines need their whole history
    function drawMenu() {
      menu.textContent = "";
      C.spec.studies.forEach((s, i) => {
        const row = el("div", "cc-mrow");
        const col = el("input"); col.type = "color"; col.value = s.color || COLORS[i % COLORS.length];
        col.addEventListener("change", () => { s.color = col.value; changed(); });
        const x = el("button", "cc-btn", "remove"); x.type = "button";
        x.addEventListener("click", () => { C.spec.studies.splice(i, 1); studiesChanged(); });
        row.append(col, el("span", "cc-mname", studyName(s)), x);
        if (s.kind === "vwap") {
          const a = el("button", "cc-btn" + (s.anchor === "day" ? " on" : ""), "from premarket"); a.type = "button";
          a.title = "Start at the first premarket candle (as thinkorswim draws it), not at 09:30";
          a.addEventListener("click", () => { s.anchor = s.anchor === "day" ? "rth" : "day"; studiesChanged(); });
          row.append(a);
          for (const b of [1, 2, 3]) {
            const on = (s.bands || []).includes(b);
            const k = el("button", "cc-btn" + (on ? " on" : ""), "±" + b); k.type = "button";
            k.title = `${b} standard deviation${b > 1 ? "s" : ""} above and below`;
            k.addEventListener("click", () => { s.bands = on ? s.bands.filter(v => v !== b) : [...(s.bands || []), b].sort(); studiesChanged(); });
            row.append(k);
          }
        }
        menu.appendChild(row);
      });
      const add = el("div", "cc-mrow");
      const len = el("input", "cc-len"); len.type = "number"; len.min = 2; len.max = 500; len.value = 20;
      len.addEventListener("keydown", e => e.stopPropagation());
      const n = () => { const v = Math.round(+len.value); return v >= 2 && v <= 500 ? v : null; };
      const mk = (label, make) => {
        const b = el("button", "cc-btn", label); b.type = "button";
        b.addEventListener("click", () => {
          const s = make();
          if (!s || C.spec.studies.length >= 8) return;
          if (C.spec.studies.some(o => (o.kind === "vwap" && s.kind === "vwap") || studyKey(o) === studyKey(s))) return;   // already there
          s.color = COLORS[C.spec.studies.length % COLORS.length];
          C.spec.studies.push(s); studiesChanged();
        });
        return b;
      };
      add.append(mk("+ VWAP", () => ({kind: "vwap", anchor: "rth", bands: []})), len,
                 mk("+ EMA", () => (n() ? {kind: "ema", length: n()} : null)), mk("+ SMA", () => (n() ? {kind: "sma", length: n()} : null)));
      const volRow = el("label", "cc-mrow");
      const vb = el("input"); vb.type = "checkbox"; vb.checked = C.spec.volume;
      vb.addEventListener("change", () => { C.spec.volume = vb.checked; changed(); setVolume(); if (C.ready) draw(); });
      volRow.append(vb, el("span", null, "Volume pane"));
      const close = el("button", "cc-btn", "close"); close.type = "button";
      close.addEventListener("click", () => { menu.hidden = true; });
      menu.append(add, volRow, close);
    }
    studyBtn.addEventListener("click", () => { menu.hidden = !menu.hidden; if (!menu.hidden) drawMenu(); });

    // ---- the chart ------------------------------------------------------------------------------
    C.pal = (hooks.colors && hooks.colors()) || BASE;
    const candleColors = () => { const u = rgb(C.pal.up), d = rgb(C.pal.down);
      return {upColor: u, downColor: d, borderUpColor: u, borderDownColor: d, wickUpColor: u, wickDownColor: d}; };
    // The page changed its colors: the same chart, drawn again in them.
    function paint() {
      const pal = (hooks.colors && hooks.colors()) || BASE;
      if (pal === C.pal || C.drag) return;
      C.pal = pal;
      if (!C.ready) return;
      C.chart.applyOptions({layout: {textColor: pal.text, panes: {separatorColor: pal.line}}, grid: {vertLines: {color: pal.grid}, horzLines: {color: pal.grid}},
        rightPriceScale: {borderColor: pal.line}, timeScale: {borderColor: pal.line}});
      C.shade.applyOptions({color: pal.shade});
      C.candle.applyOptions({...candleColors(), priceLineColor: pal.entry});
      C.orderKey = null;
      draw();
      if (C.pos) setOrderLines(C.pos);
    }
    function make() {
      const L = window.LightweightCharts;
      C.chart = L.createChart(plot, {autoSize: true,
        layout: {background: {color: "transparent"}, textColor: C.pal.text, fontSize: 11, attributionLogo: true,
                 panes: {separatorColor: C.pal.line, separatorHoverColor: "rgba(76,141,255,.3)", enableResize: true}},
        grid: {vertLines: {color: C.pal.grid}, horzLines: {color: C.pal.grid}},
        rightPriceScale: {borderColor: C.pal.line}, timeScale: {borderColor: C.pal.line, timeVisible: true, secondsVisible: false, rightOffset: 4},
        crosshair: {mode: 0}, handleScale: true, handleScroll: true});
      // Premarket and after-hours shading: a faint column behind those candles, on a scale of its own.
      C.shade = C.chart.addSeries(L.HistogramSeries, {priceScaleId: "shade", priceLineVisible: false, lastValueVisible: false,
        color: C.pal.shade, priceFormat: {type: "volume"}});
      C.chart.priceScale("shade").applyOptions({scaleMargins: {top: 0, bottom: 0}, visible: false});
      C.candle = C.chart.addSeries(L.CandlestickSeries, {...candleColors(), priceLineColor: C.pal.entry,
        // When the page asks (One screen), the price scale also makes room for the entry, stop and targets, unless
        // that would press the candles into less than a quarter of the height.
        autoscaleInfoProvider: original => {
          const res = original(), r = res && res.priceRange;
          if (!r || !hooks.fitLines || !hooks.fitLines(C) || !C.orders) return res;
          const lines = C.orders.filter(o => o.kind !== "maxloss").map(o => o.price).concat([...(C.marks || new Map()).values()].filter(m => m.fit).map(m => m.price));
          const span = Math.max(r.maxValue - r.minValue, r.maxValue * 0.001);
          let lo = r.minValue, hi = r.maxValue;
          for (const v of lines.sort((a, b) => Math.abs(a - (lo + hi) / 2) - Math.abs(b - (lo + hi) / 2)))
            if (Math.max(hi, v) - Math.min(lo, v) <= span * 4) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
          return {...res, priceRange: {minValue: lo, maxValue: hi}};
        }});
      C.ready = true;
      setVolume();
    }
    function setVolume() {
      if (!C.ready) return;
      const L = window.LightweightCharts;
      if (C.spec.volume && !C.vol) {
        C.vol = C.chart.addSeries(L.HistogramSeries, {priceFormat: {type: "volume"}, priceLineVisible: false, lastValueVisible: false}, 1);
        const panes = C.chart.panes();
        if (panes.length > 1) { panes[0].setStretchFactor(4); panes[1].setStretchFactor(1); }
      } else if (!C.spec.volume && C.vol) { C.chart.removeSeries(C.vol); C.vol = null; }
    }
    const T = t => (C.daily ? t : t + etOffset(t));
    const cbar = c => {
      const up = c.c >= c.o, k = rgb(up ? C.pal.up : C.pal.down, c.approx ? 0.45 : null);
      return {time: T(c.t), open: c.o, high: c.h, low: c.l, close: c.c, color: k, borderColor: k, wickColor: k};
    };
    const vbar = c => ({time: T(c.t), value: c.v, color: rgb(c.c >= c.o ? C.pal.up : C.pal.down, 0.35)});
    const sbar = c => (c.x ? {time: T(c.t), value: 1} : {time: T(c.t)});
    // The library joins a line across candles without a value (yesterday's VWAP to today's). So a
    // candle without a value gets an invisible point: the first half of a gap carries the value before
    // it, the second half the value after it, and the jump between them joins two invisible points.
    function lineData(pts, i) {
      const n = pts.length, out = new Array(n);
      let prev = null, k = 0;
      while (k < n) {
        const v = pts[k][1 + i];
        if (v != null) { out[k] = {time: T(pts[k][0]), value: v}; prev = v; k++; continue; }
        let e = k;
        while (e < n && pts[e][1 + i] == null) e++;
        const next = e < n ? pts[e][1 + i] : null, mid = k + Math.ceil((e - k) / 2);
        for (let j = k; j < e; j++) {
          const val = j < mid ? (prev != null ? prev : next) : (next != null ? next : prev);
          out[j] = val == null ? {time: T(pts[j][0])} : {time: T(pts[j][0]), value: val, color: "transparent"};
        }
        k = e;
      }
      return out;
    }
    function lineEnd(pts, i) {
      // {carry: the last value the line had, gap: its newest candle has none}
      let carry = null;
      for (let k = pts.length - 1; k >= 0 && carry == null; k--) carry = pts[k][1 + i];
      return {carry, gap: pts.length ? pts[pts.length - 1][1 + i] == null : true};
    }

    function studyLines() {
      // One line series per study line, rebuilt when the list of studies changed. Returns true when rebuilt.
      const L = window.LightweightCharts;
      const want = JSON.stringify(C.spec.studies);
      if (want === C.drawnSpec) return false;
      for (const s of C.lines.values()) C.chart.removeSeries(s);
      C.lines.clear();
      for (const s of C.spec.studies) {
        const names = s.kind === "vwap" ? ["vwap", ...(s.bands || []).flatMap(b => ["up" + b, "dn" + b])] : [s.kind];
        names.forEach((name, i) => {
          C.lines.set(studyKey(s) + "|" + i, C.chart.addSeries(L.LineSeries, {color: s.color || "#d6a52b", lineWidth: 1, lineStyle: i ? 2 : 0,
            priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false}));
        });
      }
      C.drawnSpec = want;
      return true;
    }
    function draw() {
      // Set everything again from what this cell holds.
      const rows = C.rows;
      C.candle.setData(rows.map(cbar));
      C.shade.setData(C.daily ? [] : rows.map(sbar));
      if (C.vol) C.vol.setData(rows.map(vbar));
      for (const [k, s] of C.lines) {
        const [key, i] = k.split("|");
        s.setData(lineData(C.study[key] || [], +i));
        C.lineEnds.set(k, lineEnd(C.study[key] || [], +i));
      }
    }
    function take(a) {
      // Merge an answer into what this cell holds. Returns true when everything has to be set again.
      const lastT = C.rows.length ? C.rows[C.rows.length - 1].t : null;
      if (a.reset) {
        C.rows = a.candles || [];
        C.study = {};
        for (const [k, v] of Object.entries(a.studies || {})) C.study[k] = v.points || [];
        // A study added while this answer was on its way is not in it: ask for everything again.
        C.key = C.spec.studies.every(s => studyKey(s) in (a.studies || {})) ? a.key : null;
        return true;
      }
      if (a.key !== C.key) { C.key = null; return false; }               // not what this cell has: ask for everything
      if (a.from == null) return false;
      const old = new Map(C.rows.filter(c => c.t >= a.from).map(c => [c.t, c]));
      let full = false;
      for (const c of a.candles) {
        const o = old.get(c.t);
        if (lastT != null && c.t < lastT && (!o || !same(o, c))) full = true;      // an older candle changed
        old.delete(c.t);
      }
      if (old.size) full = true;                                         // a candle went away
      C.rows = C.rows.filter(c => c.t < a.from).concat(a.candles);
      for (const [k, v] of Object.entries(a.studies || {}))
        C.study[k] = (C.study[k] || []).filter(p => p[0] < a.from).concat(v.points || []);
      if (!full) {
        for (const c of a.candles) {
          if (lastT != null && c.t < lastT) continue;
          C.candle.update(cbar(c));
          if (!C.daily) C.shade.update(sbar(c));
          if (C.vol) C.vol.update(vbar(c));
        }
        for (const [k, s] of C.lines) {
          const [key, i] = k.split("|");
          const end = C.lineEnds.get(k) || {carry: null, gap: true};
          let again = false;
          for (const p of ((a.studies || {})[key] || {}).points || []) {
            if (lastT != null && p[0] < lastT) continue;
            const v = p[1 + +i];
            if (v == null) {
              s.update(end.carry == null ? {time: T(p[0])} : {time: T(p[0]), value: end.carry, color: "transparent"});
              end.gap = true;
            } else if (end.gap) { again = true; break; }             // the line starts again after a gap: set it whole
            else { s.update({time: T(p[0]), value: v}); end.carry = v; }
          }
          if (again) { s.setData(lineData(C.study[key] || [], +i)); C.lineEnds.set(k, lineEnd(C.study[key] || [], +i)); }
          else C.lineEnds.set(k, end);
        }
      }
      return full;
    }

    // ---- drawn levels and order lines --------------------------------------------------------------
    function setLevels(levels) {
      const want = new Map((levels || []).map(l => [l.id, l.price]));
      for (const [id, l] of C.levelLines) {
        if (!want.has(id)) { C.candle.removePriceLine(l.line); C.levelLines.delete(id); }
        else if (want.get(id) !== l.price && !(C.drag && C.drag.id === id)) { l.price = want.get(id); l.line.applyOptions({price: l.price}); }
      }
      for (const [id, price] of want) {
        if (C.levelLines.has(id)) continue;
        // Dotted and labeled "L": a drawn level never looks like an order.
        C.levelLines.set(id, {price, line: C.candle.createPriceLine({price, color: "#8aa0b8", lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: "L"})});
      }
    }
    function setOrderLines(p) {
      // The entry, stop and targets of an open stock position in this symbol. A fixed stop and a single
      // target can be dragged when the page asked for it and the position's open time is known (the
      // move is tied to that very position). Never a trailing stop, never one of two targets.
      const can = !!(hooks.moveDrop && p && p.opened && !p.trail && (!hooks.canMove || hooks.canMove(C, p)));
      const tg = p ? (p.targets_all || []) : [];
      const want = !p ? [] : [
        {kind: "entry", title: "Entry", price: p.r ? p.r.entry : p.avg_price, color: C.pal.entry, drag: false},
        {kind: "stop", title: "Stop", price: p.stop_price, color: rgb(C.pal.down), drag: can},
        // Dotted and labeled "(app)": an app-watched cap never looks like a Schwab order.
        ...(p.max_loss && p.max_loss.trigger != null && ["ARMED", "PAUSED", "SENDING"].includes(p.max_loss.state)
          ? [{kind: "maxloss", title: p.max_loss.state === "PAUSED" ? "Max loss (paused)" : "Max loss (app)",
              price: p.max_loss.trigger, color: p.max_loss.state === "PAUSED" ? "#d6a52b" : "#ff4d6d", drag: false, lineStyle: 1}]
          : []),
        ...tg.map((t, i) => ({kind: "target", title: `Target${tg.length > 1 ? " " + (i + 1) : ""}`, price: t.price, color: rgb(C.pal.up),
                              drag: can && tg.length === 1, qty: t.qty}))].filter(x => x.price != null && isFinite(x.price));
      // What the line is worth ("-$219.60 -1.00R"), when the page wants it on the chart.
      if (hooks.lineNote) for (const o of want) { const n = hooks.lineNote(p, o); if (n) o.note = n; }
      C.pos = p || null;
      const key = JSON.stringify(want);
      if (!C.ready || key === C.orderKey) return;
      for (const o of C.orders) C.candle.removePriceLine(o.line);
      C.orders = want.map(o => ({...o, price: Number(o.price), line: C.candle.createPriceLine({price: Number(o.price), color: o.color,
        lineWidth: o.drag ? 2 : 1, lineStyle: o.lineStyle ?? 2, axisLabelVisible: true, title: (o.drag ? `${o.title} (drag)` : o.title) + (o.note ? `  ${o.note}` : "")})}));
      C.orderKey = key;
    }
    // Prices the page marks on this chart (the Pad's stop box, the ticket's, a price on its way there).
    // Lines only. setMark(id, null) removes one; setMark(null) removes all.
    // fit: the price scale makes room for it, like for the entry, stop and targets.
    function setMark(id, price, title, color, fit) {
      if (!C.marks) C.marks = new Map();
      if (id == null) { for (const k of [...C.marks.keys()]) setMark(k, null); return; }
      const key = price == null ? "" : `${price}|${title}|${color}`;
      const old = C.marks.get(id);
      if ((old ? old.key : "") === key) return;
      if (old) { if (C.candle) { try { C.candle.removePriceLine(old.line); } catch (e) {} } C.marks.delete(id); }
      if (price == null || !C.ready) return;
      C.marks.set(id, {key, price, fit: !!fit, line: C.candle.createPriceLine({price, color: color || "#d6a52b", lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title})});
    }
    // Faint bands between two prices ({a, b, color}), behind the candles. A picture only.
    function setBands(list) {
      if (!C.ready) return;
      const key = JSON.stringify(list);
      if (key === (C.bandKey || "[]")) return;
      C.bandKey = key; C.bands = list;
      if (!C.bandView) {
        const view = {zOrder: () => "bottom", renderer: () => ({draw: target => target.useBitmapCoordinateSpace(s => {
          for (const b of C.bands) {
            const y1 = C.candle.priceToCoordinate(b.a), y2 = C.candle.priceToCoordinate(b.b);
            if (y1 == null || y2 == null) continue;
            s.context.fillStyle = b.color;
            s.context.fillRect(0, Math.min(y1, y2) * s.verticalPixelRatio, s.bitmapSize.width, Math.abs(y1 - y2) * s.verticalPixelRatio);
          }
        })})};
        C.bandView = {attached: o => { C.bandRedraw = o.requestUpdate; }, updateAllViews: () => {}, paneViews: () => [view]};
        C.candle.attachPrimitive(C.bandView);
      }
      if (C.bandRedraw) C.bandRedraw();
    }
    // ---- a proposed stop or target move (the page sends it, or not) --------------------------------
    function dropMove(tell = true) {
      const m = C.move;
      if (!m) return;
      C.move = null;
      if (m.line && C.candle) { try { C.candle.removePriceLine(m.line); } catch (e) {} }
      mchip.hidden = true; mchip.textContent = "";
      if (tell && hooks.moveCancel) hooks.moveCancel(C, m);
    }
    function nearOrder(y) {
      if (!hooks.moveDrop || !C.ready) return null;
      if (C.move && !C.move.dragging) {                                 // the proposed line itself: grab it again
        const my = C.candle.priceToCoordinate(C.move.price);
        if (my != null && Math.abs(my - y) < 7) return {again: true};
      }
      let best = null, bestD = 7;
      for (const o of C.orders) {
        if (!o.drag) continue;
        const oy = C.candle.priceToCoordinate(o.price);
        if (oy == null) continue;
        const d = Math.abs(oy - y);
        if (d < bestD) { best = o; bestD = d; }
      }
      return best;
    }
    function startMove(o, e) {
      const p = C.pos;
      if (!p) return;
      // A price box with the focus is not redrawn by the page: it would keep showing an old price
      // beside the one this drag puts in it. Take the focus away first (as the Cockpit ladder does).
      if (document.activeElement && document.activeElement.matches && document.activeElement.matches("input, textarea, select")) document.activeElement.blur();
      let m = C.move;
      if (o.again && hooks.moveStart) hooks.moveStart(C, m);            // grabbed again: what was proposed before is withdrawn
      if (!o.again) {
        dropMove();
        m = C.move = {kind: o.kind, from: o.price, price: o.price, sym: C.symbol,      // the symbol it was dragged on, kept
                      ident: {side: p.side, opened: p.opened, qty: Math.abs(p.qty)},
                      line: C.candle.createPriceLine({price: o.price, color: rgb(o.kind === "stop" ? C.pal.down : C.pal.up), lineWidth: 2, lineStyle: 0,
                                                      axisLabelVisible: true, title: o.kind === "stop" ? "new stop" : "new target"})};
      }
      m.dragging = true; m.pointer = e.pointerId;
      try { plot.setPointerCapture(e.pointerId); } catch (err) {}
      // The end of the drag is heard on the whole page: a pointer let go outside the chart (possible
      // when the capture failed) gives the move up, it never leaves a line following the mouse.
      const end = ev => {
        if (ev.pointerId !== m.pointer) return;
        document.removeEventListener("pointerup", end, true);
        document.removeEventListener("pointercancel", end, true);
        finishMove(ev.type === "pointerup" && plot.contains(ev.target), ev);
      };
      document.addEventListener("pointerup", end, true);
      document.addEventListener("pointercancel", end, true);
      mchip.hidden = false; mchip.textContent = `${m.kind === "stop" ? "Stop" : "Target"} ${fmt(m.from)} to ${fmt(m.price)}`;
    }
    function finishMove(keep, e) {
      const m = C.move;
      if (!m || !m.dragging) return;
      try { plot.releasePointerCapture(e.pointerId); } catch (err) {}
      m.dragging = false;
      if (!keep || Math.abs(m.price - m.from) < (m.from < 1 ? 0.00005 : 0.005)) { dropMove(); return; }    // dropped where it was
      m.droppedAt = Date.now();
      hooks.moveDrop(C);
    }
    function near(y) {
      let best = null, bestD = 7;
      for (const [id, l] of C.levelLines) {
        const ly = C.candle.priceToCoordinate(l.price);
        if (ly == null) continue;
        const d = Math.abs(ly - y);
        if (d < bestD) { best = {id, y: ly, price: l.price}; bestD = d; }
      }
      return best;
    }
    const yOf = e => e.clientY - plot.getBoundingClientRect().top;
    function flash(text) {
      // A sentence the user must get to read (a refusal, a save that failed): it stays 5 s, and the feed's
      // own notes do not overwrite it meanwhile.
      C.flashUntil = Date.now() + 5000;
      note.textContent = text; note.classList.add("warn");
      setTimeout(() => { if (Date.now() >= C.flashUntil - 50) { note.classList.remove("warn"); if (note.textContent === text) note.textContent = ""; } }, 5000);
    }
    const say = text => { if (Date.now() >= (C.flashUntil || 0)) { note.classList.remove("warn"); note.textContent = text; } };
    async function saveLevel(op, id, price) {
      if (!hooks.level || !C.symbol) return;
      const sym = C.symbol;
      try {
        const r = await hooks.level(op, sym, id, price);
        if (sym !== C.symbol) return;
        if (r && r.levels) setLevels(r.levels); else flash((r && (r.detail || r.error)) || "The level was not saved.");
      } catch (e) { flash("The level was not saved: Edge Trader did not answer."); }
    }
    plot.addEventListener("pointerdown", e => {
      if (!C.ready || !C.symbol || e.button !== 0) return;
      const y = yOf(e);
      if (C.tool) {
        // Place a level: one click, then the tool switches off again.
        const price = C.candle.coordinateToPrice(y);
        e.stopPropagation(); e.preventDefault();
        C.tool = false; levelBtn.classList.remove("on"); plot.classList.remove("tool");
        if (price != null && price > 0) saveLevel("add", null, snap(price));
        return;
      }
      if (e.target.closest(".cc-chip")) return;
      const order = nearOrder(y);
      if (order) {                                                       // a stop or target line: propose a move
        e.stopPropagation(); e.preventDefault();
        startMove(order, e);
        return;
      }
      const hit = near(y);
      if (!hit) return;
      e.stopPropagation(); e.preventDefault();                           // the chart must not scroll while a level moves
      C.drag = {id: hit.id, from: hit.price, price: hit.price, pointer: e.pointerId};
      try { plot.setPointerCapture(e.pointerId); } catch (err) {}
    }, true);
    plot.addEventListener("dblclick", e => {
      // A double-click on a price (not on the price scale, not on a line being worked on): the page is told.
      if (!hooks.pick || !C.ready || !C.symbol || C.tool || C.drag || C.move) return;
      const box = plot.getBoundingClientRect();
      let scale = 0; try { scale = C.chart.priceScale("right").width(); } catch (err) {}
      if (e.clientX > box.right - scale) return;
      // Only inside the candle pane: under it (volume, the time axis) the library still gives a price.
      let paneH = -1; try { paneH = C.chart.panes()[0].getHeight(); } catch (err) {}
      const y = yOf(e);
      if (!(y >= 0 && y <= paneH)) return;
      const price = C.candle.coordinateToPrice(y);
      if (price != null && price > 0) hooks.pick(C, snap(price));
    });
    body.addEventListener("pointermove", e => {
      const y = yOf(e);
      if (C.move && C.move.dragging) {
        const price = C.candle.coordinateToPrice(y);
        if (price != null && price > 0) {
          C.move.price = snap(price);
          C.move.line.applyOptions({price: C.move.price});
          mchip.textContent = `${C.move.kind === "stop" ? "Stop" : "Target"} ${fmt(C.move.from)} to ${fmt(C.move.price)}`;
        }
        return;
      }
      if (C.drag) {
        const price = C.candle.coordinateToPrice(y);
        if (price != null && price > 0) {
          C.drag.price = snap(price);
          const l = C.levelLines.get(C.drag.id);
          if (l) l.line.applyOptions({price: C.drag.price});
        }
        chip.hidden = false; chip.style.top = `${y - 9}px`; chip.textContent = `L ${fmt(C.drag.price)}`;
        return;
      }
      if (e.target.closest(".cc-chip")) return;                          // on the chip itself: leave it where it is
      const hit = C.ready && !C.tool ? near(y) : null;
      chip.hidden = !hit;
      if (hit && chip.dataset.id !== hit.id + "@" + hit.price) {
        chip.dataset.id = hit.id + "@" + hit.price;
        chip.style.top = `${hit.y - 9}px`;
        chip.textContent = "";
        const x = el("button", "cc-x", "delete"); x.type = "button";
        x.addEventListener("click", () => { chip.hidden = true; chip.dataset.id = ""; saveLevel("delete", hit.id); });
        chip.append(el("span", null, `L ${fmt(hit.price)}`), x);
      } else if (!hit) chip.dataset.id = "";
    });
    const endDrag = keep => e => {
      if (!C.drag || e.pointerId !== C.drag.pointer) return;
      const d = C.drag; C.drag = null; chip.hidden = true; chip.dataset.id = "";
      try { plot.releasePointerCapture(e.pointerId); } catch (err) {}
      const l = C.levelLines.get(d.id);
      if (!l) return;
      if (keep && d.price !== d.from) { l.price = d.price; saveLevel("move", d.id, d.price); }
      else l.line.applyOptions({price: d.from});
    };
    plot.addEventListener("pointerup", endDrag(true), true);
    plot.addEventListener("pointercancel", endDrag(false), true);
    body.addEventListener("pointerleave", () => { if (!C.drag) { chip.hidden = true; chip.dataset.id = ""; } });

    // ---- what the feed sent ---------------------------------------------------------------------
    function request() {
      return {id: C.id, symbol: C.symbol, tf: C.spec.tf, studies: C.spec.studies, key: C.key};
    }
    async function apply(a, position) {
      if (!a || a.empty || !C.symbol) { C.ans = null; headline(); return; }
      if (a.symbol !== C.symbol || (a.tf && a.tf !== C.spec.tf)) return;    // an answer for what this cell showed before
      C.ans = a;
      if (a.refused) { say(a.refused); headline(); return; }
      if (a.waiting) { say(a.invalid ? `Schwab does not know ${C.symbol}.` : "Loading candles..."); headline(); return; }
      try {
        await loadLib();
        if (a !== C.ans) return;                                        // a newer answer arrived while the library loaded
        if (!C.ready) make();
        const daily = DAILY.has(C.spec.tf);
        if (daily !== C.daily) { C.daily = daily; C.chart.applyOptions({timeScale: {timeVisible: !daily}}); }
        if (studyLines() && !a.reset) { C.key = null; return; }           // new lines need their whole history: asked next time
        const first = !C.rows.length;
        if (take(a)) draw();
        if (first && C.rows.length) {
          // A new symbol or timeframe: fit its prices. A price axis dragged earlier switches auto scaling
          // off, and it would otherwise keep the old symbol's range (its candles off screen).
          C.chart.priceScale("right").applyOptions({autoScale: true});
          C.chart.timeScale().scrollToRealTime();
        }
        setLevels(a.levels);
        setOrderLines(position);
        C.okAt = Date.now();                                            // answered AND drawn
        say(C.rows.length ? "" : (a.invalid ? `Schwab does not know ${C.symbol}.` : a.error || "Waiting for candles..."));
      } catch (e) {
        // Whatever failed (the library, drawing): the next answer sets everything from scratch, so a
        // half drawn chart never stays.
        C.key = null; C.rows = []; C.study = {};
        note.textContent = "The chart is not drawing. Trying again...";
      }
      headline();
    }
    function headline() {
      const a = C.ans;
      labels.textContent = ""; status.textContent = ""; status.className = "cc-st";
      if (!a || !C.symbol || a.refused || a.waiting) return;
      const daily = DAILY.has(C.spec.tf);
      const q = a.quote, parts = [];
      if (q && q.bid != null && q.ask != null) parts.push(`Bid ${fmt(q.bid)}`, `Ask ${fmt(q.ask)}`, `Spread ${fmt(q.ask - q.bid)}`);
      if (a.labels && a.labels.atr != null) parts.push(`ATR ${fmt(a.labels.atr)}`);
      if (a.labels && a.labels.rvol) parts.push(`RVol ${a.labels.rvol.x.toFixed(2)} (${a.labels.rvol.days}d)`);
      labels.textContent = parts.join("  ");
      const stale = Date.now() - C.okAt > STALE_MS;                    // this page has no fresh answer: never look live
      const built = C.rows.some(c => c.approx);
      const bad = [], ok = [];
      if (stale) bad.push("NOT UPDATING: no answer from Edge Trader");
      if (a.invalid) bad.push(`Schwab does not know ${C.symbol}`);
      if (a.error) bad.push(a.error);
      if (!a.seeded) bad.push(daily ? "waiting for Schwab's daily candles" : "loading Schwab's candles: only what this app saw so far");
      if (q && q.delayed) bad.push("DELAYED quote: no live candle");
      else if (q && q.stale) bad.push("the quote is stale");
      else if (!q && !daily) bad.push("no quote yet");
      if (a.seeded && a.age_s != null && a.age_s > 150 && !daily) bad.push(`Schwab candles ${Math.round(a.age_s / 60)} min behind`);
      if (!daily) ok.push(a.source === "scanner" ? "Scanner ticks" : "Schwab quotes, about every 3 s");
      if (a.seen_age_s != null && !daily) ok.push(`newest trade ${Math.round(a.seen_age_s)} s old`);
      if (built) ok.push(daily ? "the last candle is still forming" : "paler candles are built here until Schwab's arrive");
      if (a.total > C.rows.length && C.rows.length) ok.push(`showing the last ${C.rows.length.toLocaleString("en-US")} candles`);
      status.textContent = [...bad, ...ok].join(" · ");
      if (bad.length) status.className = "cc-st bad";
    }

    function destroy() {
      if (C.chart) C.chart.remove();
      root.remove();
    }

    Object.assign(C, {root, body, setSpec, request, apply, headline, destroy, mchip, dropMove, flash, setMark, setBands, paint,
      setFollow(sym) { C.follow = sym || null; resolve(); },
      layout() { return {symbol: C.spec.symbol, tf: C.spec.tf, studies: C.spec.studies, volume: C.spec.volume}; }});
    fresh();
    return C;
  }

  return {create, TFS};
})();
