"""Parse MUSHclient world (.mcl), plugin (.xml) and state files.

Everything returned here is plain Python data; mushhost turns it into live
triggers, aliases, timers and Lua scripts.
"""
from __future__ import annotations

import logging
import os
import re
from xml.etree import ElementTree as ET

log = logging.getLogger(__name__)

_DOCTYPE = re.compile(r"<!DOCTYPE[^>]*>", re.I)


def _parse(text: str, what: str) -> ET.Element | None:
    text = _DOCTYPE.sub("", text)
    # MUSHclient files declare iso-8859-1 but are read here as already-decoded
    # text, so drop the declaration to stop ElementTree re-decoding.
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        log.error("XML parse error in %s: %s", what, e)
        return None


def read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    # latin-1 keeps every byte as-is; Lua sees the same bytes MUSHclient did.
    return raw.decode("latin-1")


def _bool(v, default=False) -> bool:
    if v is None:
        return default
    return str(v).strip().lower() in ("y", "yes", "1", "true")


def _int(v, default=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def trigger_from_xml(el: ET.Element) -> dict:
    a = el.attrib
    return {
        "name": a.get("name", ""),
        "match": a.get("match", ""),
        "regexp": _bool(a.get("regexp")),
        "ignore_case": _bool(a.get("ignore_case")),
        "enabled": _bool(a.get("enabled"), False),
        "keep_evaluating": _bool(a.get("keep_evaluating")),
        "omit_from_output": _bool(a.get("omit_from_output")),
        "omit_from_log": _bool(a.get("omit_from_log")),
        "sequence": _int(a.get("sequence"), 100),
        "send_to": _int(a.get("send_to"), 0),
        "send": el.findtext("send") or "",
        "script": a.get("script", ""),
        "group": a.get("group", ""),
        "one_shot": _bool(a.get("one_shot")),
        "temporary": _bool(a.get("temporary")),
        "expand_variables": _bool(a.get("expand_variables")),
        "lowercase_wildcard": _bool(a.get("lowercase_wildcard")),
        "multi_line": _bool(a.get("multi_line")),
        "lines_to_match": _int(a.get("lines_to_match"), 0),
        "sound": a.get("sound", ""),
    }


def alias_from_xml(el: ET.Element) -> dict:
    a = el.attrib
    return {
        "name": a.get("name", ""),
        "match": a.get("match", ""),
        "regexp": _bool(a.get("regexp")),
        # MUSHclient's alias dialog defaults to case-insensitive; XML omits it then.
        "ignore_case": _bool(a.get("ignore_case"), True),
        "enabled": _bool(a.get("enabled"), False),
        "keep_evaluating": _bool(a.get("keep_evaluating")),
        "sequence": _int(a.get("sequence"), 100),
        "send_to": _int(a.get("send_to"), 0),
        "send": el.findtext("send") or "",
        "script": a.get("script", ""),
        "group": a.get("group", ""),
        "one_shot": _bool(a.get("one_shot")),
        "temporary": _bool(a.get("temporary")),
        "expand_variables": _bool(a.get("expand_variables")),
        "echo_alias": _bool(a.get("echo_alias")),
        "omit_from_output": _bool(a.get("omit_from_output")),
    }


def timer_from_xml(el: ET.Element) -> dict:
    a = el.attrib
    return {
        "name": a.get("name", ""),
        "enabled": _bool(a.get("enabled"), False),
        "hour": _int(a.get("hour")),
        "minute": _int(a.get("minute")),
        "second": _float(a.get("second")),
        "at_time": _bool(a.get("at_time")),
        "one_shot": _bool(a.get("one_shot")),
        "temporary": _bool(a.get("temporary")),
        "active_closed": _bool(a.get("active_closed")),
        "send_to": _int(a.get("send_to"), 0),
        "send": el.findtext("send") or "",
        "script": a.get("script", ""),
        "group": a.get("group", ""),
    }


def items_from_root(root: ET.Element) -> dict:
    """Collect triggers/aliases/timers/variables/scripts anywhere under root."""
    out = {"triggers": [], "aliases": [], "timers": [], "variables": {}, "scripts": [], "includes": []}
    for el in root.iter("trigger"):
        out["triggers"].append(trigger_from_xml(el))
    for el in root.iter("alias"):
        out["aliases"].append(alias_from_xml(el))
    for el in root.iter("timer"):
        out["timers"].append(timer_from_xml(el))
    for el in root.iter("variable"):
        name = el.get("name")
        if name:
            out["variables"][name] = el.text or ""
    for el in root.iter("script"):
        if el.text:
            out["scripts"].append(el.text)
    for el in root.iter("include"):
        out["includes"].append({"name": el.get("name", ""), "plugin": _bool(el.get("plugin"))})
    return out


def parse_import_xml(text: str) -> dict:
    """For ImportXML(): fragments of <triggers>, <aliases>, ... without a root."""
    root = _parse("<root>" + text + "</root>", "ImportXML")
    if root is None:
        return {"triggers": [], "aliases": [], "timers": [], "variables": {}, "scripts": [], "includes": []}
    return items_from_root(root)


def load_plugin_file(path: str) -> dict | None:
    root = _parse(read_text(path), path)
    if root is None:
        return None
    plug = root.find("plugin")
    if plug is None:
        log.error("%s has no <plugin> element", path)
        return None
    info = dict(plug.attrib)
    data = items_from_root(root)
    data["info"] = info
    data["path"] = path
    # Expand <include name="..."/> (not plugins) relative to the plugin dir.
    base = os.path.dirname(path)
    for inc in data["includes"]:
        if inc["plugin"] or not inc["name"]:
            continue
        ipath = os.path.join(base, inc["name"])
        if not os.path.exists(ipath):
            log.warning("include %s not found for %s", inc["name"], path)
            continue
        itext = read_text(ipath)
        iroot = _parse(itext, ipath)
        if iroot is None:
            data["scripts"].insert(0, itext)
            continue
        sub = items_from_root(iroot) if iroot.tag != "script" else {
            "triggers": [], "aliases": [], "timers": [], "variables": {},
            "scripts": [iroot.text or ""], "includes": []}
        for k in ("triggers", "aliases", "timers"):
            data[k].extend(sub[k])
        # constants and helpers must exist before the plugin's own script runs
        data["scripts"] = sub["scripts"] + data["scripts"]
    return data


def load_world_file(path: str) -> dict | None:
    root = _parse(read_text(path), path)
    if root is None:
        return None
    world = root.find("world")
    data = items_from_root(root)
    data["info"] = dict(world.attrib) if world is not None else {}
    data["path"] = path
    return data


def load_state_file(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    root = _parse(read_text(path), path)
    if root is None:
        return {}
    return {el.get("name"): (el.text or "") for el in root.iter("variable") if el.get("name")}


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def save_state_file(path: str, plugin_name: str, world_name: str, variables: dict) -> None:
    lines = [
        '<?xml version="1.0" encoding="iso-8859-1"?>',
        "<!DOCTYPE muclient>",
        f"<!-- Plugin state saved. Plugin: \"{_esc(plugin_name)}\". World: \"{_esc(world_name)}\". -->",
        "<muclient>",
        '<variables muclient_version="5.06" world_file_version="15">',
    ]
    for k in sorted(variables):
        lines.append(f'  <variable name="{_esc(k)}">{_esc(str(variables[k]))}</variable>')
    lines += ["</variables>", "</muclient>", ""]
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "wb") as f:
        f.write("\n".join(lines).encode("latin-1", errors="replace"))
    os.replace(tmp, path)
