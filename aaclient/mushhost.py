"""A MUSHclient look-alike that runs MUSH-Z's Lua plugins unchanged.

Each plugin (and the world) gets its own Lua 5.1 state, as in MUSHclient.
Triggers, aliases and timers live in Python; their scripts run in Lua.

Strings cross into Lua as latin-1, so every byte the MUD sends reaches the
Lua code exactly as MUSHclient would have passed it on.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from typing import Callable

from lupa import lua51

from . import xmlload
from .audio import AudioEngine, PathResolver

log = logging.getLogger(__name__)

PRELUDE = os.path.join(os.path.dirname(__file__), "lua_prelude.lua")

E_OK = 0
E_TRIGGER_NOT_FOUND = 30005
E_ALIAS_NOT_FOUND = 30010
E_TIMER_NOT_FOUND = 30017
E_VARIABLE_NOT_FOUND = 30019
E_BAD_REGEX = 30021
E_UNKNOWN_OPTION = 30025
E_NO_SUCH_PLUGIN = 30034
E_NO_SUCH_ROUTINE = 30036
E_INVALID_LABEL = 30008
E_ALREADY_EXISTS = 30006

_LABEL_RE = re.compile(r"^[A-Za-z_][\w]*$")
_PCRE_FIXES = [
    (re.compile(r"\(\?P&lt;"), "(?P<"),
    (re.compile(r"\\h"), r"[ \t]"),
    (re.compile(r"\(\?<(?=[A-Za-z_])"), "(?P<"),  # (?<name>...) PCRE style
]

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")

# MUSHclient's default ANSI palette, as BGR integers (0x00BBGGRR) like its colour values.
_ANSI_NORMAL = [0x000000, 0x000080, 0x008000, 0x008080, 0x800000, 0x800080, 0x808000, 0xC0C0C0]
_ANSI_BOLD = [0x808080, 0x0000FF, 0x00FF00, 0x00FFFF, 0xFF0000, 0xFF00FF, 0xFFFF00, 0xFFFFFF]
_DEFAULT_FG, _DEFAULT_BG = 0xC0C0C0, 0x000000


def _xterm256(n: int) -> int:
    if n < 8:
        return _ANSI_NORMAL[n]
    if n < 16:
        return _ANSI_BOLD[n - 8]
    if n < 232:
        n -= 16
        r, g, b = (n // 36) % 6, (n // 6) % 6, n % 6
        conv = [0, 95, 135, 175, 215, 255]
        return conv[r] | conv[g] << 8 | conv[b] << 16
    v = 8 + (n - 232) * 10
    return v | v << 8 | v << 16


def ansi_styles(raw: str) -> tuple[str, list[dict]]:
    """Split a line into plain text and MUSHclient-style runs (text, colours, style bits)."""
    runs: list[dict] = []
    fg_idx, fg, bg, bold, style = None, _DEFAULT_FG, _DEFAULT_BG, False, 0
    pos = 0

    def emit(text):
        if text:
            colour = _ANSI_BOLD[fg_idx] if (bold and fg_idx is not None) else fg
            back, front = (colour, bg) if style & 8 else (bg, colour)
            runs.append({"text": text, "length": len(text), "textcolour": front,
                         "backcolour": back, "style": style | (1 if bold else 0)})

    for m in _SGR_RE.finditer(raw):
        emit(ANSI_RE.sub("", raw[pos:m.start()]))
        pos = m.end()
        codes = [int(c) if c.isdigit() else 0 for c in (m.group(1) or "0").split(";")]
        i = 0
        while i < len(codes):
            c = codes[i]
            if c == 0:
                fg_idx, fg, bg, bold, style = None, _DEFAULT_FG, _DEFAULT_BG, False, 0
            elif c == 1:
                bold = True
            elif c == 22:
                bold = False
            elif c == 4:
                style |= 2
            elif c == 5:
                style |= 4
            elif c == 7:
                style |= 8
            elif c in (24, 25, 27):
                style &= ~{24: 2, 25: 4, 27: 8}[c]
            elif 30 <= c <= 37:
                fg_idx, fg = c - 30, _ANSI_NORMAL[c - 30]
            elif 90 <= c <= 97:
                fg_idx, fg = None, _ANSI_BOLD[c - 90]
            elif c == 39:
                fg_idx, fg = None, _DEFAULT_FG
            elif 40 <= c <= 47:
                bg = _ANSI_NORMAL[c - 40]
            elif 100 <= c <= 107:
                bg = _ANSI_BOLD[c - 100]
            elif c == 49:
                bg = _DEFAULT_BG
            elif c in (38, 48) and i + 1 < len(codes):
                val = None
                if codes[i + 1] == 5 and i + 2 < len(codes):
                    val, i = _xterm256(codes[i + 2]), i + 2
                elif codes[i + 1] == 2 and i + 4 < len(codes):
                    r, g_, b = codes[i + 2:i + 5]
                    val, i = r | g_ << 8 | b << 16, i + 4
                if val is not None:
                    if c == 38:
                        fg_idx, fg = None, val
                    else:
                        bg = val
            i += 1
    emit(ANSI_RE.sub("", raw[pos:]))
    text = "".join(r["text"] for r in runs)
    if not runs:
        runs.append({"text": "", "length": 0, "textcolour": _DEFAULT_FG,
                     "backcolour": _DEFAULT_BG, "style": 0})
    return text, runs


def lua_str(v) -> str:
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return repr(v)
    return str(v)


def truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("y", "yes", "1", "true")
    return bool(v)


def to_pcre(pattern: str) -> str:
    for rx, rep in _PCRE_FIXES:
        pattern = rx.sub(rep, pattern)
    return pattern


def wildcard_to_regex(match: str) -> str:
    out = []
    for ch in match:
        out.append("(.*?)" if ch == "*" else re.escape(ch))
    return "^" + "".join(out) + "$"


class Variables(dict):
    """Plugin variables; counts changes so @variable patterns know to recompile."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.version = 0

    def __setitem__(self, k, v):
        if self.get(k) != v:
            self.version += 1
        super().__setitem__(k, v)

    def __delitem__(self, k):
        self.version += 1
        super().__delitem__(k)

    def pop(self, k, *default):
        if k in self:
            self.version += 1
        return super().pop(k, *default)

    def update(self, *a, **k):
        self.version += 1
        super().update(*a, **k)

    def clear(self):
        self.version += 1
        super().clear()


# ------------------------------------------------------------------- items
class Matchable:
    KIND = "item"

    def __init__(self, plugin: "Plugin", d: dict):
        self.plugin = plugin
        self.d = dict(d)
        self.name = d.get("name") or ""
        self._rx = None
        self._var_version = -1
        self.compile()

    def __getattr__(self, k):
        try:
            return self.__dict__["d"][k]
        except KeyError:
            raise AttributeError(k)

    def compile(self):
        pat = self.d.get("match", "")
        if self.d.get("expand_variables"):
            # MUSHclient expands @variables when matching, not when the trigger is
            # made: MUSH-Z sets them after importing the triggers that use them.
            self._var_version = self.plugin.variables.version
            pat = self.plugin.expand_vars(pat, regex=bool(self.d.get("regexp")))
        src = to_pcre(pat) if self.d.get("regexp") else wildcard_to_regex(pat)
        flags = re.IGNORECASE if self.d.get("ignore_case") else 0
        if self.d.get("multi_line"):
            flags |= re.MULTILINE
        try:
            self._rx = re.compile(src, flags)
        except re.error as e:
            log.warning("%s %s/%s: bad pattern %r: %s", self.KIND, self.plugin.name,
                        self.name, pat, e)
            self._rx = None

    def match(self, text: str):
        if not self.d.get("enabled"):
            return None
        if self.d.get("expand_variables") and self._var_version != self.plugin.variables.version:
            self.compile()
        if self._rx is None:
            return None
        return self._rx.search(text)

    def wildcards(self, m) -> dict:
        w = {0: m.group(0)}
        for i, g in enumerate(m.groups(), start=1):
            w[i] = g if g is not None else ""
        for k, g in m.groupdict().items():
            w[k] = g if g is not None else ""
        if self.d.get("lowercase_wildcard"):
            w = {k: v.lower() for k, v in w.items()}
        return w


class Trigger(Matchable):
    KIND = "trigger"


class Alias(Matchable):
    KIND = "alias"


class Timer:
    def __init__(self, plugin: "Plugin", d: dict):
        self.plugin = plugin
        self.d = dict(d)
        self.name = d.get("name") or ""
        self.reset()

    def __getattr__(self, k):
        try:
            return self.__dict__["d"][k]
        except KeyError:
            raise AttributeError(k)

    def interval(self) -> float:
        d = self.d
        return float(d.get("hour", 0)) * 3600 + float(d.get("minute", 0)) * 60 + float(d.get("second", 0))

    def reset(self):
        iv = self.interval()
        if self.d.get("at_time"):
            lt = time.localtime()
            today = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
            t = today + iv
            if t <= time.time():
                t += 86400
            self.next_fire = time.monotonic() + (t - time.time())
        else:
            self.next_fire = time.monotonic() + max(iv, 0.05)


