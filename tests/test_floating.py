"""The floating windows' On top button (public issue 23): never set from the page's thread directly."""
import sys
import types

from companion import floating


class Form:
    TopMost = True

    def __init__(self):
        self.queue = []

    def BeginInvoke(self, action):
        self.queue.append(action)


class Window:
    def __init__(self, form):
        self.native, self.touched = form, False

    def __setattr__(self, k, v):
        if k == "on_top":
            self.__dict__["touched"] = True
        self.__dict__[k] = v


def test_on_top_is_left_to_the_windows_own_thread(monkeypatch, tmp_path):
    monkeypatch.setattr(floating, "GEOM", tmp_path / "floating.json")
    monkeypatch.setattr(floating, "DATA", tmp_path)
    monkeypatch.setitem(sys.modules, "System", types.SimpleNamespace(Action=lambda f: f))
    form = Form()
    api = floating.Api("pad")
    api._window, api._top = Window(form), True
    assert api.pinned() is True
    assert api.pin(False) is False and api.pinned() is False
    assert form.TopMost is True and not api._window.touched      # only left a message, waited for nothing
    form.queue.pop()()
    assert form.TopMost is False and floating._load()["pad"]["pinned"] is False


def test_other_systems_use_the_librarys_own_setter():
    w = Window(None)
    floating._set_on_top(w, True)
    assert w.on_top is True
