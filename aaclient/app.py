"""Alter Aeon client: wires the telnet connection, the MUSH-Z host and a UI."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys

from .audio import AudioEngine, PathResolver
from .mushhost import ANSI_RE, Host
from .telnet import TelnetClient
from .updater import Updater

log = logging.getLogger("aaclient")

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = {
    "mushz_dir": os.path.join(HERE, "mushz"),
    "sounds_dir": "",              # e.g. the SD card; empty = MUSH-Z's own folder
    "host": "",                    # empty = take site/port from the world file
    "port": 0,
    "ui": "auto",                  # auto | btspeak | console
    "audio_buffer": 2048,
    # Windows-only or replaced by the device's speech / this app's own review keys
    "skip_plugins": ["MushReader", "sapi_lib", "Winamp", "Summary", "Trace_To_Notepad",
                     "plugin_manager", "plugin_tag", "CaptureMudOutput", "output_functions",
                     "tts_NVDA", "tts_sapi", "tts_eci", "tts_sa", "tts_wineyes", "lua_jfw",
                     "prismav_tts"],
    # next to run.sh, so it's easy to find whichever user the menu runs it as
    "log_file": os.path.join(HERE, "aaclient.log"),
    # MUSH-Z's update server, as `mushz_launcher.exe -v` reports it on Windows
    "update_server": "www.mush-z.com",
    "update_root": "/mush",
    "update_list": "update_everything.lst.gz",
    "update_on_start": True,
}


def load_config(path: str) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


class App:
    def __init__(self, cfg: dict, ui):
        self.cfg = cfg
        self.ui = ui
        mz = os.path.abspath(cfg["mushz_dir"])
        world_dir = os.path.join(mz, "worlds")
        resolver = PathResolver()
        if cfg.get("sounds_dir"):
            resolver.add_remap(os.path.join(world_dir, "alteraeon", "sounds"), cfg["sounds_dir"])
        audio = AudioEngine(resolver, buffer=int(cfg.get("audio_buffer", 2048)))
        self.host = Host(mz, world_dir, os.path.join(world_dir, "plugins", "state"), audio)
        self.host.resolver = resolver
        self.mcl = self._find_world(world_dir)
        self.telnet: TelnetClient | None = None
        self.prompt_spoken = ""
        self.echo_hidden = False      # server turned echo off (telnet)
        self.prompt_hidden = False    # a "Password:" prompt was seen
        self.hidden = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.quitting = False
        h = self.host
        h.on_display = self.ui.show
        h.on_speak = self.ui.speak
        h.on_stop_speech = self.ui.stop_speech
        h.on_send = self._send
        h.on_paste = self.ui.paste
        h.on_connect_request = lambda: self.loop.create_task(self.connect())
        h.on_disconnect_request = self.disconnect
        h.ui_msgbox = self.ui.msgbox
        h.ui_inputbox = self.ui.inputbox
        h.ui_choose = self.ui.choose

    @staticmethod
    def _find_world(world_dir: str) -> str:
        for root, _dirs, files in os.walk(world_dir):
            for f in files:
                if f.lower() == "alter_aeon.mcl":
                    return os.path.join(root, f)
        raise SystemExit(f"alter_aeon.mcl not found under {world_dir}")

    # ------------------------------------------------------------ network
    async def connect(self):
        if self.telnet and self.telnet.connected:
            return
        host = self.cfg.get("host") or self.host.options.get("site") or "www.alteraeon.com"
        port = int(self.cfg.get("port") or self.host.options.get("port") or 3010)
        self.ui.status(f"Connecting to {host} port {port}")
        self.telnet = TelnetClient(self._line, self._prompt, self._set_echo_hidden, self._closed)
        try:
            await self.telnet.connect(host, port)
        except (OSError, asyncio.TimeoutError) as e:
            self.ui.status(f"Could not connect: {e}")
            return
        self.host.connected = True
        for p in self.host.plugins:
            p.call("OnPluginConnect")

    def disconnect(self):
        if self.telnet:
            self.telnet.close()

    # ---------------------------------------------------------- passwords
    _PASSWORD_PROMPT = re.compile(r"password\s*[:?>]?\s*$", re.I)

    def _set_echo_hidden(self, hidden: bool):
        self.echo_hidden = hidden
        self._update_hidden()

    def _check_password_prompt(self, text: str):
        if self._PASSWORD_PROMPT.search(text.strip()) and not self.prompt_hidden:
            self.prompt_hidden = True
            self._update_hidden()

    def _update_hidden(self):
        hidden = self.echo_hidden or self.prompt_hidden
        if hidden != self.hidden:
            self.hidden = hidden
            self.ui.set_hidden_input(hidden)

    def _closed(self):
        was = self.host.connected
        self.host.connected = False
        if was:
            for p in self.host.plugins:
                p.call("OnPluginDisconnect")
            self.ui.status("Disconnected.")

    def _send(self, text: str):
        if self.telnet:
            self.telnet.send_line(text)

    def _line(self, raw: str):
        clean = ANSI_RE.sub("", raw)
        self._check_password_prompt(clean)
        spoken = self.prompt_spoken
        self.prompt_spoken = ""
        self.ui.begin_line_skip(spoken if spoken and clean.startswith(spoken) else "")
        self.host.receive_line(raw)
        self.ui.begin_line_skip("")

    def _prompt(self, raw: str):
        text = ANSI_RE.sub("", raw)
        self._check_password_prompt(text)
        if text and text != self.prompt_spoken:
            new = text[len(self.prompt_spoken):] if text.startswith(self.prompt_spoken) else text
            self.prompt_spoken = text
            if new.strip():
                self.ui.prompt(new)

    # ------------------------------------------------------------ sound test
    def sound_test(self):
        a = self.host.audio
        if not a.ok:
            self.ui.status(f"Sound isn't working: {a.error or 'no audio device'}. Details are in aaclient.log.")
            return
        base = self.host.fixpath(self.host.world_dir + "alteraeon/sounds")
        sample = None
        for root, _dirs, files in os.walk(base):
            for f in sorted(files):
                if f.lower().endswith((".ogg", ".wav")):
                    sample = os.path.join(root, f)
                    break
            if sample:
                break
        if not sample:
            self.ui.status(f"No sound files found in {base}. Run the update from the menu.")
            return
        vid = a.play(sample)
        self.ui.status(f"Master volume {a.master:.0f}. " + (
            f"Playing {os.path.basename(sample)}." if vid else
            f"Couldn't play {os.path.basename(sample)}; see aaclient.log."))

    # ------------------------------------------------------------ updates
    async def update_sounds(self):
        c = self.cfg
        if not (c.get("update_server") and c.get("update_list")):
            self.ui.status("Sound updates are not set up yet.")
            return
        if getattr(self, "_updating", False):
            self.ui.status("An update is already running.")
            return
        self._updating = True
        upd = Updater(self.host.app_dir, self.host.resolver, c["update_server"],
                      c.get("update_root", ""), c["update_list"])
        report = lambda msg: self.loop.call_soon_threadsafe(self.ui.status, msg)
        report("Checking for Mush-Z updates.")
        try:
            await asyncio.to_thread(upd.run, report)
        except Exception as e:
            log.warning("update failed: %s", e)
            self.ui.status("Unable to contact the server for updates. Will try again next time.")
        finally:
            self._updating = False
            self.host.resolver.forget()

    # ------------------------------------------------------------ main
    def command(self, text: str):
        """Called on the loop thread for every line the user enters."""
        if self.hidden:
            # A password goes straight to the game: no aliases, no plugins,
            # no repeat-last-command, no log.
            if self.telnet:
                self.telnet.send_line(text)
            self.prompt_hidden = False
            self._update_hidden()
            return
        if text.strip().lower() in ("/quit", "/exit"):
            self.quitting = True
            return
        if text.strip().lower() == "/soundtest":
            self.sound_test()
            return
        if text.strip().lower() == "/update":
            self.loop.create_task(self.update_sounds())
            return
        if text.strip().lower() == "/connect":
            self.loop.create_task(self.connect())
            return
        self.host.command_entered(text)

    def key(self, name: str) -> bool:
        """A bound key or chord. Returns True if something handled it."""
        acc = self.host.accelerators.get(name.lower())
        if not acc:
            return False
        cmd, send_to, pid = acc
        p = self.host.plugin_by_id(pid) or self.host.world
        self.host.send_to(p, send_to, cmd, f"Accelerator: {name}")
        return True

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.ui.attach(self)
        self.host.load_world(self.mcl, os.path.join(os.path.dirname(os.path.dirname(self.mcl)), "plugins"),
                             set(self.cfg.get("skip_plugins", [])))
        if not self.host.audio.ok:
            self.ui.status(f"Sound isn't working: {self.host.audio.error or 'no audio device'}.")
        if self.cfg.get("update_on_start"):
            self.loop.create_task(self.update_sounds())
        await self.connect()
        tick = 0
        while not self.quitting:
            await asyncio.sleep(0.02)
            self.host.audio.tick()
            tick += 1
            if tick % 5 == 0:
                self.host.tick()
            if tick % 15000 == 0:  # every ~5 minutes
                self.host.save_all_state()
        self.disconnect()
        self.host.close()


WORLD_TEMPLATE = os.path.join(HERE, "world", "alter_aeon.mcl")


def _announce(msg: str):
    print(msg, flush=True)
    try:
        from BTSpeak import host as bt_host
        bt_host.say_brl(msg)
    except Exception:
        pass


def ensure_mushz(cfg: dict) -> bool:
    """Make sure there is a runnable MUSH-Z: download it if absent, add a world file.

    Returns False if the scripts are still missing (no network on first run).
    """
    mz = os.path.abspath(cfg["mushz_dir"])
    for sub in ("worlds/alteraeon/settings", "worlds/plugins/state", "sounds/alteraeon/msp",
                "sounds/alteraeon/custom", "logs"):
        os.makedirs(os.path.join(mz, sub), exist_ok=True)
    if not os.path.exists(os.path.join(mz, "lua", "mushz", "start.lua")):
        _announce("Downloading Mush-Z for the first time. This takes a while.")
        update_only(cfg)
    have_world = any(f.lower() == "alter_aeon.mcl"
                     for _r, _d, files in os.walk(os.path.join(mz, "worlds")) for f in files)
    if not have_world:
        import shutil
        shutil.copy(WORLD_TEMPLATE, os.path.join(mz, "worlds", "alteraeon", "alter_aeon.mcl"))
    return os.path.exists(os.path.join(mz, "lua", "mushz", "start.lua"))


def update_only(cfg: dict) -> int:
    """Fetch everything the MUSH-Z update list has that this install lacks."""
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    resolver = PathResolver()
    mz = os.path.abspath(cfg["mushz_dir"])
    if cfg.get("sounds_dir"):
        os.makedirs(cfg["sounds_dir"], exist_ok=True)
        resolver.add_remap(os.path.join(mz, "worlds", "alteraeon", "sounds"), cfg["sounds_dir"])
    upd = Updater(mz, resolver, cfg["update_server"], cfg.get("update_root", ""), cfg["update_list"])
    upd.report_every = 250
    _announce("Checking for Mush-Z updates.")
    try:
        ok, failed = upd.run(_announce)
    except Exception as e:
        print(f"Unable to contact the update server: {e}", flush=True)
        return 1
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Alter Aeon client running MUSH-Z")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--ui", choices=["auto", "btspeak", "console"])
    ap.add_argument("--update", action="store_true",
                    help="download new and missing MUSH-Z files (sounds included), then exit")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.update:
        os.makedirs(cfg["mushz_dir"], exist_ok=True)
        code = update_only(cfg)
        ensure_mushz(cfg)
        return code
    if not ensure_mushz(cfg):
        _announce("Mush-Z couldn't be downloaded. Check the network connection and try again.")
        return 1
    if args.ui:
        cfg["ui"] = args.ui
    os.makedirs(os.path.dirname(os.path.abspath(cfg["log_file"])), exist_ok=True)
    logging.basicConfig(filename=cfg["log_file"], level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ui_kind = cfg["ui"]
    if ui_kind == "auto":
        try:
            import BTSpeak  # noqa: F401
            ui_kind = "btspeak"
        except ImportError:
            ui_kind = "console"
    if ui_kind == "btspeak":
        from .ui_btspeak import BTSpeakUI
        ui = BTSpeakUI()
    else:
        from .ui_console import ConsoleUI
        ui = ConsoleUI()
    app = App(cfg, ui)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        app.host.close()


if __name__ == "__main__":
    sys.exit(main())
