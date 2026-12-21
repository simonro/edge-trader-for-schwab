"""Schwab client factory, built on schwabdev (https://github.com/tylerebowers/Schwabdev, MIT).

Keys come from `.env` in the app folder (SCHWAB_APP_KEY, SCHWAB_APP_SECRET, SCHWAB_CALLBACK_URL);
SCHWAB_ENV_FILE can point to another .env to share keys with another app. Tokens live in
~/.schwabdev/tokens.db (SCHWAB_TOKENS_DB overrides); schwabdev coordinates refreshes across
processes, so apps sharing the token file can run at once. `python -m companion.login` signs in.

Never opens a streamer: Schwab allows one per user and another app (a scanner, a charting tool)
may hold it. REST polling only.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values, load_dotenv


def _fill_from(path: Path) -> None:
    """Take values from a shared .env wherever ours is unset or empty. .env.example ships
    `SCHWAB_APP_KEY=` blank, and load_dotenv never overrides a variable that is already set."""
    for k, v in dotenv_values(path).items():
        if v and not os.environ.get(k):
            os.environ[k] = v


ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
SHARED_ENV = Path(os.path.expanduser(os.environ["SCHWAB_ENV_FILE"])) if os.environ.get("SCHWAB_ENV_FILE") else None
if SHARED_ENV:
    _fill_from(SHARED_ENV)        # keys shared with another app (optional)

TOKENS_DB = Path(os.path.expanduser(os.environ.get("SCHWAB_TOKENS_DB", "~/.schwabdev/tokens.db")))
REFRESH_TOKEN_DAYS = 7
# schwabdev starts an interactive browser login when the refresh token has
# under ~60 min left. A background server must never reach that prompt.
SAFETY_HOURS = 2

# The only schwabdev.Client methods the poller may call. Everything else
# (place/replace/cancel/preview order, streamer, ...) is refused.
_ALLOWED = frozenset({
    "linked_accounts", "account_details", "account_details_all",
    "account_orders", "account_orders_all", "order_details",
    "transactions", "transaction_details",
    "quote", "quotes", "price_history", "market_hours", "market_hour",
})
# The order client: preview and place orders, cancel and replace (stop moves), and the option
# chain picker of the ticket. Every call it makes comes from a click in the dashboard.
_TRADING = frozenset({"linked_accounts", "account_details", "account_orders", "quote", "quotes",
                      "order_details", "preview_order", "place_order", "cancel_order",
                      "replace_order",    # replace: only Trader.move_stop (stop price of a live stop)
                      "option_expiration_chain", "option_chains"})


class AuthExpired(RuntimeError):
    pass


def refresh_token_age_days(db: Path = TOKENS_DB) -> float | None:
    """Days since Schwab issued the refresh token, or None. Reads only the timestamp."""
    try:
        with sqlite3.connect(db) as con:
            row = con.execute("select refresh_token_issued from schwabdev").fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    issued = datetime.fromisoformat(row[0])
    if issued.tzinfo is None:
        issued = issued.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - issued).total_seconds() / 86400


def auth_hours_left() -> float | None:
    age = refresh_token_age_days()
    return None if age is None else (REFRESH_TOKEN_DAYS - age) * 24


def mask_account(value: str) -> str:
    s = (value or "").strip()
    return f"...{s[-4:]}" if len(s) >= 4 else "***"


def configured_account() -> str:
    """The account selector in force: SCHWAB_ACCOUNT in .env (pinned, wins), else the account picked in the
    header menu (data/account_choice), else "" (the first linked account)."""
    return os.environ.get("SCHWAB_ACCOUNT", "").strip() or saved_choice().get("hash", "")


def account_pinned() -> bool:
    return bool(os.environ.get("SCHWAB_ACCOUNT", "").strip())


def _choice_file():
    from .store import DATA
    return DATA / "account_choice.json"


def saved_choice() -> dict:
    """The account picked in the header menu: {"hash", "last4"}, or {}."""
    import json
    try:
        d = json.loads(_choice_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("hash"), str) and d["hash"] else {}
    except (OSError, ValueError):
        return {}


def clear_choice() -> None:
    try:
        _choice_file().unlink()
    except FileNotFoundError:
        pass


def save_choice(account_hash: str, last4: str) -> None:
    """Written whole, then renamed: a crash never leaves half a file."""
    import json
    f = _choice_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"hash": account_hash, "last4": last4}), encoding="utf-8")
    os.replace(tmp, f)


def select_account(accts: list[dict], selector: str | None = None) -> dict:
    """Pick one linked account using SCHWAB_ACCOUNT (full number, last 4 digits, or hashValue).
    Falls back to accts[0] when unset so single-account setups stay unchanged."""
    if not accts or not isinstance(accts, list):
        raise ValueError("no linked accounts returned")
    raw = (configured_account() if selector is None else selector).strip()
    if not raw:
        chosen = accts[0]
        if not isinstance(chosen, dict) or not chosen.get("hashValue"):
            raise ValueError("linked account entry is missing hashValue")
        return chosen
    norm = raw.replace("-", "")
    valid = [a for a in accts if isinstance(a, dict) and a.get("hashValue")]
    matches = []
    for a in valid:
        num = str(a.get("accountNumber") or "").replace("-", "")
        if a["hashValue"] == raw or (num and num == norm) or (len(norm) == 4 and num.endswith(norm)):
            matches.append(a)
    if len(matches) == 1:
        return matches[0]
    avail = ", ".join(mask_account(str(a.get("accountNumber") or "")) for a in valid)
    if not matches:
        where = "SCHWAB_ACCOUNT=" + mask_account(raw) if account_pinned() or selector else (
            "The account picked in the header (" + mask_account(saved_choice().get("last4", "")) + ")")
        hint = (" Your Schwab login covers only this account: sign in again and tick the others at Schwab."
                if len(valid) == 1 else "")
        raise ValueError(f"{where} did not match any linked account ({avail}).{hint}")
    raise ValueError(
        f"SCHWAB_ACCOUNT={mask_account(raw)} matched {len(matches)} accounts; use the full account number or hashValue"
    )


class ReadOnlyClient:
    """Wraps schwabdev.Client and exposes only the methods in its allowlist."""

    def __init__(self, inner, allowed: frozenset[str] = _ALLOWED):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_allowed", allowed)

    def __getattr__(self, name):
        if name not in self._allowed:
            raise PermissionError(f"Edge Trader for Schwab: {name} is not allowed on this client")
        return getattr(self._inner, name)

    def __setattr__(self, name, value):
        raise PermissionError("ReadOnlyClient is immutable")


def make_trading_client() -> ReadOnlyClient:
    """Separate client for the order ticket (preview + place only)."""
    return make_client(_TRADING)


def make_client(allowed: frozenset[str] = _ALLOWED) -> ReadOnlyClient:
    left = auth_hours_left()
    if left is None or left < SAFETY_HOURS:
        raise AuthExpired(
            "Schwab login expired or expiring. Click Sign in to Schwab (top right) or run login.bat "
            "(python -m companion.login). Edge Trader reconnects by itself within 30 s, no restart.")
    import schwabdev

    def _no_prompt(*_a, **_k):
        raise AuthExpired("Schwab needs a browser login: run login.bat (python -m companion.login)")

    key = os.environ.get("SCHWAB_APP_KEY")
    secret = os.environ.get("SCHWAB_APP_SECRET")
    if not key or not secret:
        raise RuntimeError("SCHWAB_APP_KEY / SCHWAB_APP_SECRET not found: set them in .env (see .env.example)")
    inner = schwabdev.Client(
        app_key=key,
        app_secret=secret,
        callback_url=os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1"),
        tokens_db=str(TOKENS_DB),
        call_on_auth=_no_prompt,
        open_browser_for_auth=False,
    )
    # schwabdev retries 429/5xx three times with backoff inside one call. That hides
    # requests from the budget and blocks the poller, and a retried POST could place an
    # order twice. No automatic retries anywhere.
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    inner._session.mount("https://", HTTPAdapter(max_retries=Retry(total=0, raise_on_status=False)))
    return ReadOnlyClient(inner, allowed)
