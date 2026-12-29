// Live quotes: the Quotes chip in the status rail (Schwab quotes read every 3 s, or live ticks from Edge
// Scanner on this computer) and the window that explains how to get live quotes and connects the Scanner
// on a click. Reads /api/watch/live; the only writes are Connect and Disconnect (/api/watch/relay).
// Nothing here touches an order. Main page only. Uses the page's helpers ($, esc, post, VIEW).
(() => {
  if (VIEW) return;
  const L = {d: null, open: false, busy: false, msg: null, msgBad: false, other: false};
  const HIDE_KEY = "liveQuotesHide";               // "never", or the time (ms) the button comes back
  const REPO = "https://github.com/simonro/edge-scanner";
  const hiddenBtn = () => {
    try { const v = localStorage.getItem(HIDE_KEY); return v === "never" || (!!v && Date.now() < Number(v)); }
    catch (e) { return false; }
  };
  const setHide = v => { try { localStorage.setItem(HIDE_KEY, v); } catch (e) {} };
  const BOLT = '<svg width="11" height="11" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M9.5 1L3 9h4l-1 6 6.5-8h-4z"/></svg>';
  const CLOCK = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M8 4.5V8l2.5 1.5"/></svg>';

  const css = document.createElement("style");
  css.textContent = `
    #live-chip { display: inline-flex; align-items: center; gap: 6px; }
    #live-chip .lq { display: inline-flex; align-items: center; gap: 6px; height: 20px; padding: 0 9px; border-radius: 10px; border: 0;
      background: #141a22; color: #aab4bf; font: 600 11.5px var(--sans); cursor: pointer; }
    #live-chip .lq.live { background: var(--green-bg); color: var(--green); }
    #live-chip .lq.live i { font-style: normal; font-weight: 500; color: #8fd3b8; }
    #live-chip .lq.warn { background: var(--amber-bg); color: var(--amber); }
    #live-chip .lget { display: inline-flex; align-items: center; gap: 5px; height: 20px; padding: 0 10px; border-radius: 10px; cursor: pointer;
      border: 1px solid rgba(76,141,255,.55); background: var(--blue-bg); color: #9fc0ff; font: 600 11.5px var(--sans); }
    #live-chip .lfound { display: inline-flex; align-items: center; gap: 6px; height: 20px; padding: 0 3px 0 9px; border-radius: 10px;
      background: var(--blue-bg); color: #b9d0ff; font: 600 11.5px var(--sans); }
    #live-chip .lfound button { height: 16px; padding: 0 9px; border-radius: 8px; border: 0; background: var(--blue); color: #fff; font: 700 11px var(--sans); cursor: pointer; }
    #live-modal { position: fixed; inset: 0; z-index: 80; display: grid; place-items: center; background: rgba(4,6,9,.6); }
    #live-modal[hidden] { display: none; }
    #live-modal .lm { position: relative; width: min(540px, calc(100vw - 32px)); max-height: calc(100vh - 40px); overflow: auto; background: var(--panel);
      border: 1px solid var(--line-hi); border-radius: 12px; box-shadow: 0 20px 60px rgba(0,0,0,.6); padding: 20px 22px; font-size: 13px; }
    #live-modal h4 { margin: 0 0 4px; font-size: 16px; }
    #live-modal .lead { color: var(--muted); margin: 0 0 14px; }
    #live-modal .cmp { display: grid; grid-template-columns: auto 1fr 1fr; gap: 1px; background: var(--line); border: 1px solid var(--line);
      border-radius: 8px; overflow: hidden; margin: 0 0 16px; font-size: 12px; }
    #live-modal .cmp > div { background: var(--panel2); padding: 6px 10px; }
    #live-modal .cmp .h { color: var(--muted); font-weight: 600; font-size: 11px; }
    #live-modal .cmp .g { color: var(--green); }
    #live-modal ol { list-style: none; margin: 0 0 16px; padding: 0; display: grid; gap: 10px; }
    #live-modal li { display: grid; grid-template-columns: 24px 1fr; gap: 10px; }
    #live-modal li .n { width: 22px; height: 22px; border-radius: 50%; background: #1b2330; font-weight: 700; font-size: 11.5px; display: grid; place-items: center; }
    #live-modal li small { display: block; color: var(--muted); }
    #live-modal a { color: #9fc0ff; font-weight: 600; text-decoration: none; }
    #live-modal .lst { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 8px 10px; border-radius: 8px; margin: 0 0 12px;
      background: #0c1116; border: 1px dashed var(--line-hi); color: var(--muted); font-size: 12px; }
    #live-modal .lst.found { border: 1px solid rgba(76,141,255,.55); background: var(--blue-bg); color: #b9d0ff; }
    #live-modal .lst.ok { border: 1px solid rgba(63,182,139,.5); background: var(--green-bg); color: var(--green); }
    #live-modal .lst.bad { border: 1px solid rgba(214,165,43,.5); background: var(--amber-bg); color: var(--amber); }
    #live-modal .lst .grow { flex: 1; min-width: 160px; }
    #live-modal .lst input { width: 210px; height: 26px; }
    #live-modal .lmsg { margin: 0 0 12px; font-size: 12px; color: var(--muted); }
    #live-modal .lmsg.bad { color: #ff8f88; }
    #live-modal .foot { display: flex; gap: 8px; align-items: center; }
    #live-modal .foot .grow { flex: 1; }
    #live-modal .x { position: absolute; top: 12px; right: 12px; }
  `;
  document.head.appendChild(css);

  const chip = document.createElement("span");
  chip.id = "live-chip";
  $("fresh").before(chip);      // after the connection, also when One screen has moved that one
  const modal = document.createElement("div");
  modal.id = "live-modal";
  modal.hidden = true;
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-label", "Get live quotes");
  document.body.appendChild(modal);

  function state() {
    const d = L.d;
    if (!d) return "none";
    if (d.lost) return "lost";
    if (d.source === "scanner") return "live";
    if (d.source === "mixed") return "mixed";
    if (d.connected) return "down";
    if (d.env_bad) return "envbad";
    return "slow";
  }

  function paintChip() {
    const d = L.d, s = state();
    if (s === "none") { chip.innerHTML = ""; L.chip = ""; return; }
    let h;
    if (s === "live") h = `<button type="button" class="lq live" data-lq="open" title="Live prices from Edge Scanner at ${esc(d.address || "")}: charts, Level 1 and alerts update on every trade. P&amp;L and Live R still use the 3 s quote read.">${BOLT}Quotes · live <i>Edge Scanner</i></button>`;
    else if (s === "mixed") {
      const slow = d.slow || [], n = d.wanted - (d.slow_n ?? slow.length);
      h = `<button type="button" class="lq warn" data-lq="open" title="Edge Scanner gives live prices for ${n} of ${d.wanted} symbols. On the 3 s quote read: ${esc(slow.join(", "))} (not live at the Scanner, over its symbol limit, or no trade for a while).">${BOLT}Quotes · live ${n}/${d.wanted}</button>`;
    }
    else if (s === "down") h = `<button type="button" class="lq warn" data-lq="open" title="Connected to Edge Scanner at ${esc(d.address || "")}, but it does not give live prices right now: ${esc(d.error || "no answer")}. Prices come from the 3 s quote read meanwhile.">${CLOCK}Quotes · 3 s · Edge Scanner not answering</button>`;
    else if (s === "envbad") h = `<button type="button" class="lq warn" data-lq="open" title="EDGE_WATCH_RELAY in .env is not a valid address (it must be http://127.0.0.1:port). Prices come from the 3 s quote read.">${CLOCK}Quotes · 3 s · EDGE_WATCH_RELAY not valid</button>`;
    else if (s === "lost") h = `<span class="lq" title="Edge Trader is not answering">${CLOCK}Quotes · ?</span>`;
    else {
      h = `<button type="button" class="lq" data-lq="open" title="Charts, Level 1 and alerts use Schwab quotes read every 3 seconds. Click to see how to get live quotes.">${CLOCK}Quotes · 3 s</button>`;
      const f = d.found;
      if (!hiddenBtn() && !d.env) {
        h += f && f.ok ? `<span class="lfound">${BOLT}Edge Scanner found <button type="button" data-lq="connect" ${L.busy ? "disabled" : ""}>Connect</button></span>`
                       : `<button type="button" class="lget" data-lq="open">${BOLT}Get live quotes</button>`;
      }
    }
    if (h !== L.chip) { L.chip = h; chip.innerHTML = h; }   // compared with what was written, not the browser's rewrite of it
  }

  function statusLine() {
    const d = L.d || {}, s = state(), f = d.found;
    if (d.demo) return `<div class="lst bad">Demo mode: Edge Trader does not connect to anything here.</div>`;
    if (s === "lost") return `<div class="lst bad">Edge Trader is not answering. This window updates when it is back.</div>`;
    if (s === "mixed") return `<div class="lst bad"><span class="grow"><b>Connected</b> to ${esc(d.address || "")}: live for ${d.wanted - (d.slow_n ?? (d.slow || []).length)} of ${d.wanted} symbols.
      Still on the 3 s quote read: ${esc((d.slow || []).join(", "))}.</span>
      ${d.env ? "" : `<button type="button" class="btn sm ghost" data-lq="disconnect" ${L.busy ? "disabled" : ""}>Disconnect</button>`}</div>`;
    if (s === "live") return `<div class="lst ok">${BOLT}<span class="grow"><b>Connected</b> to Edge Scanner at ${esc(d.address || "")}</span>
      ${d.env ? "" : `<button type="button" class="btn sm ghost" data-lq="disconnect" ${L.busy ? "disabled" : ""}>Disconnect</button>`}</div>`;
    if (s === "down") return `<div class="lst bad"><span class="grow">Connected to ${esc(d.address || "")}, but: ${esc(d.error || "no answer")}. Start Edge Scanner and it reconnects by itself.</span>
      ${d.env ? "" : `<button type="button" class="btn sm ghost" data-lq="disconnect" ${L.busy ? "disabled" : ""}>Disconnect</button>`}</div>`;
    if (d.env) return `<div class="lst bad">The Scanner address is set by EDGE_WATCH_RELAY in .env${s === "envbad" ? ", and it is not valid (it must be http://127.0.0.1:port)" : ""}. Change it there.</div>`;
    const other = L.other ? `<input class="in" id="lq-addr" placeholder="http://127.0.0.1:7787" value="${esc(f && f.address || "http://127.0.0.1:7787")}">
      <button type="button" class="btn sm" data-lq="connect-addr" ${L.busy ? "disabled" : ""}>Connect</button>` : `<a href="#" data-lq="other">Other address</a>`;
    if (d.manual_off) return `<div class="lst"><span class="grow">You disconnected Edge Scanner. Edge Trader stops looking for it until you connect again or restart.</span>
      <button type="button" class="btn sm" data-lq="connect" ${L.busy ? "disabled" : ""}>Connect again</button>${other}</div>`;
    if (f && f.ok) return `<div class="lst found">${BOLT}<span class="grow"><b>Edge Scanner found</b> at ${esc(f.address)}${f.version ? ` (v${esc(f.version)})` : ""}</span>
      <button type="button" class="btn sm" style="background:var(--blue);border-color:var(--blue);color:#fff" data-lq="connect" ${L.busy ? "disabled" : ""}>Connect</button></div>`;
    return `<div class="lst"><span class="grow">${f ? esc(f.why || "Edge Scanner not found yet.") : "Looking for Edge Scanner on this computer…"} Edge Trader looks again every minute.</span>${other}</div>`;
  }

  function paintModal() {
    modal.hidden = !L.open;
    if (!L.open) { L.html = null; return; }
    if (modal.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;   // never redraw under typing
    const s = state(), d = L.d || {};
    const html = `<div class="lm">
      <button type="button" class="btn sm ghost x" data-lq="close" aria-label="Close">×</button>
      <h4>Get live quotes with Edge Scanner</h4>
      <p class="lead">Edge Trader reads Schwab quotes every 3 seconds. Edge Scanner, the free scanner from the same author, streams Schwab prices live, and Edge Trader can use them.</p>
      <div class="cmp"><div class="h"></div><div class="h">Without</div><div class="h">With Edge Scanner</div>
        <div>Chart, current candle</div><div>moves every 3 s</div><div class="g">every trade</div>
        <div>Level 1 last price</div><div>every 3 s</div><div class="g">every trade</div>
        <div>Stop / target / +1R alerts</div><div>about 3 to 6 s</div><div class="g">about 1 s</div>
        <div>Rejection alerts</div><div>after the 1-minute candle</div><div class="g">as it happens</div>
        <div>P&amp;L and Live R</div><div>every 3 s</div><div>every 3 s (no change)</div></div>
      <ol>
        <li><span class="n">1</span><div>Install Edge Scanner <small>Free and open source: <a href="${REPO}" target="_blank" rel="noopener noreferrer">${REPO.replace("https://", "")}</a></small></div></li>
        <li><span class="n">2</span><div>Sign in with the same Schwab login <small>Both apps share one Schwab connection. Nothing new to set up at Schwab.</small></div></li>
        <li><span class="n">3</span><div>Start Edge Scanner <small>Edge Trader finds it on this computer and offers to connect.</small></div></li>
      </ol>
      ${statusLine()}
      ${L.msg ? `<p class="lmsg${L.msgBad ? " bad" : ""}">${esc(L.msg)}</p>` : ""}
      <div class="foot">${s === "slow" && !d.manual_off ? `<button type="button" class="btn sm ghost" data-lq="never">Don't show again</button><span class="grow"></span>
        <button type="button" class="btn sm" data-lq="later">Remind me in 7 days</button>` : `<span class="grow"></span><button type="button" class="btn sm" data-lq="close">Close</button>`}</div>
    </div>`;
    if (html !== L.html) {                         // redraw only on a change: a click must not land on a replaced button
      const first = L.html == null;
      L.html = html; modal.innerHTML = html;
      if (first) modal.querySelector(".x")?.focus();   // the keyboard starts in the window (Esc closes it)
    }
  }

  async function load() {
    try {
      const r = await fetch("/api/watch/live", {cache: "no-store"});
      if (!r.ok) throw new Error(String(r.status));
      L.d = await r.json();
    } catch (e) { if (L.d) L.d = {...L.d, lost: true}; }
    paintChip();
    paintModal();
  }

  async function relay(body) {
    if (L.busy) return;
    L.open = true;                                   // the answer shows in the window, also after Connect on the chip
    if (modal.contains(document.activeElement)) document.activeElement.blur();   // the typing guard would hide the answer
    L.busy = true; L.msg = body.action === "connect" ? "Connecting…" : "Disconnecting…"; L.msgBad = false;
    paintChip(); paintModal();
    try {
      const r = await post("/api/watch/relay", body, 8000);
      if (r && r.ok) { L.msg = body.action === "connect" ? `Connected to ${r.address}. Live prices start within a few seconds.` : "Disconnected. Prices come from the 3 s quote read."; L.other = false; }
      else { L.msg = (r && (r.error || r.detail)) || "That did not work."; L.msgBad = true; }
    } catch (e) { L.msg = "No answer from Edge Trader."; L.msgBad = true; }
    L.busy = false;
    await load();
  }

  window.openLiveQuotes = () => { L.open = true; L.msg = null; paintModal(); };
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-lq]");
    if (!b) { if (L.open && e.target === modal) { L.open = false; paintModal(); } return; }
    const a = b.dataset.lq;
    if (a === "open") { e.preventDefault(); window.openLiveQuotes(); }
    else if (a === "close") { L.open = false; paintModal(); }
    else if (a === "other") { e.preventDefault(); L.other = true; paintModal(); }
    else if (a === "connect") relay({action: "connect", address: (L.d && L.d.found && L.d.found.address) || undefined});
    else if (a === "connect-addr") relay({action: "connect", address: ($("lq-addr") || {}).value || ""});
    else if (a === "disconnect") relay({action: "disconnect"});
    else if (a === "never") { setHide("never"); L.open = false; paintModal(); paintChip(); }
    else if (a === "later") { setHide(String(Date.now() + 7 * 864e5)); L.open = false; paintModal(); paintChip(); }
  });
  document.addEventListener("keydown", e => {
    if (!L.open) return;
    if (e.key === "Escape") { L.open = false; paintModal(); }
    else if (e.key === "Enter" && e.target.id === "lq-addr") { e.preventDefault(); relay({action: "connect", address: e.target.value || ""}); }
  });
  load();
  setInterval(load, 3000);
})();
