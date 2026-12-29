# Edge Trader for Schwab

[![CI](https://github.com/simonro/edge-trader-for-schwab/actions/workflows/ci.yml/badge.svg)](https://github.com/simonro/edge-trader-for-schwab/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/simonro/edge-trader-for-schwab)](https://github.com/simonro/edge-trader-for-schwab/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Watch the walkthrough on YouTube](https://img.shields.io/badge/YouTube-Watch_the_walkthrough-FF0000?logo=youtube&logoColor=white)](https://youtu.be/41VQNmCN2r4)

A local day-trading dashboard and one-click order ticket for a Charles Schwab account, built on the
Schwab Trader API. It shows your open positions with live R, open and realized P&L and every working
order, and lets you enter a fully protected bracket (entry, stop and target, sized from the dollars you
want to risk) and manage it with one click: stop to break-even, move the stop, trail it, replace the
target, take partials, cancel or close. A chart of the selected trade, a quick entry pad with your own
buttons and keys, and position alerts sit beside it. It runs on your own computer, next to thinkorswim.

- **Your data stays on your computer.** No account with us, no cloud, no telemetry. The app talks to Schwab, and to nothing else you have not switched on.
- **Every order is your click.** No signals, no auto-trading. Two exceptions, both opt-in per trade: pick "Auto B/E 1R" on the ticket and the app moves that trade's stop to break-even once, when price reaches +1R; tick "Send when hit" on a spread's stop and the app sends that spread's close once, when the stop is reached.
- **Protection first.** Entries go in as one Schwab bracket, so the stop and target live at Schwab even if the app or your PC is off. Leaving out the stop is possible only when you size by quantity, and the ticket asks you to confirm it every time.
- **Honest numbers.** P&L comes from your own fills, and anything incomplete is labeled as such, never shown as complete.
- **Free and MIT licensed.** No paid tier.

**[Quick start](#quick-start)** · **[Your Schwab app](#your-schwab-app)** · **[Live quotes with Edge Scanner](#works-better-with-edge-scanner)** · **[Releases](https://github.com/simonro/edge-trader-for-schwab/releases)** · **[Privacy](#privacy-and-your-data)**

**What this is not:** not financial advice, not a signal service, not affiliated with or endorsed by
Charles Schwab. Every screenshot below is invented demo data, not anyone's real account.

![The dashboard: open trades on the left, the selected trade with its chart and its Stop, Target, Partial and Add cards in the middle, the New trade ticket on the right](docs/screenshot-dashboard.png)

[![Watch on YouTube: This Free Tool Is a Game Changer for thinkorswim Day Traders](docs/video-thumbnail.jpg)](https://youtu.be/41VQNmCN2r4)

**[Watch the walkthrough first](https://youtu.be/41VQNmCN2r4)** on the Tape to Edge YouTube channel: a full tour on a live account, from sizing the shares from your risk and sending the bracket to partials that rebuild your stop and target, then the setup and the limits.

## Built on Schwabdev

Edge Trader connects to Schwab through **[Schwabdev](https://github.com/tylerebowers/Schwabdev)** by
**Tyler Bowers** (MIT licence), the Python client for the Schwab Trader API. Schwabdev handles the
Schwab sign-in (OAuth), the token refresh and the API calls. Thank you, Tyler. If Edge Trader is useful
to you, consider starring Schwabdev too.

The position chart is drawn with **[Lightweight Charts](https://github.com/tradingview/lightweight-charts)**
by TradingView (Apache 2.0 licence). The library file ships with Edge Trader and is served from your own
computer; the candles come from your Schwab account's market data.

## Privacy and your data

Edge Trader runs on your own computer and listens on `127.0.0.1` only (requests with any other host
name are refused). It needs no account and sends no telemetry.

### What stays local

- Your Schwab tokens (`~/.schwabdev/tokens.db`, managed by Schwabdev) and your app key and secret (`.env`).
- Everything the app records: positions, orders, fills, the action log and your settings, in `data/companion.db`.
- Live prices from [Edge Scanner](#works-better-with-edge-scanner), if you connect it: both apps run on this
  computer and talk over `127.0.0.1` only. Edge Trader asks it for the symbols it charts; nothing else goes across.

### What leaves your computer

- **Schwab** (`api.schwabapi.com`): the Trader API calls that read your account and send the orders you click.
- **GitHub** (`api.github.com`), once a day: a check for a newer Edge Trader release. It only shows a
  notice; it never downloads or installs anything. Turn it off with `EDGE_TRADER_NO_UPDATE_CHECK=1` in `.env`.
- **Google Fonts**: the page loads the Inter and JetBrains Mono fonts. Offline it falls back to system fonts.
- **Your trading journal**, only if you set it up and only when you press Apply: the Journal sync sends your
  fills and your notes to the [Trading Journal AI](https://github.com/simonro/Trading-Journal-AI) address you
  enter. It must be on this computer unless you tick "Allow a journal on another computer".
- **Telegram** (`api.telegram.org`), only if you put your own bot token and chat id in `.env` and switch
  "Send alerts to Telegram" on: position alerts (near stop, near target, +1R reached, volume surge,
  rejection at a level) and a notice when
  alerts pause or resume. A message holds the symbol, the alert and the prices. Never the account, the
  size or a P&L. Off by default.

### API keys

Keys live in `.env` on your machine, which is never committed. Do not share or commit `.env`, the
`data` folder, the tokens file, or screenshots of your real account.

## What's inside

- **Dashboard:** open positions (day trades and carried positions apart) with open P&L, live R, stop
  and target, protection (FULL, PARTIAL, NO STOP SEEN) and P&L at the stop; working orders including
  brackets and GTC orders; closed trades and realized P&L from your fills; a health light (LIVE,
  STALE, DISCONNECTED) that disables every order button when data is not current.
- **New trade:** symbol, side, stop, risk in dollars (four buttons you set yourself), entry at the mid,
  market, ask, bid or your own limit price (Lmt), one or two targets by R or by price, and a fixed stop, a trailing stop, or "Auto
  B/E 1R": a fixed stop that the app moves to break-even once when the mark reaches +1R of your fill
  (it checks every 3 seconds and only while the app is running; it never loosens a stop). One click
  sends one Schwab bracket. Entries must be armed each session.
- **Size by risk or by quantity:** size from your risk and stop (the default), or type the number of
  shares or contracts yourself. Sizing by quantity also allows **no stop** (a red warning and a
  confirmation on every click) and either way you can send **no target**. The order then carries only
  what you picked; add the missing stop or target later from the trade (Set stop / Set target), and
  once it has both they are paired as one OCO. **Stop + target** sends both in one click. If one of them
  is already working, the app asks first, cancels it, waits until Schwab confirms it is gone, then sends
  the pair (some accounts reject a new pair while the old stop still works). If Schwab refuses the pair,
  the stop goes back in alone.
- **Day or GTC exits (stocks):** the stop and target end at the close unless you pick GTC; then they stay at
  Schwab overnight. The entry itself is always Day. On an open trade, the Day | GTC switch on the Stop
  and Target rows sends the same stop and target again with the other duration (with two targets, the farther
  one is kept for the whole position). A GTC stop still only works in regular hours: after an overnight gap it can fill
  well past its price. Known limit: on some accounts Schwab refuses the switch for a stop plus a target (it counts the old target
  and the new one together and asks for buying power); nothing is sent then and your exits keep working.
- **Keep working and All on a partial (stocks and options):** tick Keep working and a partial limit stays at
  Schwab until it fills, instead of going to market after 3 seconds. The position has no stop while it works
  (Schwab cancels the stop and target when the limit enters), and only Close and Cancel orders are taken for it.
  When it fills, the app puts the same stop and target back once on what is left (only while the app runs).
  All sends the whole position: with Keep working, as one working limit.
- **Partials by what is left or by the original size (new in 1.9.2):** 25, 50 and 75% can be a part of the
  shares you still hold or of the size you started with. Each button shows the count it sends.
- **P&L in percent:** a small grey percent next to every dollar P&L (open, realized, closed trades), from the
  money in the trade. Options show percent of the premium; spreads and futures show none.
- **Options on the ticket:** switch the ticket to Option, type the underlying, pick the expiry, calls
  or puts and a strike from the chain (bid, ask, mark, delta, spread and open interest), then buy to
  open or sell to open. Stop and targets are option prices; contracts are sized from your risk (one
  contract = 100 shares of premium). The same one-click bracket goes to Schwab, with limit entries
  only (mid, ask or bid) and a warning on wide markets and on every sell to open.
- **Strikes and a payoff chart (new in 1.9.2):** list 10, 20, 40 or all strikes around the money, and see max
  gain, max loss and breakeven at expiry before you send. Hover the chart for values. Before fees.
- **Vertical spreads:** switch the ticket to Spread, pick the underlying, debit or
  credit, expiry, calls or puts, click the near strike and pick the width. The ticket says the trade in
  plain words (bull put, bear call, bull call or bear put: where you keep the credit, breakeven, where you
  lose the most, the short leg's delta) and sizes by quantity or by risk (one spread's max loss = 1R).
  It goes to Schwab as ONE paired net-limit order at the mid, natural or your price, after Schwab's order
  preview accepts it. Each spread then gets its own workbench: live P&L and R against the max loss,
  close all or part of it, a GTC profit target (25, 50 or 75% of the max gain, or your price) and an
  app-watched stop (see Good to know).
- **One screen layout (new in 1.9.2, the default):** the selected trade in the middle: its chart with your
  stop and target as lines, a bar from the stop to the target, and Stop, Target, Partial and Add as four cards
  under it. Your trades are on the left, each with its own small bar and its own warnings, and the ticket is on
  the right. Spreads use the same layout. The switch in the header goes back to Cockpit; the page remembers it.
- **Hide a carried position (new in 1.9.2):** the Hide link takes a position you always hold, like a money
  market fund, off the lists. It still counts in the totals, a symbol you trade that day shows again, and a
  problem on it (an order with an unclear outcome, a stop on part of it) is still shown.
- **Cockpit layout:** the other layout, one click away in the header. The selected trade gets a price ladder at true price spacing: last price, entry, stop,
  target and 1R levels, with your exits as cards beside it. Drag a stop or target line to a new price: the drag only
  fills the price box, and nothing is sent until you click the button. Spreads get their own ladder
  (net price from 0 to the width, max gain and max loss in dollars and R). An attention bar lists what
  needs you: no stop, a stop that covers only part of the position, an order with an unclear outcome,
  a spread that needs a check.
- **Add shares (new in 1.4.0):** add to a stock position from its workbench at the mid, market, ask or
  bid. **Keep stop** leaves the stop where it is (more dollars at risk); **Keep risk** moves the stop so
  the dollars at risk stay the same. Then ONE stop and target go back on the whole new size, and 1R is
  recalculated from the new average entry.
- **Chart of the selected trade (new in 1.8.0):** candles of the stock position you pick, above its workbench,
  with volume, your entry, stop and target as lines, and a chip that says how fresh the prices are. Timeframes 1,
  2, 3, 5, 10, 15 and 30 minutes, 1 hour, daily and weekly; studies VWAP (with 1, 2 or 3 deviation bands), EMA and
  SMA, plus ATR and relative volume; price levels you draw yourself. Type any symbol in its box to chart a stock
  you do not hold. The candles are Schwab's own 1-minute history, and the forming minute is built from the quotes
  the app reads.
  - **Drag the stop or the target** line to a new price: the drop only fills the price box and shows a Send chip,
    and nothing goes to Schwab until you click Send (a fixed stop or a single target of the selected trade; never a
    trailing stop).
  - **Double-click a price** on the chart to put it in the stop box of the New trade ticket and the Pad. It is a
    proposal, never an order.
  - **One symbol, three places:** the chart, the Pad and the ticket follow the symbol you last typed in any of them.
  - The **pop-out button** opens the same chart in its own window, to put on a second screen.
- **Level 1 and position alerts (new in 1.8.0):** bid and ask with size, last, spread and day volume on the
  workbench, with the age of the quote. Alerts for each open stock position: near the stop, near the target, +1R
  reached, a volume surge on a finished 1-minute candle, and a rejection at a level (your target or entry, VWAP,
  the high or low of the day, the prior day's high or low). They show on the page, can be spoken (Alert voice, in
  the header), and can go to your own Telegram bot. Each rule can be switched off, and each position muted. Alerts
  only tell you: they never send an order.
- **Sign in to Schwab from the header:** the login pill counts down Schwab's 7-day sign-in and turns into a red
  "Sign in to Schwab" button when it runs out; a click opens the sign-in in its own window.
- **Ask / Bid offset (new in 1.8.0):** next to Ask and Bid on the New trade ticket, Partial and Add shares, a
  small box takes a signed amount in dollars: `+0.05` on Ask is a limit five cents through the ask, `-0.02` on
  Bid rests two cents under the bid. Stocks only, whole cents, at most 1.00 either way; each box remembers its
  value. On the ticket, shares are sized from the offset price. On a partial or an add the limit still rests
  3 seconds and what is left goes at market, so there the offset is not a lasting price cap.
- **Bid+ and Ask- (new in 1.8.0):** two more price choices next to Mid, Ask and Bid, on the ticket, Partial and
  Add shares. They sit inside the spread and scale with it: **Bid+** is the bid plus a quarter of the spread,
  **Ask-** is the ask minus a quarter of the spread, never past the mid. On a 4 cent spread that is 1 cent, on a
  40 cent spread 10 cents; on a 1 cent spread there is no room, so they are the plain bid and ask. Stocks only.
  With no usable real-time quote the order is refused, it never goes to market instead. On a partial or an
  add, the limit rests 3 seconds like Mid does and what is left then goes at market.
- **Quick entry pad (new in 1.8.0):** a third always-on-top window (Pad, top right) with your own buttons and
  your own shortcut keys. You type only the symbol and, if you want one, the stop price. The pad shows the bid,
  ask, last and spread, your open P&L in dollars and R, today's realized P&L, and a chip for every open trade:
  click a chip to pick the trade the position buttons act on.
  - An **entry button** is one sentence you build from menus, for example "Buy, risk $500, at Mid, stop: pad
    box, target 2R, key F1": buy or short, size by risk in dollars or by shares, price (Mid, Mkt, Bid, Ask, Bid+,
    Ask-, or Ask / Bid with an offset), stop (the pad's stop box, a fixed distance, or none), Fixed or Auto B/E,
    and one target in R, or two (half the shares at the first, the rest at the second). Stocks only.
  - A **position button** takes a partial (a percent or a share count) at its own price, adds shares (an entry:
    needs arming; Bid+ / Ask- follows the trade's side; keep the stop or keep the $ at risk), moves the stop to
    break-even, sets a target or a trail in R, cancels the orders or closes. It works only on a trade you picked.
  - Each button has a **Show** switch in the editor: a hidden button keeps its settings but is not on the pad and
    its key does nothing. The **Chart** button opens the picked trade's chart in its own window.
  - **Two presses by default:** a press shows the exact order (shares, limit, stop, target, risk); the same
    button or key again within 6 seconds sends it. Esc, any other key, a change of symbol or stop, or leaving
    the window drops it. The **One-click** switch sends on the first press instead; it warns when you switch it
    on and is off again every time the window opens.
  - **A button without a stop** is allowed (shares only, no target). It always shows the order with the risk
    marked as undefined, and only a click on its red button sends it: never a key, never One-click.
  - **Shortcut keys** are set per button (letters, digits, F1 to F10 except F5, alone or with Shift, Ctrl or Alt (Shift may join Ctrl or Alt, never Ctrl with Alt), except combinations Windows uses such as Ctrl+C or Alt+F4; never
    Enter or Space). A key does exactly what the click does and sends a real order. Keys work only while the
    Pad window has the focus and you are not typing in a box; the pad says "Keys ready" or why they are paused.
    The main window has no shortcuts.
  - Entries still need arming, and every pad order goes through the same checks as the New trade ticket, plus
    one more: the server compares it with the saved button before it is sent. The wheel icon on each section opens
    its editor (add, copy, delete and reorder buttons); Export and Import share a layout as text (read every button
    and key of a layout you import).
  - **Layouts:** List, Deck (large touch keys, for a tablet used as a touch screen) and Matrix (entry buttons in
    named rows, the picked trade and its position keys at the right). The Layout button steps through them. On the
    touch layouts a risk key shows about how many shares it would send.
  - **Cancel keys:** "Cancel entries" cancels every entry still waiting for a fill, and each waiting entry has its
    own Cancel button.
- **Journal sync (new in 1.5.0):** send your trades to [Trading Journal AI](https://github.com/simonro/Trading-Journal-AI),
  a free, open-source journal that also runs on your computer. Each trade gets its notes (strategy, source,
  emotion, mistakes, entry and exit reasons, timed notes), its stop, target and close timeline, and its risk
  and R; a day note goes with them. A spread syncs as one trade with its own timeline. Sync shows a preview
  first; nothing is sent until you press Apply, and the journal backs itself up before it applies.
- **Today's tickets:** every entry of the day in one list, marked by where it came from: the New trade
  ticket, an Add shares (ADD), thinkorswim (TOS) or anywhere else (OTHER), with its protection and P&L.
- **Workbench for the selected trade:** the price ladder (original stop, current stop, entry, 1R,
  targets, price), stop to break-even, move stop, Schwab-held trailing stop (R, dollars or percent), replace
  target, partials at the mid, market, ask or bid (the stop and target are rebuilt on the rest), cancel
  orders and close. On a trailing stop, a partial or a new target asks first: restart the trail from the
  current price, or keep the stop fixed at the level the trail reached.
- **Floating windows:** small always-on-top Entry, Manage, Pad and Chart windows to keep next to your charts.
- **Market clock** with the session countdown (Schwab's calendar, holidays and early closes) and an
  optional spoken alert 10 minutes before the close if day trades are still open. Orders follow the
  same hours: on a market holiday, or after an early close (like the day after Thanksgiving), every
  order is refused, and arming lapses at that session's close.
- **Safety rails:** no order is ever retried automatically; an order with an unclear outcome blocks
  further orders for that symbol until Schwab confirms it or you press Resolve; the app never opens
  Schwab's streamer, so it never disconnects another app that uses it.

## Screenshots

**The selected trade (One screen).** The bar shows where price sits between your original stop, the
current stop and the target. Under it, one card each for the stop, the target, partials and adding shares.

![The bar and the Stop, Target, Partial and Add cards of the selected trade](docs/screenshot-workbench.png)

**Cockpit.** The other layout, one click away in the header: a price ladder at true spacing. Drag a line to
set a price, and the button sends.

![The Cockpit layout with its price ladder](docs/screenshot-cockpit.png)

**New trade.** Pick the risk, the entry price and the targets; the plan shows the exact orders and the
risk before you send.

![The New trade ticket](docs/screenshot-ticket.png)

**Spread ticket.** A bull put spread on the demo chain: the trade in plain words (where you keep the
credit, breakeven, the most you can lose, the short leg's delta), both legs, and the max loss as 1R.

![The spread ticket with a bull put spread planned](docs/screenshot-spread-ticket.png)

**Chart.** The selected trade's candles with VWAP, its entry and stop lines (drag one to move it), and the
price source in the header.

![The chart of the selected position](docs/screenshot-chart.png)

**Pad, Matrix layout.** Entry buttons in named rows on the left, the picked trade and its position keys on the
right. Every button can have its own key.

![The Pad window in its Matrix layout](docs/screenshot-pad.png)

**Manage window.** The same controls in a small always-on-top window.

![The floating Manage window](docs/screenshot-manage-window.png)

## Works better with Edge Scanner

Schwab allows one live price stream per login. Edge Trader never opens it: it reads Schwab's quotes every 3
seconds, which is plenty for P&L, Live R and every order. [Edge Scanner](https://github.com/simonro/edge-scanner),
a free scanner by the same author, holds that stream when it runs on Schwab data, and from its version 1.3.9 it
can pass live prices to Edge Trader on the same computer.

| | Without Edge Scanner | With Edge Scanner |
|---|---|---|
| Chart, current candle | moves every 3 s | every trade |
| Level 1 last price | every 3 s | every trade |
| Near stop, near target, +1R alerts | about 3 to 6 s | about 1 s |
| Rejection alerts | after the 1-minute candle | as it happens |
| P&L and Live R | every 3 s | every 3 s (no change) |

1. Install Edge Scanner and set it to Schwab data (`DATA_PROVIDER=schwab`). It signs in with the same Schwab app
   and login, so there is nothing new to set up at Schwab.
2. Start it. Edge Trader looks for it on `127.0.0.1`, ports 7787 and 7777, once a minute.
3. When it is found, click **Connect** next to the Quotes chip in the header. The chip then reads "Quotes · live".

Live prices cover up to 10 symbols at a time, your open positions first. The scanner never sees an order, and
Edge Trader never sends one through it. Disconnect from the same window; `EDGE_WATCH_RELAY` in `.env` fixes the
address instead.

![The Get live quotes window](docs/screenshot-live-quotes.png)

## Your Schwab app

Edge Trader uses your own Schwab developer app. You set it up once (Schwabdev's
[setup guide](https://tylerebowers.github.io/Schwabdev/?source=pages%2Fsetupguide.html) covers the same
steps with a video):

1. **Create a developer account** at [developer.schwab.com](https://developer.schwab.com). It is a
   separate registration from your brokerage login; use the same email as your Schwab account.
2. **Request access** to the **Trader API - Individual** product.
3. **Create an app** with the Callback URL `https://127.0.0.1` (or any `https` localhost URL you also put
   in `.env`) and add both API products: **Accounts and Trading Production** (account, orders) and
   **Market Data Production** (quotes).
4. **Wait for the status "Ready For Use".** Schwab reviews new apps and it can take a few days;
   "Approved - Pending" does not work yet.
5. **thinkorswim must be enabled** on your Schwab account (sign in to thinkorswim once); Schwab needs it
   for orders through the API.
6. Open the app (**Modify App**) and check its **Order Limit** is above 0. With 0, every order is
   refused with HTTP 429 even though everything else works.
7. Copy the **App Key** and **Secret** into `.env`. On your first `login.bat`, Schwab asks you to agree
   to the terms and pick the account(s) the app may use.

## Quick start

Requirements: Windows 10 or 11 and [Python 3.11 or newer](https://www.python.org/downloads/)
(tick "Add python.exe to PATH" when installing; `install.bat` below can install it for you). **Python 3.13 is the tested version:** with a newer one, Windows
Smart App Control can block a package the app needs. If that happens, install 3.13, delete the `.venv` folder and run
`setup.bat` again. Mac and Linux work with the manual steps.

**Windows, the easy way:** download the ZIP from the [latest release](https://github.com/simonro/edge-trader-for-schwab/releases/latest),
unzip it, and double-click **`install.bat`**. It installs Python 3.13 with winget if your PC has no
Python 3.11 to 3.13 (it asks first), runs `setup.bat`, puts an **Edge Trader for Schwab** shortcut on your
desktop, opens `.env` in Notepad for your App Key and Secret, then offers to sign you in to Schwab and start
the app. Run it again any time: finished steps are skipped.

**Windows, step by step:** download or clone this repo, then

1. `setup.bat`, once. It creates `.venv`, installs Schwabdev, FastAPI and the rest, and creates `.env`.
2. Put your Schwab App Key and Secret in `.env` (see [Your Schwab app](#your-schwab-app)).
3. `login.bat`. It opens Schwab's sign-in page through Schwabdev; approve, then paste the address of
   the page you land on (it will not load, that is expected). Repeat about once a week: Schwab's
   sign-in lasts 7 days.
4. `launch.bat`, every time. It opens http://127.0.0.1:8770. `stop.bat` stops it.

**Manual setup (Mac, Linux, or if you prefer):**

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt     # Windows: .venv\Scripts\python.exe
cp .env.example .env                                     # then put your App Key and Secret in it
.venv/bin/python -m companion.login                      # sign in to Schwab
.venv/bin/python -m companion                            # then open http://127.0.0.1:8770
```

Every install starts empty: Edge Trader shows only what your Schwab account reports, and keeps
nothing from anyone else.

## Updating to a new release

Your data (`data/`), your keys (`.env`) and your Schwab tokens are not part of a release, so an update
never touches them. Stop the app first (`stop.bat`).

**If you cloned with git:** `git pull`, then `setup.bat` if requirements changed, then `launch.bat`.

**If you downloaded the ZIP:** unzip the new version into a new folder, copy `.env` and the `data`
folder across, run `setup.bat` once, then `launch.bat`.

## Configuration

| Variable | What it does |
|---|---|
| `SCHWAB_APP_KEY`, `SCHWAB_APP_SECRET` | Your Schwab app (required). |
| `SCHWAB_CALLBACK_URL` | Must match your app's callback URL. Default `https://127.0.0.1`. |
| `SCHWAB_TOKENS_DB` | Where Schwabdev keeps the tokens. Default `~/.schwabdev/tokens.db`. |
| `SCHWAB_ACCOUNT` | Pins one linked Schwab account (last 4 digits, full number, or hashValue). Leave it out to pick the account in the app's header menu instead. Default: the first account. |
| `SCHWAB_ENV_FILE` | Read the keys from another app's `.env`, to share one Schwab sign-in between apps. |
| `COMPANION_PORT` | The local port. Default `8770`. |
| `EDGE_TRADER_NO_UPDATE_CHECK` | `1` turns off the daily check for a newer release. |
| `EDGE_TELEGRAM_TOKEN`, `EDGE_TELEGRAM_CHAT` | Your own Telegram bot and chat, for position alerts. Then switch "Send alerts to Telegram" on in Alerts. |
| `EDGE_WATCH_RELAY` | A fixed address for Edge Scanner's live prices, for example `http://127.0.0.1:7787`. Without it, Edge Trader finds the scanner by itself. |

## Good to know

- **Several Schwab accounts:** when your Schwab login covers more than one account, click the account
  in the header to switch. The app disarms trading and restarts on that account; each account keeps its
  own history file in `data/` (`companion.db` for the one you used first, `companion-<last 4>.db` for the
  others), and a new one starts with your Pad layout, chart layouts and alert settings. Open windows reload
  themselves, and a window still showing the old account cannot send anything. The switch waits while the
  app is in the middle of an order, and tells you first what it stops doing for the account you leave (a
  Keep working stop put-back, Auto B/E, a spread stop that sends). If an account is missing from the menu,
  sign in again (header Login) and tick every account at Schwab. `SCHWAB_ACCOUNT` in `.env` turns the menu
  off and pins that account.
- **Futures:** Schwab's API reports futures fills but not futures positions or orders, so Edge Trader
  shows futures realized P&L only and cannot trade futures.
- **Options:** single calls and puts, bought or sold to open from the ticket and managed like stocks
  (close, cancel, stops, Auto B/E, partials, targets, trailing stops). Prices follow each contract's own
  steps (pennies, nickels or dimes). Schwab does not document trailing stops on options, so each one is
  first checked with Schwab's order preview; if Schwab would refuse it, nothing is sent. Multi-leg orders
  sent elsewhere are shown but not traded here (only spreads sent from Edge Trader are managed as one),
  and adjusted contracts (after a split or merger) are refused. Selling to open needs the matching option
  approval level on your Schwab account.
- **Leg guard:** Close and partials ask before they send when the contract looks like one leg of a
  bigger position: an opposite-side option of the same type on the same underlying, short calls
  against long shares (short puts against short shares), or a working multi-leg order on it. Closing
  one leg alone can leave the other uncovered; the warning says which, and nothing is sent unless you
  confirm.
- **Spreads have no stop at Schwab.** Schwab's API refuses stop orders on spreads, so a spread's stop
  is watched by the app: it reads both legs' real-time quotes and fires only after two separate checks
  at the stop price, during regular hours. By default it only alerts you (a red banner and an optional
  voice line) and sends nothing. Tick **Send when hit** and, when it fires, the app cancels the spread's
  target and any working close, then sends ONE close of everything the spread holds at natural plus 2
  price steps, never past the max loss. Once, never retried, and **only while the app is running and
  connected**: if the app or your PC is off, nothing protects the spread, and the most it can lose is its
  max loss. A red banner on the spread always says which mode its stop is in. Use it at your own risk.
- **Spread legs belong to the spread.** While a spread from Edge Trader is open, single-leg actions on
  its contracts are refused; close it from its own workbench. If something changes it outside the app
  (in thinkorswim), it is flagged and waits for you to check it and press Resolve.
- **No stop at entry:** a trade sent without a stop gets its R from the first stop you set from the
  app once Schwab shows it working (a stop set in thinkorswim does not count).
- **One stream per Schwab user:** Edge Trader polls (REST) and never opens Schwab's streamer, so it
  works alongside thinkorswim and other tools. It keeps its own requests well under Schwab's limits.
- **Schwab cancels a symbol's working orders when a new order for it is entered.** Edge Trader is built
  around that: partials, target changes and trails send one new bracket for the remaining shares.
  It also means an **Add shares** order drops your stop and target while it fills: the position has no
  stop at Schwab until the add fills and the new stop goes on (usually about a second: a limit add rests
  at most 3 seconds, then the rest goes at market).
- **The chart and the alerts are a picture, not a signal.** Candles come from Schwab's price history (for the
  stock on screen about once a minute, other held stocks every 5 minutes); without Edge Scanner a rejection alert
  waits for Schwab's 1-minute candle. A delayed or missing quote is labeled as such, never shown as live.
- **Planned risk is not maximum loss:** a stop becomes a market order when it triggers and can fill
  past its price on a gap or a halt.
- **Recording mode:** `.venv\Scripts\python.exe -m companion --private` hides positions carried from
  earlier sessions, their orders, the carried P&L and the account value, so you can record or share your
  screen while showing only today's trades. It only changes what is displayed; orders work as usual.
  `--demo` runs on invented data with no Schwab connection, and refuses every order (the ticket plans on
  invented quotes and an invented AAPL option chain, so you can try it).

## Contributing

Bug reports and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, tests and
the safety rules every change must keep. Please report security problems privately, as described in
[SECURITY.md](SECURITY.md), not in a public issue.

## Who made this

A day trader who wanted one-click, defined-risk brackets and fast trade management on Schwab, next to
his charts. Built by describing the problems to Claude Code.

- YouTube: [@tapetoedge](https://www.youtube.com/@tapetoedge)
- X: [@tapetoedge](https://x.com/tapetoedge)

Educational software, not financial advice. Not affiliated with Charles Schwab. No affiliate
relationship with anything shown here. You are responsible for your own trading decisions and every
order you send, and the software comes with no warranty.

## License

MIT. See [LICENSE](LICENSE). Schwabdev is MIT licensed by Tyler Bowers.
