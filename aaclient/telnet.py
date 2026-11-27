"""Minimal asyncio telnet client that behaves like MUSHclient on the wire.

Accepts: ECHO (password hiding), SGA, EOR/GA prompts, TTYPE, MCCP2 compression.
Refuses everything else, the way MUSHclient does by default.
"""
from __future__ import annotations

import asyncio
import logging
import zlib
from typing import Callable

log = logging.getLogger(__name__)

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
GA, EOR_CMD, NOP = 249, 239, 241
ECHO, SGA, TTYPE, EOR_OPT, NAWS, MCCP2 = 1, 3, 24, 25, 31, 86

ACCEPT_WILL = {ECHO, SGA, EOR_OPT, MCCP2}
ACCEPT_DO = {TTYPE}
MAX_LINE = 16384


class TelnetClient:
    def __init__(self, on_line: Callable[[str], None], on_prompt: Callable[[str], None],
                 on_echo: Callable[[bool], None] | None = None,
                 on_close: Callable[[], None] | None = None,
                 terminal_type: str = "MUSHclient"):
        self.on_line = on_line
        self.on_prompt = on_prompt
        self.on_echo = on_echo or (lambda hidden: None)
        self.on_close = on_close or (lambda: None)
        self.ttype = terminal_type.encode("ascii")
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._inflate = None
        self._buf = bytearray()      # decoded text bytes waiting for a newline
        self._iac = bytearray()      # partial IAC sequence carried between reads
        self._prompt_task: asyncio.Task | None = None
        self.connected = False

    async def connect(self, host: str, port: int, timeout: float = 15):
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout)
        self.connected = True
        asyncio.get_running_loop().create_task(self._read_loop())

    def close(self):
        if self.writer:
            self.writer.close()
        self.connected = False

    def send_line(self, text: str):
        if not self.writer or not self.connected:
            return
        data = text.encode("latin-1", errors="replace").replace(b"\xff", b"\xff\xff")
        self.writer.write(data + b"\r\n")

    def _raw(self, *b: int):
        if self.writer:
            self.writer.write(bytes(b))

    async def _read_loop(self):
        try:
            while True:
                chunk = await self.reader.read(8192)
                if not chunk:
                    break
                self._feed(chunk)
        except (ConnectionError, OSError) as e:
            log.info("connection error: %s", e)
        finally:
            self.connected = False
            self._flush_partial(force=True)
            self.on_close()

    def _feed(self, chunk: bytes):
        if self._inflate is not None:
            try:
                # bounded so a tiny compressed packet can't balloon memory
                parts, total = [], 0
                piece = self._inflate.decompress(chunk, 1 << 20)
                while piece:
                    parts.append(piece)
                    total += len(piece)
                    if total > 8 << 20 or not self._inflate.unconsumed_tail:
                        break
                    piece = self._inflate.decompress(self._inflate.unconsumed_tail, 1 << 20)
                chunk = b"".join(parts)
            except zlib.error as e:
                log.error("MCCP error: %s", e)
                self._inflate = None
                return
            if self._inflate.eof:
                rest = self._inflate.unused_data
                self._inflate = None
                chunk += rest
        data = bytes(self._iac) + chunk
        self._iac.clear()
        i, n = 0, len(data)
        out = self._buf
        while i < n:
            b = data[i]
            if b != IAC:
                out.append(b)
                i += 1
                continue
            if i + 1 >= n:
                self._iac += data[i:]
                break
            cmd = data[i + 1]
            if cmd == IAC:
                out.append(IAC)
                i += 2
            elif cmd in (WILL, WONT, DO, DONT):
                if i + 2 >= n:
                    self._iac += data[i:]
                    break
                self._negotiate(cmd, data[i + 2])
                i += 3
            elif cmd == SB:
                end = data.find(bytes([IAC, SE]), i + 2)
                if end < 0:
                    self._iac += data[i:]
                    break
                started = self._subneg(data[i + 2:end])
                i = end + 2
                if started:
                    # everything after IAC SE is compressed
                    self._lines_from_buffer()
                    self._feed(data[i:])
                    return
            elif cmd in (GA, EOR_CMD):
                i += 2
                self._lines_from_buffer()
                self._flush_partial(force=True)
            else:
                i += 2
        if len(self._iac) > MAX_LINE:   # unterminated subnegotiation: drop it
            self._iac.clear()
        self._lines_from_buffer()
        if len(self._buf) > MAX_LINE:
            self._flush_partial(force=True)
        self._schedule_prompt()

    def _negotiate(self, cmd: int, opt: int):
        if cmd == WILL:
            if opt in ACCEPT_WILL:
                self._raw(IAC, DO, opt)
                if opt == ECHO:
                    self.on_echo(True)
            else:
                self._raw(IAC, DONT, opt)
        elif cmd == WONT:
            self._raw(IAC, DONT, opt)
            if opt == ECHO:
                self.on_echo(False)
        elif cmd == DO:
            if opt in ACCEPT_DO:
                self._raw(IAC, WILL, opt)
            else:
                self._raw(IAC, WONT, opt)
        elif cmd == DONT:
            self._raw(IAC, WONT, opt)

    def _subneg(self, body: bytes) -> bool:
        if not body:
            return False
        opt = body[0]
        if opt == TTYPE and len(body) > 1 and body[1] == 1:   # SEND
            self.writer.write(bytes([IAC, SB, TTYPE, 0]) + self.ttype + bytes([IAC, SE]))
        elif opt == MCCP2:
            self._inflate = zlib.decompressobj()
            return True
        return False

    def _lines_from_buffer(self):
        buf = self._buf
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                return
            line = bytes(buf[:nl]).rstrip(b"\r")
            del buf[:nl + 1]
            self._cancel_prompt()
            self.on_line(line.decode("latin-1"))

    def _cancel_prompt(self):
        if self._prompt_task and not self._prompt_task.done():
            self._prompt_task.cancel()
        self._prompt_task = None

    def _schedule_prompt(self):
        self._cancel_prompt()
        if self._buf:
            self._prompt_task = asyncio.get_running_loop().create_task(self._prompt_later())

    async def _prompt_later(self):
        try:
            await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            return
        self._flush_partial(force=False)

    def _flush_partial(self, force: bool):
        """A line with no newline after a pause is a prompt. Tell the UI, keep it buffered."""
        if not self._buf:
            return
        text = bytes(self._buf).rstrip(b"\r").decode("latin-1")
        if force:
            self._buf.clear()
            self.on_line(text)
        else:
            self.on_prompt(text)