# ----------------------------------------------------------------- plugins
class Plugin:
    def __init__(self, host: "Host", pid: str, name: str, path: str = "", info: dict | None = None):
        self.host = host
        self.id = pid
        self.name = name
        self.path = path
        self.info = info or {}
        self.enabled = True
        self.sequence = int(float(self.info.get("sequence", 0) or 0))
        self.save_state = truthy(self.info.get("save_state", "n"))
        self.triggers: "OrderedDict[str, Trigger]" = OrderedDict()
        self.aliases: "OrderedDict[str, Alias]" = OrderedDict()
        self.timers: "OrderedDict[str, Timer]" = OrderedDict()
        self.variables: Variables = Variables()
        self._anon = 0
        self._sorted_triggers: list[Trigger] | None = None
        self._sorted_aliases: list[Alias] | None = None
        self._chunk_cache: "OrderedDict[str, object]" = OrderedDict()
        self.lua = lua51.LuaRuntime(encoding="latin-1", unpack_returned_tuples=True,
                                    register_eval=False)
        host.install_api(self)

    # -- items ---------------------------------------------------------
    def _key(self, name: str) -> str:
        if name:
            return name.lower()
        self._anon += 1
        return f"*anon{self._anon}"

    def add_trigger(self, d: dict) -> Trigger:
        t = Trigger(self, d)
        self.triggers[self._key(t.name)] = t
        self._sorted_triggers = None
        return t

    def add_alias(self, d: dict) -> Alias:
        a = Alias(self, d)
        self.aliases[self._key(a.name)] = a
        self._sorted_aliases = None
        return a

    def add_timer(self, d: dict) -> Timer:
        t = Timer(self, d)
        self.timers[self._key(t.name)] = t
        return t

    def sorted_triggers(self) -> list[Trigger]:
        if self._sorted_triggers is None:
            self._sorted_triggers = sorted(self.triggers.values(), key=lambda t: t.d.get("sequence", 100))
        return self._sorted_triggers

    def sorted_aliases(self) -> list[Alias]:
        if self._sorted_aliases is None:
            self._sorted_aliases = sorted(self.aliases.values(), key=lambda a: a.d.get("sequence", 100))
        return self._sorted_aliases

    def changed(self):
        self._sorted_triggers = None
        self._sorted_aliases = None

    def expand_vars(self, text: str, regex: bool = False) -> str:
        def rep(m):
            v = self.variables.get(m.group(2), "")
            return re.escape(v) if regex and not m.group(1) else v
        return re.sub(r"@(!?)([A-Za-z_]\w*)", rep, text)

    # -- running Lua ---------------------------------------------------
    def run_code(self, code: str, chunkname: str = "script"):
        if not code.strip():
            return
        fn = self._chunk_cache.get(code)
        if fn is None:
            loader = self.lua.globals().loadstring
            res = loader(code, "=" + chunkname)
            fn, err = (res[0], res[1]) if isinstance(res, tuple) else (res, None)
            if fn is None:
                self.host.script_error(self, chunkname, err)
                return
            self._chunk_cache[code] = fn
            if len(self._chunk_cache) > 400:
                self._chunk_cache.popitem(last=False)
        else:
            self._chunk_cache.move_to_end(code)
        try:
            fn()
        except Exception as e:
            self.host.script_error(self, chunkname, e)

    def find_function(self, name: str):
        obj = self.lua.globals()
        for part in name.split("."):
            try:
                obj = obj[part]
            except Exception:
                return None
            if obj is None:
                return None
        return obj

    def call(self, name: str, *args, quiet_missing: bool = True):
        fn = self.find_function(name)
        if fn is None:
            if not quiet_missing:
                self.host.script_error(self, name, "function not found")
            return None
        try:
            return fn(*args)
        except Exception as e:
            self.host.script_error(self, name, e)
            return None

    def wildcard_table(self, w: dict):
        return self.lua.table_from(w)


