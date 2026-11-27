"""Linux stand-in for mushz_launcher.exe's update step.

The Windows updater keeps `update_manifest.lst` (hash, size, path per file),
fetches the server's list (zlib-compressed, same line format), and downloads
whatever differs. Hashes are the first 20 hex digits of SHA-256.

Paths in the list are relative to the MUSH-Z folder; the sounds folder can be
redirected (to an SD card) through the same PathResolver the game uses.
"""
from __future__ import annotations

import concurrent.futures
import fnmatch
import hashlib
import logging
import os
import posixpath
import tempfile
import urllib.parse
import urllib.request
import zlib
from typing import Callable

log = logging.getLogger(__name__)

HEADER = [
    "# This is an automatically generated file - do not modify",
    "# It contains a list of the files currently managed by the",
    "# updater.  Changing or deleting it may cause your next",
    "# update to download far more things than it needs.",
]
# Windows programs and libraries are no use here.
SKIP_PATTERNS = ["*.exe", "*.dll", "*.lib", "*.hlp", "*.cnt", "*.fon", "*.ico", "*.pyc",
                 "*.chm", "*.mdb", "update_manifest.lst", "update_exclude.lst", "unins*",
                 "docs/*", "fonts/*", "jfw/*", "mushNVDA/*"]
MAX_FILE = 200 * 1024 * 1024
MAX_LIST = 32 * 1024 * 1024


def file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()[:20]


def parse_manifest(text: str) -> dict[str, tuple[str, int]]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        out[parts[2].replace("\\", "/")] = (parts[0].lower(), int(parts[1]))
    return out


def safe_relpath(path: str) -> str | None:
    p = path.replace("\\", "/")
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        return None
    norm = posixpath.normpath(p)
    if norm.startswith("..") or norm == "." or "/../" in f"/{norm}/":
        return None
    return norm


