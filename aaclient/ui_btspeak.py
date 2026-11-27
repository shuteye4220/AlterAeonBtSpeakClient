"""BTSpeak front end: one input line that stays open, with game output spoken
and brailled as it arrives.

Keys inside the game:
  Enter                  send the line
  Z-chord (Escape)       quit (asks first)
  Up/Down, dot-1/dot-4 chords   review game output a line at a time
  Home / End             first / last line of the output
  C-chord                read the output line under review
  7-chord / 8-chord      older / newer typed commands
  Letter with dot 8      MUSH-Z's Alt+letter keys (Alt+H = speak HP, Alt+I/J/K/L = walk...)
  QWERTY F-keys          MUSH-Z's F-key macros, with Shift/Ctrl/Alt as on Windows
  M-chord                Alter Aeon menu: every MUSH-Z key command by name, volume, reconnect...

The dialog runs on its own thread (it blocks in curses). Everything that
touches the game or Lua is handed to the asyncio loop thread.
"""
from __future__ import annotations

import curses
import logging
import queue
import threading
from gettext import gettext

from BTSpeak import dialogs, host

log = logging.getLogger(__name__)

# curses numbers F-keys 1-12 plain, 13-24 shifted, 25-36 control,
# 37-48 control+shift, 49-60 alt (the standard xterm/linux layout).
_FKEY_PREFIX = {0: "", 1: "shift+", 2: "ctrl+", 3: "ctrl+shift+", 4: "alt+"}

# MUSH-Z's key commands, described for the menu. Others show their raw command.
_KEY_LABELS = {
    "ttshp": "Speak hit points", "ttsmana": "Speak mana", "ttsmv": "Speak moves",
    "ttsgold": "Speak gold", "ttsexp": "Speak experience", "ttsop": "Speak opponent",
    "voldown": "Volume down", "volup": "Volume up", "voltoggle": "Sounds on or off",
    "stand": "Stand", "_sleep": "Sleep", "enter portal": "Enter portal",
    "macro-abort": "Abort macro", "macro-interrupt": "Interrupt macro", "macro-stop": "Stop macro",
    "redo": "Repeat last command", "reloadaudio": "Reload audio", "goldlog": "Gold log",
    "stealth": "Stealth", "automaticmove": "Automatic move", "mapping": "Mapping",
    "n": "North", "s": "South", "e": "East", "w": "West", "ne": "Northeast",
    "nw": "Northwest", "se": "Southeast", "sw": "Southwest", "u": "Up", "d": "Down",
}


def _key_label(key: str, cmd: str) -> str:
    desc = _KEY_LABELS.get(cmd)
    if desc is None and len(cmd) == 3 and cmd[0] == "f" and cmd[1:].isdigit():
        desc = f"F{int(cmd[1:])} macro"
    if desc is None and len(cmd) == 4 and cmd[1] == "f" and cmd[2:].isdigit():
        desc = {"c": "Control", "s": "Shift", "a": "Alt"}.get(cmd[0], "") + f" F{int(cmd[2:])} macro"
    return f"{desc or cmd}, {key}"