# -------------------------------------------------------------------- host
class Host:
    """Owns plugins, routes text between the MUD, the scripts and the UI."""

    def __init__(self, app_dir: str, world_dir: str, state_dir: str,
                 audio: AudioEngine | None = None, world_id: str = ""):
        self.app_dir = os.path.abspath(app_dir).rstrip("/") + "/"
        self.world_dir = os.path.abspath(world_dir).rstrip("/") + "/"
        self.state_dir = os.path.abspath(state_dir).rstrip("/") + "/"
        # One resolver for scripts and sound alike, so the SD-card redirect
        # applies to playing a sound as well as to checking that it exists.
        self.resolver = audio.resolver if audio else PathResolver()
        self.audio = audio or AudioEngine(self.resolver)
        self.world_id = world_id or uuid.uuid4().hex[:24]
        self.world_info: dict = {}
        self.world_name = "world"
        self.plugins: list[Plugin] = []
        self.world: Plugin | None = None
        self.options = {"enable_triggers": 1, "enable_timers": 1, "enable_aliases": 1,
                        "enable_scripts": 1, "command_stack_character": ";",
                        "enable_command_stack": 1, "speed_walk_prefix": ".",
                        "enable_speed_walk": 1, "port": 3010, "site": "",
                        "display_my_input": 1, "log_script_errors": 1}
        self.connected = False
        self.accelerators: dict[str, tuple[str, int]] = {}
        self.notepads: dict[str, str] = {}
        self.clipboard = ""
        self.output: list[str] = []      # displayed lines, for review
        self.recent_raw: list[str] = []  # last lines received, for multi-line triggers
        self.partial = ""                # Tell()/ColourTell() line being built
        self._unique = 0
        self._rex: dict[int, re.Pattern] = {}
        self._in_execute = 0
        self._rex_ids: dict[tuple, int] = {}
        self._simulate_depth = 0
        # MSP sound downloads (server-supplied URLs) may only come from here
        self.download_domains = ["alteraeon.com"]
        # UI hooks, replaced by the app
        self.on_display: Callable[[str, str], None] = lambda text, kind: print(text)
        self.on_speak: Callable[[str, bool], None] = lambda text, interrupt: None
        self.on_stop_speech: Callable[[], None] = lambda: None
        self.on_send: Callable[[str], None] = lambda text: log.info("SEND %s", text)
        self.on_paste: Callable[[str], None] = lambda text: None
        self.on_connect_request: Callable[[], None] = lambda: None
        self.on_disconnect_request: Callable[[], None] = lambda: None
        self.ui_msgbox = None
        self.ui_inputbox = None
        self.ui_choose = None
        with open(PRELUDE, encoding="utf-8") as f:
            self._prelude = f.read()

    # ================================================================ load
    def load_world(self, mcl_path: str, plugins_dir: str, skip: set[str] = frozenset()):
        data = xmlload.load_world_file(mcl_path)
        if data is None:
            raise RuntimeError(f"cannot read {mcl_path}")
        self.world_info = data["info"]
        self.world_name = self.world_info.get("name", "world")
        self.world_id = self.world_info.get("id", self.world_id)
        for k in ("site", "port", "command_stack_character", "speed_walk_prefix"):
            if k in self.world_info:
                self.options[k] = self.world_info[k]
        for k in ("enable_command_stack", "enable_speed_walk"):
            if k in self.world_info:
                self.options[k] = 1 if truthy(self.world_info[k]) else 0
        w = Plugin(self, "", "World", mcl_path, {"sequence": "0"})
        self.world = w
        w.variables.update(data["variables"])
        saved = os.path.join(self.state_dir, "world-variables.xml")
        w.variables.update(xmlload.load_state_file(saved))
        self._add_items(w, data)
        self.plugins.append(w)
        for inc in data["includes"]:
            if not inc["plugin"]:
                continue
            name = inc["name"]
            if os.path.splitext(os.path.basename(name))[0].lower() in {s.lower() for s in skip}:
                log.info("skipping plugin %s", name)
                continue
            path = self.resolver.resolve(os.path.join(plugins_dir, name))
            if path:
                self.load_plugin(path)
            else:
                log.warning("plugin %s not found", name)
        self._sort_plugins()

    def _sort_plugins(self):
        # Negative-sequence plugins, then the world, then the rest (MUSHclient order).
        self.plugins.sort(key=lambda p: (p.sequence, 0 if p is self.world else 1))

    def load_plugin(self, path: str) -> Plugin | None:
        data = xmlload.load_plugin_file(path)
        if data is None:
            return None
        info = data["info"]
        pid = info.get("id", "").lower()
        if any(p.id == pid for p in self.plugins if pid):
            log.warning("plugin %s already loaded", pid)
            return None
        p = Plugin(self, pid, info.get("name", os.path.basename(path)), path, info)
        p.variables.update(data["variables"])
        if p.save_state:
            p.variables.update(xmlload.load_state_file(self.state_path(p)))
        self._add_items(p, data)
        self.plugins.append(p)
        self._sort_plugins()
        for i, code in enumerate(data["scripts"]):
            p.run_code(code, f"Plugin {p.name}" + (f" script {i}" if i else ""))
        p.call("OnPluginInstall")
        log.info("loaded plugin %s (%d triggers, %d aliases, %d timers)", p.name,
                 len(p.triggers), len(p.aliases), len(p.timers))
        return p

    def _add_items(self, p: Plugin, data: dict):
        for d in data["triggers"]:
            p.add_trigger(d)
        for d in data["aliases"]:
            p.add_alias(d)
        for d in data["timers"]:
            p.add_timer(d)

    def state_path(self, p: Plugin) -> str:
        return os.path.join(self.state_dir, f"{self.world_id}-{p.id}-state.xml")

    def save_all_state(self):
        for p in self.plugins:
            if p is self.world:
                xmlload.save_state_file(os.path.join(self.state_dir, "world-variables.xml"),
                                        "World", self.world_name, p.variables)
                continue
            p.call("OnPluginSaveState")
            if p.save_state:
                try:
                    xmlload.save_state_file(self.state_path(p), p.name, self.world_name, p.variables)
                except OSError as e:
                    log.error("saving state for %s: %s", p.name, e)

    def close(self):
        for p in self.plugins:
            p.call("OnPluginClose")
        self.save_all_state()
        self.audio.free()

    # ============================================================ output
    def script_error(self, plugin: Plugin, where: str, err):
        msg = f"Script error in {plugin.name} ({where}): {err}"
        log.error(msg)
        self.display(msg, "error")

    def display(self, text: str, kind: str = "note"):
        """Show a finished line to the user (spoken by the UI)."""
        self.output.append(text)
        if len(self.output) > 5000:
            del self.output[:1000]
        self.on_display(text, kind)

    def note(self, text: str):
        text = self.partial + text
        self.partial = ""
        for line in text.split("\n"):
            self.display(line.rstrip("\r"), "note")

    def tell(self, text: str):
        # A newline inside Tell() ends the line (MUSH-Z's styleNote ends with Tell("\n")).
        self.partial += text
        while "\n" in self.partial:
            line, self.partial = self.partial.split("\n", 1)
            self.display(line.rstrip("\r"), "note")

    # ============================================================ input
    def receive_line(self, raw: str):
        """A complete line from the MUD (ANSI still present)."""
        line, styles = ansi_styles(raw.rstrip("\r"))
        line = line.rstrip("\r")
        self.recent_raw.append(line)
        if len(self.recent_raw) > 200:
            del self.recent_raw[:100]
        omit = False
        deferred: list[tuple] = []
        if self.options["enable_triggers"]:
            for p in list(self.plugins):
                if not p.enabled:
                    continue
                omit |= self._match_triggers(p, line, deferred, styles)
        if not omit:
            self.display(line, "mud")
            for p in self.plugins:
                if p is not self.world and p.enabled:
                    fn = p.find_function("OnPluginScreendraw")
                    if fn is not None:
                        try:
                            fn(0, 0, line)
                        except Exception as e:
                            self.script_error(p, "OnPluginScreendraw", e)
        for action in deferred:
            self._run_deferred(*action, styles=styles)

    def _match_triggers(self, p: Plugin, line: str, deferred: list, styles=()) -> bool:
        omit = False
        for t in p.sorted_triggers():
            if not t.d.get("enabled"):
                continue
            text = line
            if t.d.get("multi_line") and t.d.get("lines_to_match", 0) > 1:
                text = "\n".join(self.recent_raw[-t.d["lines_to_match"]:])
            m = t.match(text)
            if not m:
                continue
            w = t.wildcards(m)
            if t.d.get("omit_from_output"):
                omit = True
            send = t.d.get("send", "")
            st = t.d.get("send_to", 0)
            if send:
                text_to_send = self.substitute(p, send, w, t.d.get("expand_variables"))
                if st == 14:
                    deferred.append(("send", p, t, text_to_send, st, line, w))
                else:
                    if st == 12:
                        self._set_trigger_styles(p, styles)
                    self.send_to(p, st, text_to_send, f"Trigger: {t.name or t.d.get('match')}")
            if t.d.get("sound"):
                self.api_sound(p, t.d["sound"])
            if t.d.get("script"):
                deferred.append(("script", p, t, None, None, line, w))
            if t.d.get("one_shot"):
                self._delete_item(p.triggers, t)
                p.changed()
            if not t.d.get("keep_evaluating"):
                break
        return omit

    def _run_deferred(self, kind, p, t, text, st, line, w, styles=()):
        if kind == "send":
            self._set_trigger_styles(p, styles)
            self.send_to(p, st, text, f"Trigger: {t.name or t.d.get('match')}")
            return
        fn = p.find_function(t.d["script"])
        if fn is None:
            self.script_error(p, t.d["script"], "trigger script function not found")
            return
        try:
            # MUSHclient passes the line's style runs as a 4th argument
            fn(t.name, line, p.wildcard_table(w), p.lua.table_from(list(styles), recursive=True))
        except Exception as e:
            self.script_error(p, t.d["script"], e)

    @staticmethod
    def _set_trigger_styles(p: Plugin, styles):
        """MUSHclient gives a trigger's send-to-script code the line's style runs
        in the global TriggerStyleRuns."""
        p.lua.globals()["TriggerStyleRuns"] = p.lua.table_from(list(styles), recursive=True)

    @staticmethod
    def _delete_item(table: OrderedDict, item):
        for k, v in list(table.items()):
            if v is item:
                del table[k]

    def substitute(self, p: Plugin, text: str, w: dict, expand: bool = False) -> str:
        def rep(m):
            s = m.group(1)
            if s == "%":
                return "%"
            if s.startswith("<"):
                return str(w.get(s[1:-1], ""))
            n = int(s)
            return str(w.get(n, ""))
        out = re.sub(r"%(%|\d|<[A-Za-z_]\w*>)", rep, text)
        if expand:
            out = p.expand_vars(out)
        return out

    # ============================================================ sending
    def send_to(self, p: Plugin, send_to: int, text: str, label: str = ""):
        st = int(send_to or 0)
        if st in (12, 14):
            p.run_code(text, label or "send")
        elif st in (0, 8, 13):
            for line in text.split("\n"):
                if line.strip() or st == 0:
                    self.send(line)
        elif st == 10:
            for line in text.split("\n"):
                if line.strip():
                    self.execute(line)
        elif st == 2:
            self.note(text)
        elif st == 1:
            self.on_paste(text)
        elif st in (4, 5, 7):
            title = label or "notepad"
            if st == 5:
                self.notepads[title] = self.notepads.get(title, "") + text
            else:
                self.notepads[title] = text
        elif st == 9:
            p.variables[label or "variable"] = text
        elif st == 11:
            self.send_speedwalk(text)
        # 3 (status) and 6 (log) are ignored

    def send(self, text: str, echo: bool = True):
        if not self.connected:
            self.display("You are not connected.", "note")
            return
        for p in self.plugins:
            if p is self.world or not p.enabled:
                continue
            fn = p.find_function("OnPluginSend")
            if fn is not None:
                try:
                    if fn(text) is False:
                        return
                except Exception as e:
                    self.script_error(p, "OnPluginSend", e)
        self.on_send(text)
        for p in self.plugins:
            if p is not self.world and p.enabled:
                fn = p.find_function("OnPluginSent")
                if fn is not None:
                    try:
                        fn(text)
                    except Exception as e:
                        self.script_error(p, "OnPluginSent", e)

    def send_speedwalk(self, text: str):
        for cmd in self.expand_speedwalk(text):
            self.send(cmd)

    @staticmethod
    def expand_speedwalk(text: str) -> list[str]:
        dirs = {"n": "north", "s": "south", "e": "east", "w": "west", "u": "up", "d": "down",
                "f": None}
        out = []
        for m in re.finditer(r"(\d*)\s*(\([^)]*\)|[nsewud]{1,2})", text, re.I):
            count = int(m.group(1) or 1)
            tok = m.group(2)
            if tok.startswith("("):
                cmd = tok[1:-1].split("/")[0]
            else:
                cmd = {"ne": "northeast", "nw": "northwest", "se": "southeast",
                       "sw": "southwest"}.get(tok.lower()) or dirs.get(tok.lower()[0], tok)
            out.extend([cmd] * min(count, 50))
        return out

    def command_entered(self, text: str):
        """What the user typed and pressed Enter on."""
        for p in self.plugins:
            if p is self.world or not p.enabled:
                continue
            fn = p.find_function("OnPluginCommandEntered")
            if fn is not None:
                try:
                    r = fn(text)
                    if isinstance(r, str):
                        text = r
                except Exception as e:
                    self.script_error(p, "OnPluginCommandEntered", e)
        if text == "\t":  # MUSHclient convention: plugin swallowed the command
            return
        self.execute(text)

    def execute(self, text: str):
        """Process a command as if typed: stacking, speedwalk, aliases, then send."""
        self._in_execute += 1
        try:
            if self._in_execute > 20:
                self.display("Alias recursion too deep; command dropped.", "error")
                return
            sep = str(self.options.get("command_stack_character") or ";")
            if self.options.get("enable_command_stack") and sep and sep in text:
                parts = [s.replace("\x00", sep) for s in text.replace(sep + sep, "\x00").split(sep)]
            else:
                parts = [text]
            for part in parts:
                self._execute_one(part)
        finally:
            self._in_execute -= 1

    def _execute_one(self, text: str):
        for p in self.plugins:
            if p is self.world or not p.enabled:
                continue
            fn = p.find_function("OnPluginCommand")
            if fn is not None:
                try:
                    if fn(text) is False:
                        return
                except Exception as e:
                    self.script_error(p, "OnPluginCommand", e)
        swp = str(self.options.get("speed_walk_prefix") or "")
        if self.options.get("enable_speed_walk") and swp and text.startswith(swp) and len(text) > len(swp):
            self.send_speedwalk(text[len(swp):])
            return
        if self._builtin_alias(text):
            return
        matched = False
        if self.options["enable_aliases"]:
            for p in list(self.plugins):
                if not p.enabled:
                    continue
                for a in p.sorted_aliases():
                    m = a.match(text)
                    if not m:
                        continue
                    matched = True
                    w = a.wildcards(m)
                    send = a.d.get("send", "")
                    if send:
                        self.send_to(p, a.d.get("send_to", 0),
                                     self.substitute(p, send, w, a.d.get("expand_variables")),
                                     f"Alias: {a.name or a.d.get('match')}")
                    if a.d.get("script"):
                        fn = p.find_function(a.d["script"])
                        if fn is None:
                            self.script_error(p, a.d["script"], "alias script function not found")
                        else:
                            try:
                                fn(a.name, text, p.wildcard_table(w))
                            except Exception as e:
                                self.script_error(p, a.d["script"], e)
                    if a.d.get("one_shot"):
                        self._delete_item(p.aliases, a)
                        p.changed()
                    if not a.d.get("keep_evaluating"):
                        break
        if not matched:
            self.send(text)

    # Speech plugins (sapi_lib, MushReader) are replaced by the device's speech.
    def _builtin_alias(self, text: str) -> bool:
        low = text.strip().lower()
        for prefix, interrupt in (("tts_interrupt ", True), ("sapi_interrupt ", True),
                                  ("tts_note ", False), ("sapi_note ", False), ("sapi ", False)):
            if low.startswith(prefix):
                self.on_speak(text.strip()[len(prefix):], interrupt)
                return True
        if low in ("tts_stop", "sapi_stop"):
            self.on_stop_speech()
            return True
        return False

    # ============================================================ timers
    def tick(self):
        if not self.options["enable_timers"]:
            return
        now = time.monotonic()
        for p in list(self.plugins):
            if not p.enabled:
                continue
            for key, t in list(p.timers.items()):
                if not t.d.get("enabled") or now < t.next_fire:
                    continue
                if not self.connected and not t.d.get("active_closed"):
                    t.reset()
                    continue
                if t.d.get("one_shot"):
                    p.timers.pop(key, None)
                else:
                    t.reset()
                send = t.d.get("send", "")
                if send:
                    self.send_to(p, t.d.get("send_to", 0), send, f"Timer: {t.name}")
                if t.d.get("script"):
                    p.call(t.d["script"], t.name, quiet_missing=False)

    # ============================================================ helpers
    def fixpath(self, path: str) -> str:
        path = path.replace("\\", "/")
        m = re.match(r"^[A-Za-z]:/", path)
        if m:
            path = self.app_dir + path[3:]
        path = self.resolver.remap(path)
        resolved = self.resolver.resolve(path)
        if resolved:
            return resolved
        # Doesn't exist yet: resolve the directory part so new files land in
        # the real (case-correct) folder.
        d, base = os.path.split(path)
        rd = self.resolver.resolve(d) if d else None
        return os.path.join(rd, base) if rd else path

    def writable_roots(self) -> list[str]:
        roots = [self.app_dir, self.state_dir, "/tmp/"]
        roots += [t for _p, t in self.resolver.remaps]
        return [os.path.realpath(r) for r in roots]

    def fixpath_write(self, path: str):
        """Like fixpath, but scripts may only write inside the MUSH-Z folders.

        MUD text can end up inside trigger scripts (MUSHclient's %1), so this
        keeps a hostile line from touching anything else in the home folder.
        """
        fixed = self.fixpath(path)
        real = os.path.realpath(fixed)
        for r in self.writable_roots():
            if real == r or real.startswith(r.rstrip("/") + "/"):
                return fixed
        log.warning("blocked write outside MUSH-Z folders: %s", fixed)
        return None, "writing outside the MUSH-Z folders is not allowed"

    def plugin_by_id(self, pid) -> Plugin | None:
        pid = (pid or "").lower()
        if pid == "":
            return self.world
        for p in self.plugins:
            if p.id == pid:
                return p
        return None

    def unique(self) -> int:
        self._unique += 1
        return self._unique

    # ============================================================ API
    def install_api(self, p: Plugin):
        L = p.lua
        g = L.globals()
        host = self
        tbl = L.table_from

        def ret_list(items):
            return tbl(list(items)) if items else None

        api: dict[str, Callable] = {}

        def reg(fn):
            api[fn.__name__] = fn
            return fn

        # --- output
        @reg
        def Note(*a):
            host.note("".join(lua_str(x) for x in a))

        @reg
        def Tell(*a):
            host.tell("".join(lua_str(x) for x in a))

        @reg
        def ColourNote(*a):
            host.note("".join(lua_str(a[i]) for i in range(2, len(a), 3)))

        @reg
        def ColourTell(*a):
            host.tell("".join(lua_str(a[i]) for i in range(2, len(a), 3)))

        @reg
        def AnsiNote(*a):
            host.note(ANSI_RE.sub("", "".join(lua_str(x) for x in a)))

        api["print"] = lambda *a: host.note(" ".join(lua_str(x) for x in a))
        api["NoteStyle"] = lambda *a: None
        api["NoteColourFore"] = lambda *a: None
        api["SetNoteColourFore"] = lambda *a: None
        api["SetNoteColourBack"] = lambda *a: None
        api["SetNoteColour"] = lambda *a: None
        api["GetNoteColourFore"] = lambda *a: 0xFFFFFF
        api["GetNoteColourBack"] = lambda *a: 0
        api["NoteHr"] = lambda *a: None
        api["Hyperlink"] = lambda action, text="", *a: host.note(lua_str(text or action))
        api["Simulate"] = lambda text: host.simulate(lua_str(text))
        api["DeleteOutput"] = lambda: host.output.clear()
        api["DeleteLines"] = lambda n: None
        api["Redraw"] = lambda: None
        api["Repaint"] = lambda: None
        api["SetStatus"] = lambda *a: None
        api["Activate"] = lambda: None
        api["ActivateClient"] = lambda: None
        api["SetTrace"] = lambda *a: None
        api["Trace"] = lambda *a: None
        api["TraceOut"] = lambda *a: None
        api["SetChanged"] = lambda *a: None
        api["Pause"] = lambda *a: None
        api["SetInputFont"] = lambda *a: None
        api["SetOutputFont"] = lambda *a: None
        api["FlashIcon"] = lambda *a: None
        api["Bookmark"] = lambda *a: None
        api["OpenBrowser"] = lambda url: host.note(f"Link: {lua_str(url)}")
        api["SetClipboard"] = lambda text: setattr(host, "clipboard", lua_str(text))
        api["GetClipboard"] = lambda: host.clipboard
        api["PasteCommand"] = lambda text: host.on_paste(lua_str(text))
        api["SetCommand"] = lambda text: host.on_paste(lua_str(text)) or E_OK
        api["GetCommand"] = lambda: ""
        api["PushCommand"] = lambda: ""
        api["SelectCommand"] = lambda: None
        api["ErrorDesc"] = lambda code: lua_str(code)

        # --- sending
        @reg
        def Send(*a):
            host.send("".join(lua_str(x) for x in a))
            return E_OK

        api["SendNoEcho"] = lambda *a: host.send("".join(lua_str(x) for x in a), echo=False) or E_OK
        api["SendImmediate"] = api["SendNoEcho"]
        api["SendPush"] = Send
        api["Queue"] = lambda text, echo=True: host.send(lua_str(text)) or E_OK
        api["DiscardQueue"] = lambda: 0
        api["GetQueue"] = lambda: None
        api["Execute"] = lambda text: host.execute(lua_str(text)) or E_OK
        api["SendSpecial"] = lambda text, echo=True, queue=False, log_=False, history=False: host.send(lua_str(text)) or E_OK
        api["EvaluateSpeedwalk"] = lambda text: "\n".join(host.expand_speedwalk(lua_str(text)))
        api["ReverseSpeedwalk"] = lambda text: lua_str(text)
        api["Connect"] = lambda: host.on_connect_request() or E_OK
        api["Disconnect"] = lambda: host.on_disconnect_request() or E_OK
        api["IsConnected"] = lambda: host.connected

        # --- sound
        api["Sound"] = lambda f: host.api_sound(p, lua_str(f))
        api["PlaySound"] = lambda buf=0, f="", loop=False, vol=0, pan=0: host.api_playsound(buf, f, loop, vol, pan)
        api["StopSound"] = lambda buf=0: host.audio.stop(0) or E_OK
        api["GetSoundStatus"] = lambda buf=0: -1

        # --- variables
        api["GetVariable"] = lambda name: p.variables.get(lua_str(name))
        api["SetVariable"] = lambda name, val: p.variables.__setitem__(lua_str(name), lua_str(val)) or E_OK

        @reg
        def DeleteVariable(name):
            return E_OK if p.variables.pop(lua_str(name), None) is not None else E_VARIABLE_NOT_FOUND

        api["GetVariableList"] = lambda: tbl(dict(p.variables)) if p.variables else None

        @reg
        def GetPluginVariable(pid, name):
            q = host.plugin_by_id(lua_str(pid))
            return q.variables.get(lua_str(name)) if q else None

        api["GetPluginVariableList"] = lambda pid: (lambda q: tbl(dict(q.variables)) if q else None)(host.plugin_by_id(lua_str(pid)))

        # --- plugin info / calls
        api["GetPluginID"] = lambda: p.id
        api["GetPluginName"] = lambda: p.name
        api["GetPluginList"] = lambda: ret_list(q.id for q in host.plugins if q is not host.world)
        api["IsPluginInstalled"] = lambda pid: host.plugin_by_id(lua_str(pid)) is not None and lua_str(pid) != ""
        api["IsPluginInstalledByName"] = lambda n: any(q.name.lower() == lua_str(n).lower() for q in host.plugins)
        api["IsPluginInstalledFromName"] = api["IsPluginInstalledByName"]
        api["EnablePlugin"] = lambda pid, flag=True: host.enable_plugin(lua_str(pid), flag)
        api["SaveState"] = lambda: host.save_plugin_state(p)
        api["ReloadPlugin"] = lambda pid: E_OK
        api["LoadPlugin"] = lambda path: E_OK
        api["UnloadPlugin"] = lambda pid: E_OK

        @reg
        def GetPluginInfo(pid, code):
            q = host.plugin_by_id(lua_str(pid))
            if q is None:
                return None
            code = int(code)
            info = q.info
            return {1: q.name, 2: info.get("author", ""), 3: info.get("purpose", ""),
                    4: info.get("purpose", ""), 6: q.path, 7: q.id, 8: info.get("purpose", ""),
                    9: len(q.triggers), 10: len(q.aliases), 11: len(q.timers),
                    12: len(q.variables), 16: True, 17: q.enabled,
                    18: float(info.get("version", 0) or 0),
                    19: float(info.get("requires", 0) or 0),
                    20: os.path.dirname(q.path).rstrip("/") + "/", 22: q.sequence,
                    }.get(code)

        @reg
        def CallPlugin(pid, routine, *args):
            q = host.plugin_by_id(lua_str(pid))
            if q is None or q is host.world:
                return E_NO_SUCH_PLUGIN
            fn = q.find_function(lua_str(routine))
            if fn is None:
                return E_NO_SUCH_ROUTINE
            try:
                res = fn(*[lua_str(x) if not isinstance(x, (int, float, bool)) else x for x in args])
            except Exception as e:
                host.script_error(q, lua_str(routine), e)
                return 30037
            if isinstance(res, tuple):
                return (E_OK,) + res
            return (E_OK, res) if res is not None else E_OK

        @reg
        def PluginSupports(pid, routine):
            q = host.plugin_by_id(lua_str(pid))
            if q is None:
                return E_NO_SUCH_PLUGIN
            return E_OK if q.find_function(lua_str(routine)) is not None else E_NO_SUCH_ROUTINE

        api["BroadcastPlugin"] = lambda msg, text="": host.broadcast(p, msg, lua_str(text))

        # --- triggers / aliases / timers
        def coll(kind):
            return {"trigger": p.triggers, "alias": p.aliases, "timer": p.timers}[kind]

        def find(kind, name):
            return coll(kind).get(lua_str(name).lower())

        def notfound(kind):
            return {"trigger": E_TRIGGER_NOT_FOUND, "alias": E_ALIAS_NOT_FOUND,
                    "timer": E_TIMER_NOT_FOUND}[kind]

        def enable(kind, name, flag=True):
            it = find(kind, name)
            if it is None:
                return notfound(kind)
            it.d["enabled"] = truthy(flag) if flag is not None else True
            if kind == "timer" and it.d["enabled"]:
                it.reset()
            return E_OK

        def enable_group(kinds, group, flag=True):
            group = lua_str(group).lower()
            n = 0
            for kind in kinds:
                for it in coll(kind).values():
                    if (it.d.get("group") or "").lower() == group:
                        it.d["enabled"] = truthy(flag) if flag is not None else True
                        if kind == "timer" and it.d["enabled"]:
                            it.reset()
                        n += 1
            return n

        def delete(kind, name):
            k = lua_str(name).lower()
            if coll(kind).pop(k, None) is None:
                return notfound(kind)
            p.changed()
            return E_OK

        def delete_group(kind, group):
            group = lua_str(group).lower()
            c = coll(kind)
            keys = [k for k, it in c.items() if (it.d.get("group") or "").lower() == group]
            for k in keys:
                del c[k]
            p.changed()
            return len(keys)

        api["EnableTrigger"] = lambda n, f=True: enable("trigger", n, f)
        api["EnableAlias"] = lambda n, f=True: enable("alias", n, f)
        api["EnableTimer"] = lambda n, f=True: enable("timer", n, f)
        api["EnableTriggerGroup"] = lambda g_, f=True: enable_group(["trigger"], g_, f)
        api["EnableAliasGroup"] = lambda g_, f=True: enable_group(["alias"], g_, f)
        api["EnableTimerGroup"] = lambda g_, f=True: enable_group(["timer"], g_, f)
        api["EnableGroup"] = lambda g_, f=True: enable_group(["trigger", "alias", "timer"], g_, f)
        api["DeleteTrigger"] = lambda n: delete("trigger", n)
        api["DeleteAlias"] = lambda n: delete("alias", n)
        api["DeleteTimer"] = lambda n: delete("timer", n)
        api["DeleteTriggerGroup"] = lambda g_: delete_group("trigger", g_)
        api["DeleteAliasGroup"] = lambda g_: delete_group("alias", g_)
        api["DeleteTimerGroup"] = lambda g_: delete_group("timer", g_)
        api["DeleteGroup"] = lambda g_: sum(delete_group(k, g_) for k in ("trigger", "alias", "timer"))
        api["DeleteTemporaryTriggers"] = lambda: host._delete_temp(p.triggers, p)
        api["DeleteTemporaryAliases"] = lambda: host._delete_temp(p.aliases, p)
        api["DeleteTemporaryTimers"] = lambda: host._delete_temp(p.timers, p)
        api["IsTrigger"] = lambda n: E_OK if find("trigger", n) else E_TRIGGER_NOT_FOUND
        api["IsAlias"] = lambda n: E_OK if find("alias", n) else E_ALIAS_NOT_FOUND
        api["IsTimer"] = lambda n: E_OK if find("timer", n) else E_TIMER_NOT_FOUND
        api["GetTriggerList"] = lambda: ret_list(t.name for t in p.triggers.values() if t.name)
        api["GetAliasList"] = lambda: ret_list(a.name for a in p.aliases.values() if a.name)
        api["GetTimerList"] = lambda: ret_list(t.name for t in p.timers.values() if t.name)
        api["GetTriggerGroupList"] = lambda g_: ret_list(t.name for t in p.triggers.values()
                                                         if t.name and (t.d.get("group") or "").lower() == lua_str(g_).lower())
        api["ResetTimer"] = lambda n: (find("timer", n).reset() or E_OK) if find("timer", n) else E_TIMER_NOT_FOUND
        api["ResetTimers"] = lambda: [t.reset() for t in p.timers.values()] and None
        api["StopEvaluatingTriggers"] = lambda all_=False: None

        bool_opts = {"enabled", "regexp", "ignore_case", "keep_evaluating", "omit_from_output",
                     "omit_from_log", "one_shot", "temporary", "expand_variables",
                     "lowercase_wildcard", "multi_line", "echo_alias", "at_time",
                     "active_closed", "repeat"}
        int_opts = {"sequence", "send_to", "lines_to_match", "hour", "minute"}
        float_opts = {"second"}

        def get_opt(kind, name, opt):
            it = find(kind, name)
            if it is None:
                return None
            opt = lua_str(opt).lower()
            if opt == "sendto":
                opt = "send_to"
            v = it.d.get(opt)
            if opt in bool_opts:
                return 1 if v else 0
            return v

        def set_opt(kind, name, opt, val):
            it = find(kind, name)
            if it is None:
                return notfound(kind)
            opt = lua_str(opt).lower()
            if opt == "sendto":
                opt = "send_to"
            if opt in bool_opts:
                it.d[opt] = truthy(val) if not isinstance(val, (int, float)) else bool(val)
            elif opt in int_opts:
                try:
                    it.d[opt] = int(float(val))
                except (TypeError, ValueError):
                    return E_UNKNOWN_OPTION
            elif opt in float_opts:
                it.d[opt] = float(val)
            else:
                it.d[opt] = lua_str(val)
            if kind in ("trigger", "alias") and opt in ("match", "regexp", "ignore_case",
                                                        "multi_line", "expand_variables"):
                it.compile()
            if kind == "timer" and opt in ("hour", "minute", "second", "enabled", "at_time"):
                it.reset()
            p.changed()
            return E_OK

        api["GetTriggerOption"] = lambda n, o: get_opt("trigger", n, o)
        api["SetTriggerOption"] = lambda n, o, v: set_opt("trigger", n, o, v)
        api["GetAliasOption"] = lambda n, o: get_opt("alias", n, o)
        api["SetAliasOption"] = lambda n, o, v: set_opt("alias", n, o, v)
        api["GetTimerOption"] = lambda n, o: get_opt("timer", n, o)
        api["SetTimerOption"] = lambda n, o, v: set_opt("timer", n, o, v)

        trig_info = {1: "match", 2: "send", 3: "sound", 4: "script", 5: "omit_from_log",
                     6: "omit_from_output", 7: "keep_evaluating", 8: "enabled", 9: "regexp",
                     10: "ignore_case", 15: "send_to", 16: "temporary", 19: "sequence",
                     26: "group", 36: "one_shot"}
        alias_info = {1: "match", 2: "send", 3: "script", 6: "enabled", 7: "regexp",
                      8: "ignore_case", 16: "group", 18: "send_to", 20: "sequence"}
        timer_info = {1: "hour", 2: "minute", 3: "second", 4: "send", 5: "script",
                      6: "enabled", 7: "one_shot", 8: "at_time", 14: "temporary",
                      19: "group", 20: "send_to", 23: "active_closed"}

        def get_info(kind, table, name, code):
            it = find(kind, name)
            if it is None:
                return None
            key = table.get(int(code))
            if key is None:
                if kind == "timer" and int(code) == 13:
                    return max(0.0, it.next_fire - time.monotonic())
                return None
            v = it.d.get(key)
            return v

        api["GetTriggerInfo"] = lambda n, c: get_info("trigger", trig_info, n, c)
        api["GetAliasInfo"] = lambda n, c: get_info("alias", alias_info, n, c)
        api["GetTimerInfo"] = lambda n, c: get_info("timer", timer_info, n, c)

        def valid_label(name):
            return name == "" or _LABEL_RE.match(name)

        @reg
        def AddTriggerEx(name, match, response, flags, colour=-1, wildcard=0, sound="",
                         script="", send_to=0, sequence=100):
            name = lua_str(name)
            if not valid_label(name):
                return E_INVALID_LABEL
            flags = int(flags or 0)
            if name and name.lower() in p.triggers and not flags & 1024:
                return E_ALREADY_EXISTS
            p.add_trigger({
                "name": name, "match": lua_str(match), "send": lua_str(response),
                "enabled": bool(flags & 1), "omit_from_log": bool(flags & 2),
                "omit_from_output": bool(flags & 4), "keep_evaluating": bool(flags & 8),
                "ignore_case": bool(flags & 16), "regexp": bool(flags & 32),
                "expand_variables": bool(flags & 512), "lowercase_wildcard": bool(flags & 2048),
                "temporary": bool(flags & 16384), "one_shot": bool(flags & 32768),
                "sound": lua_str(sound), "script": lua_str(script),
                "send_to": int(send_to or 0), "sequence": int(sequence or 100), "group": "",
            })
            return E_OK

        api["AddTrigger"] = lambda n, m, r, f, c=-1, w=0, s="", sc="": AddTriggerEx(n, m, r, f, c, w, s, sc, 0, 100)

        @reg
        def AddAlias(name, match, response, flags, script=""):
            name = lua_str(name)
            if not valid_label(name):
                return E_INVALID_LABEL
            flags = int(flags or 0)
            if name and name.lower() in p.aliases and not flags & 1024:
                return 30011
            p.add_alias({
                "name": name, "match": lua_str(match), "send": lua_str(response),
                "enabled": bool(flags & 1), "keep_evaluating": bool(flags & 8),
                "ignore_case": bool(flags & 32), "regexp": bool(flags & 128),
                "expand_variables": bool(flags & 512), "temporary": bool(flags & 16384),
                "one_shot": bool(flags & 32768), "script": lua_str(script),
                "send_to": 11 if flags & 2048 else 0, "sequence": 100, "group": "",
            })
            return E_OK

        @reg
        def AddTimer(name, hour, minute, second, response, flags, script=""):
            name = lua_str(name)
            if not valid_label(name):
                return E_INVALID_LABEL
            flags = int(flags or 0)
            if name and name.lower() in p.timers and not flags & 1024:
                return 30018
            p.add_timer({
                "name": name, "hour": int(hour or 0), "minute": int(minute or 0),
                "second": float(second or 0), "send": lua_str(response),
                "enabled": bool(flags & 1), "at_time": bool(flags & 2),
                "one_shot": bool(flags & 4), "active_closed": bool(flags & 32),
                "temporary": bool(flags & 16384), "script": lua_str(script),
                "send_to": 11 if flags & 8 else (2 if flags & 16 else 0), "group": "",
            })
            return E_OK

        def do_after(seconds, text, send_to):
            seconds = float(seconds or 0)
            name = f"_doafter{host.unique()}"
            p.add_timer({"name": name, "second": max(0.05, seconds), "send": lua_str(text),
                         "enabled": True, "one_shot": True, "temporary": True,
                         "active_closed": True, "send_to": int(send_to)})
            return E_OK

        api["DoAfter"] = lambda s, t: do_after(s, t, 0)
        api["DoAfterNote"] = lambda s, t: do_after(s, t, 2)
        api["DoAfterSpeedWalk"] = lambda s, t: do_after(s, t, 11)
        api["DoAfterSpecial"] = lambda s, t, st: do_after(s, t, st)

        @reg
        def ImportXML(text):
            data = xmlload.parse_import_xml(lua_str(text))
            n = 0
            for d in data["triggers"]:
                p.add_trigger(d)
                n += 1
            for d in data["aliases"]:
                p.add_alias(d)
                n += 1
            for d in data["timers"]:
                p.add_timer(d)
                n += 1
            for k, v in data["variables"].items():
                p.variables[k] = v
                n += 1
            return n

        api["ExportXML"] = lambda *a: ""

        # --- keys
        @reg
        def Accelerator(key, cmd):
            host.accelerators[lua_str(key).lower()] = (lua_str(cmd), 10, p.id)
            return E_OK

        api["AcceleratorTo"] = lambda key, cmd, st=10: host.accelerators.__setitem__(
            lua_str(key).lower(), (lua_str(cmd), int(st or 10), p.id)) or E_OK
        api["AcceleratorList"] = lambda: ret_list(f"{k} = {v[0]}" for k, v in host.accelerators.items())

        # --- notepads
        api["AppendToNotepad"] = lambda title, *a: host.notepad(lua_str(title), "".join(lua_str(x) for x in a), True)
        api["SendToNotepad"] = lambda title, *a: host.notepad(lua_str(title), "".join(lua_str(x) for x in a), False)
        api["ReplaceNotepad"] = api["SendToNotepad"]
        api["ActivateNotepad"] = lambda title: host.show_notepad(lua_str(title))
        api["GetNotepadText"] = lambda title: host.notepads.get(lua_str(title), "")
        api["GetNotepadList"] = lambda *a: ret_list(host.notepads.keys())
        api["CloseNotepad"] = lambda title, *a: host.notepads.pop(lua_str(title), None) and None
        api["NotepadReadOnly"] = lambda *a: None
        api["NotepadSaveMethod"] = lambda *a: None
        api["NotepadFont"] = lambda *a: None
        api["NotepadColour"] = lambda *a: None
        api["SaveNotepad"] = lambda *a: None

        # --- options / info
        api["GetOption"] = lambda name: host.options.get(lua_str(name).lower(), 0)
        api["SetOption"] = lambda name, val: host.options.__setitem__(lua_str(name).lower(), val) or E_OK
        api["GetAlphaOption"] = lambda name: lua_str(host.options.get(lua_str(name).lower(), ""))
        api["SetAlphaOption"] = lambda name, val: host.options.__setitem__(lua_str(name).lower(), lua_str(val)) or E_OK
        api["GetGlobalOption"] = lambda name: 0
        api["GetCurrentValue"] = lambda name: host.options.get(lua_str(name).lower())
        api["GetDefaultValue"] = lambda name: None
        api["GetLoadedValue"] = lambda name: None
        api["Version"] = lambda: "5.06"
        api["GetUniqueNumber"] = lambda: host.unique()
        api["GetUniqueID"] = lambda: uuid.uuid4().hex[:24]
        api["CreateGUID"] = lambda: str(uuid.uuid4()).upper()
        api["GetWorldID"] = lambda: host.world_id
        api["WorldName"] = lambda: host.world_name
        api["GetWorldList"] = lambda: tbl([host.world_name])
        api["GetWorldIdList"] = lambda: tbl([host.world_id])
        api["Trim"] = lambda s: lua_str(s).strip()
        api["MtRand"] = lambda: __import__("random").random()
        api["MtSrand"] = lambda *a: None
        api["GetLinesInBufferCount"] = lambda: len(host.output)
        api["GetLineCount"] = lambda: len(host.output)
        api["GetSentBytes"] = lambda: 0
        api["GetReceivedBytes"] = lambda: 0
        api["GetConnectDuration"] = lambda: 0
        api["GetHostAddress"] = lambda name: None
        api["GetHostName"] = lambda ip: ""
        api["Hash"] = lambda s: hashlib.sha1(lua_str(s).encode("latin-1", "replace")).hexdigest()
        api["Base64Encode"] = lambda s, multi=False: base64.b64encode(lua_str(s).encode("latin-1", "replace")).decode("ascii")
        api["Base64Decode"] = lambda s: base64.b64decode(lua_str(s)).decode("latin-1")
        api["MakeRegularExpression"] = lambda s: wildcard_to_regex(lua_str(s))
        api["FixupEscapeSequences"] = lambda s: lua_str(s)
        api["FixupHTML"] = lambda s: lua_str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        api["StripANSI"] = lambda s: ANSI_RE.sub("", lua_str(s))
        api["GetRecentLines"] = lambda n: "\n".join(host.output[-int(n or 1):])
        api["GetLineInfo"] = lambda line, code=None: host.line_info(line, code)
        api["GetStyleInfo"] = lambda line, style=None, code=None: host.style_info(line, style, code)
        api["GetSysColor"] = lambda *a: 0
        api["GetFrame"] = lambda: 0
        api["TextRectangle"] = lambda *a: E_OK
        api["SetScroll"] = lambda *a: E_OK
        api["WindowCreate"] = lambda *a: E_OK
        api["WindowShow"] = lambda *a: E_OK
        api["WindowDelete"] = lambda *a: E_OK
        api["GetInfo"] = lambda code: host.get_info(p, code)
        api["ChangeDir"] = lambda d: E_OK
        api["ColourNameToRGB"] = lambda name: 0xFFFFFF
        api["RGBColourToName"] = lambda n: host.colour_name(n)
        api["GetMapColour"] = lambda n: n
        api["GetCustomColourName"] = lambda n: ""
        api["Help"] = lambda *a: None
        api["Menu"] = lambda *a: ""
        api["TranslateDebug"] = lambda *a: 0
        api["Debug"] = lambda *a: ""
        api["Speak"] = lambda text: host.on_speak(lua_str(text), False)

        @reg
        def Replace(source, search, replacement, multiple=True):
            source, search = lua_str(source), lua_str(search)
            if not search:
                return source
            return source.replace(search, lua_str(replacement), -1 if truthy(multiple) else 1)

        _ansi = [0x000000, 0x000080, 0x008000, 0x008080, 0x800000, 0x800080, 0x808000, 0xC0C0C0]
        _bold = [0x808080, 0x0000FF, 0x00FF00, 0x00FFFF, 0xFF0000, 0xFF00FF, 0xFFFF00, 0xFFFFFF]
        api["GetNormalColour"] = lambda n: _ansi[(int(n) - 1) % 8] if n else 0
        api["GetBoldColour"] = lambda n: _bold[(int(n) - 1) % 8] if n else 0
        api["AdjustColour"] = lambda c, method=0: c
        api["PickColour"] = lambda *a: -1
        api["DoCommand"] = lambda *a: E_OK     # menu commands (Preferences...) have no screen here
        api["SetCursor"] = lambda *a: E_OK
        # Miniwindows draw graphics nobody here can see; accept and ignore.
        for _w in ("WindowCreate", "WindowShow", "WindowDelete", "WindowPosition", "WindowResize",
                   "WindowRectOp", "WindowCircleOp", "WindowLine", "WindowText", "WindowFont",
                   "WindowAddHotspot", "WindowDeleteHotspot", "WindowDragHandler",
                   "WindowScrollwheelHandler", "WindowHotspotTooltip", "WindowGradient",
                   "WindowPolygon", "WindowBlendImage", "WindowImageFromWindow", "WindowLoadImage",
                   "WindowDrawImage", "WindowSetZOrder", "WindowMoveHotspot", "WindowMenu"):
            api.setdefault(_w, lambda *a: E_OK)
        api["WindowInfo"] = lambda *a: None
        api["WindowFontInfo"] = lambda *a: None
        api["WindowTextWidth"] = lambda win, font, text, *a: len(lua_str(text)) * 8
        api["WindowList"] = lambda: None

        for k, fn in api.items():
            g[k] = fn

        # helpers used by the Lua prelude
        helpers = {
            "bit": host._bit,
            "readdir": lambda pat: host.readdir(L, lua_str(pat)),
            "msgbox": lambda msg, title="", kind="ok": host.msgbox(lua_str(msg), lua_str(title)),
            "inputbox": lambda msg, title="", default=None: host.inputbox(lua_str(msg), lua_str(title), default),
            "choose": lambda msg, title, t, default=None, multi=False: host.choose(L, lua_str(msg), lua_str(title), t, default),
            "hash": lambda algo, s: hashlib.new(algo, lua_str(s).encode("latin-1", "replace")).hexdigest(),
            "b64": lambda s, enc: (base64.b64encode(lua_str(s).encode("latin-1")).decode("ascii")
                                   if enc else base64.b64decode(lua_str(s)).decode("latin-1")),
            "clock": time.monotonic,
            "fixpath": lambda path: host.fixpath(lua_str(path)),
            "fixpath_write": lambda path: host.fixpath_write(lua_str(path)),
            "os_execute": lambda cmd=None: host.os_execute(cmd),
            "audio_module": lambda: tbl(host.audio.lua_module()),
            "http_get": lambda url: host.http_get(lua_str(url)),
            "rex_new": lambda pat, flags=0: host.rex_new(lua_str(pat), flags),
            "rex_match": lambda rid, s, init=1: host.rex_match(L, rid, lua_str(s), init, False),
            "rex_exec": lambda rid, s, init=1: host.rex_match(L, rid, lua_str(s), init, True),
        }
        g["_host"] = tbl(helpers)
        lua_dirs = [self.app_dir + "lua/?.lua", self.app_dir + "lua/?/init.lua",
                    self.world_dir + "plugins/?.lua", self.app_dir + "?.lua"]
        g["package"]["path"] = ";".join(lua_dirs)
        g["package"]["cpath"] = ""
        L.execute(self._prelude)

    # --- API helpers -------------------------------------------------------
    def api_sound(self, p: Plugin, f: str):
        handled = False
        for q in self.plugins:
            if q is self.world or not q.enabled:
                continue
            fn = q.find_function("OnPluginPlaySound")
            if fn is not None:
                handled = True
                try:
                    fn(f)
                except Exception as e:
                    self.script_error(q, "OnPluginPlaySound", e)
        if not handled and f and "=" not in f:
            self.audio.play(f)
        return E_OK

    def api_playsound(self, buf, f, loop, vol, pan):
        f = lua_str(f)
        if f:
            # MUSHclient: vol is dB (0 loudest, -100 silent)
            v = max(0.0, 100.0 + float(vol or 0))
            self.audio.play(f, 1 if loop else 0, float(pan or 0), v)
        return E_OK

    def simulate(self, text: str):
        # Scripts may Simulate() from inside a trigger; a pattern that matches its
        # own output would otherwise loop until Python's stack runs out.
        if self._simulate_depth >= 8:
            log.warning("Simulate nested too deeply; dropped %r", text[:80])
            return
        self._simulate_depth += 1
        try:
            # MUSH-Z writes Simulate("%1\\r\\n") inside trigger XML, which reaches
            # Lua as a literal backslash-r backslash-n; treat it as the newline it means.
            text = re.sub(r"(?:\\r)?\\n$", "\n", text)
            lines = text.replace("\r", "").split("\n")
            if len(lines) > 1 and lines[-1] == "":
                lines.pop()           # "text\r\n" is one line, not two
            for line in lines:
                self.receive_line(line)
        finally:
            self._simulate_depth -= 1

    def notepad(self, title: str, text: str, append: bool):
        self.notepads[title] = (self.notepads.get(title, "") if append else "") + text
        return True

    def show_notepad(self, title: str):
        text = self.notepads.get(title)
        if text:
            for line in text.replace("\r", "").split("\n"):
                if line.strip():
                    self.display(line, "notepad")
        return True

    def enable_plugin(self, pid: str, flag) -> int:
        q = self.plugin_by_id(pid)
        if q is None:
            return E_NO_SUCH_PLUGIN
        q.enabled = truthy(flag)
        return E_OK

    def save_plugin_state(self, p: Plugin):
        p.call("OnPluginSaveState")
        if p.save_state and p is not self.world:
            xmlload.save_state_file(self.state_path(p), p.name, self.world_name, p.variables)
        return E_OK

    def broadcast(self, sender: Plugin, msg, text: str):
        for q in self.plugins:
            if q is sender or q is self.world or not q.enabled:
                continue
            fn = q.find_function("OnPluginBroadcast")
            if fn is not None:
                try:
                    fn(msg, sender.id, sender.name, text)
                except Exception as e:
                    self.script_error(q, "OnPluginBroadcast", e)
        return 0

    def _delete_temp(self, table, p):
        keys = [k for k, it in table.items() if it.d.get("temporary")]
        for k in keys:
            del table[k]
        p.changed()
        return len(keys)

    def get_info(self, p: Plugin, code):
        code = int(code)
        return {
            1: str(self.options.get("site", "")), 2: self.world_name,
            3: "", 28: self.world_info.get("name", ""),
            35: "", 54: self.world_dir + "alteraeon/alter_aeon.mcl",
            56: self.app_dir, 57: self.state_dir,
            59: "", 60: self.world_dir + "plugins/", 64: self.app_dir + "logs/",
            66: self.app_dir, 67: self.world_dir, 68: self.app_dir,
            72: "5.06", 74: self.app_dir + "sounds/", 106: not self.connected,
            227: 8 if self.connected else 0,
            232: time.monotonic(), 239: 0, 240: 8, 241: 16,
        }.get(code)

    @staticmethod
    def colour_name(n) -> str:
        try:
            n = int(n)
        except (TypeError, ValueError):
            return ""
        names = {0xFFFFFF: "white", 0x000000: "black", 0x0000FF: "red", 0x00FF00: "lime",
                 0xFF0000: "blue", 0x00FFFF: "yellow", 0xFF00FF: "magenta",
                 0xFFFF00: "cyan", 0xC0C0C0: "silver", 0x808080: "gray",
                 0x000080: "maroon", 0x008000: "green", 0x800000: "navy",
                 0x008080: "olive", 0x800080: "purple", 0x808000: "teal"}
        return names.get(n, f"#{n & 0xFF:02X}{(n >> 8) & 0xFF:02X}{(n >> 16) & 0xFF:02X}")

    def line_info(self, line, code):
        try:
            text = self.output[int(line) - 1]
        except (TypeError, ValueError, IndexError):
            return None
        code = int(code) if code is not None else 1
        return {1: text, 2: len(text), 3: True, 4: False, 5: False, 6: False,
                9: time.time(), 11: 1}.get(code)

    def style_info(self, line, style, code):
        try:
            text = self.output[int(line) - 1]
        except (TypeError, ValueError, IndexError):
            return None
        if code is None:
            return None
        return {1: text, 2: len(text), 3: 1, 4: 0, 14: 0xC0C0C0, 15: 0}.get(int(code))

    @staticmethod
    def _bit(op, *args):
        def i32(x):
            x = int(float(x or 0)) & 0xFFFFFFFF
            return x - (1 << 32) if x & 0x80000000 else x
        if op == "and":
            r = -1
            for a in args:
                r &= i32(a)
            return i32(r)
        if op == "or":
            r = 0
            for a in args:
                r |= i32(a)
            return i32(r)
        if op == "xor":
            r = 0
            for a in args:
                r ^= i32(a)
            return i32(r)
        if op == "not":
            return i32(~i32(args[0]))
        if op == "shl":
            return i32(i32(args[0]) << int(args[1]))
        if op == "shr":
            return i32((i32(args[0]) & 0xFFFFFFFF) >> int(args[1]))
        if op == "tostring":
            n, base = int(float(args[0])), int(args[1])
            digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            if n == 0:
                return "0"
            s, neg = "", n < 0
            n = abs(n)
            while n:
                s = digits[n % base] + s
                n //= base
            return "-" + s if neg else s
        return 0

    def readdir(self, L, pattern: str):
        import glob
        pat = self.fixpath(pattern)
        res = {}
        for path in glob.glob(pat):
            name = os.path.basename(path)
            st = os.stat(path)
            res[name] = L.table_from({"size": st.st_size, "directory": os.path.isdir(path),
                                      "write_time": int(st.st_mtime)})
        return L.table_from(res) if res else None

    def msgbox(self, msg: str, title: str):
        if self.ui_msgbox:
            return self.ui_msgbox(msg, title)
        self.note(f"{title}: {msg}" if title else msg)
        return "ok"

    def inputbox(self, msg: str, title: str, default):
        if self.ui_inputbox:
            return self.ui_inputbox(msg, title, lua_str(default) if default is not None else "")
        self.note(f"{title}: {msg} (input boxes are not supported yet)")
        return None

    def choose(self, L, msg, title, t, default):
        if t is None:
            return None
        items = [(k, lua_str(v)) for k, v in t.items()]
        if self.ui_choose:
            return self.ui_choose(msg, title, items, default)
        self.note(f"{title}: {msg} (choice lists are not supported yet)")
        return None

    def os_execute(self, cmd):
        """Only the harmless `md <dir>` is honoured; nothing reaches a shell."""
        if cmd is None:
            return 0
        cmd = lua_str(cmd).strip()
        m = re.match(r'^(?:md|mkdir)\s+"?(.+?)"?\s*$', cmd, re.I)
        if m:
            path = self.fixpath(m.group(1))
            real = os.path.realpath(path)
            roots = (os.path.realpath(self.app_dir), os.path.realpath(self.state_dir))
            if any(real == r or real.startswith(r + os.sep) for r in roots):
                os.makedirs(real, exist_ok=True)
                self.resolver.forget()
                return 0
        log.warning("blocked os.execute(%r)", cmd)
        return 1

    def http_get(self, url: str):
        """Small, bounded downloader used for MSP sound files."""
        import urllib.parse
        import urllib.request
        u = urllib.parse.urlparse(url)
        hostname = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not any(
                hostname == d or hostname.endswith("." + d) for d in self.download_domains):
            log.warning("blocked download from %s", url)
            return None, 0
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MUSHclient/5.06"})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read(20 * 1024 * 1024 + 1)
                if len(body) > 20 * 1024 * 1024:
                    return None, 0
                return body.decode("latin-1"), r.status
        except Exception as e:
            log.info("download failed %s: %s", url, e)
            return None, 0

    def rex_new(self, pat: str, flags):
        f = 0
        try:
            fl = int(float(flags or 0))
        except (TypeError, ValueError):
            fl = 0
        if fl & 1:
            f |= re.IGNORECASE
        if fl & 2:
            f |= re.MULTILINE
        if fl & 4:
            f |= re.DOTALL
        key = (pat, f)
        rid = self._rex_ids.get(key)
        if rid is not None:
            return rid
        try:
            rx = re.compile(to_pcre(pat), f)
        except re.error as e:
            return None, str(e)
        rid = self.unique()
        self._rex[rid] = rx
        self._rex_ids[key] = rid
        return rid

    def rex_match(self, L, rid, s: str, init, _exec: bool):
        rx = self._rex.get(int(rid))
        if rx is None:
            return None
        start = max(0, int(init) - 1)
        m = rx.search(s, start)
        if not m:
            return None
        caps = {}
        for i, gval in enumerate(m.groups(), start=1):
            caps[i] = gval if gval is not None else False
        for k, gval in m.groupdict().items():
            caps[k] = gval if gval is not None else False
        return m.start() + 1, m.end(), L.table_from(caps)