class Updater:
    def __init__(self, mushz_dir: str, resolver, server: str, root: str, list_name: str,
                 allowed_hosts: list[str] | None = None):
        self.dir = os.path.abspath(mushz_dir)
        self.resolver = resolver
        self.server = server.strip()
        self.root = "/" + root.strip().strip("/") + "/" if root.strip("/") else "/"
        self.list_name = list_name.strip().lstrip("/")
        self.allowed = [h.lower() for h in (allowed_hosts or [self.server])]
        self.manifest_path = os.path.join(self.dir, "update_manifest.lst")
        self.report_every = 25

    # ---------------------------------------------------------------- urls
    def _url(self, rel: str) -> str:
        quoted = urllib.parse.quote(rel)
        url = f"https://{self.server}{self.root}{quoted}"
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not any(host == a or host.endswith("." + a) for a in self.allowed):
            raise ValueError(f"update host {host} is not allowed")
        return url

    def _get(self, url: str, limit: int) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "Mush-Z Linux updater"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"{url} is larger than expected")
        return data

    # ---------------------------------------------------------------- lists
    def remote_list(self) -> dict[str, tuple[str, int]]:
        raw = self._get(self._url(self.list_name), MAX_LIST)
        try:
            d = zlib.decompressobj(zlib.MAX_WBITS | 32)   # zlib or gzip header
            text = d.decompress(raw, MAX_LIST * 8)
        except zlib.error:
            text = raw
        return parse_manifest(text.decode("latin-1"))

    def local_manifest(self) -> dict[str, tuple[str, int]]:
        if not os.path.exists(self.manifest_path):
            return {}
        with open(self.manifest_path, encoding="latin-1") as f:
            return parse_manifest(f.read())

    def excludes(self) -> list[str]:
        pats = list(SKIP_PATTERNS)
        path = os.path.join(self.dir, "update_exclude.lst")
        if os.path.exists(path):
            with open(path, encoding="latin-1") as f:
                pats += [ln.strip().replace("\\", "/") for ln in f
                         if ln.strip() and not ln.lstrip().startswith("#")]
        return pats

    def save_manifest(self, entries: dict[str, tuple[str, int]]):
        tmp = self.manifest_path + ".tmp"
        with open(tmp, "w", encoding="latin-1", errors="replace") as f:
            f.write("\n".join(HEADER) + "\n\n")
            for path, (h, size) in sorted(entries.items(), reverse=True):
                f.write(f"{h} {size:10d} {path}\n")
        os.replace(tmp, self.manifest_path)

    # ---------------------------------------------------------------- paths
    def target(self, rel: str) -> str | None:
        rel = safe_relpath(rel)
        if rel is None:
            return None
        path = self.resolver.remap(os.path.join(self.dir, rel))
        resolved = self.resolver.resolve(path)
        path = resolved or path
        real = os.path.realpath(path)
        roots = [os.path.realpath(self.dir)] + [os.path.realpath(t) for _p, t in self.resolver.remaps]
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            return None
        return path

    # ---------------------------------------------------------------- run
    def plan(self, remote, local, excludes) -> list[tuple[str, str, int, str]]:
        todo = []
        for rel, (h, size) in remote.items():
            low = rel.lower()
            base = posixpath.basename(low)
            if any(fnmatch.fnmatch(low, p.lower()) or fnmatch.fnmatch(base, p.lower()) for p in excludes):
                continue
            tgt = self.target(rel)
            if tgt is None:
                log.warning("refusing unsafe path from update list: %r", rel)
                continue
            have = local.get(rel)
            exists = os.path.exists(tgt) and os.path.getsize(tgt) == size
            if exists and have == (h, size):
                continue
            # A file copied over by hand but missing from the manifest: check it
            # rather than download it again.
            if exists and have is None:
                try:
                    if file_hash(tgt) == h:
                        local[rel] = (h, size)
                        continue
                except OSError:
                    pass
            todo.append((rel, h, size, tgt))
        return todo

    def fetch_one(self, rel: str, h: str, size: int, tgt: str) -> bool:
        data = self._get(self._url(rel), min(MAX_FILE, size * 2 + 65536))
        if hashlib.sha256(data).hexdigest()[:20] != h:
            try:
                # never inflate past the size the list promised
                data = zlib.decompressobj(zlib.MAX_WBITS | 32).decompress(data, size + 1)
            except zlib.error:
                pass
        if len(data) != size or hashlib.sha256(data).hexdigest()[:20] != h:
            log.warning("hash mismatch for %s", rel)
            return False
        os.makedirs(os.path.dirname(tgt), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".dl-", dir=os.path.dirname(tgt))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, tgt)
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return True

    def run(self, report: Callable[[str], None]) -> tuple[int, int]:
        remote = self.remote_list()
        local = self.local_manifest()
        known = dict(local)
        todo = self.plan(remote, local, self.excludes())
        if local != known:
            self.save_manifest(local)     # files found already in place, now recorded
        if not todo:
            report("Everything appears to be up to date already.")
            return 0, 0
        total_mb = sum(t[2] for t in todo) / 1e6
        report(("One file to update" if len(todo) == 1 else f"{len(todo)} files to update")
               + (f", {total_mb:.0f} megabytes." if total_mb >= 1 else "."))
        ok = failed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = {pool.submit(self.fetch_one, *t): t for t in todo}
            for fut in concurrent.futures.as_completed(futs):
                rel, h, size, _tgt = futs[fut]
                try:
                    good = fut.result()
                except Exception as e:
                    log.warning("download of %s failed: %s", rel, e)
                    good = False
                if good:
                    ok += 1
                    local[rel] = (h, size)
                else:
                    failed += 1
                if (ok + failed) % 25 == 0:
                    self.save_manifest(local)     # an interrupted download resumes from here
                if (ok + failed) % self.report_every == 0:
                    report(f"{ok + failed} of {len(todo)} files done.")
        self.save_manifest(local)
        report(f"{ok} of {len(todo)} files successfully updated."
               + (f" {failed} failed; they will be tried again next time." if failed else ""))
        return ok, failed
