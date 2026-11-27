-- Loaded into every plugin's Lua state before its own script.
-- Recreates the parts of MUSHclient's Lua environment that MUSH-Z relies on.
-- _host is a Python table of helpers installed by mushhost.

world = setmetatable({}, { __index = _G })

-- ---------------------------------------------------------------- flags
trigger_flag = { Enabled = 1, OmitFromLog = 2, OmitFromOutput = 4, KeepEvaluating = 8,
  IgnoreCase = 16, RegularExpression = 32, ExpandVariables = 512, Replace = 1024,
  LowercaseWildcard = 2048, Temporary = 16384, OneShot = 32768 }
alias_flag = { Enabled = 1, KeepEvaluating = 8, IgnoreAliasCase = 32, OmitFromLogFile = 64,
  RegularExpression = 128, ExpandVariables = 512, Replace = 1024, AliasSpeedWalk = 2048,
  AliasQueue = 4096, AliasMenu = 8192, Temporary = 16384, OneShot = 32768 }
timer_flag = { Enabled = 1, AtTime = 2, OneShot = 4, TimerSpeedWalk = 8, TimerNote = 16,
  ActiveWhenClosed = 32, Replace = 1024, Temporary = 16384 }
sendto = { world = 0, command = 1, output = 2, status = 3, notepadnew = 4, notepadappend = 5,
  logfile = 6, notepadreplace = 7, commandqueue = 8, variable = 9, execute = 10,
  speedwalk = 11, script = 12, immediate = 13, scriptafteromit = 14 }
custom_colour = { NoChange = -1, Custom1 = 0, Custom2 = 1, Custom3 = 2, Custom4 = 3 }
miniwin = {}

error_code = { eOK = 0, eWorldOpen = 30001, eWorldClosed = 30002, eNoNameSpecified = 30003,
  eCannotPlaySound = 30004, eTriggerNotFound = 30005, eTriggerAlreadyExists = 30006,
  eTriggerCannotBeEmpty = 30007, eInvalidObjectLabel = 30008, eScriptNameNotLocated = 30009,
  eAliasNotFound = 30010, eAliasAlreadyExists = 30011, eAliasCannotBeEmpty = 30012,
  eCouldNotOpenFile = 30013, eLogFileNotOpen = 30014, eTimerNotFound = 30017,
  eTimerAlreadyExists = 30018, eVariableNotFound = 30019, eBadRegularExpression = 30021,
  eTimeInvalid = 30022, eUnknownOption = 30025, eOptionOutOfRange = 30026,
  ePluginFileNotFound = 30030, eProblemsLoadingPlugin = 30031, eNoSuchPlugin = 30034,
  eNoSuchRoutine = 30036, eBadParameter = 30046 }
error_desc = {}
for k, v in pairs(error_code) do error_desc[v] = k end
error_desc[0] = "No error"

-- ------------------------------------------------------------------ bit
bit = {
  band = function(...) return _host.bit("and", ...) end,
  bor = function(...) return _host.bit("or", ...) end,
  xor = function(...) return _host.bit("xor", ...) end,
  bxor = function(...) return _host.bit("xor", ...) end,
  neg = function(a) return _host.bit("not", a) end,
  bnot = function(a) return _host.bit("not", a) end,
  shl = function(a, n) return _host.bit("shl", a, n) end,
  shr = function(a, n) return _host.bit("shr", a, n) end,
  ashr = function(a, n) return _host.bit("shr", a, n) end,
  tonumber = function(s, base) return tonumber(s, base or 10) end,
  tostring = function(n, base) return _host.bit("tostring", n, base or 10) end,
}

-- ---------------------------------------------------------------- utils
utils = {}
function utils.split(s, sep, count)
  assert(type(s) == "string", "utils.split needs a string")
  sep = sep or ","
  local t = {}
  local start = 1
  local n = 0
  while true do
    if count and count > 0 and n >= count then break end
    local i = string.find(s, sep, start, true)
    if not i then break end
    table.insert(t, string.sub(s, start, i - 1))
    start = i + #sep
    n = n + 1
  end
  table.insert(t, string.sub(s, start))
  return t
