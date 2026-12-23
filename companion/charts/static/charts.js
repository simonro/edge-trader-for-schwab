// Charts workspace. Main page: the chart of the selected stock position, above the workbench.
// Chart window (?view=chart): that same chart, detached into its own window.
// On those two a fixed stop or a single target line can be dragged: the drop only fills the page's own
// Move stop / target price box and shows a chip; Send on the chip IS the page's own order button (the
// same one the workbench and the Cockpit ladder use), and the server refuses it unless the position and
// the line still are what was dragged. Nothing in this file sends an order by itself.
// Charts window (?view=charts&win=1..4): a grid of 1, 2, 4 or 6 cells; each cell has its own timeframe
// and studies and is pinned to a symbol or follows the active symbol. Every window: tells the server
// which symbol the user acted on last (a trade picked, a symbol typed in the ticket or the Pad).
// The Charts windows are TABLED (Simon, 2026-11-23): everything about them is off unless the server
// says otherwise in this script's first line (EDGE_CHART_WINDOWS=1). Off: only the main page's chart.
// Nothing here places, changes or cancels an order: this script reads /api/charts/feed and saves
// layouts and drawn levels. Uses the page's helpers ($, post, VIEW, SEL, lastState, select).
(() => {
  const CHARTS = VIEW === "charts", MAIN = !VIEW, WINDOWS = window.EDGE_CHART_WINDOWS === true;
  const SOLO = VIEW === "chart", POSITION = MAIN || SOLO;       // POSITION: one chart that follows the selected stock position
  const WIN = MAIN ? "main" : SOLO ? "chart" : (["1", "2", "3", "4"].includes(new URLSearchParams(location.search).get("win"))
    ? new URLSearchParams(location.search).get("win") : "1");
  const STOCK = new Set(["EQUITY", "COLLECTIVE_INVESTMENT"]);
  const SYMBOL = /^(?:[A-Z]{1,5}(?:[./][A-Z]{1,2})?|\$[A-Z]{1,6}(?:\.[A-Z]{1,2})?)$/;
  const S = {cells: [], grid: 0, focus: null, busy: false, okAt: 0, fast: false, active: null, saveTimer: null, shut: false,
             told: null, relay: false, demo: false};

  // One screen's chart colors (cockpit.css, "Slate"); every other chart keeps the usual ones.
  const SLATE = {up: "92,196,154", down: "238,125,114", entry: "#7fb0f5", text: "#98a2af", line: "#2a3038", grid: "rgba(152,162,175,.07)", shade: "rgba(152,162,175,.035)"};
  const css = document.createElement("style");
  css.textContent = `
    .cc { display: flex; flex-direction: column; min-width: 0; min-height: 0; position: relative; background: var(--panel); border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
    .cc-h { display: flex; align-items: center; gap: 6px; padding: 4px 8px; min-height: 30px; border-bottom: 1px solid var(--line); font-size: 11.5px; color: var(--muted); flex-wrap: wrap; }
    .cc-sym { width: 74px; height: 22px; padding: 0 6px; background: var(--panel2); border: 1px solid var(--line-hi); border-radius: 4px; color: var(--text);
      font: 700 12.5px var(--mono); text-transform: uppercase; }
    .cc-tf { height: 22px; background: var(--panel2); border: 1px solid var(--line-hi); border-radius: 4px; color: var(--text); font: 600 11.5px var(--sans); }
    .cc-btn { height: 22px; padding: 0 7px; background: transparent; border: 1px solid var(--line-hi); border-radius: 4px; color: var(--muted); font: 600 11px var(--sans); cursor: pointer; }
    .cc-btn:hover { color: var(--text); } .cc-btn.on { color: var(--blue); border-color: rgba(76,141,255,.6); background: var(--blue-bg); }
    .cc-lab { font: 500 11.5px var(--mono); color: var(--text); white-space: nowrap; }
    .cc-st { flex: 1; min-width: 120px; text-align: right; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .cc-st.bad { color: var(--amber); }
    .cc-b { position: relative; flex: 1; min-height: 0; }
    .cc-plot { position: absolute; inset: 0; } .cc-plot.tool { cursor: crosshair; }
    /* The chart library lays itself out with a table: the page's own table styles must not reach it. */
    .cc-plot table { border-collapse: separate; border-spacing: 0; }
    .cc-plot td { padding: 0 !important; height: auto; border: 0; white-space: normal; }
    .cc-chip[hidden] { display: none; }
    .cc-note { position: absolute; inset: 0; display: grid; place-items: center; color: var(--dim); font-size: 12.5px; pointer-events: none; text-align: center; padding: 0 20px; }
    .cc-note.warn { color: var(--amber); font-weight: 600; font-size: 13.5px; text-shadow: 0 0 6px #000, 0 0 2px #000; }
    .cc-chip { position: absolute; left: 8px; z-index: 5; display: flex; align-items: center; gap: 6px; padding: 1px 6px; border-radius: 4px;
      background: var(--panel2); border: 1px solid var(--line-hi); font: 600 11px var(--mono); color: var(--text); }
    .cc-x { border: 0; background: transparent; color: #ff8f88; font: 600 11px var(--sans); cursor: pointer; padding: 0; }
    .cc-menu { position: absolute; top: 32px; left: 8px; z-index: 8; min-width: 300px; padding: 8px 10px; border-radius: 8px; background: var(--panel);
      border: 1px solid var(--line-hi); box-shadow: 0 12px 36px rgba(0,0,0,.55); font-size: 12px; display: grid; gap: 6px; }
    .cc-menu[hidden] { display: none; }
    .cc-mrow { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; } .cc-mname { min-width: 90px; color: var(--text); }
    .cc-mrow input[type=color] { width: 22px; height: 22px; padding: 0; border: 0; background: transparent; }
    .cc-len { width: 56px; height: 22px; background: var(--panel2); border: 1px solid var(--line-hi); border-radius: 4px; color: var(--text); font: 600 11.5px var(--mono); padding: 0 4px; }
    .cc.fixed .cc-h > .cc-btn:first-of-type { display: none; }
    .cc.fixed .cc-sym { pointer-events: none; border-color: transparent; background: transparent; width: 64px; }
    .cc.link .cc-h > .cc-btn:first-of-type { display: none; }
    .cc.link .cc-sym { width: 84px; height: 26px; font-size: 13.5px; }
    .cc.focus { border-color: rgba(76,141,255,.55); }
    .cc-move { position: absolute; top: 8px; left: 10px; z-index: 6; max-width: 420px; padding: 7px 10px; border-radius: 8px; display: grid; gap: 4px;
      background: var(--panel); border: 1px solid var(--line-hi); box-shadow: 0 10px 30px rgba(0,0,0,.5); font-size: 12px; color: var(--text); }
    .cc-move[hidden] { display: none; }
    .cc-move .l1 { font-weight: 600; } .cc-move .l1 b { font-family: var(--mono); }
    .cc-move .l2 { color: var(--muted); } .cc-move .l2.amb { color: var(--amber); } .cc-move .l2.neg { color: #ff8f88; }
    .cc-move .l3 { display: flex; align-items: center; gap: 8px; margin-top: 2px; }
    .cc-result { position: absolute; top: 8px; right: 78px; z-index: 6; max-width: 380px; padding: 7px 10px; border-radius: 8px; display: grid; gap: 4px;
      background: var(--panel); border: 1px solid var(--line-hi); box-shadow: 0 10px 30px rgba(0,0,0,.5); font-size: 12px; color: var(--text); }
    .cc-result[hidden] { display: none; }
    .cc-result .l1 { font-weight: 600; } .cc-result .l2.ok { color: var(--green); } .cc-result .l2.bad { color: #ff8f88; }
    .cc-result .btn { justify-self: start; }
    #charts-main .cm-h .popbtn { margin-left: 0; }
    body.view-chart .only-float { display: inline-flex !important; }
    body.view-chart .only-main { display: none !important; }
    body.view-chart { min-width: 0; }
    body.view-chart header { height: auto; flex-wrap: wrap; gap: 8px; padding: 4px 10px; row-gap: 4px; }
    body.view-chart header h1, body.view-chart #fresh, body.view-chart #auth, body.view-chart #voice, body.view-chart #arm-chip,
    body.view-chart .stats, body.view-chart .bottom, body.view-chart #lock, body.view-chart .attn { display: none; }
    body.view-chart .clock { font-size: 14px; }
    body.view-chart main { display: block; padding: 6px; }
    body.view-chart main > section:not(#chartwin) { display: none; }
    #chartwin { display: flex; height: calc(100vh - 52px); border: 0; background: transparent; }
    #chartwin .cc { flex: 1; }
    #charts-main { border-bottom: 1px solid var(--line); background: var(--panel); flex: none; }
    #charts-main[hidden] { display: none; }
    #charts-main .cm-h { display: flex; align-items: center; gap: 10px; padding: 4px 14px; font-size: 11.5px; color: var(--muted); cursor: pointer; user-select: none; }
    #charts-main .cm-h a { color: var(--muted); margin-left: auto; }
    #charts-main .cm-q { display: inline-flex; align-items: center; gap: 6px; height: 18px; padding: 0 8px; border-radius: 9px;
      background: #141a22; color: #aab4bf; font-weight: 600; font-size: 11px; }
    #charts-main .cm-q:empty { display: none; }
    #charts-main .cm-q.live { background: var(--green-bg); color: var(--green); }
    #charts-main .cm-q button { border: 0; background: none; padding: 0; color: #9fc0ff; font: inherit; cursor: pointer; }
    #charts-main .cm-b { height: 340px; display: flex; } #charts-main .cm-b .cc { flex: 1; border: 0; border-radius: 0; }
    #charts-main.shut .cm-b { display: none; }
    #charts-main.nosym .cm-b { height: 66px; }
    body.view-charts .only-float { display: inline-flex !important; }
    body.view-charts .only-main { display: none !important; }
    body.view-charts { min-width: 0; }
    body.view-charts header { height: auto; flex-wrap: wrap; gap: 8px; padding: 4px 10px; row-gap: 4px; }
    body.view-charts header h1, body.view-charts #fresh, body.view-charts #auth, body.view-charts #voice, body.view-charts #arm-chip,
    body.view-charts .stats, body.view-charts .bottom, body.view-charts #lock, body.view-charts .attn { display: none; }
    body.view-charts .clock { font-size: 14px; }
    body.view-charts main { display: block; padding: 6px; }
    body.view-charts main > section:not(#charts) { display: none; }
    #charts { display: flex; flex-direction: column; gap: 6px; height: calc(100vh - 52px); border: 0; background: transparent; }
    #charts .cw-top { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--muted); flex: none; }
    #charts .cw-top a { color: var(--muted); margin-left: auto; }
    #charts .cw-act { width: 92px; height: 26px; padding: 0 8px; background: var(--panel2); border: 1px solid var(--line-hi); border-radius: 5px; color: var(--text);
      font: 700 13px var(--mono); text-transform: uppercase; }
    #charts .cw-grid { flex: 1; min-height: 0; display: grid; gap: 6px; }
    #charts .cw-grid.g1 { grid-template: 1fr / 1fr; } #charts .cw-grid.g2 { grid-template: 1fr / 1fr 1fr; }
    #charts .cw-grid.g4 { grid-template: 1fr 1fr / 1fr 1fr; } #charts .cw-grid.g6 { grid-template: 1fr 1fr / 1fr 1fr 1fr; }
    #charts .cw-warn { color: var(--amber); }
  `;
  document.head.appendChild(css);

  const stockPos = sym => (lastState && lastState.positions || []).find(p => p.symbol === sym && STOCK.has(p.asset_type)) || null;
  function selectedSymbol() {
    // The symbol the position chart shows: the selected stock position, or the underlying of a selected
    // option position (its chart only: an option's own stop and target are not prices of the underlying).
    const sp = MAIN && window.SPREAD_SHOWN ? window.SPREAD_SHOWN() : null;      // One screen, a spread on it: its underlying
    if (sp) return SYMBOL.test(sp.symbol) ? sp.symbol : null;
    const p = typeof SEL !== "undefined" && SEL ? (lastState && lastState.positions || []).find(x => x.symbol === SEL) : null;
    if (!p) return null;
    if (STOCK.has(p.asset_type)) return p.symbol;
    return p.asset_type === "OPTION" && SYMBOL.test(String(p.underlying || "")) ? p.underlying : null;
  }

  // ---- the active symbol: told by every window ---------------------------------------------------
  let tellTimer = null;
  function tell(symbol, source) {
    const sym = String(symbol || "").trim().toUpperCase();
    // The same thing said twice in a moment is said once. Later it is said again: another window may
    // have made another symbol active in between.
    if (!SYMBOL.test(sym) || (S.told === sym + "|" + source && Date.now() - S.toldAt < 1500)) return;
    S.told = sym + "|" + source; S.toldAt = Date.now();
    post("/api/charts/active", {symbol: sym, source}, 4000).then(r => { if (r && r.symbol) setActive(r.symbol); }).catch(() => { S.told = null; });
  }
  function tellTrade(sym) {
    const p = (lastState && lastState.positions || []).find(x => x.symbol === sym);
    if (!p) return;
    tell(STOCK.has(p.asset_type) ? p.symbol : p.underlying, "trade");     // an option position charts its underlying
  }
  if (WINDOWS) {
    // Only with Charts windows is there an active symbol to tell: without them the page is left as it is.
    const baseSelect = select;
    select = sym => { baseSelect(sym); try { tellTrade(sym); } catch (e) {} };
    document.addEventListener("input", e => {
      const id = e.target && e.target.id;
      if (id !== "t-sym" && id !== "pad-sym") return;
      clearTimeout(tellTimer);
      const v = e.target.value;
      tellTimer = setTimeout(() => tell(v, id === "t-sym" ? "ticket" : "pad"), 400);    // once the typing has settled
    });
  }
  function setActive(sym) {
    S.active = sym || null;
    if (CHARTS) {
      for (const c of S.cells) c.setFollow(S.active);
      const box = $("cw-act");
      if (box && document.activeElement !== box) box.value = S.active || "";
    }
  }

  // ---- the symbol link: the charts, the Pad and the main page's ticket (Simon, 2026-11-26) ---------------
  // One linked symbol: typed in a chart's box, in the Pad or in the main ticket, it shows in the others.
  // A price double-clicked on a chart is a proposal for the stop boxes of the Pad and the ticket; each says
  // back what its box really holds, and the chart draws that. Only symbols in boxes and lines on charts:
  // nothing here plans or sends an order, and a box is always changed through its own typing path (the
  // `input` event), so the window does exactly what it does when the user types there.
  const LINK = {seq: null, symbol: null, source: null, age: 0, readAt: 0, got: false, reading: false, gen: 0,
                prop: null, held: {}, stopReadAt: 0};
  const LINK_FRESH = 10;                           // seconds: an older symbol or stop is not typed into a box, an older held stop is not drawn
  const FROM = {chart: "the chart", pad: "the Pad", ticket: "the ticket"};
  const linkAge = () => LINK.age + (Date.now() - LINK.readAt) / 1000;
  const ageOf = rec => (rec ? (+rec.age_s || 0) + (Date.now() - LINK.stopReadAt) / 1000 : 0);
  async function readLink() {
    if (LINK.reading) return;                      // one read at a time: answers never arrive out of order
    LINK.reading = true;
    const gen = LINK.gen, ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 3000);     // never wait forever
    try {
      const r = await fetch("/api/charts/active", {cache: "no-store", signal: ctl.signal}).then(x => x.json());
      // An answer that was on its way while this page said something new is older than what the page knows.
      if (gen === LINK.gen && r && typeof r.seq === "number") {
        const now = Date.now();
        Object.assign(LINK, {seq: r.seq, symbol: r.symbol || null, source: r.source || null, age: +r.age_s || 0, readAt: now,
                             got: true, prop: r.stop && typeof r.stop.seq === "number" ? r.stop : null,
                             held: r.held && typeof r.held === "object" ? r.held : {}, stopReadAt: now});
      }
    } catch (e) {}
    finally { clearTimeout(timer); LINK.reading = false; }
  }
  const stopFmt = p => (p >= 1 ? p.toFixed(2) : p.toFixed(4));
  const typeIn = (box, value) => { box.value = value; box.dispatchEvent(new Event("input", {bubbles: true})); };
  // A window with a symbol box and a stop box that follows the link. o: {kind: "pad" | "ticket",
  // sym() -> the box's symbol ("" when this window is not on a stock), symBox(), stopBox() -> the box or
  // null when it cannot take a stop now, busy() -> nothing may be typed in now, note(text),
  // applied(what, value) after a box was changed}.
  function follower(o) {
    const K = {first: true, seen: "", at: 0, toldAt: 0, applied: null, stopSeen: null, stopAt: 0, stopTold: null,
               stopApplied: null, stopBeat: 0, stopClr: null};
    const tellStop = (symbol, price) => post("/api/charts/stop", {symbol, price, source: o.kind}, 4000);
    function stops(sym, now) {
      const prop = LINK.prop, box = o.stopBox(), held = LINK.held[o.kind] || null;
      if (prop && prop.seq !== K.stopApplied) {
        if (prop.price == null || ageOf(prop) > LINK_FRESH) { K.stopApplied = prop.seq; K.stopTold = null; }     // nothing to take, or too old
        else if (box && prop.symbol === sym && !o.busy()) {
          K.stopApplied = prop.seq; K.stopTold = null;                   // whatever the box holds now is told again
          typeIn(box, stopFmt(prop.price));
          o.note(`Stop from the chart: ${box.value}`);
          o.applied("stop", box.value);
        }
      }
      const raw = box ? box.value.trim() : "", key = sym + "|" + raw;
      if (key !== K.stopSeen) { K.stopSeen = key; K.stopAt = now; }
      if (now - K.stopAt < 450) return;                                  // still being typed
      const valid = SYMBOL.test(sym);
      // The server still shows this window's stop for a symbol it is no longer on: taken back, once.
      if (held && held.price != null && (!valid || held.symbol !== sym)) {
        if (K.stopClr !== held.seq) { K.stopClr = held.seq; tellStop(held.symbol, null).catch(() => { K.stopClr = null; }); }
        return;
      }
      if (!valid) return;
      const num = /^([0-9]+[.]?[0-9]*|[.][0-9]+)$/.test(raw) ? parseFloat(raw) : null;
      const price = num != null && num > 0 ? num : null;
      const same = !!held && held.symbol === sym && held.price === price;
      if (key === K.stopTold) {
        // Told already: said again every 3 s while it stands, so a closed window's stop leaves the chart.
        // Also when the server no longer has it (it was restarted, or another page took it back).
        if (price != null && now - K.stopBeat > 3000) { K.stopBeat = now; tellStop(sym, price).catch(() => {}); }
        return;
      }
      K.stopTold = key;
      if (same) return;
      if (price == null && !(held && held.symbol === sym && held.price != null)) return;    // no stop here and none shown: nothing to say
      K.stopBeat = now;
      tellStop(sym, price).then(r => { if (!(r && typeof r.seq === "number") && K.stopTold === key) K.stopTold = null; })
        .catch(() => { if (K.stopTold === key) K.stopTold = null; });
    }
    setInterval(async () => {
      const box = o.symBox();
      if (!box) return;
      await readLink();
      if (!LINK.got) return;
      if (K.first) {                               // what was said before this window opened is not typed into it
        K.first = false; K.applied = LINK.seq; K.stopApplied = LINK.prop ? LINK.prop.seq : null;
      }
      // sym() null: this window has no stock symbol box right now (the ticket in Option or Spread mode).
      // Nothing is told or typed then, and coming back does not count as a new symbol.
      const now = Date.now(), v0 = o.sym(), v = v0 || "";
      if (v0 === null) { stops("", now); if (LINK.seq !== K.applied && linkAge() > LINK_FRESH) K.applied = LINK.seq; return; }
      if (v !== K.seen) { K.seen = v; K.at = now; }
      // This window's symbol, once it has settled, is told once (typed, or set by a click here).
      if (v && K.toldAt !== K.at && now - K.at >= 450 && SYMBOL.test(v)) {
        const at = K.toldAt = K.at;
        if (v !== LINK.symbol) {
          post("/api/charts/active", {symbol: v, source: o.kind}, 4000)
            .then(r => { if (r && typeof r.seq === "number") K.applied = r.seq; }).catch(() => { if (K.toldAt === at) K.toldAt = 0; });
          return;
        }
      }
      stops(v, now);
      if (LINK.seq === K.applied) return;
      // Only a symbol another window of the link said, and only a fresh one: a symbol that could not be
      // typed in within LINK_FRESH seconds (this window was busy) is dropped, never typed in later.
      if (!(LINK.source in FROM) || LINK.source === o.kind || linkAge() > LINK_FRESH) { K.applied = LINK.seq; return; }
      if (o.busy()) return;
      K.applied = LINK.seq;
      if (LINK.symbol && LINK.symbol !== v) {
        K.seen = LINK.symbol; K.at = K.toldAt = now;
        typeIn(box, LINK.symbol);                  // the window's own typing path: its prices are cleared, its plan or preview dropped
        o.note(`Symbol from ${FROM[LINK.source]}: ${LINK.symbol}`);
        o.applied("symbol", LINK.symbol);
      }
    }, 500);
  }
  const inFocus = sel => document.hasFocus() && !!(document.activeElement && document.activeElement.closest(sel));
  if (VIEW === "pad") {
    follower({kind: "pad",
      sym: () => $("pad-sym").value.trim().toUpperCase(), symBox: () => $("pad-sym"), stopBox: () => $("pad-stop"),
      // Not while the Pad is being typed in, an order is shown or waits for its answer, or the editor is open.
      busy: () => inFocus("#pad-sym, #pad-stop") || !!document.querySelector("#pad-prev.show, #pad-ed.show"),
      note: text => { const m = $("pad-msg"); if (m) { m.className = "warn"; m.textContent = text; } },
      applied: (what, value) => {
        // A held symbol picks its trade 0.4 s later, like one typed in the Pad (Simon's call, 2026-11-26).
        if (what === "symbol" && (lastState && lastState.positions || []).some(p => p.symbol === value)) {
          const m = $("pad-msg"); if (m) m.textContent += " (its trade is now picked)";
        }
      }});
  }
  if (MAIN && $("t-sym") && $("t-stop")) {
    // The main page's New trade ticket, stock mode only (an option's or a spread's price is not a stock
    // price). A linked change goes through the ticket's own `input` path: the shown plan is dropped, Place
    // trade goes off and a new plan is read. On top of that Place trade is held for 1.5 s (LINK_HOLD, read
    // by the page), so a click that was on its way when the box changed sends nothing.
    const css2 = document.createElement("style");
    css2.textContent = `#t-link { font-size: 11.5px; color: var(--amber); min-height: 0; margin: 0 0 6px; } #t-link:empty { display: none; }
      .in.linkflash { outline: 2px solid var(--amber); outline-offset: 1px; }`;
    document.head.appendChild(css2);
    const line = document.createElement("div");
    line.id = "t-link";
    $("t-go").insertAdjacentElement("beforebegin", line);
    let noteTimer = null;
    const stock = () => T.asset === "EQUITY" && $("t-sym").offsetParent !== null;      // not the option or the spread ticket
    follower({kind: "ticket",
      sym: () => (stock() ? $("t-sym").value.trim().toUpperCase() : null),
      symBox: () => $("t-sym"),
      stopBox: () => (stock() && !$("t-stop").disabled ? $("t-stop") : null),
      // Not in another ticket mode, during a send, or while the ticket is being typed in.
      // Nor while the ticket shows an order whose outcome is unknown (its id must stay, so a second click only reports).
      busy: () => !stock() || T.busy || (!!T.lostKey && T.lostKey === T.intentKey) || inFocus("#ticket input, #ticket select, #ticket textarea"),
      note: text => { line.textContent = text; clearTimeout(noteTimer); noteTimer = setTimeout(() => { line.textContent = ""; }, 8000); },
      applied: what => {
        LINK_HOLD = Date.now() + 1500;
        // A share count belongs to the symbol it was typed for: a linked symbol empties it (Quantity mode),
        // so a ticket is never complete again without a touch here.
        if (what === "symbol" && T.sizeMode === "qty" && $("t-qty").value) typeIn($("t-qty"), "");
        const box = $(what === "symbol" ? "t-sym" : "t-stop");
        box.classList.add("linkflash");
        renderTicket();
        setTimeout(() => { box.classList.remove("linkflash"); renderTicket(); }, 1550);
      }});
  }

  if (!MAIN && !CHARTS && !SOLO) return;           // Entry, Manage and Pad windows: only the reporting above
  if (CHARTS && !WINDOWS) {
    const off = document.createElement("section");
    off.id = "charts";
    off.textContent = "Charts windows are switched off in this version. The chart of an open stock position is on the main page.";
    off.style.cssText = "padding:24px;color:var(--muted);font-size:13px";
    document.querySelector("main").appendChild(off);
    return;
  }

  // ---- shared: the chart cell script, the feed loop, saving -----------------------------------------
  function loadCell() {
    if (window.EdgeChart) return Promise.resolve();
    return new Promise((ok, bad) => {
      const el = document.createElement("script");
      el.src = "/charts/chartcell.js";
      el.onload = () => (window.EdgeChart ? ok() : bad(new Error("chart cell")));
      el.onerror = () => bad(new Error("chart cell"));
      document.head.appendChild(el);
    });
  }
  const hooks = {
    changed: () => { clearTimeout(S.saveTimer); S.saveTimer = setTimeout(saveLayout, 600); },
    focus: cell => { S.focus = cell; for (const c of S.cells) c.root.classList.toggle("focus", CHARTS && c === cell && S.cells.length > 1); },
    level: (op, symbol, id, price) => post("/api/charts/levels", {op, symbol, id, price}, 5000),
    colors: () => MAIN && window.ONE_ON && ONE_ON() ? SLATE : null,
    fitLines: () => MAIN && !!window.ONE_ON && ONE_ON(),
    // One screen view (cockpit.js): the stop and target lines carry their dollars and R, the ladder is not there.
    lineNote: (p, o) => {
      if (!MAIN || !window.ONE_ON || !ONE_ON() || o.kind === "entry" || o.kind === "maxloss") return "";
      const entry = p.r ? p.r.entry : p.avg_price, d = p.side === "LONG" ? 1 : -1;
      if (entry == null) return "";
      const n = (o.kind === "stop" ? p.stop_qty : o.qty) || Math.abs(p.qty), move = (Number(o.price) - entry) * d;
      return money(move * n * (p.multiplier || 1)) + (p.r ? " " + fmtR(move / p.r.rps) : "");
    },
  };

  // ---- a stop or target dragged on the chart: fills the page's price box, the page's own button sends -----
  const boxOf = kind => (kind === "stop" ? MS_INPUT : TG_INPUT);
  const boxFmt = v => (v < 1 ? v.toFixed(4) : v.toFixed(2));
  const onGrid = v => Math.abs((v >= 1 ? Math.round(v * 100) / 100 : Math.round(v * 10000) / 10000) - v) < 1e-9;
  function lineNow(p, kind) {
    // The price the position's fixed stop / single target has right now, or null when there is no such line.
    if (!p || p.trail) return null;
    if (kind === "stop") return p.stop_price;
    const t = p.targets_all || [];
    return t.length === 1 ? t[0].price : null;
  }
  function samePosition(p, m) {
    const now = lineNow(p, m.kind);
    // Also: it is still the SELECTED position (an option on the same underlying may be selected now).
    return !!p && typeof SEL !== "undefined" && SEL === p.symbol
      && p.side === m.ident.side && !!p.opened && p.opened === m.ident.opened
      && Math.abs(Math.abs(p.qty) - m.ident.qty) < 1e-9 && now != null && Math.abs(now - m.from) < 1e-9;
  }
  function through(p, m) {
    // true: a stop here would fill at once, or a target here is a close (or there is no price to judge by).
    const q = p.quote || {}, d = p.side === "LONG" ? 1 : -1, v = m.price;
    const bid = q.bid || p.last, ask = q.ask || p.last;
    if (!(bid > 0) || !(ask > 0)) return true;
    // A stop: at or through the side it triggers on. A target: at or inside the quote (the server
    // refuses a long target at or under the ask, a short one at or over the bid).
    return m.kind === "stop" ? (d > 0 ? v >= bid : v <= ask) : (d > 0 ? v <= ask : v >= bid);
  }
  const boxHolds = m => !!m.boxed && boxOf(m.kind)[m.sym] === m.boxed;     // the page's box still holds what this move put there
  function giveUp(cell, why) {
    // Drop the proposed move; the price box is cleared only if it still holds what this move wrote.
    // A move whose Send is on its way is not lost by this: its answer is shown when it comes (results()).
    const m = cell.move;
    if (!m) return;
    if (boxHolds(m)) boxOf(m.kind)[m.sym] = "";
    cell.dropMove(false);
    if (why) cell.flash(why);
    if (lastState) render(lastState);
  }
  function paintMove(cell) {
    const m = cell.move;
    if (!m || m.dragging) return;
    const sym = m.sym, p = stockPos(sym), isStop = m.kind === "stop";
    const key = `${isStop ? "ms" : "tg"}:${sym}`;
    if (m.sent) {
      // Send was clicked and the page's own button is working on it. Nothing is judged or dropped now:
      // the answer comes in results(), word for word.
      const html = `<div class="l1">${isStop ? "Moving stop" : "Replacing target"} ${esc(sym)} to <b>${boxFmt(m.price)}</b></div>
        <div class="l2">Sent to Edge Trader. Waiting for the answer: do not send it again.</div>`;
      if (html !== m.html) { m.html = html; cell.mchip.innerHTML = html; }
      cell.mchip.hidden = false;
      return;
    }
    if (cell.symbol !== sym) return giveUp(cell);                     // the chart shows another symbol now
    if (!samePosition(p, m)) return giveUp(cell, "The position or the line changed: the move on the chart was dropped. Nothing was sent.");
    if (!boxHolds(m)) return giveUp(cell, "The price was changed elsewhere: the move on the chart was dropped. Nothing was sent.");
    const d = p.side === "LONG" ? 1 : -1, thr = through(p, m);
    const entry = p.r ? p.r.entry : p.avg_price;
    const n = isStop && p.stop_qty > 0 ? p.stop_qty : Math.abs(p.qty);
    const pnl = entry != null ? (m.price - entry) * d * n : null;
    const looser = isStop && (m.price - m.from) * d < 0;
    const mixed = isStop && p.stop_best != null && Math.abs(p.stop_best - p.stop_price) > 1e-9;
    const uncov = isStop && p.stop_qty > 0 && p.stop_qty < Math.abs(p.qty) ? Math.abs(p.qty) - p.stop_qty : 0;
    const expect = JSON.stringify({kind: m.kind, side: m.ident.side, opened: m.ident.opened, qty: m.ident.qty, from: m.from});
    const send = isStop ? actionBtn(key, "Send", "move", {symbol: sym, expect, clickonly: 1}, "", thr, "primary cd-send")
                        : actionBtn(key, "Send", "target", {symbol: sym, custom: 1, expect, clickonly: 1}, "", thr, "primary cd-send");
    const html = `<div class="l1">${isStop ? "Move stop" : "Replace target"} ${esc(sym)} ${boxFmt(m.from)} to <b>${boxFmt(m.price)}</b></div>
      <div class="l2${thr ? " neg" : ""}">${thr ? `Through the market (${isStop ? "it would fill at once" : "use Close or Partial"}): not sent from here.`
        : `if it fills ${esc(money(pnl))} · ${esc(qty(n))} sh · ${isStop ? "replaces the working stop" : (p.stop_price != null ? "one new OCO with the stop, whole position" : "a lone target: still NO STOP")}`}</div>
      ${looser && !thr ? `<div class="l2 amb">Loosens the stop.</div>` : ""}
      ${mixed ? `<div class="l2 amb">Your stops sit at ${boxFmt(p.stop_price)} to ${boxFmt(p.stop_best)}: every one moves to ${boxFmt(m.price)}.</div>` : ""}
      ${uncov ? `<div class="l2 amb">${esc(qty(uncov))} sh stay without a stop.</div>` : ""}
      <div class="l3">${send}<button type="button" class="btn cd-cancel">Cancel</button><span class="mut">drag the line again to change · Esc</span></div>`;
    if (html !== m.html) { m.html = html; cell.mchip.innerHTML = html; }     // never redrawn under a click that changed nothing
    cell.mchip.hidden = false;
  }
  // What was sent from a chart and has no answer yet: {cell, m, key, kind, sym, price, working}. Kept apart
  // from the proposed move, so the answer is shown even if the move's chip is gone by then (Esc, another
  // symbol, another timeframe).
  const SENT = [];
  function showResult(cell, x, r) {
    let box = cell.body.querySelector(".cc-result");
    if (!box) { box = document.createElement("div"); box.className = "cc-result"; cell.body.appendChild(box); }
    const ok = !!r && r.cls === "ok";
    const text = r && r.text ? r.text : "Edge Trader recorded no answer for this. Check the position in the workbench or in thinkorswim.";
    // The server's own words, kept until dismissed: a move can be partly done, refused, or unknown.
    box.innerHTML = `<div class="l1">${esc(x.sym)} ${x.kind === "stop" ? "stop" : "target"} to ${boxFmt(x.price)}: ${ok ? "done" : "NOT confirmed as done"}</div>
      <div class="l2 ${ok ? "ok" : "bad"}">${esc(text)}</div><button type="button" class="btn sm cd-ok">OK</button>`;
    box.hidden = false;
  }
  function results() {
    for (let i = SENT.length - 1; i >= 0; i--) {
      const x = SENT[i];
      if (CONFIRM.busy.has(x.key)) continue;                            // the page's button is still working
      const r = POS_MSG[x.sym];
      if (r === x.working && Date.now() - x.at < 30000) continue;       // its answer is not written yet
      SENT.splice(i, 1);
      showResult(x.cell, x, r === x.working ? null : r);
      if (x.cell.move === x.m) {                                        // the chip of this very move: its job is done
        if (boxHolds(x.m)) boxOf(x.kind)[x.sym] = "";
        x.cell.dropMove(false);
      }
      if (lastState) render(lastState);
    }
  }
  if (POSITION) {
    hooks.emptyText = "Select an open stock or option position to see its chart.";
    // Lines can be dragged only on the chart of the SELECTED stock position (with an option selected the
    // chart shows the underlying: a stock position in it is not the one being worked on).
    hooks.canMove = (cell, p) => typeof SEL !== "undefined" && SEL === p.symbol;
    hooks.moveStart = (cell, m) => {
      // The line was grabbed again: what was proposed before is withdrawn from the page's price box.
      if (boxHolds(m)) { boxOf(m.kind)[m.sym] = ""; if (lastState) render(lastState); }
      m.boxed = null; m.html = null;
    };
    hooks.moveDrop = cell => {
      const m = cell.move, p = stockPos(m.sym);
      if (cell.symbol !== m.sym || !samePosition(p, m) || !onGrid(m.price)) {
        cell.dropMove(false); cell.flash("The position or the line changed: nothing is proposed."); return;
      }
      m.boxed = boxFmt(m.price);
      boxOf(m.kind)[m.sym] = m.boxed;                                   // the page's own price box: Send sends what is in it
      m.sent = false; m.html = null;
      paintMove(cell);
      if (lastState) render(lastState);
    };
    hooks.moveCancel = (cell, m) => {
      if (boxHolds(m)) { boxOf(m.kind)[m.sym] = ""; if (lastState) render(lastState); }
    };
    const cellOf = node => S.cells.find(c => c.root.contains(node));
    document.addEventListener("click", e => {
      const okBtn = e.target.closest(".cd-ok");
      if (okBtn) { okBtn.closest(".cc-result").hidden = true; return; }
      const cancel = e.target.closest(".cd-cancel");
      if (cancel) { const c = cellOf(cancel); if (c) giveUp(c); return; }
      const send = e.target.closest(".cd-send");
      if (!send) return;
      // Last look before the page's own button acts: one real click, not right after the drop, the same
      // position and line that were dragged, the price box untouched, on the cent grid, not through the
      // market. Anything else stops the click here and nothing is sent.
      const cell = cellOf(send), m = cell && cell.move;
      const stop = why => { e.preventDefault(); e.stopImmediatePropagation(); if (cell && why) giveUp(cell, why); };
      if (!m || m.dragging || m.sent) return stop();
      if (e.detail !== 1) return stop();                                // Enter, Space or a double click never send
      if (Date.now() - (m.droppedAt || 0) < 600) return stop();         // the chip may have appeared under the pointer
      if (cell.symbol !== m.sym || send.dataset.symbol !== m.sym) return stop("Nothing sent: the chart shows another symbol now.");
      const p = stockPos(m.sym);
      if (!samePosition(p, m)) return stop("Nothing sent: the position or the line changed.");
      const bv = parseFloat(boxOf(m.kind)[m.sym]);
      if (!boxHolds(m) || !(Math.abs(bv - m.price) < 1e-9) || !onGrid(bv)) return stop("Nothing sent: the price was changed elsewhere.");
      if (through(p, m)) return stop("Nothing sent: that price is through the market now.");
      // From here the page's own button acts (in this same click). Remember it, so its answer is shown
      // whatever happens to the chip meanwhile.
      m.sent = true; m.html = null;
      const x = {cell, m, key: send.dataset.key, kind: m.kind, sym: m.sym, price: m.price, at: Date.now(), working: null};
      SENT.push(x);
      setTimeout(() => { x.working = POS_MSG[x.sym]; }, 0);             // the "Moving stop to..." note the button just wrote
    }, true);
    document.addEventListener("keydown", e => {
      if (e.key === "Escape") for (const c of S.cells) if (c.move && !c.move.sent) giveUp(c);
    });
    setInterval(() => { results(); for (const c of S.cells) if (c.move && !c.move.dragging) paintMove(c); }, 250);
  }
  function specs() {
    // Every cell's settings, also of cells a smaller grid does not show right now.
    const now = S.cells.map(c => c.layout());
    return [...now, ...(S.specs || []).slice(now.length)].slice(0, 6);
  }
  function saveLayout() {
    const cells = POSITION ? S.cells.map(c => ({...c.layout(), symbol: null})) : specs();
    post("/api/charts/layout", {win: WIN, layout: {grid: POSITION ? 1 : S.grid, cells}}, 5000)
      .then(r => { S.saveError = r && r.detail ? `Layout NOT saved: ${r.detail}` : null; })
      .catch(() => { S.saveError = "Layout NOT saved: Edge Trader did not answer."; })
      .finally(topLine);
  }
  // A spread's chart never draws a stock position's own entry, stop and target: they would read as the spread's.
  const spreadChart = c => { const x = MAIN && window.SPREAD_SHOWN ? window.SPREAD_SHOWN() : null; return !!x && x.symbol === c.symbol; };
  function shown() {
    // The cells that are on screen right now. Only those are asked for, so only their symbols are kept.
    if (MAIN) return !S.shut && !$("charts-main").hidden ? S.cells : [];
    return S.cells;
  }
  async function tick() {
    if (S.busy) return;
    const cells = shown().filter(c => c.symbol);
    for (const c of S.cells) c.headline();                              // an old answer never keeps looking live
    if (!cells.length && !CHARTS) return;                               // a Charts window still asks: it learns the active symbol
    S.busy = true;
    try {
      const focus = S.focus && cells.includes(S.focus) ? S.focus : cells[0];
      const r = await post("/api/charts/feed", {win: WIN, visible: !document.hidden,
        // The main page's chart is the focused one whenever the page shows: its candles come every minute
        // (as before the Charts windows). A Charts window only says so while it has the keyboard.
        focused: focus && (POSITION ? !document.hidden : document.hasFocus()) ? focus.symbol : null,
        cells: cells.map(c => c.request())}, 4000);
      if (!r || !r.cells) throw new Error("feed");
      S.okAt = Date.now(); S.relay = !!r.relay; S.demo = !!r.demo;
      S.fast = Object.values(r.cells).some(a => a && a.source === "scanner");
      if (CHARTS && (r.active || {}).symbol !== S.active) setActive((r.active || {}).symbol);
      // Nothing typed or picked anywhere yet: start on the trade this window has selected.
      if (CHARTS && !S.asked && !(r.active || {}).symbol && typeof SEL !== "undefined" && SEL) tellTrade(SEL);
      S.asked = true;
      for (const c of cells) c.apply(r.cells[c.id], c.symbol && !spreadChart(c) ? stockPos(c.symbol) : null);
      topLine();
      speedLabel();
    } catch (e) { S.fast = false; topLine(); speedLabel(); }   // no answer: never keep saying "Live"
    finally { S.busy = false; }
  }
  // The main chart's header says how fast its forming candle moves: live from Edge Scanner, or every 3 s
  // from the Schwab quote read (with the same "Get live" the status rail's Quotes chip opens).
  function speedLabel() {
    const q = $("cm-q");
    if (!q) return;
    const live = S.relay && S.fast;
    const h = live ? "⚡ Live · Edge Scanner"
      : `3 s updates${typeof window.openLiveQuotes === "function" ? ` <button type="button" data-lq="open">Get live</button>` : ""}`;
    q.className = "cm-q" + (live ? " live" : "");
    q.title = live ? "The current candle is built from Edge Scanner's live ticks; Schwab's own candle replaces it when the minute ends."
      : "The current candle is built from Schwab quotes read every 3 seconds, so it moves in steps (drawn paler). Schwab's own candle replaces it when the minute ends.";
    if (q.dataset.h !== h) { q.dataset.h = h; q.innerHTML = h; }
  }
  function topLine() {
    const t = $("cw-info");
    if (!t) return;
    const lost = Date.now() - S.okAt > 8000;
    t.className = lost || S.saveError ? "cw-warn" : "";
    t.textContent = lost ? "NOT UPDATING: no answer from Edge Trader" : S.saveError ? S.saveError
      : `${S.demo ? "DEMO: invented candles · " : ""}${S.relay ? "Scanner relay connected" : "prices from the Schwab quote read, about every 3 s"}`;
  }
  if (CHARTS) {
    // The page writes its own title at every state it gets: this one is written right after it.
    const baseRender = render;
    render = st => { baseRender(st); document.title = `${S.active ? S.active + " · " : ""}Charts ${WIN} · Edge Trader`; };
  }
  let last = 0;
  setInterval(() => {
    const every = document.hidden ? 5000 : (S.fast ? 500 : 1000);
    if (Date.now() - last >= every - 20) { last = Date.now(); tick(); }
  }, 250);

  // ---- a position chart with the symbol link: the main page's chart and the Chart window ---------------
  // What such a chart shows: the selected position, or the linked symbol (typed in the chart's own box,
  // in the other chart or in the Pad), whichever changed last. A double-click on a price is the stop for
  // the Pad's stop box. linked(apply) sets the cell hooks and returns choose() -> the symbol to show;
  // apply() is the caller's own "show it now".
  function linked(apply) {
    hooks.emptyText = "Type a symbol in the box, or select an open position.";
    const V = {pos: undefined, seq: undefined, show: null};
    hooks.symbol = (cell, sym) => {
      if (!sym) { V.show = selectedSymbol(); apply(); return; }        // emptied: back to the selected position
      V.show = sym; apply();
      post("/api/charts/active", {symbol: sym, source: "chart"}, 4000)
        .then(r => {
          if (r && typeof r.seq === "number") {
            V.seq = r.seq; LINK.gen++;
            Object.assign(LINK, {seq: r.seq, symbol: r.symbol, source: r.source || "chart", age: 0, readAt: Date.now(), got: true});
          } else if (r && r.detail) cell.flash(String(r.detail));
        })
        .catch(() => cell.flash("Edge Trader did not answer: the Pad was not told."));
    };
    // A double-click on a price: only said to the server here; the Pad takes it (or not), and the line
    // on the chart says which.
    hooks.pick = (cell, price) => {
      const sym = cell.symbol;
      // A ticket box with the cursor in it would not take the price: the double-click on the chart ends the typing there.
      const el = document.activeElement;
      if (el && el.closest && el.closest("#ticket") && el.blur) el.blur();
      post("/api/charts/stop", {symbol: sym, price, source: "chart"}, 4000)
        .then(r => { if (r && typeof r.seq === "number") { LINK.gen++; LINK.prop = {...r, age_s: 0}; mark(); } else cell.flash((r && r.detail) ? String(r.detail) : "The stop was not passed on."); })
        .catch(() => cell.flash("Edge Trader did not answer: the stop was not passed on."));
    };
    const HELD = [["pad", "Pad stop", "#e5534b"], ["ticket", "Ticket stop", "#c678dd"]];
    const mark = () => {
      const cell = S.cells[0], prop = LINK.prop;
      if (!cell) return;
      let taken = false;
      for (const [kind, title, color] of HELD) {
        // A holder repeats its stop every 3 s while it is open: an older one is not shown (its window was closed).
        const h = LINK.held[kind];
        const on = !!h && h.price != null && h.symbol === cell.symbol && ageOf(h) <= LINK_FRESH;
        cell.setMark(kind, on ? h.price : null, title, color);
        if (on && prop && h.price === prop.price) taken = true;
      }
      // A double-clicked price no box holds yet: shown as waiting, and not for long.
      const wait = !!prop && prop.price != null && prop.symbol === cell.symbol && !taken && ageOf(prop) <= LINK_FRESH;
      cell.setMark("wait", wait ? prop.price : null, "stop: waiting for the Pad or the ticket", "#d6a52b");
    };
    setInterval(mark, 300);
    setInterval(readLink, 700);
    return () => {
      const pos = selectedSymbol();
      const at = Math.max(typeof SEL_AT === "number" ? SEL_AT : 0, (MAIN && window.SPREAD_SHOWN && window.SPREAD_SHOWN()?.at) || 0);     // a click on the trade already selected brings its chart back
      const id = `${pos || ""}|${(typeof SEL !== "undefined" && SEL) || ""}`;      // another trade on the same symbol counts as a new pick
      if (id !== V.pos || (pos && at > (V.at || 0))) { V.pos = id; V.at = at; if (pos || !LINK.symbol) V.show = pos; else V.show = LINK.symbol; }
      if (LINK.got && LINK.seq !== V.seq) { const first = V.seq === undefined; V.seq = LINK.seq; if (LINK.symbol && !(first && V.show)) V.show = LINK.symbol; }
      return V.show || null;
    };
  }

  // ---- main page: the chart of the selected stock position, or of a typed symbol ---------------------
  if (MAIN) {
    S.shut = false;           // always open when the page loads (Simon, 2026-12-22); hiding it lasts until then
    const box = document.createElement("div");
    box.id = "charts-main";
    box.hidden = true;
    box.innerHTML = `<div class="cm-h" id="cm-h"><b id="cm-t">Chart</b><span id="cm-s"></span><span class="cm-q" id="cm-q"></span>
      <button type="button" class="btn sm ghost popbtn" data-open="chart" title="Detach: this chart in its own window">⧉</button>
      <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">Charts by TradingView</a></div><div class="cm-b" id="cm-b"></div>`;
    // Above the workbench, outside it: the page redraws the workbench every second, and a chart inside
    // it would be thrown away each time.
    $("workspace").insertAdjacentElement("beforebegin", box);
    $("cm-h").addEventListener("click", e => {
      if (e.target.closest("a, button")) return;
      S.shut = !S.shut;
      follow();
    });
    // Always on the page since 2026-11-26 (Simon): with no position selected and no symbol typed it is
    // one low row with the symbol box.
    const choose = linked(() => follow());
    // Asked while the page draws, so One screen's title and its chart never name two symbols. null: no chart on screen.
    // CHART_OWN: the symbol of the picked trade's own chart, null when it has none (an adjusted option).
    const quiet = fn => { try { return fn(); } catch (e) { console.error("chart symbol", e); return null; } };     // never breaks the page's drawing
    Object.defineProperty(window, "CHART_SHOWS", {get: () => S.shut || !S.cells[0] ? null : quiet(choose)});
    Object.defineProperty(window, "CHART_OWN", {get: () => quiet(selectedSymbol)});
    let drawn;
    function follow() {
      const sym = choose();
      box.hidden = false;
      box.classList.toggle("shut", S.shut);
      box.classList.toggle("nosym", !sym);
      $("cm-s").textContent = S.shut ? "show" : "hide";
      if (S.cells[0]) { S.cells[0].paint(); S.cells[0].setFollow(sym && !S.shut ? sym : null); spreadLines(S.cells[0]); }
      const now = window.CHART_SHOWS;
      if (now !== drawn) { drawn = now; if (window.ONE_ON && ONE_ON() && lastState) render(lastState); }     // the title follows at once
    }
    // A spread on One screen: its strikes and breakeven, on the chart of its own underlying only.
    const SP_IDS = ["sp-gain", "sp-loss", "sp-be"], SP_COLOR = {up: "#5cc49a", down: "#ee7d72", "": "#c5ccd5"};
    function spreadLines(cell) {
      const x = window.SPREAD_SHOWN ? window.SPREAD_SHOWN() : null, on = !!x && x.symbol === cell.symbol;
      for (const id of SP_IDS) {
        const l = on ? x.lines.find(q => q.id === id) : null;
        cell.setMark(id, l ? l.price : null, l ? l.title : "", l ? SP_COLOR[l.kind] : null, true);
      }
      cell.setBands(on ? x.bands.map(b => ({a: b.a, b: b.b, color: `rgba(${b.kind === "up" ? SLATE.up : SLATE.down},.07)`})) : []);
    }
    Promise.all([loadCell(), readLink(), fetch("/api/charts/layout?win=main", {cache: "no-store"}).then(r => r.json())]).then(([, , layout]) => {
      const cell = EdgeChart.create($("cm-b"), hooks);
      cell.root.classList.add("link");
      cell.setSpec({...((layout.cells || [])[0] || {}), symbol: null});
      S.cells = [cell];
      follow();
      setInterval(follow, 500);
    }).catch(() => { $("cm-t").textContent = "The chart could not be loaded."; box.hidden = false; });
    // A header button that opens the first Charts window (only while the windows are switched on).
    const anchor = WINDOWS ? document.querySelector('header [data-open="manage"]') : null;
    if (anchor) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "btn sm ghost"; b.dataset.open = "charts"; b.textContent = "Charts ⧉";
      b.title = "A window with a grid of charts: timeframes, studies and drawn levels";
      anchor.insertAdjacentElement("afterend", b);
    }
    return;
  }

  // ---- Chart window: the selected stock position's chart, detached ---------------------------------
  if (SOLO) {
    const sec = document.createElement("section");
    sec.id = "chartwin";
    document.querySelector("main").appendChild(sec);
    const baseRender = render;                     // the page writes its own title at every state it gets
    render = st => { baseRender(st); document.title = `${S.cells[0] && S.cells[0].symbol ? S.cells[0].symbol + " · " : ""}Chart · Edge Trader`; };
    const follow = () => { if (S.cells[0]) S.cells[0].setFollow(choose()); };
    const choose = linked(() => follow());
    Promise.all([loadCell(), readLink(), fetch("/api/charts/layout?win=chart", {cache: "no-store"}).then(r => r.json())]).then(([, , layout]) => {
      const cell = EdgeChart.create(sec, hooks);
      cell.root.classList.add("link");
      cell.setSpec({...((layout.cells || [])[0] || {}), symbol: null});
      S.cells = [cell];
      follow();
      setInterval(follow, 500);
    }).catch(() => { sec.textContent = "The chart could not be loaded."; });
    return;
  }

  // ---- Charts window ------------------------------------------------------------------------------
  document.title = `Charts ${WIN} · Edge Trader`;
  const sec = document.createElement("section");
  sec.id = "charts";
  sec.innerHTML = `<div class="cw-top">
      <input class="cw-act" id="cw-act" autocomplete="off" spellcheck="false" placeholder="SYMBOL" maxlength="10"
        title="The active symbol: every following chart shows it">
      <span>Grid</span><span id="cw-grids"></span>
      <button type="button" class="cc-btn" id="cw-new" title="Open another Charts window, with its own layout (up to 4)">New window</button>
      <span id="cw-info"></span>
      <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">Charts by TradingView</a></div>
    <div class="cw-grid" id="cw-grid"></div>`;
  document.querySelector("main").appendChild(sec);
  for (const n of [1, 2, 4, 6]) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "cc-btn"; b.textContent = n; b.dataset.grid = n;
    b.addEventListener("click", () => { setGrid(n, specs()); hooks.changed(); });
    $("cw-grids").appendChild(b);
  }
  const act = $("cw-act");
  act.addEventListener("change", () => { const v = act.value.trim().toUpperCase(); if (v) { S.told = null; tell(v, "charts"); } else act.value = S.active || ""; });
  act.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); act.blur(); } e.stopPropagation(); });
  act.addEventListener("focus", () => act.select());
  $("cw-new").addEventListener("click", () => post("/api/floating/open", {kind: "charts", win: (+WIN % 4) + 1}).catch(() => {}));

  function setGrid(n, specs) {
    for (const c of S.cells) c.destroy();
    S.cells = []; S.focus = null; S.grid = n; S.specs = specs;
    const grid = $("cw-grid");
    grid.className = "cw-grid g" + n;
    for (const b of $("cw-grids").children) b.classList.toggle("on", +b.dataset.grid === n);
    for (let i = 0; i < n; i++) {
      const cell = EdgeChart.create(grid, hooks);
      cell.setSpec(specs[i] || {symbol: null, tf: "5m", volume: true,
        studies: [{kind: "vwap", anchor: "rth", bands: [], color: "#d6a52b"}, {kind: "ema", length: 8, color: "#4c8dff"}]});
      cell.setFollow(S.active);
      S.cells.push(cell);
    }
  }
  Promise.all([loadCell(), fetch(`/api/charts/layout?win=${WIN}`, {cache: "no-store"}).then(r => r.json())]).then(([, layout]) => {
    setGrid([1, 2, 4, 6].includes(layout.grid) ? layout.grid : 4, layout.cells || []);
    tick();
  }).catch(() => { $("cw-info").textContent = "The charts could not be loaded."; });
})();
