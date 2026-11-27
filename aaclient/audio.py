"""Sound engine standing in for MUSH-Z's Windows audio.dll (BASS).

Implements the calls LuaAudio.xml makes: play, stop, volume, pan, pitch,
slides, fades, delayed play and isPlaying.  Volumes are 0-100, pan is
-100 (left) to 100 (right), times are milliseconds.

All methods must be called from one thread (the asyncio loop thread).
"""
from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict

log = logging.getLogger(__name__)

# audio.dll's pitch units aren't documented. -100..100 is mapped onto
# one octave down..one octave up; change this if it sounds wrong.
PITCH_OCTAVES_AT_100 = 1.0

_MAX_CACHE_BYTES = 120 * 1024 * 1024


class _Slide:
    __slots__ = ("attr", "start", "end", "t0", "dur")

    def __init__(self, attr, start, end, dur):
        self.attr, self.start, self.end = attr, start, end
        self.t0, self.dur = time.monotonic(), max(dur, 1e-3)


class _Voice:
    __slots__ = ("id", "path", "channel", "sound", "loop", "vol", "pan", "pitch",
                 "slides", "started", "start_at", "stop_after_fade")

    def __init__(self, vid, path, loop, vol, pan):
        self.id, self.path, self.loop = vid, path, loop
        self.vol, self.pan, self.pitch = vol, pan, 0.0
        self.channel = None
        self.sound = None
        self.slides: list[_Slide] = []
        self.started = 0.0
        self.start_at = 0.0
        self.stop_after_fade = False


class PathResolver:
    """Resolve Windows-style, case-insensitive paths against a Linux tree."""

    def __init__(self):
        self._dir_cache: dict[str, dict[str, str]] = {}
        # (prefix, replacement) pairs, e.g. MUSH-Z's sounds folder -> SD card
        self.remaps: list[tuple[str, str]] = []

    def add_remap(self, prefix: str, target: str):
        prefix = prefix.replace("\\", "/").rstrip("/") + "/"
        target = target.rstrip("/") + "/"
        self.remaps.append((prefix.lower(), target))

    def remap(self, path: str) -> str:
        low = path.lower()
        for prefix, target in self.remaps:
            if low.startswith(prefix) or low + "/" == prefix:
                return target + path[len(prefix):]
        return path

    def resolve(self, path: str) -> str | None:
        if not path:
            return None
        path = self.remap(path.replace("\\", "/"))
        if os.path.exists(path):
            return path
        parts = path.split("/")
        cur = "/" if path.startswith("/") else "."
        for part in parts:
            if part in ("", "."):
                continue
            if part == "..":
                cur = os.path.dirname(cur)
                continue
            nxt = os.path.join(cur, part)
            if os.path.exists(nxt):
                cur = nxt
                continue
            listing = self._dir_cache.get(cur)
            if listing is None:
                try:
                    listing = {n.lower(): n for n in os.listdir(cur)}
                except OSError:
                    return None
                self._dir_cache[cur] = listing
            real = listing.get(part.lower())
            if real is None:
                return None
            cur = os.path.join(cur, real)
        return cur

    def forget(self):
        self._dir_cache.clear()


