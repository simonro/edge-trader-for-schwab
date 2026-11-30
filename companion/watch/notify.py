"""Telegram notifications: sendMessage only, on a worker thread, with a delivery record.

The bot token and chat id come from the environment (EDGE_TELEGRAM_TOKEN, EDGE_TELEGRAM_CHAT),
never from the page, and are never logged, stored or returned. A message says a symbol, the alert
and the prices involved: never the account, the size, a P&L or dollars at risk. One try per
message (5 s), no retry: a late alert is worse than a missing one that the page marks as failed.
At most PER_MINUTE messages a minute; the overflow becomes one "more alerts" line.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("companion.watch.notify")

PER_MINUTE = 10
TIMEOUT = 5.0
QUEUE_MAX = 50
MAX_TEXT = 500
TOKEN_RE = re.compile(r"^\d{3,20}:[A-Za-z0-9_-]{20,80}$")
CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{3,64})$")


def _send(token: str, chat: str, text: str) -> tuple[bool, str | None]:
    """One sendMessage. Returns (ok, error). The error never holds the address (it has the token)."""
    data = json.dumps({"chat_id": chat, "text": text[:MAX_TEXT], "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            ok = json.loads(r.read(100_000)).get("ok") is True
            return (True, None) if ok else (False, "Telegram refused the message")
    except urllib.error.HTTPError as e:
        hint = {401: "the bot token is wrong", 400: "the chat id is wrong, or the bot was never started in that chat",
                403: "the bot may not write to that chat", 429: "Telegram is rate limiting the bot"}.get(e.code, "")
        return False, f"HTTP {e.code}" + (f": {hint}" if hint else "")
    except (urllib.error.URLError, OSError):
        return False, "Telegram is not reachable"
    except ValueError:
        return False, "Telegram's answer could not be read"
    except Exception as e:          # never the exception's text: it can hold the address, and so the token
        return False, f"the message could not be sent ({type(e).__name__})"


class Telegram:
    def __init__(self, token: str | None, chat: str | None, send=_send, mono=time.monotonic, clock=time.time):
        self._token, self._chat = (token or "").strip(), (chat or "").strip()
        # A value that does not look like a token or a chat id is never put into a request.
        self.bad = bool(self._token or self._chat) and not (TOKEN_RE.match(self._token) and CHAT_RE.match(self._chat))
        if self.bad:
            self._token = self._chat = ""
        self._send, self._mono, self._clock = send, mono, clock
        self._q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._sent_at: list[float] = []
        self._lock = threading.Lock()
        self._stat = {"sent": 0, "failed": 0, "dropped": 0, "last_ok": None, "last_error": None,
                      "last_error_at": None}
        self._overflow = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        return bool(self._token and self._chat)

    def start(self) -> None:
        if self.configured and not (self._thread and self._thread.is_alive()):
            self._thread = threading.Thread(target=self._run, name="watch-telegram", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def enqueue(self, text: str, done=None) -> bool:
        """Queue one message; done(status) is called with "sent", "failed: why" or "dropped"."""
        if not self.configured:
            if done:
                done("not set up")
            return False
        try:
            self._q.put_nowait((text, done))
            return True
        except queue.Full:
            with self._lock:
                self._stat["dropped"] += 1
                self._overflow += 1
            if done:
                done("dropped: too many alerts waiting")
            return False

    def send_now(self, text: str) -> tuple[bool, str | None]:
        """Send on the calling thread (the Test button, the closing message). Counts in the record."""
        if not self.configured:
            return False, "Telegram is not set up: EDGE_TELEGRAM_TOKEN and EDGE_TELEGRAM_CHAT in .env"
        if not self._room(keep=0):                       # the same per-minute limit as every other send
            return False, f"over the limit of {PER_MINUTE} messages a minute: try again in a minute"
        ok, err = self._safe_send(text)
        self._record(ok, err)
        return ok, err

    def _safe_send(self, text: str) -> tuple[bool, str | None]:
        try:
            return self._send(self._token, self._chat, text)
        except Exception as e:                           # the class only, never the text
            return False, f"the message could not be sent ({type(e).__name__})"

    def _record(self, ok: bool, err: str | None) -> None:
        with self._lock:
            if ok:
                self._stat["sent"] += 1
                self._stat["last_ok"] = self._clock()
            else:
                self._stat["failed"] += 1
                self._stat["last_error"], self._stat["last_error_at"] = err, self._clock()

    def _room(self, keep: int = 1) -> bool:
        """Take a slot of this minute if one is free. One slot stays for the "more alerts" line."""
        now = self._mono()
        with self._lock:
            self._sent_at = [t for t in self._sent_at if now - t < 60]
            if len(self._sent_at) >= PER_MINUTE - keep:
                return False
            self._sent_at.append(now)
            return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                text, done = self._q.get(timeout=1.0)
            except queue.Empty:
                self._flush_overflow()
                continue
            try:
                self._deliver(text, done)
            except Exception as e:           # a callback: never kill the thread, never log exception text
                log.warning("telegram delivery failed: %s", type(e).__name__)

    def _deliver(self, text: str, done) -> None:
        if not self._room():
            with self._lock:
                self._overflow += 1
                self._stat["dropped"] += 1
            if done:
                done("dropped: over the per-minute limit")
            return
        ok, err = self._safe_send(text)
        self._record(ok, err)
        if done:
            done("sent" if ok else f"failed: {err}")

    def _flush_overflow(self) -> None:
        if not self._overflow or not self._room(keep=0):
            return
        with self._lock:
            n, self._overflow = self._overflow, 0
        ok, err = self._safe_send(f"{n} more alert{'s' if n != 1 else ''} not sent (limit {PER_MINUTE} a minute). "
                                  "Open Edge Trader.")
        self._record(ok, err)

    def status(self) -> dict:
        with self._lock:
            return {"configured": self.configured, "bad": self.bad, **self._stat}
