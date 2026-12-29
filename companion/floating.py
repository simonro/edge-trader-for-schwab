"""Floating windows: Entry (the New trade ticket), Manage (the selected position's workbench), Pad
(quick entry buttons), Chart (the selected stock position's chart, detached from the main page) and
Charts (a grid of charts, up to four windows; tabled, see companion/charts).

    pythonw -m companion.floating entry
    pythonw -m companion.floating manage
    pythonw -m companion.floating charts 2      (Charts window 2: its own layout and place on screen)

Each window is the same dashboard page in a compact view (?view=entry / ?view=manage), shown in
a native window (pywebview on Windows' Edge WebView2): no tabs, no address bar, and a pin button
that keeps it on top. It talks only to the local Edge Trader server, so it adds no Schwab requests.
Size and position are remembered per window in data/floating.json.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PORT = int(os.environ.get("COMPANION_PORT", "8770"))
DATA = Path(__file__).resolve().parent.parent / "data"
GEOM = DATA / "floating.json"
DEFAULTS = {"entry": {"width": 380, "height": 700}, "manage": {"width": 560, "height": 560},
            "pad": {"width": 460, "height": 520}, "charts": {"width": 1280, "height": 800},
            "chart": {"width": 1000, "height": 620}}
TITLES = {"entry": "Edge Trader · Entry", "manage": "Edge Trader · Manage", "pad": "Edge Trader · Pad",
          "charts": "Edge Trader · Charts", "chart": "Edge Trader · Chart"}
CHART_WINDOWS = ("1", "2", "3", "4")


def _load() -> dict:
    try:
        return json.loads(GEOM.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(kind: str, geom: dict) -> None:
    allg = _load()
    allg[kind] = geom
    DATA.mkdir(parents=True, exist_ok=True)
    GEOM.write_text(json.dumps(allg, indent=1), encoding="utf-8")


def _on_screen(g: dict) -> bool:
    """True when a saved position still lies on a connected monitor. A window closed while minimized
    reports a place far off every monitor, and a monitor (a tablet used as a screen) may be gone: such a
    position is not used. Tested on a point inside the title bar."""
    x, y = g.get("x"), g.get("y")
    if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        return bool(user32.MonitorFromPoint(wintypes.POINT(int(x) + 60, int(y) + 15), 0))      # 0: no monitor there gives NULL
    except Exception:
        return x > -20000 and y > -20000


def _set_on_top(window, on: bool) -> None:
    """Pin or unpin the window from the window's own thread. A call from the page runs on another thread, and
    pywebview's own on_top setter changes the form from there: the window then waits for Python while Python
    waits for the window, and it freezes for good (public issue 23). BeginInvoke only leaves a message."""
    form = getattr(window, "native", None)
    if form is not None and hasattr(form, "BeginInvoke"):
        from System import Action
        form.BeginInvoke(Action(lambda: setattr(form, "TopMost", on)))
    else:
        window.on_top = on            # not Windows


class Api:
    """Called from the page as window.pywebview.api.*"""

    def __init__(self, kind: str):
        self.kind = kind
        self._window = None   # private: pywebview exposes public attributes to the page
        self._top = False

    def pin(self, on: bool) -> bool:
        self._top = bool(on)
        _set_on_top(self._window, self._top)
        g = _load().get(self.kind, {})
        g["pinned"] = bool(on)
        _save(self.kind, g)
        return self._top

    def pinned(self) -> bool:
        return self._top


def main() -> None:
    import webview
    kind = (sys.argv[1] if len(sys.argv) > 1 else "manage").lower()
    if kind not in DEFAULTS:
        raise SystemExit("usage: python -m companion.floating entry|manage|pad|chart|charts [1-4]")
    url, title, key = f"http://127.0.0.1:{PORT}/?view={kind}", TITLES[kind], kind
    if kind == "charts":
        n = sys.argv[2] if len(sys.argv) > 2 else "1"
        if n not in CHART_WINDOWS:
            raise SystemExit("usage: python -m companion.floating charts [1-4]")
        url, title, key = f"{url}&win={n}", f"{title} {n}", f"charts-{n}"
    g = {**DEFAULTS[kind], **_load().get(key, {})}
    if not _on_screen(g):
        g = {**g, **DEFAULTS[kind], "x": None, "y": None}              # off every monitor: default size, Windows places it
    api = Api(key)
    # A chart window is a main window, not a tool on top of others: not pinned unless asked.
    pinned = bool(g.get("pinned", kind not in ("charts", "chart")))
    win = webview.create_window(title, url, js_api=api,
                                width=g["width"], height=g["height"], x=g.get("x"), y=g.get("y"),
                                on_top=pinned, min_size=(320, 300),
                                background_color="#0b0e13")
    api._window, api._top = win, pinned

    def remember():
        try:
            if not _on_screen({"x": win.x, "y": win.y}):
                return                              # closed while minimized or off every monitor: keep the last real place and size
            _save(key, {"width": win.width, "height": win.height, "x": win.x, "y": win.y,
                         "pinned": api._top})
        except Exception:
            pass

    win.events.closing += remember
    DATA.mkdir(parents=True, exist_ok=True)
    webview.start(private_mode=False, storage_path=str(DATA / "webview"))


if __name__ == "__main__":
    main()
