// Quick entry pad (optional feature, loaded when /api/state lists "pad").
// Main page: only a header button that opens the Pad window. Pad window (?view=pad), "Deck" layout:
// symbol + stop, quote, open P&L, trade chips, then two bands of user-defined buttons.
//   Entry button: asks the server for the plan of its preset (/api/pad/plan, which takes the button
//     from the SAVED layout), shows it, and sends it through the ticket's own /api/ticket/submit
//     with "pad": {rev, button_id, stop_box} so the server checks it against the saved button again.
//   Position button: one of the page's own actionBtn buttons (same handler, same confirms), with
//     data-pick so it only acts on a trade the user picked himself.
//   Keys: a button may have a shortcut. A key does exactly what a click on that button does. Keys work
//     only in this window, while it has the focus and nothing is being typed.
// Uses the page's globals: $, esc, post, money, px, qty, render, lastState, HEALTH, VIEW, SEL, POS_MSG,
// actionBtn, pickStrict, select, offTxt, tick.
(function () {
  const anchor = document.querySelector('header [data-open="manage"]');
  if (anchor && !document.getElementById("pad-open")) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "btn sm ghost"; b.id = "pad-open"; b.dataset.open = "pad";
    b.title = "Small always-on-top window with your own entry and position buttons and their shortcut keys"; b.textContent = "Pad ⧉";
    anchor.after(" ", b);
  }
  if (VIEW !== "pad") return;

  const css = document.createElement("style");
  css.textContent = `
  body.view-pad #strip { display: none !important; }
  #pad { padding: 0; display: flex; flex-direction: column; overflow: hidden; }
  .pd-hd { display: flex; gap: 6px; align-items: center; padding: 8px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  .pd-hd .in { height: 30px; font-family: var(--mono); } #pad-sym { width: 80px; text-transform: uppercase; font-weight: 600; } #pad-stop { width: 88px; }
  .pd-lab { font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; } .pd-sp { flex: 1; }
  #pad-one { border-radius: 999px; } #pad-one.on { background: var(--amber-bg); border-color: var(--amber); color: var(--amber); }
  #pad-q { display: grid; grid-template-columns: repeat(4, 1fr); border-bottom: 1px solid var(--line); }
  #pad-q div { padding: 5px 8px; border-right: 1px solid var(--line); min-width: 0; } #pad-q div:last-child { border: 0; }
  #pad-q b { display: block; font: 600 14px var(--mono); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #pad-q span { font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; } #pad-q.old b { color: var(--muted); }
  #pad-pl { display: flex; gap: 10px; align-items: baseline; padding: 6px 8px; border-bottom: 1px solid var(--line); background: var(--panel2); font-size: 12px; flex-wrap: wrap; }
  .pd-day { display: inline-flex; gap: 6px; white-space: nowrap; }
  #pad-pl b { font: 600 15px var(--mono); } #pad-pl .m { color: var(--muted); } #pad-pl .g { color: var(--green); } #pad-pl .r { color: var(--red); } #pad-pl .mono { font-family: var(--mono); }
  #pad-pos { display: flex; gap: 6px; padding: 8px; overflow-x: auto; border-bottom: 1px solid var(--line); }
  #pad-pos:empty { display: none; }
  .pd-p { border: 1px solid var(--line-hi); border-radius: 6px; padding: 4px 8px; font-size: 11px; background: var(--panel); white-space: nowrap; color: var(--text); cursor: pointer; }
  .pd-p b { font: 600 12px var(--mono); margin-right: 4px; } .pd-p .g { color: var(--green); } .pd-p .r { color: var(--red); }
  .pd-p.on { border-color: var(--blue); background: var(--blue-bg); box-shadow: inset 0 -2px 0 var(--blue); }
  .pd-p.on::before { content: "PICKED "; font-size: 9px; color: var(--blue); letter-spacing: .08em; }
  .pd-p.auto { border-style: dashed; }
  .pd-band { padding: 8px 8px 2px; font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: .08em; display: flex; justify-content: space-between; gap: 8px; }
  .pd-band b { color: var(--text); font-weight: 600; } .pd-band .w { color: var(--amber); text-transform: none; letter-spacing: 0; }
  .pd-gear { border: 0; background: none; color: var(--muted); cursor: pointer; font-size: 14px; line-height: 1; padding: 0 4px; vertical-align: -1px; }
  .pd-gear:hover { color: var(--text); }
  #pad-wait { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 8px 8px; } #pad-wait:empty { display: none; }
  #pad-wait .btn { height: 28px; font-size: 12px; } #pad-wait .btn.pd-all { font-weight: 700; } #pad-wait .btn[disabled] { opacity: .45; }
  .pd-grid { display: grid; gap: 6px; padding: 4px 8px 8px; }
  button.padx { position: relative; display: block; text-align: left; min-height: 52px; height: auto; padding: 6px 8px 5px; line-height: 1.25; white-space: normal;
    font-weight: 600; font-size: 13px; background: var(--raise-hi, #1a212b); border: 1px solid var(--line-hi); border-left-width: 3px; border-radius: 6px; }
  button.padx small { display: block; font: 500 11px var(--mono); color: var(--muted); margin-top: 2px; }
  button.padx .ns { color: var(--red); font-weight: 700; }
  button.padx kbd { float: right; margin: 1px 0 0 4px; font: 600 10px var(--mono); color: var(--text); background: var(--bg); border: 1px solid var(--line-hi);
    border-bottom-width: 2px; border-radius: 4px; padding: 0 5px; }
  button.padx[disabled] { opacity: .4; }
  .pad-c-green { border-left-color: var(--green) !important; } .pad-c-red { border-left-color: var(--red) !important; } .pad-c-blue { border-left-color: var(--blue) !important; }
  .pad-c-amber { border-left-color: var(--amber) !important; } .pad-c-gray { border-left-color: var(--line-hi) !important; }
  button.padx.hot { outline: 2px solid var(--amber); outline-offset: 1px; } .pd-grid.wait button.padx:not(.hot) { opacity: .4; }
  #pad-prev { border-top: 2px solid var(--amber); background: var(--panel); padding: 10px; display: none; }
  #pad-prev.show { display: block; } #pad-prev.danger { border-top-color: var(--red); }
  #pad-prev h3 { margin: 0 0 6px; font-size: 13px; } #pad-prev h3 .g { color: var(--green); } #pad-prev h3 .r { color: var(--red); } #pad-prev h3 .m { color: var(--muted); font-weight: 500; }
  .pd-row { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; margin-bottom: 8px; }
  .pd-row span { display: block; font-size: 10px; color: var(--muted); text-transform: uppercase; } .pd-row b { font: 600 13px var(--mono); }
  .pd-row .g { color: var(--green); } .pd-row .r { color: var(--red); }
  .pd-send { display: flex; gap: 8px; align-items: center; } .pd-send .go { flex: 1; height: 36px; font-weight: 700; }
  .pd-send .go.nostop { background: var(--red); border-color: var(--red); color: #fff; }
  #pad-cd { font: 600 12px var(--mono); color: var(--amber); min-width: 26px; text-align: right; }
  .pd-bar { height: 3px; background: var(--line); border-radius: 2px; margin-top: 8px; overflow: hidden; } .pd-bar i { display: block; height: 100%; background: var(--amber); width: 100%; }
  .pd-warn { color: var(--amber); font-size: 12px; margin-bottom: 6px; } .pd-danger { color: var(--red); font-size: 12.5px; font-weight: 600; margin-bottom: 8px; }
  .pd-foot { display: flex; justify-content: space-between; gap: 10px; padding: 6px 8px; border-top: 1px solid var(--line); font-size: 11.5px; color: var(--muted); background: var(--panel2); }
  #pad-keys { white-space: nowrap; } #pad-keys i { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--dim); margin-right: 5px; }
  #pad-keys.ready i { background: var(--green); } #pad-keys.wait i { background: var(--amber); }
  #pad-msg { text-align: right; } #pad-msg.bad { color: var(--red); } #pad-msg.ok { color: var(--green); } #pad-msg.warn { color: var(--amber); }
  #pad-ed { display: none; padding: 8px; font-size: 12px; } #pad-ed.show { display: block; }
  .pd-sent { border: 1px solid var(--line-hi); border-radius: 6px; background: var(--panel); padding: 7px 8px; margin-bottom: 6px; }
  .pd-sent.hid { opacity: .55; } .pd-show { display: inline-flex; gap: 4px; align-items: center; font-size: 11px; color: var(--muted); }
  .pd-sent.open { border-color: var(--blue); } .pd-sent.over { outline: 2px dashed var(--blue); }
  .pd-sent .top { display: flex; gap: 6px; align-items: center; margin-bottom: 5px; }
  .pd-sent .grip { color: var(--dim); cursor: grab; user-select: none; padding: 0 2px; }
  .pd-sent .top .in { height: 26px; width: 150px; font-weight: 600; } .pd-sent select { height: 26px; background: var(--panel2); color: var(--text); border: 1px solid var(--line-hi); border-radius: 6px; }
  .pd-tok { display: inline-flex; align-items: center; gap: 4px; margin: 2px 3px 2px 0; padding: 3px 7px; border-radius: 5px; border: 1px solid var(--line-hi); background: var(--panel2);
    font: 500 12px var(--mono); color: var(--text); cursor: pointer; }
  .pd-tok::after { content: "▾"; color: var(--dim); font-size: 9px; } .pd-tok.on { border-color: var(--blue); } .pd-tok.red { border-color: var(--red); color: var(--red); } .pd-tok.k { border-style: dashed; }
  .pd-w { color: var(--muted); margin-right: 3px; }
  .pd-menu { margin: 6px 0 0; border: 1px solid var(--blue); border-radius: 6px; background: var(--bg); padding: 6px; display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .pd-menu button { height: 26px; padding: 0 9px; border-radius: 4px; border: 1px solid var(--line-hi); background: var(--panel); color: var(--text); font: 500 12px var(--mono); cursor: pointer; }
  .pd-menu button.sel { background: var(--blue-bg); color: var(--blue); border-color: var(--blue); } .pd-menu button.red.sel { background: var(--red-bg); color: var(--red); border-color: var(--red); }
  .pd-menu .in { height: 26px; width: 70px; font-family: var(--mono); } .pd-menu em { flex-basis: 100%; font-style: normal; font-size: 11px; color: var(--muted); }
  .pd-tools { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin: 6px 0; } .pd-tools label { color: var(--muted); }
  .pd-tools select { height: 28px; background: var(--panel2); color: var(--text); border: 1px solid var(--line-hi); border-radius: 6px; }
  #pad-io { width: 100%; height: 80px; font: 11px var(--mono); background: var(--panel2); color: var(--text); border: 1px solid var(--line-hi); border-radius: 6px; }
  /* "Deck" theme (the Deck button in the header, remembered per browser): square touch keys for a tablet
     used as a touch screen. Looks only: the same buttons, handlers and keys. The layout's column count
     is not used here, the keys fill the window's width. */
  .pad-c-green { --kc: var(--green); } .pad-c-red { --kc: var(--red); } .pad-c-blue { --kc: var(--blue); } .pad-c-amber { --kc: var(--amber); } .pad-c-gray { --kc: #5d6877; }
  #pad-theme.on { background: var(--blue-bg); border-color: var(--blue); color: var(--blue); }
  body.pad-deck, body.pad-deck #pad, body.pad-deck #pad-pl, body.pad-deck .pd-foot { background: #050608; }
  body.pad-deck .pd-hd { gap: 10px; padding: 10px 12px; } body.pad-deck .pd-hd .in { height: 42px; font-size: 17px; }
  body.pad-deck #pad-sym { width: 110px; } body.pad-deck #pad-stop { width: 110px; }
  body.pad-deck .pd-hd .btn { height: 42px; padding: 0 14px; font-size: 13px; }
  body.pad-deck #pad-q b { font-size: 17px; } body.pad-deck #pad-q div { padding: 8px 12px; }
  body.pad-deck #pad-pl { padding: 8px 12px; font-size: 13px; }
  body.pad-deck #pad-pos { gap: 10px; padding: 10px 12px; }
  body.pad-deck .pd-p { padding: 11px 16px; font-size: 14px; border-radius: 12px; background: #11151b; } body.pad-deck .pd-p b { font-size: 15px; }
  body.pad-deck .pd-band { padding: 12px 14px 4px; font-size: 11px; } body.pad-deck .pd-gear { font-size: 20px; padding: 4px 10px; }
  body.pad-deck .pd-grid { grid-template-columns: repeat(auto-fill, minmax(var(--dk, 148px), 1fr)) !important; gap: 14px; padding: 8px 12px 14px; }
  body.pad-deck button.padx { aspect-ratio: 1 / 1; min-height: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center;
    padding: 10px 8px; border: 0; border-radius: calc(var(--dk, 148px) * .16); font-size: calc(var(--dk, 148px) * .128); font-weight: 700; line-height: 1.15; color: #fff; overflow: hidden; touch-action: manipulation;
    background: linear-gradient(170deg, color-mix(in srgb, var(--kc, #5d6877) 46%, #151a21), color-mix(in srgb, var(--kc, #5d6877) 16%, #0a0c10));
    box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--kc, #5d6877) 55%, #1b2028), inset 0 1px 0 1px rgba(255,255,255,.10), 0 3px 0 #000; }
  body.pad-deck button.padx:not([disabled]):active { transform: translateY(2px) scale(.97); box-shadow: inset 0 0 0 1px var(--kc, #5d6877), inset 0 0 18px rgba(0,0,0,.5); }
  body.pad-deck button.padx small { margin-top: 8px; font-size: max(10.5px, calc(var(--dk, 148px) * .082)); line-height: 1.25; color: rgba(255,255,255,.72); }
  body.pad-deck button.padx kbd { position: absolute; top: 7px; right: 8px; float: none; margin: 0; background: rgba(0,0,0,.45); border-color: rgba(255,255,255,.22); }
  body.pad-deck button.padx .ns { color: #fff; background: #c0271d; border-radius: 4px; padding: 0 5px; white-space: nowrap; }
  body.pad-deck button.padx[disabled] { opacity: .32; }
  body.pad-deck button.padx.hot { outline: 3px solid var(--amber); outline-offset: 2px; }
  body.pad-deck #pad-wait { gap: 10px; padding: 0 12px 12px; } body.pad-deck #pad-wait .btn { height: 44px; font-size: 14px; border-radius: 12px; padding: 0 16px; }
  body.pad-deck #pad-prev { padding: 14px; } body.pad-deck #pad-prev h3 { font-size: 16px; } body.pad-deck .pd-row b { font-size: 16px; }
  body.pad-deck .pd-send .go { height: 58px; font-size: 17px; border-radius: 14px; } body.pad-deck .pd-send .btn.sm { height: 58px; padding: 0 18px; border-radius: 14px; }
  /* Share estimate on a risk key (Deck and Matrix): a data attribute, so the key's own text never changes
     under a press. An estimate from the last quote; the plan the server makes is what counts. */
  body.pad-deck button.padx[data-est]::after { content: attr(data-est); display: block; margin-top: 5px; font: 700 12px var(--mono); color: #fff; opacity: .95; }
  body.pad-deck button.padx.wrong { filter: saturate(.35) brightness(.62); } body.pad-deck button.padx.wrong::after { color: #ffd9a0; }
  body.pad-deck #pad.oneclick { box-shadow: inset 0 0 0 3px var(--amber); }
  #pad-card, .pd-rl { display: none; }
  /* "Matrix" view (the Deck button's last step): a fixed layout. Entry keys five a row with the row named
     at its left, the picked trade and its keys in a panel at the right. Looks only, like the Deck sizes:
     the same buttons, handlers and keys. Under 900 px wide the panel goes below the entries. */
  body.pad-matrix #pad-main { display: grid; grid-template-columns: minmax(0, 1fr) 372px; column-gap: 14px; align-items: start; padding-right: 12px; }
  /* One screen: the quote and the trade chips share the first row, the bands the second. */
  body.pad-matrix #pad-q { grid-column: 1; grid-row: 1; } body.pad-matrix #pad-q div { padding: 5px 12px; }
  body.pad-matrix #pad-pos { grid-column: 2; grid-row: 1; padding: 6px 0; border-bottom: 0; align-self: center; min-width: 0; scrollbar-width: none; }
  body.pad-matrix .pd-p { padding: 8px 12px; }
  body.pad-matrix #pad-eband { grid-column: 1; grid-row: 2; padding-top: 8px; } body.pad-matrix #pad-ge { grid-column: 1; grid-row: 3; } body.pad-matrix #pad-wait { grid-column: 1; grid-row: 4; }
  body.pad-matrix #pad-pband { grid-column: 2; grid-row: 2; padding-left: 0; padding-top: 8px; } body.pad-matrix #pad-side { grid-column: 2; grid-row: 3 / span 2; }
  body.pad-matrix #pad-prev { grid-column: 1 / -1; grid-row: 5; margin-right: -12px; }
  body.pad-matrix .pd-band { white-space: nowrap; min-width: 0; height: 30px; align-items: center; overflow: hidden; }
  body.pad-matrix .pd-band > span:last-child { overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  body.pad-matrix #pad-ge { grid-template-columns: 124px repeat(5, minmax(0, 1fr)) !important; gap: 7px; padding-top: 2px; padding-bottom: 8px; }
  body.pad-matrix #pad-gp { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; gap: 7px; padding: 7px 0 8px; }
  body.pad-matrix #pad-gp.many { grid-template-columns: repeat(3, minmax(0, 1fr)) !important; }
  body.pad-matrix button.padx { aspect-ratio: auto; min-height: 72px; font-size: 22px; border-radius: 14px; padding: 5px; }
  body.pad-matrix #pad-gp button.padx { min-height: 60px; font-size: 16px; }
  /* Close stays where the layout puts it; when it is the last key it also takes what is left of the last row. */
  body.pad-matrix #pad-gp button.padx.pad-a-close { grid-column: span var(--cs, 1); font-size: 20px; }
  body.pad-matrix button.padx small { margin-top: 4px; font-size: 11px; }
  /* The row's subtitle says what its keys have in common, and a tablet has no keyboard: the key keeps
     its name, the NO STOP mark and the share estimate. The full sentence is in the editor. */
  body.pad-matrix #pad-ge button.padx .pd-d, body.pad-matrix button.padx kbd { display: none; }
  body.pad-matrix #pad-ge button.padx small:not(:has(.ns)) { display: none; }
  body.pad-matrix #pad-pl { display: none; }
  body.pad-matrix .pd-rl { display: flex; flex-direction: column; justify-content: center; min-width: 0; padding-left: 2px; }
  body.pad-matrix .pd-rl b { font-size: 19px; font-weight: 800; color: var(--kc, var(--text)); overflow-wrap: anywhere; line-height: 1.15; }
  body.pad-matrix .pd-rl span { font-size: 12px; color: var(--muted); line-height: 1.25; margin-top: 2px; overflow-wrap: anywhere; }
  body.pad-matrix #pad-card { display: grid; gap: 4px; background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 8px 12px; font-size: 13.5px; }
  body.pad-matrix #pad-card .ln { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; min-width: 0; white-space: nowrap; height: 28px; }
  body.pad-matrix #pad-card .ln > span { overflow: hidden; text-overflow: ellipsis; min-width: 0; } body.pad-matrix #pad-card .ln > span:last-child { flex: none; }
  body.pad-matrix #pad-card b { font-family: var(--mono); font-weight: 700; } body.pad-matrix #pad-card .pnl b:first-child { font-size: 20px; font-weight: 800; }
  body.pad-matrix #pad-card .g { color: var(--green); } body.pad-matrix #pad-card .r { color: var(--red); } body.pad-matrix #pad-card .m { color: var(--muted); }
  @media (max-width: 900px) {
    body.pad-matrix #pad-main { display: block; padding-right: 0; }
    body.pad-matrix #pad-prev { margin-right: 0; } body.pad-matrix #pad-pos { padding: 8px 12px; }
    body.pad-matrix #pad-side { padding: 0 12px; } body.pad-matrix #pad-pband { padding-left: 14px; }
    body.pad-matrix #pad-ge { grid-template-columns: 84px repeat(5, minmax(0, 1fr)) !important; }
    body.pad-matrix button.padx { min-height: 64px; font-size: 15px; } body.pad-matrix .pd-rl b { font-size: 14px; }
  }
  .pd-rows { border: 1px solid var(--line-hi); border-radius: 6px; padding: 6px 8px; margin: 8px 0; } .pd-rows .in { height: 26px; }
  body.pad-deck .pd-foot { padding: 9px 12px; font-size: 13px; }`;
  document.head.appendChild(css);

  const sec = document.createElement("section");
  sec.className = "panel"; sec.id = "pad";
  sec.innerHTML = `<div class="pd-hd">
      <input class="in" id="pad-sym" autocomplete="off" spellcheck="false" placeholder="SYMBOL" maxlength="10">
      <span class="pd-lab">Stop</span><input class="in" id="pad-stop" inputmode="decimal" autocomplete="off" placeholder="price">
      <span class="pd-sp"></span>
      <button type="button" class="btn sm ghost" id="pad-theme" title="Touch views for a tablet used as a screen. Each press steps: Deck M, L, S (square keys), Matrix (entries five a row with named rows, the trade in a panel), off. Looks only, the buttons do the same.">Deck</button>
      <button type="button" class="btn sm ghost" data-open="chart" title="The chart of the picked position, in its own window">Chart</button>
      <button type="button" class="btn sm" id="pad-one" title="One-click: a press on an entry button sends at once. Off: a press shows the order and waits for a second press.">One-click off</button></div>
    <div id="pad-main">
      <div id="pad-q"></div><div id="pad-pl"></div><div id="pad-pos"></div>
      <div class="pd-band" id="pad-eband"><span>New entries<button type="button" class="pd-gear" data-padedit="entry" title="Edit the entry buttons">&#9881;</button></span><span id="pad-eh"></span></div><div class="pd-grid" id="pad-ge"></div><div id="pad-wait"></div>
      <div class="pd-band" id="pad-pband"><span><span id="pad-pt"></span><button type="button" class="pd-gear" data-padedit="position" title="Edit the position buttons">&#9881;</button></span><span id="pad-ph"></span></div>
      <div id="pad-side"><div id="pad-card"></div><div class="pd-grid" id="pad-gp"></div></div>
      <div id="pad-prev"></div>
    </div>
    <div id="pad-ed"></div>
    <div class="pd-foot"><span id="pad-keys"><i></i></span><span id="pad-msg"></span></div>`;
  document.querySelector("main").appendChild(sec);

  // P.pending: the order shown and waiting for the second press. P.unknown: an order sent with no answer
  // (the same ticket id is kept, so asking again can never send it twice). P.seq changes with every
  // edit, so an answer that belongs to older inputs is dropped. P.held: keys that are down (a key must
  // be released before it acts again).
  const P = {layout: null, rev: null, prefsRev: null, loading: false, busy: false, seq: 0, pending: null, unknown: null,
             oneClick: false, edit: false, draft: null, tok: null, capture: null, html: {}, lookSeq: 0, lookTimer: null,
             expTimer: null, cdTimer: null, quote: null, held: new Set(), focusAt: 0, lastSent: null, posMsg: "", want: null, boxOff: false, pickTimer: null};
  const PREVIEW_MS = 6000, MIN_AGE_MS = 400, FOCUS_MS = 300, QUOTE_MS = 5000;
  const symVal = () => $("pad-sym").value.trim().toUpperCase();
  const stopVal = () => $("pad-stop").value.trim();
  const say = (text, cls = "") => { const m = $("pad-msg"); m.className = cls; m.textContent = text || ""; };
  const COLORS = ["green", "red", "blue", "amber", "gray"];
  const PRICE = {mid: "Mid", market: "Mkt", ask: "Ask", bid: "Bid", bidplus: "Bid+", askminus: "Ask-"};
  // Ctrl or Alt, each with or without Shift, or Shift alone. Never Ctrl+Alt (the AltGr key arrives as that).
  // Ctrl / Alt combinations the window owns are refused too, with or without Shift.
  const KEY_RE = /^(Ctrl\+|Alt\+)?(Shift\+)?(Key[A-Z]|Digit[0-9]|Numpad[0-9]|F[1-46-9]|F10)$/;
  const KEY_TAKEN = /^(Ctrl\+(Shift\+)?Key[ACFJNOPQRSTVWXYZ]|Ctrl\+Shift\+KeyI|(Ctrl|Alt)\+(Shift\+)?F4)$/;
  const KEY_OK = {test: k => KEY_RE.test(k) && !KEY_TAKEN.test(k)};
  const combo = e => (e.metaKey ? "Meta+" : "") + (e.ctrlKey ? "Ctrl+" : "") + (e.altKey ? "Alt+" : "") + (e.shiftKey ? "Shift+" : "") + e.code;
  const keyName = k => !k ? "none" : k.replace(/Key([A-Z])/, "$1").replace(/Digit(\d)/, "$1").replace(/Numpad(\d)/, "Num$1").replace("Shift+", "Shift+");
  const priceTxt = b => !b.price ? "" : PRICE[b.price] + (b.price === "ask" || b.price === "bid" ? offTxt(b.offset) : "");
  const cents = v => Math.round(v * 100) + "c";
  const INSIDE = ["bidplus", "askminus"];
  const partTxt = b => b.part === "shares" ? `${b.shares} sh` : `${b.pct}%${b.of === "original" ? " orig" : ""}`;
  const isOrig = b => b.action === "partial" && b.part !== "shares" && b.of === "original";
  // The one-line summary on a tile. Text only: the caller escapes it (noStop is drawn apart, in red).
  function desc(b, pos) {
    if (isOrig(b)) {
      const c = pos ? partCalc(pos, b.pct / 100, "original") : null;
      return c == null ? `of original · ${priceTxt(b)}` : c.unknown ? "original not known" : c.over ? `only ${qty(Math.abs(pos.qty))} left`
        : c.closes ? `all ${qty(c.n)} · closes` : `${qty(c.n)} of ${qty(pos.original_qty)} · ${priceTxt(b)}`;
    }
    if (b.kind === "entry")
      return [priceTxt(b), b.stop_mode === "none" ? null : b.stop_mode === "box" ? "box" : cents(b.stop_cents) + " stop",
              b.stop_mode !== "none" && b.stop_type === "autobe" ? "A-B/E" : null,
              b.target_r ? (b.target1_r ? `${b.target1_r}R + ${b.target_r}R` : b.target_r + "R") : null].filter(Boolean).join(" · ");
    return {add: `at ${INSIDE.includes(b.price) ? "Bid+/Ask-" : priceTxt(b)} · keep ${b.keep === "risk" ? "$ risk" : "stop"}`, partial: `at ${priceTxt(b)}`, be: "break-even", target: `${b.r}R`, trail: `${b.r}R`, cancel: "all orders", close: "market"}[b.action];
  }
  const autoLabel = b => b.kind === "entry" ? `${b.side === "LONG" ? "Buy" : "Short"} ${b.size_mode === "risk" ? "$" + b.size : b.size}${b.target1_r ? " 2T" : ""}`
    : {add: `Add ${b.shares}`, partial: `Partial ${partTxt(b)}`, be: "Stop to B/E", target: `Target ${b.r}R`, trail: `Trail ${b.r}R`, cancel: "Cancel orders", close: "Close"}[b.action];
  // The key sits on the summary line, right side, so a long one (Ctrl+Shift+1) never covers the name.
  // On a tile the key is short (^ Ctrl, ⇧ Shift, Alt): "^⇧1" instead of "Ctrl+Shift+1"; the full name is its tooltip.
  const keyShort = k => keyName(k).replace("Ctrl+", "^").replace("Shift+", "⇧").replace("Alt+", "Alt ");
  const tileInner = (b, pos) => `<small>${b.key ? `<kbd title="${esc(keyName(b.key))}">${esc(keyShort(b.key))}</kbd>` : ""}<span class="pd-d">${esc(desc(b, pos))}${b.kind === "entry" && b.stop_mode === "none" ? " · " : ""}</span>${b.kind === "entry" && b.stop_mode === "none" ? `<span class="ns">NO STOP</span>` : ""}</small>`;

  async function loadLayout() {
    if (P.loading) return;
    P.loading = true;
    try {
      const l = await fetch("/api/pad/layout", {cache: "no-store"}).then(r => r.json());
      if (l.rev !== P.rev) dropPending(P.pending ? "The layout changed: the preview was dropped." : "");   // a preview belongs to its layout
      P.layout = l; P.rev = l.rev;
      P.prefsRev = lastState?.ui?.prefs_rev ?? P.prefsRev;
    } catch (e) {} finally { P.loading = false; paint(); }
  }

  // ---- quote, P&L, trade chips ---------------------------------------------------------------------
  const posOf = sym => (lastState?.positions || []).find(p => p.symbol === sym) || null;
  function quoteNow() {
    const sym = symVal(), p = sym && posOf(sym);
    if (p && p.quote && p.quote.bid != null) return {...p.quote, live: true};            // the poller's own quote (every 3 s)
    return P.quote && P.quote.sym === sym ? P.quote : null;
  }
  function paintQuote() {
    const q = quoteNow(), n = v => v == null ? "-" : px(v);
    const age = q && !q.live ? Math.round((Date.now() - q.at) / 1000) : 0;
    const box = $("pad-q");
    box.classList.toggle("old", !!q && !q.live && age > 12);
    const spread = q && q.bid != null && q.ask != null ? (q.ask - q.bid).toFixed(q.ask < 1 ? 4 : 2) : "-";
    const html = q && q.found === false ? `<div style="grid-column:1/-1"><span>Quote</span><b>not found</b></div>`
      : `<div><span>Bid</span><b>${n(q?.bid)}</b></div><div><span>Ask</span><b>${n(q?.ask)}</b></div><div><span>Last</span><b>${n(q?.last)}</b></div>`
        + `<div><span>Spread${q && !q.live ? ` · ${age}s old` : ""}</span><b>${spread}</b></div>`;
    if (box.innerHTML !== html) box.innerHTML = html;
  }
  function paintPnl() {
    const st = lastState, sym = symVal(), p = sym && posOf(sym);
    const cls = v => v > 0 ? "g" : v < 0 ? "r" : "m";
    let left = sym ? `<span class="m">No open position in ${esc(sym)}</span>` : `<span class="m">Type a symbol, or click a trade</span>`;
    if (p) {
      const lr = p.r && p.r.live_r != null ? `<span class="mono ${cls(p.r.live_r)}">${p.r.live_r > 0 ? "+" : ""}${Number(p.r.live_r).toFixed(2)}R</span>` : `<span class="m">no R</span>`;
      left = `<span class="m">${p.side === "LONG" ? "Long" : "Short"} ${qty(p.qty)} @ ${px(p.avg_price)}</span><span class="m">open</span><b class="${cls(p.open_pnl)}">${money(p.open_pnl)}</b>${pctS(p.open_pnl_pct)}${lr}`;
    }
    const rz = st?.summary?.realized;
    const day = rz ? `<span class="pd-day"><span class="m">Realized today</span><span class="mono ${cls(rz.net)}">${money(rz.net)}</span>${rz.complete === false ? `<span class="m" title="Some closes are estimated or not resolved yet">(incomplete)</span>` : ""}</span>` : "";
    const html = `${left}<span class="pd-sp"></span>${day}`;
    const box = $("pad-pl"); if (box.innerHTML !== html) box.innerHTML = html;
  }
  function paintChips() {
    const rows = (lastState?.positions || []);
    const html = rows.map(p => {
      const on = !P.boxOff && pickStrict(p.symbol), auto = !on && SEL === p.symbol;
      return `<button type="button" class="pd-p${on ? " on" : auto ? " auto" : ""}" data-padpick="${esc(p.symbol)}" title="${on ? "Position buttons and keys act on this trade" : "Click to pick this trade for the position buttons"}">`
        + `<b>${esc(p.display)}</b>${p.side === "SHORT" ? "short " : ""}<span class="${p.open_pnl >= 0 ? "g" : "r"}">${money(p.open_pnl)}</span></button>`;
    }).join("");
    const box = $("pad-pos"); if (P.html.pos !== html) { box.innerHTML = html; P.html.pos = html; }
  }

  // The trade the position buttons act on follows the Pad's own symbol box (Simon, 2026-11-23): the
  // symbol the user typed there, or sent an entry on, is picked as soon as its position shows up with
  // a known open time. Once only per symbol, so a pick made in another window is not fought. While the
  // box shows another symbol than the picked trade, the position buttons are off (boxOff).
  function tryPick() {
    const sym = P.want; if (!sym) return;
    if (sym !== symVal()) { P.want = null; return; }
    const p = posOf(sym); if (!p || !p.opened) return;
    P.want = null; P.boxOff = false;
    if (!pickStrict(sym)) select(sym);
  }
  function commitSym() { clearTimeout(P.pickTimer); P.want = symVal() || null; paint(); }

  // ---- the two grids --------------------------------------------------------------------------------
  // shown: the name drawn on the key when it is not the whole label (the Matrix view leaves out the
  // row's title). Only what is drawn: the button, its id and what it does are the same.
  function buttonHtml(b, pos, shown) {
    const cls = `padx pad-c-${COLORS.includes(b.color) ? b.color : "gray"}${b.kind === "position" ? " pad-a-" + b.action : ""}`;
    if (b.kind === "entry") {
      const off = HEALTH !== "live" || P.busy || !!P.unknown;
      return `<button type="button" class="btn ${cls}${P.pending && P.pending.id === b.id ? " hot" : ""}" data-padgo="${esc(b.id)}" title="${esc(b.label)}" ${off ? "disabled" : ""}>${esc(shown || b.label)}${tileInner(b)}</button>`;
    }
    if (!pos) return `<button type="button" class="btn ${cls}" disabled title="Click a trade above first">${esc(b.label)}${tileInner(b)}</button>`;
    const sym = pos.symbol, base = {symbol: sym, pick: 1};
    const orig = isOrig(b) ? partCalc(pos, b.pct / 100, "original") : null;     // off when unknown or more than is left
    const [act, data] = {partial: ["partial", {...base, ...(b.part === "shares" ? {shares: b.shares} : orig ? partData(sym, b.pct / 100, "original", orig) : {pct: b.pct / 100}), mode: b.price, offset: b.offset || 0}], be: ["be", base],
      target: ["target", {...base, r: b.r}], trail: ["trail", {...base, unit: "R", value: b.r, basis: "MARK"}],
      cancel: ["symcancel", base], close: ["close", base],
      // Add at Bid+ or Ask-: the inside price on the side of the add (Bid+ adding to a long, Ask- to a short).
      add: ["add", {...base, shares: b.shares, mode: INSIDE.includes(b.price) ? (pos.side === "SHORT" ? "askminus" : "bidplus") : b.price, offset: b.offset || 0, stopmode: b.keep === "risk" ? "risk" : "price"}]}[b.action];
    const noR = (b.action === "target" || b.action === "trail") && !pos.r;
    const stockOnly = (b.action === "add" || (b.action === "partial" && (b.price === "bidplus" || b.price === "askminus"))) && pos.asset_type !== "EQUITY";
    // An add is an entry: off until entries are armed (the server refuses it too).
    // Also off while a pad order waits for its answer or a press is being read.
    const unarmed = b.action === "add" && (!lastState?.trading?.armed || !!P.unknown || P.busy);
    // A share count that is the whole position is not a partial: the tile is off (the server refuses it too).
    const whole = b.action === "partial" && b.part === "shares" && b.shares >= Math.abs(pos.qty);
    // Cancel orders says how many working orders the symbol has, like the main page, and is off at none.
    const nOrd = b.action === "cancel" ? (lastState?.orders || []).filter(o => o.symbol === sym).length : null;
    return actionBtn(`pad-${b.id}:${sym}`, nOrd == null ? b.label : `${b.label} (${nOrd})`, act, data, "", noR || stockOnly || whole || unarmed || nOrd === 0 || (orig && (orig.n < 1 || orig.over)), cls, tileInner(b, pos));
  }
  // ---- Matrix view: rows of five entry keys, each row named at its left --------------------------------
  const ROW = 5;
  const chunks = list => { const out = []; for (let i = 0; i < list.length; i += ROW) out.push(list.slice(i, i + ROW)); return out; };
  // A row's name when none was typed: the first word its buttons share ("Buy"), and what they have in common.
  function rowAuto(row) {
    const words = row.map(b => b.label.split(" ")[0]), f = row[0];
    const title = row.every(b => b.label.includes(" ")) && words.every(w => w === words[0]) ? words[0] : "";
    const sub = (f.size_mode === "qty" ? "shares" : "risk") + (f.stop_mode === "none" ? ", no stop" : f.target1_r ? ", two targets" : f.target_r ? `, ${f.target_r}R target` : ", no target");
    return {title, sub};
  }
  function rowName(rows, i, row) {
    const set = (rows || [])[i] || {}, auto = rowAuto(row);
    return {title: set.title || auto.title, sub: set.sub || auto.sub};
  }
  function matrixHtml(ent, pos) {
    return chunks(ent).map((row, i) => {
      const n = rowName(P.layout.rows, i, row), lead = n.title ? n.title.toLowerCase() + " " : null;
      const short = b => lead && b.label.toLowerCase().startsWith(lead) && b.label.length > lead.length ? b.label.slice(lead.length) : "";
      return `<div class="pd-rl pad-c-${COLORS.includes(row[0].color) ? row[0].color : "gray"}"><b>${esc(n.title)}</b><span>${esc(n.sub)}</span></div>`
        + row.map(b => buttonHtml(b, pos, short(b))).join("") + (row.length < ROW ? `<div style="grid-column:span ${ROW - row.length}"></div>` : "");
    }).join("");
  }
  // The picked trade, in the Matrix view's panel: two lines, with or without a trade, so the keys
  // under it never move when a position opens.
  function paintCard(pos) {
    const cls = v => v > 0 ? "g" : v < 0 ? "r" : "m";
    const rz = lastState?.summary?.realized;
    const day = rz ? `<span class="m">Today${rz.complete === false ? " (incomplete)" : ""}</span> <b class="${cls(rz.net)}">${money(rz.net)}</b>` : "";
    let l1 = `<span class="m">No trade picked</span>`, l2 = `<span class="m">Tap a trade, or type its symbol</span>`;
    if (pos) {
      const t = (pos.targets_all || []).map(x => px(x.price)).join(", ");
      const lr = pos.r && pos.r.live_r != null ? `<b class="${cls(pos.r.live_r)}">${pos.r.live_r > 0 ? "+" : ""}${Number(pos.r.live_r).toFixed(2)}R</b>` : `<span class="m">no R</span>`;
      l1 = `<span><b>${esc(pos.display)}</b> <span class="m">${pos.side === "LONG" ? "long" : "short"} ${qty(pos.qty)} at ${px(pos.avg_price)}</span></span>`
        + `<span class="pnl"><b class="${cls(pos.open_pnl)}">${money(pos.open_pnl)}</b>${pctS(pos.open_pnl_pct)} ${lr}</span>`;
      l2 = `<span><span class="m">Stop</span> <b class="${pos.trail || pos.stop_price != null ? "" : "r"}">${pos.trail ? "trailing" : pos.stop_price != null ? px(pos.stop_price) : pos.protection === "UNKNOWN" ? "NOT KNOWN" : "NONE"}</b>`
        + ` <span class="m">Target</span> <b>${t || "none"}</b></span>`;
    } else l1 += `<span></span>`;
    const html = `<div class="ln">${l1}</div><div class="ln">${l2}<span>${day}</span></div>`;
    const box = $("pad-card"); if (box.innerHTML !== html) box.innerHTML = html;
  }
  // What a risk key would send, about: drawn from a data attribute so the key's text stays as it is
  // (the redraw check and a press in progress never see it). Only a guide from the last quote.
  function paintEst() {
    const deck = document.body.classList.contains("pad-deck"), q = quoteNow();
    const fresh = !!q && q.bid > 0 && q.ask > 0 && (q.live || Date.now() - q.at < 12000);
    const stop = parseFloat(stopVal());
    for (const el of $("pad-ge").querySelectorAll("button[data-padgo]")) {
      const b = P.layout.buttons.find(x => x.id === el.dataset.padgo);
      let est = "", wrong = false;
      if (deck && fresh && b && b.size_mode === "risk") {
        const long = b.side === "LONG", entry = long ? q.ask : q.bid;
        const dist = b.stop_mode === "cents" ? b.stop_cents : stop > 0 ? (long ? entry - stop : stop - entry) : null;
        if (dist != null && dist <= 0) { wrong = true; est = long ? "stop above price" : "stop below price"; }
        else if (dist != null) { const n = Math.floor(b.size / dist); est = n >= 1 ? `≈ ${n.toLocaleString("en-US")} sh` : "under 1 share"; }
      }
      if ((el.dataset.est || "") !== est) { if (est) el.dataset.est = est; else delete el.dataset.est; }
      el.classList.toggle("wrong", wrong);
    }
  }
  // Redraw only when something changed (a redraw eats a click in progress). The page also changes
  // buttons directly ("Working...", disabled on stale data), so the live buttons are compared too.
  function putGrid(id, html, cols) {
    const grid = $(id);
    grid.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
    let same = html === P.html[id];
    if (same) {
      const t = document.createElement("div"); t.innerHTML = html;
      const want = [...t.querySelectorAll("button")], have = [...grid.querySelectorAll("button")];
      same = want.length === have.length && want.every((w, n) => w.disabled === have[n].disabled && w.textContent === have[n].textContent);
    }
    if (!same) { grid.innerHTML = html; P.html[id] = html; }
  }
  function paint() {
    if (!P.layout) return;
    $("pad-main").style.display = P.edit ? "none" : "";
    const one = $("pad-one");
    one.classList.toggle("on", P.oneClick); one.textContent = P.oneClick ? "One-click ON" : "One-click off";
    sec.classList.toggle("oneclick", P.oneClick);       // the touch views frame the whole pad while it is on
    paintKeys();
    if (P.edit) return;
    const st = lastState, lay = P.layout, cols = Math.min(6, Math.max(2, parseInt(lay.cols) || 3));
    tryPick();
    const sel = st && (st.positions || []).find(p => p.symbol === SEL);
    const pos = sel && !P.boxOff && pickStrict(sel.symbol) ? sel : null;
    paintQuote(); paintPnl(); paintChips();
    const armed = !!st?.trading?.armed;
    $("pad-eh").innerHTML = armed ? "armed" : `<span class="w">entries not armed</span>`;
    const put = (id, html) => { const el = $(id); if (el.innerHTML !== html) el.innerHTML = html; };   // no redraw under a click
    put("pad-pt", pos ? `Manage positions: <b>${esc(pos.display)} ${pos.side === "LONG" ? "long" : "short"} ${qty(pos.qty)}</b>` : "Manage positions");
    put("pad-ph", pos ? "picked" : `<span class="w">${(st?.positions || []).length ? "off: click a trade above, or type its symbol" : "no open trade"}</span>`);
    const shown = lay.buttons.filter(b => !b.hidden);
    const ent = shown.filter(b => b.kind === "entry"), ps = shown.filter(b => b.kind === "position");
    const matrix = document.body.classList.contains("pad-matrix");
    putGrid("pad-ge", (matrix ? matrixHtml(ent, pos) : ent.map(b => buttonHtml(b, pos)).join("")) || `<div class="empty" style="grid-column:1/-1">No entry buttons. Click the wheel to add some.</div>`, cols);
    putGrid("pad-gp", ps.map(b => buttonHtml(b, pos)).join("") || `<div class="empty" style="grid-column:1/-1">No position buttons.</div>`, cols);
    $("pad-gp").classList.toggle("many", ps.length > 10);
    // Matrix view: how many columns Close takes, so it fills the last row beside the other keys.
    const pc = ps.length > 10 ? 3 : 2, lastClose = ps.length && ps[ps.length - 1].action === "close";
    $("pad-gp").style.setProperty("--cs", lastClose ? pc - (ps.length - 1) % pc : 1);
    if (matrix) paintCard(pos);
    paintEst();
    // Entries still waiting for a fill (every symbol): the page's own Cancel entry button, so the same
    // handler and server checks as Pending orders on the main page. Its answer shows in the footer.
    // In front of them, always in the same place (Simon, 2026-11-27): "Cancel entries (n)", the page's own
    // Cancel all entries button (/api/ticket/cancel_entries), off while nothing waits.
    const waiting = (st?.orders || []).filter(o => o.cancellable);
    const waitHtml = actionBtn("all", `Cancel entries (${waiting.length})`, "all", {all: 1}, "", waiting.length === 0, "danger pd-all")
      + waiting.map(o => actionBtn(`o:${o.order_id}`,
      `Cancel · ${o.instruction.replaceAll("_", " ").toLowerCase()} ${qty(o.qty)} ${o.display || o.symbol} @ ${px(o.price)}`,
      "entry", {order: o.order_id}, "", false, "danger")).join("");
    // A refused cancel leaves the page's "Working..." on the button: redraw it once the press is over.
    const stuck = [...$("pad-wait").querySelectorAll("button")].some(b => b.textContent === "Working..." && !CONFIRM.busy.has(b.dataset.key));
    if (P.html.wait !== waitHtml || stuck) { $("pad-wait").innerHTML = waitHtml; P.html.wait = waitHtml; }
    $("pad-ge").classList.toggle("wait", !!P.pending);
    paintPreview();
    const m = SEL && POS_MSG[SEL];
    if (m && m.text && m.text !== P.posMsg) { P.posMsg = m.text; say(m.text, m.cls); }
  }

  // ---- keys status ------------------------------------------------------------------------------------
  const typing = () => !!document.activeElement?.closest?.("input, textarea, select, [contenteditable]");
  function keysState() {
    if (P.edit) return ["", "Keys off while you edit"];
    if (!(P.layout?.buttons || []).some(b => b.key && !b.hidden)) return ["", "No keys set (click a wheel to add)"];
    if (!document.hasFocus()) return ["wait", "Keys paused: window not focused"];
    if (typing()) return ["wait", "Keys paused: typing (Enter to finish)"];
    if (P.unknown) return ["wait", "Keys paused: an order needs your check"];
    return ["ready", lastState?.trading?.armed ? "Keys ready" : "Keys ready (entries not armed)"];
  }
  function paintKeys() {
    const [cls, text] = keysState(), el = $("pad-keys");
    if (el.dataset.t !== cls + text) { el.dataset.t = cls + text; el.className = cls; el.innerHTML = `<i></i>${esc(text)}`; }
  }

  // ---- the preview drawer -------------------------------------------------------------------------------
  function headLine(i) {
    const p = i.plan;
    const how = p.market ? "at market" : `limit at ${({mid: "the mid", ask: "the ask" + offTxt(p.entry_offset), bid: "the bid" + offTxt(p.entry_offset), bidplus: "Bid+", askminus: "Ask-"})[p.entry] || p.entry}`;
    return `<span class="${p.side === "LONG" ? "g" : "r"}">${p.side === "LONG" ? "BUY" : "SELL SHORT"} ${qty(p.qty)} ${esc(p.symbol)}</span> <span class="m">${esc(how)}</span>`;
  }
  function rowLine(i) {
    const p = i.plan, b = i.button;
    return `<div class="pd-row"><div><span>Shares</span><b>${qty(p.qty)}</b></div><div><span>${p.market ? "About" : "Limit"}</span><b>${esc(p.limit)}</b></div>`
      + `<div><span>Stop${b.stop_type === "autobe" ? " A-B/E" : ""}</span><b class="r">${p.has_stop ? esc(p.stop) : "NONE"}</b></div>`
      + (p.qty1 ? `<div><span>T1 ${b.target1_r}R · ${qty(p.qty1)}</span><b class="g">${esc(p.target1)}</b></div><div><span>T2 ${b.target_r}R · ${qty(p.qty - p.qty1)}</span><b class="g">${esc(p.target)}</b></div>`
        : `<div><span>Target${p.has_target ? " " + b.target_r + "R" : ""}</span><b class="g">${p.has_target ? esc(p.target) : "-"}</b></div>`)
      + `<div><span>Risk${p.market && p.has_stop ? " est." : ""}</span><b>${p.has_stop ? money(p.planned_risk, false) : "undefined"}</b></div></div>`;
  }
  function paintPreview() {
    const box = $("pad-prev"), i = P.unknown || P.pending;
    box.classList.toggle("show", !!i);
    if (!i) { if (box.innerHTML) box.innerHTML = ""; box.dataset.k = ""; return; }
    const nostop = !i.plan.has_stop;
    box.classList.toggle("danger", !!P.unknown || nostop);
    const k = `${P.unknown ? "u" : "p"}:${i.ticketId}:${P.busy}:${HEALTH}`;
    if (box.dataset.k === k) return;                    // keep the drawer's buttons in place (a redraw eats a click)
    box.dataset.k = k;
    const warn = (i.plan.warnings || []).map(w => `<div class="pd-warn">${esc(w)}</div>`).join("");
    const key = i.button.key ? keyName(i.button.key) : "";
    box.innerHTML = P.unknown
      ? `<div class="pd-danger">No answer for this order. It MAY have been sent: check thinkorswim.</div><h3>${headLine(i)}</h3>${rowLine(i)}
         <div class="pd-send"><button type="button" class="btn sm" id="pad-retry" ${P.busy ? "disabled" : ""}>Ask again (same order, cannot send twice)</button>
         <button type="button" class="btn sm ghost" id="pad-drop">I checked: dismiss</button></div>`
      : `<h3>${headLine(i)}</h3>${rowLine(i)}${warn}
         ${nostop ? `<div class="pd-danger">NO STOP on this order. Its risk is not defined. Only a click on the red button sends it.</div>` : ""}
         <div class="pd-send"><button type="button" class="btn go ${nostop ? "nostop" : "buy"}" id="pad-send" ${P.busy || HEALTH !== "live" ? "disabled" : ""}>${nostop ? "Send WITHOUT a stop" : `Send${key ? ` (${esc(key)} again)` : ""}`}</button>
         <button type="button" class="btn sm ghost" id="pad-drop">Esc</button><span id="pad-cd"></span></div>
         <div class="pd-bar"><i id="pad-bar"></i></div>`;
    countdown();
  }
  function countdown() {
    const i = P.pending, cd = $("pad-cd"), bar = $("pad-bar");
    if (!i || !cd) return;
    const left = Math.max(0, i.expires - Date.now());
    cd.textContent = Math.ceil(left / 1000) + " s"; if (bar) bar.style.width = (100 * left / PREVIEW_MS) + "%";
  }
  function dropPending(why) {
    clearTimeout(P.expTimer); clearInterval(P.cdTimer);
    if (P.pending) { P.pending = null; if (why) say(why, "warn"); }
    P.seq++;
  }

  // ---- an entry press -----------------------------------------------------------------------------------
  async function press(id) {
    if (P.edit || P.busy || P.unknown) return;
    if (HEALTH !== "live") { say("Waiting for live data.", "warn"); return; }
    if (!lastState?.trading?.armed) { say("Entries are not armed: click the arm switch at the top.", "warn"); return; }
    const sym = symVal(), stop = stopVal();
    if (!sym) { say("Type a symbol first.", "warn"); return; }
    // A second press right after a send is a double press, not a second order (the server checks this too).
    if (P.lastSent && P.lastSent.id === id && P.lastSent.sym === sym && Date.now() - P.lastSent.at < 2500) {
      say("Ignored: the same button was pressed again within 2.5 s of a send.", "warn"); return;
    }
    dropPending();
    const seq = P.seq, rev = P.rev;
    P.busy = true; say("Reading the plan..."); paint();
    let r;
    try { r = await post("/api/pad/plan", {button_id: id, rev, symbol: sym, stop}); }
    catch (e) { P.busy = false; say("Lost contact with Edge Trader. Nothing was sent.", "bad"); paint(); return; }
    P.busy = false;
    if (seq !== P.seq || sym !== symVal() || stop !== stopVal() || rev !== P.rev) { say("The pad changed while the plan was read. Nothing was sent: press again.", "warn"); paint(); return; }
    if (!r.ok || !r.plan?.ok) {
      say(((r.errors || [])[0] || "No plan.") + " Nothing was sent.", "bad");
      if (/layout changed/.test((r.errors || [])[0] || "")) loadLayout();
      paint(); return;
    }
    // The stop the button promises must be in the plan; only a no-stop button may come without one.
    if (!r.plan.has_stop !== (r.button.stop_mode === "none")) { say("The plan's stop does not match this button. Nothing was sent.", "bad"); paint(); return; }
    const intent = {id, sym, stop, rev, req: r.req, plan: r.plan, button: r.button, ticketId: crypto.randomUUID(), at: Date.now(), expires: Date.now() + PREVIEW_MS};
    // One-click sends at once, except a button without a stop: that one always waits for its red button.
    if (P.oneClick && r.plan.has_stop) { await send(intent); return; }
    P.pending = intent; say(r.plan.has_stop ? "" : "No stop on this button: read the order, then click the red button.", r.plan.has_stop ? "" : "warn");
    P.expTimer = setTimeout(() => { if (P.pending === intent) { dropPending("The preview expired. Nothing was sent."); paint(); } }, PREVIEW_MS + 100);
    P.cdTimer = setInterval(countdown, 200);
    paint();
  }
  function submitBody(i) {
    const p = i.plan, q = i.req;
    return {ticket_id: i.ticketId, symbol: p.symbol, side: p.side, stop: p.has_stop ? p.stop : "", risk: p.risk, r: p.r_multiple, entry: p.entry,
            target_price: null, t1_price: null, size_mode: p.size_mode, qty: p.size_mode === "qty" ? p.qty : null, targets: q.targets,
            limit_price: null, entry_offset: p.entry_offset || 0, confirm_no_stop: !p.has_stop,
            expected_limit: p.limit, expected_qty: p.qty, expected_target: p.has_target ? p.target : null,
            split: p.qty1 ? p.split : 0, t1_r: p.qty1 ? p.t1_r : 0, expected_qty1: p.qty1 || 0, expected_target1: p.qty1 ? p.target1 : null,
            stop_type: q.stop_type,
            trail_unit: "R", trail_value: 1, trail_basis: "MARK", expected_trail_offset: null, expected_trail_start: null,
            pad: {rev: i.rev, button_id: i.id, stop_box: i.stop}};
  }
  async function send(i, again = false) {
    if (P.busy) return;
    if (HEALTH !== "live") { say("Waiting for live data. Nothing was sent.", "warn"); return; }
    if (!again) {
      // The order on screen must still be what the pad says: same symbol, stop and layout, and not expired.
      if (Date.now() > i.expires) { dropPending("The preview expired. Nothing was sent."); paint(); return; }
      if (i.sym !== symVal() || i.stop !== stopVal() || i.rev !== P.rev) { dropPending("The pad changed. Nothing was sent: press again."); paint(); return; }
    }
    clearTimeout(P.expTimer); clearInterval(P.cdTimer);
    P.pending = null; P.busy = true; say("Sending to Schwab..."); paint();
    let r;
    try { r = await post("/api/ticket/submit", submitBody(i)); }
    catch (e) {
      P.busy = false; P.unknown = i; P.lastSent = {id: i.id, sym: i.sym, at: Date.now()};
      say("No answer from Edge Trader. The order MAY have been sent: check thinkorswim.", "bad"); paint(); return;
    }
    P.busy = false;
    // Asked again and the answer is a refusal that says nothing about the first try (not this ticket's
    // recorded result): the outcome is still not known.
    P.unknown = r.status === "UNKNOWN" || r.status === "SENDING" || (again && !r.ok && !r.duplicate && !r.status) ? i : null;
    const p = i.plan;
    if (P.unknown) { P.lastSent = {id: i.id, sym: i.sym, at: Date.now()}; say((r.error || "Schwab did not confirm this order.") + " It MAY be working: check thinkorswim.", "bad"); paint(); tick(); return; }
    if (r.ok) {
      P.lastSent = {id: i.id, sym: i.sym, at: Date.now()};
      if (i.sym === symVal()) P.want = i.sym;           // the trade just entered here becomes the picked one
      say(`${r.duplicate ? "Already sent" : "Sent"}: ${p.side === "LONG" ? "buy" : "short"} ${qty(p.qty)} ${p.symbol} at ${p.market ? "market" : p.limit}, ${p.has_stop ? "stop " + p.stop : "NO STOP"}. ${r.message || ""}`, "ok");
    } else {
      say(r.error || r.message || "Not sent.", "bad");
      if (/layout changed/.test(r.error || "")) loadLayout();
    }
    paint(); tick();
  }
  // One way in for a click and for a key. The same entry button again while its preview waits = Send
  // (not within 0.4 s: the second half of a double click must not send), except a no-stop preview.
  function activate(b) {
    if (b.kind !== "entry") return;
    const i = P.pending;
    if (i && i.id === b.id) {
      if (!i.plan.has_stop) { say("No stop on this order: only a click on the red button sends it.", "warn"); return; }
      if (Date.now() - i.at < MIN_AGE_MS) return;
      send(i); return;
    }
    press(b.id);
  }

  // The page writes the answer of a Cancel entry into the ticket's message line, which this window
  // does not show: repeat it in the pad's footer.
  if ($("t-msg")) new MutationObserver(() => {
    const m = $("t-msg"), t = m.textContent.trim();
    if (t) say(t, m.classList.contains("bad") ? "bad" : m.classList.contains("warn") ? "warn" : "ok");
  }).observe($("t-msg"), {childList: true, characterData: true, subtree: true});

  // ---- inputs: every edit drops a waiting preview ----------------------------------------------------------
  function lookup(sym, seq) {
    return post("/api/ticket/lookup", {symbol: sym}).then(q => {
      if (seq !== P.lookSeq || sym !== symVal()) return;
      // quote_age_s: the answer came from the poller's own quote read, that many seconds old.
      P.quote = {sym, found: q.found !== false, bid: q.bid, ask: q.ask, last: q.last, at: Date.now() - (q.quote_age_s || 0) * 1000};
      paintQuote();
    }).catch(() => {});
  }
  function symChanged() {
    $("pad-stop").value = "";                           // a stop belongs to the symbol it was typed for
    dropPending(P.pending ? "Symbol changed: the preview was dropped." : ""); P.quote = null; paint();
    clearTimeout(P.lookTimer);
    const seq = ++P.lookSeq, sym = symVal();
    if (sym) P.lookTimer = setTimeout(() => lookup(sym, seq), 400);
  }
  $("pad-sym").addEventListener("input", () => {
    P.boxOff = true; P.want = null; symChanged();      // typing: no trade is picked until the symbol is complete
    // Also for a symbol the Chart window's link typed in here (Simon, 2026-11-26): a held symbol sent
    // from the chart picks its trade, like one typed in this box.
    clearTimeout(P.pickTimer); P.pickTimer = setTimeout(commitSym, 400);
  });
  $("pad-sym").addEventListener("change", commitSym);  // Enter or leaving the box: at once
  $("pad-stop").addEventListener("input", () => { dropPending(P.pending ? "Stop changed: the preview was dropped." : ""); paint(); });
  // The quote of a symbol with no open position: re-read every 5 s while this window has the focus, or
  // while a touch view is on (a tablet used as a button panel rarely has the keyboard). A held symbol
  // uses the poller's own quote. A symbol looked up again and again rides the poller's one batched
  // quote read, so this is no request of its own to Schwab.
  setInterval(() => {
    const sym = symVal();
    if (!sym || P.edit || document.hidden || !(document.hasFocus() || document.body.classList.contains("pad-deck"))) { paintQuote(); paintEst(); return; }
    const p = posOf(sym);
    if (p && p.quote && p.quote.bid != null) return;
    if (P.quote && P.quote.sym === sym && P.quote.found === false) return;
    lookup(sym, ++P.lookSeq);
  }, QUOTE_MS);
  // Losing focus drops a waiting preview AND a plan still being read (one-click must not send after
  // the user has moved to another window).
  window.addEventListener("blur", () => { P.held.clear(); dropPending(P.pending ? "The window lost focus: the preview was dropped." : ""); paint(); });
  window.addEventListener("focus", () => { P.focusAt = Date.now(); paintKeys(); });
  document.addEventListener("focusin", paintKeys); document.addEventListener("focusout", () => setTimeout(paintKeys, 0));
  // Deck theme: a class on the body, remembered in this browser. Looks only.
  // The button steps through off, Deck M, L, S (the smallest width of a key, in px) and Matrix (a fixed
  // layout: body.pad-matrix on top of the Deck's key style).
  const DECK = [["", 0, "List"], ["m", 148, "Deck M"], ["l", 188, "Deck L"], ["s", 112, "Deck S"], ["x", 148, "Matrix"]];
  const setDeck = n => {
    const [id, size, label] = DECK[n], b = $("pad-theme");
    document.body.classList.toggle("pad-deck", !!size); document.body.style.setProperty("--dk", (size || 148) + "px");
    document.body.classList.toggle("pad-matrix", id === "x");
    b.classList.toggle("on", !!size);
    b.textContent = `Layout: ${label} ▸`;
    b.title = `Change layout (now ${label}). Next: ${DECK[(n + 1) % DECK.length][2]}`;
    P.html = {}; paint();                              // the entry grid is drawn differently in the Matrix view
  };
  let deckN = 0; try { const v = localStorage.getItem("padTheme"); deckN = Math.max(0, DECK.findIndex(d => d[0] === (v === "deck" ? "m" : v))); } catch (e) {}
  setDeck(deckN);
  $("pad-theme").addEventListener("click", () => {
    deckN = (deckN + 1) % DECK.length; setDeck(deckN);
    try { localStorage.setItem("padTheme", DECK[deckN][0]); } catch (e) {}
  });
  $("pad-one").addEventListener("click", () => {
    if (!P.oneClick && !confirm("Switch on one-click sending?\n\nA press on an entry button, by mouse or by its key, will then send a REAL order at once, with no preview and no second press, whenever entries are armed.\n\nButtons without a stop still ask first. One-click switches off again when this window closes.")) return;
    P.oneClick = !P.oneClick; dropPending(); say(P.oneClick ? "One-click is ON: an entry button or its key sends at once." : "One-click is off.", P.oneClick ? "warn" : ""); paint();
  });
  sec.addEventListener("click", e => {
    const gear = e.target.closest("[data-padedit]");
    if (gear) { openEditor(gear.dataset.padedit); return; }
    const pick = e.target.closest("[data-padpick]");
    if (pick) {
      const sym = pick.dataset.padpick, p = posOf(sym);
      clearTimeout(P.pickTimer); P.want = null; P.boxOff = false;
      select(sym);                                      // the page's own pick (what pickStrict checks)
      if (p && p.asset_type === "EQUITY" && symVal() !== sym) { $("pad-sym").value = sym; symChanged(); }
      else { dropPending(P.pending ? "Trade changed: the preview was dropped." : ""); paint(); }
      return;
    }
    const go = e.target.closest("[data-padgo]");
    // The second click of a double click (detail 2+) is never a second press, however slow it is.
    if (go && e.detail > 1) return;
    if (go && !go.disabled) { const b = P.layout.buttons.find(x => x.id === go.dataset.padgo); if (b) activate(b); return; }
    if (e.target.closest("#pad-send") && P.pending) { if (e.detail > 1) return; send(P.pending); return; }
    if (e.target.closest("#pad-retry") && P.unknown) { send(P.unknown, true); return; }
    if (e.target.closest("#pad-drop")) {
      if (P.unknown) { P.unknown = null; say("Dismissed. If the order is working in thinkorswim, manage it there or in the main window."); }
      else dropPending("");
      paint();
    }
  });

  // ---- keys ---------------------------------------------------------------------------------------------
  // Enter / Space never press a pad button or Send (they would also answer a focused button by accident).
  for (const ev of ["keydown", "keyup"]) document.addEventListener(ev, e => {
    if ((e.key === "Enter" || e.key === " " || e.code === "Space") && e.target.closest?.("button.padx, #pad-send, #pad-retry, .pd-p")) e.preventDefault();
  }, true);
  document.addEventListener("keyup", e => { P.held.delete(e.code); });
  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.isComposing) return;
    if (["Shift", "Control", "Alt", "Meta"].includes(e.key)) return;
    const k = combo(e);
    if (P.edit) { if (P.capture && !typing()) captureKey(e, k); return; }
    const inBox = typing();
    if (e.key === "Escape") {
      if (inBox) document.activeElement.blur();
      else if (P.pending) { dropPending("Cancelled. Nothing was sent."); paint(); }
      return;
    }
    if (inBox) { if (e.key === "Enter" && document.activeElement.closest("#pad-sym, #pad-stop")) { e.preventDefault(); document.activeElement.blur(); } return; }
    const b = (P.layout?.buttons || []).find(x => x.key && x.key === k && !x.hidden);
    if (!b) {
      if (e.ctrlKey || e.altKey || e.metaKey) return;   // Ctrl+C and the like: not a pad key, leave the preview alone
      // Any other key cancels a waiting preview (never a no-stop one's danger: it only drops it too).
      if (P.pending && e.key.length === 1) { dropPending("Another key: the preview was dropped. Nothing was sent."); paint(); }
      return;
    }
    e.preventDefault();
    if (e.repeat || P.held.has(e.code)) return;         // a held key acts once; it must be released first
    P.held.add(e.code);
    if (!document.hasFocus()) return;
    if (Date.now() - P.focusAt < FOCUS_MS) { say("Key ignored: the window had just been clicked into.", "warn"); return; }
    if (P.unknown) { say("Key ignored: an order needs your check first.", "warn"); return; }
    if (b.kind === "entry") {
      if (P.pending && P.pending.id !== b.id) dropPending();
      activate(b); return;
    }
    if (P.pending) { dropPending("Another key: the preview was dropped. Nothing was sent."); paint(); }
    // A position key clicks the tile itself, so it takes the page's own path (pick check, confirms).
    const tile = [...$("pad-gp").querySelectorAll("button.cx")].find(x => x.dataset.key?.startsWith(`pad-${b.id}:`));
    if (!tile) { say(`${b.label}: click a trade above first.`, "warn"); return; }
    if (tile.disabled) { say(`${b.label} is not available right now.`, "warn"); return; }
    tile.click();
  });

  // ---- Add (an entry on the picked trade): two presses, like the entry buttons ----------------------------
  // The first press (click or key) names the add in the footer; the same tile again within 6 s (not within
  // 0.4 s: a double click) lets the click through to the page's own Add path. One-click sends at once. After
  // a send the same tile is held 2.5 s. Runs in the capture phase, before the page's button handler.
  $("pad-gp").addEventListener("click", e => {
    const t = e.target.closest("button.cx[data-act='add']"); if (!t || t.disabled) return;
    const k = t.dataset.key, now = Date.now(), stop = () => { e.stopImmediatePropagation(); e.preventDefault(); };
    if (P.addSent && P.addSent.k === k && now - P.addSent.at < 2500) { stop(); say("Ignored: this Add was sent less than 2.5 s ago.", "warn"); return; }
    const armed = P.addArm && P.addArm.k === k && now < P.addArm.until;
    if (P.oneClick || (armed && now - P.addArm.at >= MIN_AGE_MS)) { P.addArm = null; P.addSent = {k, at: now}; return; }
    stop();
    if (armed) return;                                          // a double click is one press
    P.addArm = {k, at: now, until: now + PREVIEW_MS};
    const mode = PRICE[t.dataset.mode] || t.dataset.mode;
    say(`Add ${t.dataset.shares} ${t.dataset.symbol} at ${mode}, keep ${t.dataset.stopmode === "risk" ? "$ risk" : "stop"}: press it again within 6 s to send. Schwab drops the stop until the add fills.`, "warn");
  }, true);

  // ---- the editor: each button is one sentence of tokens ----------------------------------------------------
  const NEW = {entry: () => ({id: newId(), label: "Buy $100", color: "green", kind: "entry", key: "", side: "LONG", size_mode: "risk", size: 100, price: "mid",
                             offset: 0, stop_mode: "box", stop_cents: 0.2, stop_type: "fixed", target_r: 2}),
               position: () => ({id: newId(), label: "Partial 50%", color: "blue", kind: "position", key: "", action: "partial", part: "pct", pct: 50, price: "mid", offset: 0, r: 2})};
  function newId() { let id; do { id = "b" + Math.random().toString(36).slice(2, 8); } while ((P.draft?.buttons || []).some(b => b.id === id)); return id; }
  const tok = (b, f, text, cls = "") => `<button type="button" class="pd-tok ${cls}${P.tok && P.tok.id === b.id && P.tok.f === f ? " on" : ""}" data-tok="${f}">${esc(text)}</button>`;
  const w = t => `<span class="pd-w">${t}</span>`;
  function sentence(b) {
    if (b.kind === "entry") {
      const ns = b.stop_mode === "none";
      return tok(b, "side", b.side === "LONG" ? "Buy" : "Short") + tok(b, "size", b.size_mode === "risk" ? `risk $${b.size}` : `${b.size} shares`) + w("at")
        + tok(b, "price", priceTxt(b)) + w("stop") + tok(b, "stop", ns ? "NO STOP" : b.stop_mode === "box" ? "pad box" : cents(b.stop_cents), ns ? "red" : "")
        + (ns ? "" : tok(b, "stype", b.stop_type === "autobe" ? "Auto B/E 1R" : "Fixed") + w("target") + tok(b, "target", b.target_r ? b.target_r + "R" : "none")
          + (b.target_r ? w("first") + tok(b, "t1", b.target1_r ? `${b.target1_r}R for half` : "none") : ""))
        + w("key") + tok(b, "key", keyName(b.key), "k");
    }
    const a = b.action;
    return tok(b, "action", {partial: `Partial ${b.part === "shares" ? partTxt(b) : b.pct + "%"}`, be: "Stop to B/E", target: `Target ${b.r}R`, trail: `Trail ${b.r}R`, cancel: "Cancel orders", close: "Close", add: `Add ${b.shares} shares`}[a])
      + (a === "partial" ? (b.part === "shares" ? "" : tok(b, "of", b.of === "original" ? "of the original" : "of what is left")) + w("on the picked trade at") + tok(b, "price", priceTxt(b))
         : a === "add" ? w("to the picked trade at") + tok(b, "price", INSIDE.includes(b.price) ? "Bid+ long / Ask- short" : priceTxt(b)) + w("keep") + tok(b, "keep", b.keep === "risk" ? "$ risk" : "stop")
         : w("on the picked trade")) + w("key") + tok(b, "key", keyName(b.key), "k");
  }
  const opt = (f, v, text, cur, cls = "") => `<button type="button" class="${cls}${String(v) === String(cur) ? " sel" : ""}" data-set="${f}" data-v="${esc(v)}">${esc(text)}</button>`;
  const numIn = (f, cur, ph = "") => `<input class="in" data-num="${f}" inputmode="decimal" placeholder="${ph}" value="${esc(cur ?? "")}">`;
  function menu(b, f) {
    const prices = ["mid", "market", "bid", "ask", "bidplus", "askminus"].map(v => opt("price", v, PRICE[v], b.price)).join("");
    const priceHelp = `${b.price === "ask" || b.price === "bid" ? `<span class="pd-w">offset $</span>${numIn("offset", b.offset || "", "0.05")}` : ""}<em>Bid+ and Ask- step a quarter of the spread inside the quote (never past the mid). An offset on Ask or Bid is in dollars, like 0.05 or -0.02.</em>`;
    if (f === "side") return opt("side", "LONG", "Buy", b.side) + opt("side", "SHORT", "Short", b.side);
    if (f === "size") return opt("size_mode", "risk", "Risk $", b.size_mode) + opt("size_mode", "qty", "Shares", b.size_mode) + numIn("size", b.size)
      + `<em>Risk $ sizes the shares from the stop. Shares is a fixed share count.</em>`;
    if (f === "price") return prices + priceHelp;
    if (f === "stop") return opt("stop_mode", "box", "Pad stop box", b.stop_mode) + opt("stop_mode", "cents", "Distance $", b.stop_mode)
      + opt("stop_mode", "none", "NO STOP", b.stop_mode, "red") + (b.stop_mode === "cents" ? numIn("stop_cents", b.stop_cents, "0.25") : "")
      + `<em>${b.stop_mode === "none" ? "No stop: shares only, no target, and the pad shows the order and waits for a click on its red button every time, also in One-click mode and for a key."
          : b.stop_mode === "cents" ? "A fixed distance in dollars from the entry price (0.25 = 25 cents)." : "The price typed in the pad's Stop box when you press the button."}</em>`;
    if (f === "stype") return opt("stop_type", "fixed", "Fixed", b.stop_type) + opt("stop_type", "autobe", "Auto B/E 1R", b.stop_type)
      + `<em>Auto B/E moves the stop to break-even once, when the trade reaches +1R, while Edge Trader runs.</em>`;
    if (f === "target") return opt("target_r", 0, "none", b.target_r ? "x" : 0) + `<span class="pd-w">or R</span>` + numIn("target_r", b.target_r || "", "2");
    if (f === "t1") return opt("target1_r", 0, "one target", b.target1_r ? "x" : 0) + `<span class="pd-w">or first target R</span>` + numIn("target1_r", b.target1_r || "", "1")
      + `<em>Two targets: half the shares exit at the first target, the rest at the second (an odd share count puts the extra share on the second). The first must be below the second.</em>`;
    if (f === "keep") return opt("keep", "stop", "Keep stop", b.keep) + opt("keep", "risk", "Keep $ risk", b.keep)
      + `<em>Keep stop: the stop stays where it is (more $ at risk). Keep $ risk: the stop moves toward the price so the $ at risk stays the same. Schwab drops the stop while the add is working.</em>`;
    if (f === "action") return ["partial", "add", "be", "target", "trail", "cancel", "close"].map(v => opt("action", v, {partial: "Partial", add: "Add shares", be: "Stop to B/E", target: "Target", trail: "Trail", cancel: "Cancel orders", close: "Close"}[v], b.action)).join("")
      + (b.action === "add" ? numIn("shares", b.shares) + `<em>An entry: needs entries armed. A limit rests 3 s, then the rest goes at market. Bid+ or Ask- follows the trade: Bid+ adding to a long, Ask- adding to a short.</em>` : "")
      + (b.action === "partial" ? opt("part", "pct", "%", b.part || "pct") + opt("part", "shares", "Shares", b.part || "pct")
          + (b.part === "shares" ? numIn("shares", b.shares) : numIn("pct", b.pct))
          + `<em>${b.part === "shares" ? "A fixed share count. If it is the whole position or more, nothing is sent: use Close." : "A percent of the picked trade, 1 to 99."}</em>` : b.action === "target" || b.action === "trail" ? `<span class="pd-w">R</span>` + numIn("r", b.r) : "");
    if (f === "of") return opt("of", "left", "What is left", b.of || "left") + opt("of", "original", "The original", b.of || "left")
      + `<em>The original is the largest size held in the trade. When that percent is exactly what is left, the button says "closes" and closes the trade; when it is more, the button is off.</em>`;
    if (f === "key") return `<em><b>${P.capture === b.id ? "Press the key now" : "Key: " + esc(keyName(b.key))}</b>. Letters, digits and F1 to F10 (not F5), alone or with Shift, Ctrl or Alt (Shift may join Ctrl or Alt; never Ctrl with Alt). Fn cannot be read. Backspace clears, Esc cancels. A key another button uses moves here. Enter and Space cannot be used.</em>`;
    return "";
  }
  function paintEditor() {
    const ed = $("pad-ed");
    ed.classList.toggle("show", P.edit);
    if (!P.edit) { ed.innerHTML = ""; return; }
    const ent = P.edit === "entry";
    const cards = P.draft.buttons.filter(b => b.kind === P.edit).map(b => `<div class="pd-sent${P.tok && P.tok.id === b.id ? " open" : ""}${b.hidden ? " hid" : ""}" data-card="${esc(b.id)}">
        <div class="top"><span class="grip" draggable="true" title="Drag to reorder">⠿</span><input class="in" data-label="1" maxlength="24" value="${esc(b.label)}" title="The name on the button">
          <select data-color="1" title="Colour">${COLORS.map(c => `<option${c === b.color ? " selected" : ""}>${c}</option>`).join("")}</select>
          <label class="pd-show" title="Off: the button stays in the layout but is not on the pad, and its key does nothing"><input type="checkbox" data-show="1"${b.hidden ? "" : " checked"}>Show</label>
          <span class="pd-sp"></span><button type="button" class="btn sm ghost" data-ed="copy" title="A copy of this button, without its key, to change into a similar one">Copy</button><button type="button" class="btn sm ghost" data-ed="del">Delete</button></div>
        ${sentence(b)}${P.tok && P.tok.id === b.id ? `<div class="pd-menu">${menu(b, P.tok.f)}</div>` : ""}</div>`).join("");
    // Matrix view: the names at the left of its rows (five shown entry buttons a row, in the order above).
    const rowsHtml = !ent ? "" : `<div class="pd-rows"><div class="pd-tools"><b>Matrix view rows</b><span class="pd-w">five shown buttons a row, in the order above. Leave a box empty to name the row from its buttons; a button's name is drawn without the row's title.</span></div>`
      + (chunks(P.draft.buttons.filter(b => b.kind === "entry" && !b.hidden)).map((row, i) => {
          const set = (P.draft.rows || [])[i] || {}, auto = rowAuto(row);
          return `<div class="pd-tools"><span class="pd-w">Row ${i + 1}</span><input class="in" data-row="${i}" data-rf="title" maxlength="16" style="width:130px" placeholder="${esc(auto.title || "title")}" value="${esc(set.title || "")}" title="The row's title">`
            + `<input class="in" data-row="${i}" data-rf="sub" maxlength="28" style="width:220px" placeholder="${esc(auto.sub)}" value="${esc(set.sub || "")}" title="The row's subtitle">`
            + `<span class="pd-w">${esc(row[0].label)}${row.length > 1 ? " to " + esc(row[row.length - 1].label) : ""}</span></div>`;
        }).join("") || `<div class="empty">No entry buttons shown.</div>`) + `</div>`;
    ed.innerHTML = `<div class="pd-tools"><b>${ent ? "New entries" : "Manage positions"}: each button is one sentence, click a word to change it. Copy makes a similar one.</b></div>
      ${cards || `<div class="empty">No buttons yet.</div>`}${rowsHtml}
      <div class="pd-tools"><button type="button" class="btn sm" data-ed="${ent ? "adde" : "addp"}">+ ${ent ? "Entry" : "Position"} button</button>
        <label>Columns</label><select data-cols="1">${[2, 3, 4, 5, 6].map(n => `<option${n === P.draft.cols ? " selected" : ""}>${n}</option>`).join("")}</select></div>
      <div class="pd-tools"><button type="button" class="btn sm buy" data-ed="save">Save layout</button><button type="button" class="btn sm ghost" data-ed="cancel">Cancel</button>
        <span class="pd-sp"></span><label>Whole pad:</label><button type="button" class="btn sm ghost" data-ed="export">Export</button><button type="button" class="btn sm ghost" data-ed="import">Import from the box</button>
        <button type="button" class="btn sm ghost" data-ed="starter">Starter layout</button></div>
      <textarea id="pad-io" spellcheck="false" placeholder="Export puts the layout here to copy. To import, paste a layout here and press Import from the box.">${esc(P.io || "")}</textarea>`;
  }
  function openEditor(open) {
    dropPending("");
    P.edit = open; P.tok = null; P.capture = null; P.io = "";
    P.draft = open ? JSON.parse(JSON.stringify({version: 1, cols: P.layout.cols, buttons: P.layout.buttons, rows: P.layout.rows || []})) : null;
    P.html = {}; say(""); paint(); paintEditor();
  }
  const cardOf = el => P.draft.buttons.find(x => x.id === el.closest("[data-card]")?.dataset.card);
  // One change to a button, keeping it a button the server accepts and its label in step when the
  // label was still the automatic one.
  function setField(b, f, v) {
    const auto = b.label === autoLabel(b), was = b[f];
    b[f] = v;
    if (b.kind === "entry") {
      if (f === "stop_mode" && v === "none") { b.stop_type = "none"; b.target_r = 0; b.target1_r = 0; if (b.size_mode !== "qty") { b.size_mode = "qty"; b.size = 100; } }
      if (f === "stop_mode" && v !== "none" && b.stop_type === "none") b.stop_type = "fixed";
      if (f === "stop_mode" && v === "cents" && !(b.stop_cents > 0)) b.stop_cents = 0.25;
      if (f === "size_mode" && v === "risk" && b.stop_mode === "none") { b.stop_mode = "box"; b.stop_type = "fixed"; }
      if (f === "size_mode" && was !== v) b.size = 100;
      if (f === "target1_r" && !Number.isFinite(v)) { b.target1_r = 0; v = 0; }
      if (f === "target_r" && !(b.target1_r < v)) b.target1_r = 0;
      if (f === "target1_r" && v && !(v < b.target_r)) { b.target1_r = 0; say("The first target must be below the second.", "warn"); }
      if (f === "side" && ["green", "red"].includes(b.color)) b.color = b.side === "LONG" ? "green" : "red";
    } else if (f === "action") {
      if (v === "partial") { b.part = b.part || "pct"; b.pct = b.pct || 50; b.price = b.price || "mid"; b.offset = b.offset || 0; }
      if (v === "target" || v === "trail") b.r = b.r || (v === "trail" ? 1 : 2);
      if (v === "add") { b.shares = b.shares || 100; b.price = b.price || "mid"; b.offset = b.offset || 0; b.keep = b.keep || "stop"; }
      b.color = v === "close" ? "red" : v === "be" ? "amber" : v === "partial" ? "blue" : v === "add" ? "green" : "gray";
    }
    if (f === "part") { if (v === "shares") b.shares = b.shares || 100; else b.pct = b.pct || 50; }
    if (f === "price" && v !== "ask" && v !== "bid") b.offset = 0;
    if (auto) b.label = autoLabel(b).slice(0, 24);
  }
  function captureKey(e, k) {
    const b = P.draft.buttons.find(x => x.id === P.capture);
    e.preventDefault();
    if (!b || e.key === "Escape") { P.capture = null; paintEditor(); return; }
    if (e.key === "Backspace" || e.key === "Delete") b.key = "";
    else if (!KEY_OK.test(k)) { say(KEY_TAKEN.test(k) ? keyName(k) + " is not available: Windows or the window uses it (copy, paste, find, close, reload...). Press another key."
      : /Ctrl\+Alt\+|Meta\+/.test(k) ? "That is not available: Ctrl with Alt (the AltGr key sends it) and the Windows key cannot be used. Press another key." : "That key cannot be a shortcut: use a letter, a digit or F1 to F10 (not F5).", "warn"); return; }
    else { for (const o of P.draft.buttons) if (o.key === k) o.key = ""; b.key = k; }
    P.capture = null; P.tok = null; say(""); paintEditor();
  }
  $("pad-ed").addEventListener("change", e => {
    const el = e.target;
    if (el.id === "pad-io") return;
    if (el.dataset.cols) { P.draft.cols = parseInt(el.value); return; }
    if (el.dataset.row) {
      const rows = P.draft.rows || (P.draft.rows = []), i = parseInt(el.dataset.row);
      while (rows.length <= i) rows.push({title: "", sub: ""});
      rows[i][el.dataset.rf === "sub" ? "sub" : "title"] = el.value.trim();
      return;
    }
    const b = cardOf(el); if (!b) return;
    if (el.dataset.label) { b.label = el.value; return; }
    if (el.dataset.color) { b.color = el.value; return; }
    if (el.dataset.show) { b.hidden = !el.checked; paintEditor(); return; }
    if (el.dataset.num) { setField(b, el.dataset.num, el.value.trim() === "" ? 0 : Number(el.value)); paintEditor(); }
  });
  $("pad-ed").addEventListener("input", e => { if (e.target.id === "pad-io") P.io = e.target.value; });
  let dragId = null;
  $("pad-ed").addEventListener("dragstart", e => { dragId = e.target.closest(".grip") ? e.target.closest("[data-card]")?.dataset.card : null; if (!dragId) e.preventDefault(); });
  $("pad-ed").addEventListener("dragover", e => { if (dragId && e.target.closest("[data-card]")) e.preventDefault(); });
  $("pad-ed").addEventListener("drop", e => {
    const to = e.target.closest("[data-card]")?.dataset.card;
    if (!dragId || !to || to === dragId) { dragId = null; return; }
    e.preventDefault();
    const bs = P.draft.buttons, from = bs.findIndex(x => x.id === dragId), at = bs.findIndex(x => x.id === to);
    bs.splice(at, 0, bs.splice(from, 1)[0]);
    dragId = null; paintEditor();
  });
  $("pad-ed").addEventListener("click", async e => {
    const t = e.target.closest("[data-tok]");
    if (t) {
      const b = cardOf(t), f = t.dataset.tok, same = P.tok && P.tok.id === b.id && P.tok.f === f;
      P.tok = same ? null : {id: b.id, f}; P.capture = !same && f === "key" ? b.id : null;
      paintEditor(); return;
    }
    const s = e.target.closest("[data-set]");
    if (s) {
      const b = cardOf(s), f = s.dataset.set, raw = s.dataset.v;
      setField(b, f, f === "target_r" || f === "target1_r" ? Number(raw) : raw); paintEditor(); return;
    }
    const a = e.target.closest("[data-ed]")?.dataset.ed; if (!a) return;
    if (a === "adde" || a === "addp") { const b = NEW[a === "adde" ? "entry" : "position"](); P.draft.buttons.push(b); P.tok = null; }
    else if (a === "copy") {
      // A copy sits right under its original. Keys are unique, so the copy has none; a name typed by
      // hand gets "copy" so the two can be told apart (an automatic name follows the sentence anyway).
      const b = cardOf(e.target), c = JSON.parse(JSON.stringify(b));
      c.id = newId(); c.key = "";
      if (b.label !== autoLabel(b)) c.label = (b.label.slice(0, 19) + " copy");
      P.draft.buttons.splice(P.draft.buttons.indexOf(b) + 1, 0, c); P.tok = null;
    }
    else if (a === "del") { const b = cardOf(e.target); P.draft.buttons = P.draft.buttons.filter(x => x !== b); P.tok = null; }
    else if (a === "cancel") { openEditor(false); return; }
    else if (a === "export") { P.io = JSON.stringify({version: 1, cols: P.draft.cols, buttons: P.draft.buttons, rows: P.draft.rows || []}, null, 1); say("The layout is in the box: copy it.", "ok"); }
    else if (a === "import") {
      // The server checks the text first; only its cleaned answer is ever drawn (an imported layout is
      // someone else's text).
      let l;
      try { l = JSON.parse(P.io || ""); } catch (err) { say("That is not a pad layout (it must be the text an Export gives).", "bad"); return; }
      try {
        const r = await fetch("/api/pad/check", {method: "POST", headers: {"Content-Type": "application/json", "X-Companion": "1", "X-Edge-Account": window.EDGE_ACCT || ""}, body: JSON.stringify(l)});
        const j = await r.json();
        if (!r.ok) { say(`Not imported: ${j.detail || "the layout is not valid"}.`, "bad"); return; }
        P.draft = {version: 1, cols: j.cols, buttons: j.buttons, rows: j.rows || []}; P.tok = null;
        say("Imported into the editor. Read what every button and key does, then press Save layout.", "warn");
      } catch (err) { say("Not imported: Edge Trader not reachable.", "bad"); return; }
    }
    else if (a === "starter") {
      if (!confirm("Replace the buttons in the editor with the starter layout?")) return;
      try { const r = await fetch("/api/pad/starter", {cache: "no-store"}).then(x => x.json()); P.draft = {version: 1, cols: r.cols, buttons: r.buttons, rows: r.rows || []}; P.tok = null; } catch (err) { say("Could not read the starter layout.", "bad"); }
    }
    else if (a === "save") {
      try {
        const r = await fetch("/api/pad/layout", {method: "POST", headers: {"Content-Type": "application/json", "X-Companion": "1", "X-Edge-Account": window.EDGE_ACCT || ""}, body: JSON.stringify(P.draft)});
        const j = await r.json();
        if (!r.ok) { say(`Not saved: ${j.detail || "the layout is not valid"}.`, "bad"); return; }
        P.layout = j; P.rev = j.rev; openEditor(false); say("Layout saved.", "ok"); return;
      } catch (err) { say("Not saved: Edge Trader not reachable.", "bad"); return; }
    }
    paintEditor();
  });

  // ---- hook into the page's render ----------------------------------------------------------------------
  const base = render;
  render = function (st) {
    if (renderHeld()) return;
    base(st);
    const rev = st?.ui?.prefs_rev;
    if (P.layout && rev !== undefined && rev !== P.prefsRev && !P.edit) { P.prefsRev = rev; loadLayout(); }
    paint();
  };
  loadLayout();
})();
