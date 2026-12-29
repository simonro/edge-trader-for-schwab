// Watch: a Level 1 line on the selected stock position (its chart is in the charts package), and alerts on open
// stock positions (near stop, near target, +1R reached) shown here and, when set up, sent to Telegram.
// Nothing here places, changes or cancels an order: this script only reads /api/watch and saves
// alert settings. Main page only. Uses the page's helpers ($, esc, px, qty, post, speak, VIEW).
(() => {
  if (VIEW) return;                       // the floating windows stay as they are
  const W = {data: null, at: 0, err: false, open: false, seen: null, busy: false, msg: null, flashUntil: 0};
  const RULE = {near_stop: "Near stop", near_target: "Near target", one_r: "+1R reached", volume_surge: "Volume surge", rejection: "Rejection"};
  const SRC = {scanner: "Scanner ticks", schwab: "Schwab quotes", "schwab candle": "Schwab candle"};

  const css = document.createElement("style");
  css.textContent = `
    #watch-bar { display: flex; align-items: center; gap: 10px; padding: 5px 16px; min-height: 30px; font-size: 12px;
      border-bottom: 1px solid var(--line); background: var(--panel2); color: var(--muted); }
    #watch-bar .wbad { display: none; }
    #watch-bar:empty { display: none; }
    #watch-bar .wst { font: 700 10.5px var(--sans); letter-spacing: .6px; padding: 2px 7px; border-radius: 4px; border: 1px solid var(--line-hi); }
    #watch-bar .wst.watching { color: var(--green); border-color: rgba(63,182,139,.5); }
    #watch-bar .wst.paused { color: #ff8f88; border-color: rgba(229,83,75,.6); background: var(--red-bg); }
    #watch-bar .wlast { color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; flex: 1; }
    #watch-bar.flash { background: linear-gradient(90deg, rgba(214,165,43,.22), var(--panel2) 80%); }
    #watch-bar .wbtn { margin-left: auto; }
    .w-l1 { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 18px; padding: 7px 14px; border-top: 1px solid var(--line);
      border-bottom: 1px solid var(--line); background: var(--panel2); font: 500 12.5px var(--mono, Consolas, monospace); }
    .w-l1 .k { font: 600 10px var(--sans); letter-spacing: .5px; text-transform: uppercase; color: var(--muted); margin-right: 5px; }
    .w-l1 .sz { color: var(--muted); }
    .w-l1 .src { margin-left: auto; font: 600 10.5px var(--sans); color: var(--muted); }
    .w-l1 .src.live { color: var(--green); } .w-l1 .src.bad { color: var(--amber); }
    .w-l1.stale { opacity: .6; }
    #watch-panel { position: fixed; right: 16px; top: 96px; width: 420px; max-height: calc(100vh - 120px); overflow: auto; z-index: 60;
      background: var(--panel); border: 1px solid var(--line-hi); border-radius: 10px; box-shadow: 0 16px 48px rgba(0,0,0,.55); padding: 12px 14px; font-size: 12.5px; }
    #watch-panel h4 { margin: 10px 0 6px; font: 700 11px var(--sans); letter-spacing: .6px; text-transform: uppercase; color: var(--muted); }
    #watch-panel h4:first-child { margin-top: 0; }
    #watch-panel .wrow { display: flex; align-items: center; gap: 8px; margin: 5px 0; }
    #watch-panel .wrow .in { width: 70px; height: 26px; }
    #watch-panel .wfeed { display: grid; gap: 4px; max-height: 220px; overflow: auto; }
    #watch-panel .wa { padding: 5px 8px; border-radius: 6px; background: var(--panel2); border: 1px solid var(--line); }
    #watch-panel .wa small { display: block; color: var(--muted); }
    #watch-panel .wa .bad { color: #ff8f88; }
    #watch-panel .note { color: var(--muted); font-size: 11.5px; margin: 4px 0; }
    #watch-panel .x { float: right; }
  `;
  document.head.appendChild(css);

  const bar = document.createElement("div");
  bar.id = "watch-bar";
  $("attn").insertAdjacentElement("afterend", bar);
  const panel = document.createElement("div");
  panel.id = "watch-panel";
  panel.hidden = true;
  document.body.appendChild(panel);

  const tm = s => s ? new Date(s * 1000).toLocaleTimeString("en-US", {timeZone: "America/New_York", hour: "numeric", minute: "2-digit", second: "2-digit"}) : "";
  const big = v => v == null ? "-" : Number(v).toLocaleString("en-US", {maximumFractionDigits: 0});
  const num = v => v == null || !isFinite(v) ? null : Number(v);

  // ---- Level 1 line in the workbench ----------------------------------------------------------
  function l1Inner(sym) {
    const d = W.data, q = d && d.l1 ? d.l1[sym] : null;
    if (!q) return null;
    const lost = W.err || Date.now() - W.at > 6000;        // this page lost the server: say so, never look live
    const bid = num(q.bid), ask = num(q.ask);
    const spread = bid != null && ask != null ? ask - bid : null;
    const scanner = q.source === "scanner";
    let src, cls = "";
    if (lost) { src = "NO DATA from Edge Trader"; cls = "bad"; }
    else if (q.delayed) { src = "DELAYED quote"; cls = "bad"; }
    else if (q.stale) { src = `STALE: read ${Math.round(q.read_age_s)} s ago`; cls = "bad"; }
    else if (scanner) { src = `Scanner ticks · bid/ask Schwab ${Math.round(q.read_age_s)} s`; cls = "live"; }
    else src = `Schwab quote, about every 3 s${q.trade_age_s != null ? ` · last trade ${Math.round(q.trade_age_s)} s ago` : ""}`;
    return {stale: lost || q.stale || q.delayed, html:
      `<span><span class="k">Bid</span>${px(bid)} <span class="sz">x ${big(q.bid_size)}</span></span>
       <span><span class="k">Ask</span>${px(ask)} <span class="sz">x ${big(q.ask_size)}</span></span>
       <span><span class="k">Last</span>${px(num(q.last))} <span class="sz">x ${big(q.last_size)}</span></span>
       <span><span class="k">Spread</span>${spread == null ? "-" : px(spread)}</span>
       <span><span class="k">Day vol</span>${big(q.volume)}</span>
       <span class="src ${cls}">${esc(src)}</span>`};
  }
  function l1Html(sym) {
    const x = l1Inner(sym);
    return x ? `<div class="w-l1${x.stale ? " stale" : ""}" id="w-l1" data-sym="${esc(sym)}">${x.html}</div>` : "";
  }
  function refreshL1() {
    const el = $("w-l1");
    if (!el) return;
    const x = l1Inner(el.dataset.sym);
    if (!x) { el.remove(); return; }
    el.className = "w-l1" + (x.stale ? " stale" : "");
    el.innerHTML = x.html;
  }
  const baseWorkspace = renderWorkspace;
  renderWorkspace = (p, st) => {
    const html = baseWorkspace(p, st);
    if (!p || p.asset_type === "OPTION" || html.includes("one-other")) return html;      // another symbol's chart: not this trade's quote
    const strip = l1Html(p.symbol);
    if (!strip) return html;
    const at = html.indexOf('<div class="cw-body">');
    return at < 0 ? html + strip : html.slice(0, at) + strip + html.slice(at);
  };

  // ---- the bar ----------------------------------------------------------------------------------
  // Header switch for spoken market alerts, next to the page's own Voice button (that one speaks fills,
  // the close warning and spread stops). It is the same setting as the Alerts panel checkbox.
  const vbtn = document.createElement("button");
  vbtn.type = "button"; vbtn.id = "watch-voice-btn"; vbtn.className = "btn sm ghost voice";
  vbtn.title = "Spoken market alerts (near stop, near target, +1R, volume surge, rejection). Click to switch on/off.";
  $("voice")?.after(vbtn);
  function paintVoiceBtn() {
    const on = !!W.data?.settings?.voice;
    vbtn.textContent = on ? "Alert voice on" : "Alert voice off";
    vbtn.classList.toggle("off", !on); vbtn.disabled = !W.data;
  }
  vbtn.addEventListener("click", async () => {
    if (!W.data) return;
    const on = !W.data.settings.voice;
    await save(s => { s.voice = on; });
    if (W.data.settings.voice === on && on && typeof speak === "function") speak("Alert voice on.");
  });

  function renderBar() {
    paintVoiceBtn();
    const d = W.data;
    if (!d) { bar.innerHTML = ""; return; }
    const lost = W.err || Date.now() - W.at > 6000;
    const h = d.health || {}, tg = d.telegram || {}, s = d.settings || {};
    const state = lost ? "paused" : h.state;
    const label = {watching: "WATCHING", paused: "PAUSED", idle: "IDLE", closed: "MARKET CLOSED"}[state] || "-";
    const why = lost ? "Edge Trader is not answering" : h.reason;
    const n = (h.symbols || []).length;
    const relay = d.relay || {};
    const live = Object.values(relay.symbols || {}).filter(x => x.status === "live").length;
    const feed = relay.configured ? (relay.available ? `Scanner ticks ${live}/${n}` : "Scanner off: Schwab quotes") : "Schwab quotes";
    const blind = Object.entries(h.blind || {});
    const tgTxt = !s.telegram ? "Telegram off" : !tg.configured ? "Telegram not set up"
      : tg.last_error_at && (!tg.last_ok || tg.last_error_at > tg.last_ok) ? "Telegram FAILING" : "Telegram on";
    const a = (d.alerts || [])[0];
    const recent = a && Date.now() / 1000 - a.at < 600;
    bar.className = Date.now() < W.flashUntil ? "flash" : "";
    bar.innerHTML = `<span class="wst ${esc(state || "")}">ALERTS ${label}</span>
      ${state === "watching" && (/FAILING/.test(tgTxt) || /off:/.test(feed)) ? `<span class="wbad amb">${esc([/off:/.test(feed) ? "Scanner off" : "", /FAILING/.test(tgTxt) ? tgTxt : ""].filter(Boolean).join(" · "))}</span>` : ""}
      <span class="winfo">${state === "watching" ? `${n} stock${n === 1 ? "" : "s"} · ${esc(feed)}` : esc(why || "")} · ${esc(tgTxt)}</span>
      ${state === "watching" && blind.length ? `<span class="amb"><b>NOT watched:</b> ${blind.map(([k, v]) => `${esc(k)} (${esc(v)})`).join(", ")}</span>` : ""}
      <span class="wlast">${recent ? `${esc(tm(a.at))} ${esc(a.text)}` : ""}</span>
      <button type="button" class="btn sm ghost wbtn" id="watch-open">Alerts${(d.alerts || []).length ? ` (${d.alerts.length})` : ""}</button>`;
  }

  // ---- the panel --------------------------------------------------------------------------------
  function renderPanel() {
    panel.hidden = !W.open;
    if (!W.open || !W.data) return;
    if (panel.contains(document.activeElement) && document.activeElement.tagName === "INPUT"
        && document.activeElement.type === "number") return;          // never redraw under a box being typed in
    if (panel.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;   // nor under an open list
    const d = W.data, s = d.settings, tg = d.telegram || {}, h = d.health || {}, relay = d.relay || {};
    const chk = (id, on, text) => `<label class="wrow"><input type="checkbox" data-w="${id}" ${on ? "checked" : ""}> ${text}</label>`;
    const muted = new Set(s.muted || []);
    const posRows = Object.entries(h.keys || {}).map(([sym, key]) =>
      `<label class="wrow"><input type="checkbox" data-mute="${esc(key)}" ${muted.has(key) ? "" : "checked"}> ${esc(sym)}</label>`).join("");
    const tgState = tg.bad ? `The token or chat id in .env does not look right (token like 123456:ABC..., chat id a number). Nothing is sent.`
      : !tg.configured ? `Not set up. Put EDGE_TELEGRAM_TOKEN and EDGE_TELEGRAM_CHAT in .env, then restart Edge Trader.`
      : `Ready. Sent ${tg.sent || 0}, failed ${tg.failed || 0}, dropped ${tg.dropped || 0}.${tg.last_ok ? ` Last delivered ${esc(tm(tg.last_ok))}.` : ""}${tg.last_error ? ` Last error ${esc(tm(tg.last_error_at))}: ${esc(tg.last_error)}.` : ""}`;
    const relayTxt = !relay.configured ? (relay.error ? esc(relay.error) : "No Scanner relay set (EDGE_WATCH_RELAY). Prices come from the Schwab quote read, about every 3 s.")
      : relay.available ? `Scanner relay connected. ${Object.entries(relay.symbols || {}).map(([k, v]) => `${esc(k)} ${esc(v.status)}`).join(", ") || "No stock held."}`
      : `Scanner relay not available (${esc(relay.error || "no answer")}). Prices come from the Schwab quote read, about every 3 s.`;
    panel.innerHTML = `<button type="button" class="btn sm ghost x" id="watch-close">Close</button>
      <h4>Alerts today</h4>
      <div class="wfeed">${(d.alerts || []).map(a => `<div class="wa">${esc(a.text)}<small>${esc(tm(a.at))} · ${esc(RULE[a.rule] || a.rule)} · ${esc(SRC[a.source] || a.source || "")}${a.note ? ` · <b class="${/^NOT/.test(a.note) ? "bad" : ""}">${esc(a.note)}</b>` : a.early ? " · early, waiting for Schwab's candle" : ""} · Telegram: <span class="${/^(failed|dropped)/.test(a.delivery || "") ? "bad" : ""}">${esc(a.delivery || "-")}</span></small></div>`).join("") || `<div class="note">Nothing fired in the last 24 hours.</div>`}</div>
      <h4>Rules (stocks, regular session)</h4>
      ${chk("near_stop", s.rules.near_stop, "Near stop")}${chk("near_target", s.rules.near_target, "Near target")}${chk("one_r", s.rules.one_r, "+1R reached (once per position)")}
      <div class="wrow">Near means within <input class="in num" type="number" step="0.05" min="0.05" max="1" data-wn="near_r" value="${esc(s.near_r)}"> R, or
        <input class="in num" type="number" step="0.05" min="0.05" max="5" data-wn="near_pct" value="${esc(s.near_pct)}"> % of the price when the position has no R</div>
      ${chk("volume_surge", s.rules.volume_surge, "Volume surge (a finished 1-minute candle)")}
      <div class="wrow">A minute with at least <input class="in num" type="number" step="0.5" min="1.5" max="50" data-wn="surge_x" value="${esc(s.surge_x)}"> times the median of
        its last 20 minutes, and at least <input class="in num" type="number" step="1000" min="0" data-wn="surge_min" value="${esc(s.surge_min)}"> shares</div>
      ${chk("rejection", s.rules.rejection, "Rejection at a level (a finished 1-minute candle)")}
      <div class="wrow">A wick of at least <input class="in num" type="number" step="5" min="30" max="90" data-wn="wick_pct" value="${esc(s.wick_pct)}"> % of the candle, through
        a target, the entry, VWAP, the high or low of day, or the prior day's high or low</div>
      <div class="note">Candle alerts come when the minute is over. With Scanner ticks they come at once, marked early, and Schwab's candle then confirms them or not. Without the Scanner, a rejection needs Schwab's candle, which arrives each minute only for the stock on screen.</div>
      <div class="note">An alert needs two different prints at least a second apart. After one fires it waits 5 minutes and for the price to move away first. Alerts never send, change or cancel an order.</div>
      ${posRows ? `<h4>Watched positions</h4>${posRows}` : ""}
      <h4>Telegram</h4>
      ${chk("telegram", s.telegram, "Send alerts to Telegram")}
      <div class="note">${tgState}</div>
      <div class="wrow"><button type="button" class="btn sm" id="watch-test" ${tg.configured ? "" : "disabled"}>Send a test message</button><span class="note" id="watch-msg">${esc(W.msg || "")}</span></div>
      <div class="note">A message says the symbol, the alert and the prices. Never the account, the size or a P&amp;L. If Edge Trader is closed normally it says so; if it is killed or the computer sleeps, it cannot: no message then means nothing.</div>
      <h4>This page</h4>
      ${chk("voice", s.voice, "Say alerts out loud on this page")}
      ${voiceRow()}
      <h4>Price source</h4>
      <div class="note">${relayTxt}</div>`;
  }

  // The voice list comes from the browser: Edge offers "Online (Natural)" voices, Chrome "Google" ones;
  // both send the spoken text (the alert) to Microsoft or Google. The Windows voices stay on this computer.
  function voiceRow() {
    if (!("speechSynthesis" in window) || typeof pickVoice !== "function") return `<div class="note">This browser cannot speak.</div>`;
    const vs = speechSynthesis.getVoices().filter(v => /^en/i.test(v.lang));
    if (!vs.length) return `<div class="note">No English voice offered by this browser yet.</div>`;
    const cur = pickVoice()?.name;
    const opts = vs.map(v => `<option value="${esc(v.name)}"${v.name === cur ? " selected" : ""}>${esc(v.name)}${v.localService ? "" : " (online)"}</option>`).join("");
    return `<div class="wrow"><select id="watch-voice" class="in">${opts}</select><button type="button" class="btn sm" id="watch-vtest">Test voice</button></div>
      <div class="note">This voice speaks everything on this page (alerts and fills). The most natural voices are Edge's "Online (Natural)" ones or Chrome's "Google" ones. Online voices send the alert text to Microsoft or Google to be spoken; the others stay on this computer.</div>`;
  }
  if ("speechSynthesis" in window) speechSynthesis.addEventListener("voiceschanged", () => renderPanel());

  // Spoken form of an alert: symbol and what happened, no prices (Simon, 2026-11-25). The feed and
  // Telegram keep the full text. The symbol is spelled out so "MRNA" is not read as a word.
  const SAY = {near_stop: "close to stop loss", near_target: "close to target", one_r: "up one R",
               volume_surge: "volume surge", rejection: "rejection"};
  function sayAlert(a) {
    const what = SAY[a.rule];
    if (!what || !a.symbol) return a.text;
    return `${String(a.symbol).split("").join(" ")}, ${what}`;
  }

  async function save(change) {
    const s = JSON.parse(JSON.stringify(W.data.settings));
    change(s);
    delete s.muted;
    try {
      const r = await post("/api/watch/settings", s);
      if (r && r.settings) W.data.settings = r.settings; else W.msg = (r && (r.detail || r.error)) || "Not saved.";
    } catch (e) { W.msg = "Not saved: Edge Trader did not answer."; }
    renderPanel(); renderBar();
  }
  document.addEventListener("click", async e => {
    if (e.target.closest("#watch-open")) { W.open = !W.open; W.msg = null; renderPanel(); return; }
    if (e.target.closest("#watch-close")) { W.open = false; renderPanel(); return; }
    if (e.target.closest("#watch-vtest")) { if (typeof speak === "function") speak("N V D A, close to stop loss"); return; }
    if (e.target.closest("#watch-test")) {
      W.msg = "Sending..."; renderPanel();
      try { const r = await post("/api/watch/test", {}); W.msg = r.ok ? "Delivered. Check Telegram." : `Not delivered: ${r.error || "unknown"}`; }
      catch (err) { W.msg = "Edge Trader did not answer."; }
      renderPanel();
    }
  });
  panel.addEventListener("change", async e => {
    if (e.target.id === "watch-voice") { try { localStorage.setItem("voiceName", e.target.value); } catch (err) {} e.target.blur(); renderPanel(); return; }
    const t = e.target;
    if (!W.data) return;
    if (t.dataset.mute) {
      try { const r = await post("/api/watch/mute", {key: t.dataset.mute, on: !t.checked}); if (r && r.settings) W.data.settings = r.settings; }
      catch (err) { /* the next poll shows what is saved */ }
      renderPanel(); return;
    }
    if (t.dataset.w) return save(s => { if (t.dataset.w in s.rules) s.rules[t.dataset.w] = t.checked; else s[t.dataset.w] = t.checked; });
    if (t.dataset.wn) { const v = parseFloat(t.value); if (isFinite(v)) { t.blur(); return save(s => { s[t.dataset.wn] = v; }); } }
  });

  // ---- polling ----------------------------------------------------------------------------------
  async function poll() {
    if (W.busy) return;
    W.busy = true;
    try {
      const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), 3000);
      const r = await fetch("/api/watch", {cache: "no-store", signal: ctl.signal});
      clearTimeout(t);
      if (!r.ok) throw new Error("http");
      const d = await r.json();
      const top = (d.alerts || []).reduce((m, a) => Math.max(m, a.id || 0), 0);
      if (W.seen != null && top > W.seen) {
        W.flashUntil = Date.now() + 8000;
        if (d.settings.voice && typeof speak === "function")
          for (const a of (d.alerts || []).filter(a => (a.id || 0) > W.seen).reverse()) speak(sayAlert(a), true);
      }
      W.seen = Math.max(W.seen || 0, top);
      const first = !W.data;
      W.data = d; W.at = Date.now(); W.err = false;
      if (first && typeof lastState !== "undefined" && lastState) render(lastState);      // the strip appears at once
    } catch (e) { W.err = true; }
    finally { W.busy = false; }
    renderBar(); refreshL1(); renderPanel();
  }
  setInterval(() => { if (!document.hidden || !W.data) poll(); else if (Date.now() - W.at > 5000) poll(); }, 1000);
  poll();
})();