end
utils.readdir = function(pattern) return _host.readdir(pattern) end
utils.msgbox = function(msg, title, kind) return _host.msgbox(msg, title, kind) end
utils.umsgbox = utils.msgbox
utils.inputbox = function(msg, title, default) return _host.inputbox(msg, title, default) end
utils.editbox = utils.inputbox
utils.choose = function(msg, title, t, default) return _host.choose(msg, title, t, default, false) end
utils.listbox = function(msg, title, t, default) return _host.choose(msg, title, t, default, false) end
utils.multilistbox = function(msg, title, t) return nil end
utils.filepicker = function() return nil end
utils.directorypicker = function() return nil end
utils.tohex = function(s) return (string.gsub(s, ".", function(c) return string.format("%02X", string.byte(c)) end)) end
utils.fromhex = function(s) return (string.gsub(s, "%x%x", function(h) return string.char(tonumber(h, 16)) end)) end
utils.md5 = function(s) return _host.hash("md5", s) end
utils.sha256 = function(s) return _host.hash("sha256", s) end
utils.hash = function(s) return _host.hash("sha1", s) end
utils.base64encode = function(s) return _host.b64(s, true) end
utils.base64decode = function(s) return _host.b64(s, false) end
utils.timer = function() return _host.clock() end
utils.shellexecute = function() return nil, "not supported" end
utils.info = function() return { app_directory = GetInfo(66), world_files_directory = GetInfo(67) } end
utils.utf8valid = function() return true end
utils.utf8len = function(s) return #s end
utils.utf8sub = string.sub
utils.metaphone = function(s) return s end
utils.compress = function(s) return s end
utils.decompress = function(s) return s end
utils.activatenotepad = function(t) return ActivateNotepad(t) end
utils.appendtonotepad = function(t, s) return AppendToNotepad(t, s) end
utils.reload_global_prefs = function() end
utils.sendtofront = function() end
utils.xmlread = function() return nil end

-- ------------------------------------------------------------------ rex
rex = {}
local rex_meta = {}
rex_meta.__index = rex_meta
function rex.new(pattern, flags)
  local id, err = _host.rex_new(pattern, flags or 0)
  if not id then error(err, 2) end
  return setmetatable({ _id = id }, rex_meta)
end
function rex_meta:match(s, init)
  return _host.rex_match(self._id, s, init or 1)
end
function rex_meta:exec(s, init)
  return _host.rex_exec(self._id, s, init or 1)
end
function rex_meta:gmatch(s, f)
  local pos, n = 1, 0
  while true do
    local st, en, caps = _host.rex_exec(self._id, s, pos)
    if not st then break end
    n = n + 1
    local m = string.sub(s, st, en)
    if f then f(m, caps) end
    pos = (en >= st) and (en + 1) or (st + 1)
    if pos > #s + 1 then break end
  end
  return n
end

-- ------------------------------------------- files: Windows paths, no shell
local raw_open, raw_lines = io.open, io.lines
local raw_remove, raw_rename = os.remove, os.rename
local raw_loadfile, raw_dofile = loadfile, dofile
local fix = function(p) if type(p) ~= "string" then return p end return _host.fixpath(p) end
local fixw = function(p)
  if type(p) ~= "string" then return p end
  return _host.fixpath_write(p)
end
io.open = function(p, mode, ...)
  if type(mode) == "string" and mode:find("[wa+]") then
    local fp, err = fixw(p)
    if not fp then return nil, err end
    return raw_open(fp, mode, ...)
  end
  return raw_open(fix(p), mode, ...)
end
io.lines = function(p, ...) if p == nil then return raw_lines() end return raw_lines(fix(p), ...) end
os.remove = function(p)
  local fp, err = fixw(p)
  if not fp then return nil, err end
  return raw_remove(fp)
end
os.rename = function(a, b)
  local fa, ea = fixw(a)
  local fb, eb = fixw(b)
  if not fa or not fb then return nil, ea or eb end
  return raw_rename(fa, fb)
end
loadfile = function(p) return raw_loadfile(fix(p)) end
dofile = function(p) return raw_dofile(fix(p)) end
os.execute = function(cmd) return _host.os_execute(cmd) end
io.popen = function() return nil, "io.popen is disabled" end

local raw_loadlib = package.loadlib
package.loadlib = function(lib, fn)
  if type(lib) == "string" and string.lower(lib):find("audio%.dll$") then
    return function() audio = _host.audio_module() return audio end
  end
  return nil, "native libraries are not available", "open"
end

-- MUSHclient's socket.http is replaced by a small downloader (MSP sounds).
package.preload["socket.http"] = function()
  local M = {}
  function M.request(t)
    local url = type(t) == "table" and t.url or t
    local body, code = _host.http_get(url)
    if type(t) == "table" and t.sink then
      if body then t.sink(body) end
      t.sink(nil)
      return body and 1 or nil, code or 0, {}
    end
    return body, code or 0, {}
  end
  return M
end
package.preload["socket"] = function() return { http = require "socket.http" } end
