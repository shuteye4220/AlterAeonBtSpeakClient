"""Plain terminal front end, for testing on any Linux box (Orca reads the terminal)."""
from __future__ import annotations

import sys
import threading


class ConsoleUI:
    def __init__(self):
        self.app = None
        self.hidden = False
        self.skip = ""

    def attach(self, app):
        self.app = app
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in sys.stdin:
            self.app.loop.call_soon_threadsafe(self.app.command, line.rstrip("\n"))
        self.app.loop.call_soon_threadsafe(setattr, self.app, "quitting", True)

    # console-only commands for testing the update step

    @staticmethod
    def _out(text: str):
        # MUD text is latin-1-decoded bytes; show it as UTF-8 where it is.
        try:
            text = text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    def show(self, text: str, kind: str):
        # A prompt already printed shouldn't be repeated when its line completes.
        if kind == "mud" and self.skip and text.startswith(self.skip):
            text = text[len(self.skip):]
            self.skip = ""
            if not text.strip():
                return
        self._out(text)

    def prompt(self, text: str):
        self._out(text)

    def begin_line_skip(self, prefix: str):
        self.skip = prefix

    def speak(self, text: str, interrupt: bool):
        self._out(text)

    def stop_speech(self):
        pass

    def status(self, text: str):
        self._out(text)

    def paste(self, text: str):
        self._out(f"(command line: {text})")

    def set_hidden_input(self, hidden: bool):
        self.hidden = hidden

    def msgbox(self, msg, title):
        self._out(f"{title}: {msg}" if title else msg)
        return "ok"

    def inputbox(self, msg, title, default):
        self._out(f"{title}: {msg} (not supported in console mode)")
        return None

    def choose(self, msg, title, items, default):
        self._out(f"{title}: {msg} (not supported in console mode)")
        return None