class GameDialog(dialogs.InputDialog):
    def __init__(self, ui: "BTSpeakUI"):
        self.ui = ui
        menu = [
            dialogs.MenuCommand("keys", gettext("Key commands"), lambda d: ui.menu_keys(d), key="K"),
            dialogs.MenuCommand("review", gettext("Review output from the start"), lambda d: ui.review_top(), key=""),
            dialogs.MenuCommand("volup", gettext("Volume up"), lambda d: ui.app_execute("volup")),
            dialogs.MenuCommand("voldown", gettext("Volume down"), lambda d: ui.app_execute("voldown")),
            dialogs.MenuCommand("sound", gettext("Sounds on or off"), lambda d: ui.app_execute("voltoggle")),
            dialogs.MenuCommand("update", gettext("Check for sound updates"), lambda d: ui.app_call("update")),
            dialogs.MenuCommand("connect", gettext("Reconnect"), lambda d: ui.app_call("connect")),
            dialogs.MenuCommand("disconnect", gettext("Disconnect"), lambda d: ui.app_call("disconnect")),
            dialogs.MenuCommand("quit", gettext("Quit Alter Aeon"), lambda d: ui.quit_from_dialog(d)),
        ]
        super().__init__("", default_text="", speak_grade=False, history_key="aaclient-commands",
                         app_menu=menu, app_menu_title=gettext("Alter Aeon menu"))
        self.refresh_interval = 1
        self.exit_condition = ui.poll

    def _init_curses(self):
        super()._init_curses()
        # wake several times a second so queued work (paste, password mode, quit) is picked up
        self.window.timeout(250)

    # -- sending -------------------------------------------------------
    def on_Enter(self) -> bool:
        super().on_Enter()               # records history, sets self.result
        text = self.result if isinstance(self.result, str) else ""
        self.result = None
        self._history_index = None
        self.update_field("", spoken="")
        self.ui.command(text)
        return True

    def on_Escape(self) -> bool:
        self.ui.quit_from_dialog(self)
        return True

    # -- review --------------------------------------------------------
    def on_LinePrev(self) -> bool:
        return self.ui.review(-1)

    def on_LineNext(self) -> bool:
        return self.ui.review(1)

    def on_Home(self) -> bool:
        return self.ui.review_top()

    def on_End(self) -> bool:
        return self.ui.review_bottom()

    def on_LineRead(self) -> bool:
        return self.ui.review(0)

    # -- command history on 7-chord / 8-chord ----------------------------
    def on_Prev(self) -> bool:
        return dialogs.InputDialog.on_LinePrev(self)

    def on_Next(self) -> bool:
        return dialogs.InputDialog.on_LineNext(self)

    # -- MUSH-Z keys -------------------------------------------------------
    def on_Key(self, key) -> bool:
        if isinstance(key, int) and curses.KEY_F1 <= key <= curses.KEY_F0 + 60:
            n = key - curses.KEY_F0
            name = _FKEY_PREFIX[(n - 1) // 12] + f"f{(n - 1) % 12 + 1}"
            return self.ui.key(name)
        return super().on_Key(key)


# Meta letters (letter with dot 8, or Alt+letter on a keyboard) become MUSH-Z's alt+ keys.
def _make_meta(letter: str):
    def handler(self) -> bool:
        return self.ui.key(f"alt+{letter}")
    handler.__name__ = f"on_Meta{letter.upper()}"
    return handler


for _l in "abcdefghijklmnopqrstuvwxyz":
    setattr(GameDialog, f"on_Meta{_l.upper()}", _make_meta(_l))
del _l


class BTSpeakUI:
    def __init__(self):
        self.app = None
        self.lines: list[str] = []
        self.review_pos: int | None = None    # None = following new output
        self.skip = ""
        self._batch: list[str] = []
        self._batch_handle = None
        self._ui_jobs: "queue.Queue[tuple]" = queue.Queue()
        self.dialog: GameDialog | None = None
        self.hidden = False
        self._thread: threading.Thread | None = None

    # ================================================== lifecycle
    def attach(self, app):
        self.app = app
        host.set_app_context("Alter Aeon")
        self._thread = threading.Thread(target=self._run_dialog, name="btspeak-ui", daemon=True)
        self._thread.start()

    def _run_dialog(self):
        try:
            self.dialog = GameDialog(self)
            self.dialog.run()
        except Exception:
            log.exception("game dialog failed")
        finally:
            self.app.loop.call_soon_threadsafe(setattr, self.app, "quitting", True)

    def poll(self) -> bool:
        """Runs on the dialog thread a few times a second (exit_condition hook)."""
        d = self.dialog
        while True:
            try:
                fn, args, done = self._ui_jobs.get_nowait()
            except queue.Empty:
                break
            try:
                done["result"] = fn(d, *args)
            except Exception as e:
                log.exception("ui job failed")
                done["error"] = e
            finally:
                done["event"].set()
        if d is not None and d.password_field != self.hidden:
            d.password_field = d.password = self.hidden
            d.update_content()
        return bool(self.app and self.app.quitting)

    def _in_ui(self, fn, *args, timeout: float = 600):
        """Run fn(dialog, *args) on the dialog thread and wait for it (called from the loop thread)."""
        if self.dialog is None or threading.current_thread() is self._thread:
            return fn(self.dialog, *args)
        done = {"event": threading.Event()}
        self._ui_jobs.put((fn, args, done))
        if not done["event"].wait(timeout):
            return None
        return done.get("result")

    # ================================================== from the dialog thread
    def command(self, text: str):
        self.review_pos = None
        host.say("", immediate=True)       # a new command cuts off old speech
        self.app.loop.call_soon_threadsafe(self.app.command, text)

    def key(self, name: str) -> bool:
        fut = _call_on_loop(self.app.loop, self.app.key, name)
        if fut is False:
            host.playRejectedAction()
        return True

    def app_execute(self, cmd: str):
        self.app.loop.call_soon_threadsafe(self.app.host.execute, cmd)

    def app_call(self, what: str):
        fn = {"connect": lambda: self.app.loop.create_task(self.app.connect()),
              "disconnect": self.app.disconnect,
              "update": lambda: self.app.loop.create_task(self.app.update_sounds())}[what]
        self.app.loop.call_soon_threadsafe(fn)

    def quit_from_dialog(self, d):
        if dialogs.request_confirmation(gettext("Quit Alter Aeon?"), default=False, stdscr=d.window):
            self.app.loop.call_soon_threadsafe(setattr, self.app, "quitting", True)
            d.close()

    def menu_keys(self, d):
        accs = _call_on_loop(self.app.loop, lambda: dict(self.app.host.accelerators)) or {}
        if not accs:
            return gettext("No key commands are defined.")
        items = sorted(accs.items(), key=lambda kv: _key_label(kv[0], kv[1][0]).lower())
        choices = {k: _key_label(k, v[0]) for k, v in items}
        picked = dialogs.request_choice(choices, gettext("Key commands"), stdscr=d.window)
        if picked is None:
            return None
        self.app.loop.call_soon_threadsafe(self.app.key, picked.key)
        return None

    def review(self, step: int) -> bool:
        if not self.lines:
            host.playRejectedAction()
            return True
        pos = len(self.lines) - 1 if self.review_pos is None else self.review_pos
        new = pos + step
        if new < 0 or new >= len(self.lines):
            host.playRejectedAction()
            new = max(0, min(len(self.lines) - 1, new))
        self.review_pos = new
        host.say_brl(self.lines[new] or gettext("blank"), immediate=True)
        return True

    def review_top(self) -> bool:
        self.review_pos = -1 if self.lines else None
        return self.review(1) if self.lines else True

    def review_bottom(self) -> bool:
        self.review_pos = None
        if self.lines:
            host.say_brl(self.lines[-1], immediate=True)
        return True

    # ================================================== from the loop thread
    @staticmethod
    def _text(text: str) -> str:
        try:
            return text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text

    def show(self, text: str, kind: str):
        if kind == "mud" and self.skip and text.startswith(self.skip):
            text = text[len(self.skip):]
            self.skip = ""
            if not text.strip():
                return
        text = self._text(text)
        self.lines.append(text)
        if len(self.lines) > 3000:
            del self.lines[:500]
            if self.review_pos is not None:
                self.review_pos = max(0, self.review_pos - 500)
        if self.review_pos is not None or not text.strip():
            return                     # reviewing: don't talk over the line being read
        self._queue_speech(text)

    def _queue_speech(self, text: str):
        # Lines arriving together are spoken as one utterance, so the braille
        # display shows the burst and speech isn't chopped up.
        self._batch.append(text)
        if self._batch_handle is None:
            self._batch_handle = self.app.loop.call_later(0.05, self._flush_speech)

    def _flush_speech(self):
        self._batch_handle = None
        if self._batch:
            host.say_brl("\n".join(self._batch))
            self._batch.clear()

    def prompt(self, text: str):
        self.show(text, "prompt")

    def begin_line_skip(self, prefix: str):
        self.skip = prefix

    def speak(self, text: str, interrupt: bool):
        text = self._text(text)
        if interrupt:
            self._batch.clear()
        host.say_brl(text, immediate=interrupt)

    def stop_speech(self):
        self._batch.clear()
        host.say("", immediate=True)

    def status(self, text: str):
        self.show(text, "status")

    def paste(self, text: str):
        self._in_ui(lambda d: d.update_field(self._text(text)), timeout=5)

    def set_hidden_input(self, hidden: bool):
        self.hidden = hidden

    def msgbox(self, msg, title):
        text = f"{title}: {msg}" if title else msg
        self._in_ui(lambda d: dialogs.show_message(self._text(text), stdscr=d.window))
        return "ok"

    def inputbox(self, msg, title, default):
        return self._in_ui(lambda d: dialogs.request_input(self._text(msg or title or "Input"),
                                                           default_text=default or "",
                                                           stdscr=d.window))

    def choose(self, msg, title, items, default):
        choices = {str(k): self._text(v) for k, v in items}
        picked = self._in_ui(lambda d: dialogs.request_choice(choices, self._text(msg or title),
                                                              stdscr=d.window))
        if picked is None:
            return None
        for k, _v in items:
            if str(k) == picked.key:
                return k
        return None


def _call_on_loop(loop, fn, *args, timeout: float = 5):
    """Run fn on the asyncio loop thread and return its result (from another thread)."""
    done = threading.Event()
    box = {}

    def run():
        try:
            box["r"] = fn(*args)
        except Exception:
            log.exception("loop call failed")
            box["r"] = None
        finally:
            done.set()
    loop.call_soon_threadsafe(run)
    done.wait(timeout)
    return box.get("r")