class AudioEngine:
    def __init__(self, resolver: PathResolver | None = None, channels: int = 48,
                 buffer: int = 2048):
        self.resolver = resolver or PathResolver()
        self.master = 100.0
        self.default_pan = 0.0
        self.voices: dict[int, _Voice] = {}
        self._next_id = 1
        self._cache: OrderedDict[tuple, object] = OrderedDict()
        self._cache_bytes = 0
        self.ok = False
        self.error = ""
        self._missing_logged: set[str] = set()
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        for driver in self._driver_candidates():
            if driver:
                os.environ["SDL_AUDIODRIVER"] = driver
            try:
                import pygame
                self.pg = pygame
                pygame.mixer.pre_init(frequency=44100, size=-16, channels=2, buffer=buffer)
                pygame.mixer.init()
                pygame.mixer.set_num_channels(channels)
                self.freq, _fmt, self.nch = pygame.mixer.get_init()
                self.ok = True
                self.error = ""
                log.info("audio ready: driver %s, %d Hz, %d channels, buffer %d, uid %d",
                         driver or "default", self.freq, self.nch, buffer, os.getuid())
                break
            except Exception as e:
                self.error = f"{driver or 'default'}: {e}"
                log.warning("audio driver %s failed (uid %d): %s", driver or "default", os.getuid(), e)
                try:
                    self.pg.mixer.quit()
                except Exception:
                    pass
        if not self.ok:
            log.error("no audio driver worked; last error %s", self.error)
        try:
            import numpy
            self.np = numpy
        except ImportError:
            self.np = None
            log.warning("numpy missing: pitch changes disabled")

    @staticmethod
    def _driver_candidates() -> list[str]:
        """SDL audio drivers to try, best first."""
        if os.environ.get("SDL_AUDIODRIVER"):
            return [os.environ["SDL_AUDIODRIVER"]]
        if os.environ.get("PULSE_SERVER"):
            # run.sh found the user's PipeWire/PulseAudio session (we're root)
            return ["pulseaudio", "pipewire", "alsa"]
        pi = False
        try:
            with open("/proc/device-tree/model", encoding="ascii", errors="ignore") as f:
                pi = "Raspberry Pi" in f.read()
        except OSError:
            pass
        # BTTown uses ALSA on the BTSpeak's Raspberry Pi
        return ["alsa", "pulseaudio", "pipewire"] if pi else [""]

    # -- loading -------------------------------------------------------
    def _load(self, path: str, rate: float = 1.0):
        key = (path, round(rate, 3))
        snd = self._cache.get(key)
        if snd is not None:
            self._cache.move_to_end(key)
            return snd
        if rate == 1.0:
            snd = self.pg.mixer.Sound(path)
        else:
            base = self._load(path, 1.0)
            snd = self._resample(base, rate)
        size = snd.get_length() * self.freq * 4
        self._cache[key] = snd
        self._cache_bytes += size
        while self._cache_bytes > _MAX_CACHE_BYTES and len(self._cache) > 1:
            k, old = self._cache.popitem(last=False)
            self._cache_bytes -= old.get_length() * self.freq * 4
        return snd

    def _resample(self, snd, rate):
        np = self.np
        arr = self.pg.sndarray.array(snd)
        n = arr.shape[0]
        new_n = max(1, int(n / rate))
        x_new = np.linspace(0, n - 1, new_n)
        x_old = np.arange(n)
        if arr.ndim == 1:
            out = np.interp(x_new, x_old, arr).astype(arr.dtype)
        else:
            out = np.empty((new_n, arr.shape[1]), dtype=arr.dtype)
            for c in range(arr.shape[1]):
                out[:, c] = np.interp(x_new, x_old, arr[:, c])
        return self.pg.sndarray.make_sound(np.ascontiguousarray(out))

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _rate(pitch: float) -> float:
        return 2.0 ** (max(-100.0, min(100.0, pitch)) / 100.0 * PITCH_OCTAVES_AT_100)

    def _apply(self, v: _Voice):
        if v.channel is None:
            return
        g = max(0.0, min(1.0, self.master / 100.0 * v.vol / 100.0))
        p = max(-1.0, min(1.0, v.pan / 100.0))
        left = g * min(1.0, 1.0 - p)
        right = g * min(1.0, 1.0 + p)
        v.channel.set_volume(left, right)

    def _start(self, v: _Voice) -> bool:
        try:
            snd = self._load(v.path, self._rate(v.pitch))
        except Exception as e:
            log.warning("cannot load %s: %s", v.path, e)
            return False
        ch = self.pg.mixer.find_channel(True)
        if ch is None:
            return False
        ch.play(snd, loops=-1 if v.loop else 0)
        v.channel, v.sound, v.started = ch, snd, time.monotonic()
        self._apply(v)
        return True

    def _alive(self, v: _Voice) -> bool:
        if v.start_at:
            return True
        return (v.channel is not None and v.channel.get_busy()
                and v.channel.get_sound() is v.sound)

    def _voice(self, vid) -> _Voice | None:
        try:
            return self.voices.get(int(vid))
        except (TypeError, ValueError):
            return None

    # -- audio.dll API -------------------------------------------------
    def play(self, file, loop=0, pan=None, vol=None, delay_ms=0) -> int:
        if not self.ok:
            return 0
        path = self.resolver.resolve(str(file or ""))
        if not path:
            if len(self._missing_logged) < 50 and file not in self._missing_logged:
                self._missing_logged.add(file)
                log.warning("sound not found: %s", file)
            return 0
        vid = self._next_id
        self._next_id += 1
        v = _Voice(vid, path, bool(loop and float(loop) != 0),
                   100.0 if vol is None else float(vol),
                   self.default_pan if pan is None else float(pan))
        if delay_ms and float(delay_ms) > 0:
            v.start_at = time.monotonic() + float(delay_ms) / 1000.0
        elif not self._start(v):
            return 0
        self.voices[vid] = v
        return vid

    def stop(self, vid=0):
        if vid in (None, 0, 0.0):
            if self.ok:
                self.pg.mixer.stop()
            self.voices.clear()
            return
        v = self.voices.pop(int(vid), None)
        if v and v.channel is not None and v.channel.get_sound() is v.sound:
            v.channel.stop()

    def volume(self, x, vid=None):
        x = max(0.0, min(100.0, float(x or 0)))
        if vid in (None, 0, 0.0):
            self.master = x
            for v in self.voices.values():
                self._apply(v)
            return
        v = self._voice(vid)
        if v:
            v.vol = x
            v.slides = [s for s in v.slides if s.attr != "vol"]
            self._apply(v)

    def get_volume(self, vid=None):
        if vid in (None, 0, 0.0):
            return self.master
        v = self._voice(vid)
        return v.vol if v else 0

    def pan(self, x, vid=None):
        x = float(x or 0)
        if vid in (None, 0, 0.0):
            self.default_pan = x
            return
        v = self._voice(vid)
        if v:
            v.pan = x
            self._apply(v)

    def pitch(self, x, vid):
        v = self._voice(vid)
        if not v or self.np is None:
            return
        v.pitch = float(x or 0)
        if v.start_at:
            return
        # Pitch is set right after play; restart with the resampled sound.
        if time.monotonic() - v.started < 0.25 and v.channel is not None:
            if v.channel.get_sound() is v.sound:
                v.channel.stop()
            self._start(v)

    def slide(self, attr, x, vid, ms):
        v = self._voice(vid)
        if not v:
            return
        if attr == "pitch":
            return self.pitch(x, vid)
        start = getattr(v, attr)
        v.slides = [s for s in v.slides if s.attr != attr]
        v.slides.append(_Slide(attr, start, float(x or 0), float(ms or 0) / 1000.0))

    def fadeout(self, vid, ms=500):
        v = self._voice(vid)
        if v:
            self.slide("vol", 0, vid, ms or 500)
            v.stop_after_fade = True

    def is_playing(self, vid) -> int:
        v = self._voice(vid)
        return 1 if v and self._alive(v) else 0

    def free(self):
        self.stop(0)

    # -- housekeeping, call ~every 20 ms ---------------------------------
    def tick(self):
        if not self.voices:
            return
        now = time.monotonic()
        dead = []
        for vid, v in self.voices.items():
            if v.start_at:
                if now >= v.start_at:
                    v.start_at = 0.0
                    if not self._start(v):
                        dead.append(vid)
                continue
            if v.slides:
                keep = []
                for s in v.slides:
                    f = min(1.0, (now - s.t0) / s.dur)
                    setattr(v, s.attr, s.start + (s.end - s.start) * f)
                    if f < 1.0:
                        keep.append(s)
                v.slides = keep
                self._apply(v)
                if not keep and v.stop_after_fade:
                    if v.channel is not None and v.channel.get_sound() is v.sound:
                        v.channel.stop()
                    dead.append(vid)
                    continue
            if not self._alive(v):
                dead.append(vid)
        for vid in dead:
            self.voices.pop(vid, None)

    def lua_module(self) -> dict:
        """Functions exposed to Lua as the `audio` table (luaopen_audio)."""
        return {
            "play": lambda f, loop=0, pan=None, vol=None: self.play(f, loop, pan, vol),
            "playDelay": lambda f, ms=0, pan=None, vol=None: self.play(f, 0, pan, vol, ms),
            "playDelayLooped": lambda f, ms=0, pan=None, vol=None: self.play(f, 1, pan, vol, ms),
            "stop": lambda vid=0: self.stop(vid),
            "volume": lambda x, vid=None: self.volume(x, vid),
            "getVolume": lambda vid=None: self.get_volume(vid),
            "pan": lambda x, vid=None: self.pan(x, vid),
            "pitch": lambda x, vid=None: self.pitch(x, vid),
            "freq": lambda x=None, vid=None: None,
            "slideVol": lambda x, vid, ms=0: self.slide("vol", x, vid, ms),
            "slidePan": lambda x, vid, ms=0: self.slide("pan", x, vid, ms),
            "slidePitch": lambda x, vid, ms=0: self.slide("pitch", x, vid, ms),
            "fadeout": lambda vid, ms=500: self.fadeout(vid, ms),
            "isPlaying": lambda vid: self.is_playing(vid),
            "free": lambda: self.free(),
        }
