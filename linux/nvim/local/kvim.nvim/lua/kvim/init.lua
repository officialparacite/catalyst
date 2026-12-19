--- kvim.nvim — stage code from Neovim for Kiro's /kplan and /kbuild.
---
--- Staged context lives in ~/.cache/kvim/<kiro-session-id>.json, one file per
--- Kiro session, so several Kiro chats never share or overwrite each other's
--- staging. Inside a /kvim pane the session comes from $KIRO_SESSION_ID; in a
--- Neovim started outside Kiro you bind one with :KiroSession (<leader>ks).
---
--- Each entry stores a location (path, 1-based lines, 1-based *character*
--- columns, mode) plus a snapshot of the selected text. Extmarks keep the
--- location current while you edit and save; when a file changes on disk
--- (e.g. after /kbuild) entries are re-anchored by searching for their
--- snapshot, and marked "stale" if it can't be found.
local M = {}

local uv = vim.uv or vim.loop
local api = vim.api
local ns = api.nvim_create_namespace("kvim")
local WARN, ERROR = vim.log.levels.WARN, vim.log.levels.ERROR

local defaults = {
  dir = "~/.cache/kvim",
  max_age_days = 7, -- delete staging files untouched for this long
  autoreload_ms = 1500, -- poll :checktime so open buffers pick up agent edits; 0 disables
  sign = "▎",
  sign_hl = "DiagnosticInfo",
}
local cfg = vim.deepcopy(defaults)

---@type table<string, {buf: integer, id: integer}> entry id -> extmark
local marks = {}
local timer, watcher, debounce

local ROOT_MARKERS = { ".git", "Config", "package.json", "Cargo.toml", "go.mod", "pyproject.toml" }
local VISUAL = { v = "char", V = "line", ["\22"] = "block" }

-- ------------------------------------------------------------------ helpers

local function notify(msg, level)
  vim.notify(msg, level or vim.log.levels.INFO, { title = "kvim" })
end

local function now_iso()
  return os.date("!%Y-%m-%dT%H:%M:%SZ")
end

--- Identifies the terminal tab/pane. The /kvim pane and the Kiro chat share it,
--- which lets the resolver find staging after /chat new changes the session id.
local function window_key()
  local w = vim.env.TMUX_PANE
  if not w or w == "" then w = vim.env.TERM_SESSION_ID end
  if not w or w == "" then return nil end
  return w
end

local function read_json(path)
  local f = io.open(path, "r")
  if not f then return nil end
  local s = f:read("*a")
  f:close()
  local ok, data = pcall(vim.json.decode, s)
  if ok and type(data) == "table" then return data end
  return nil
end

--- Atomic write (temp file + rename) so readers never see a half-written file.
local function write_json(path, data)
  vim.fn.mkdir(vim.fs.dirname(path), "p")
  local tmp = ("%s.%d.tmp"):format(path, vim.fn.getpid())
  local f = assert(io.open(tmp, "w"))
  f:write(vim.json.encode(data))
  f:close()
  assert(uv.fs_rename(tmp, path))
end

local function current_session()
  local bound = vim.g.kvim_session
  if type(bound) == "string" and bound ~= "" then return bound end
  local sid = vim.env.KIRO_SESSION_ID
  if sid and sid ~= "" then return sid end
  return nil
end

local function staging_path(sid)
  return vim.fs.joinpath(cfg.dir, sid .. ".json")
end

local function buf_path(buf)
  if not api.nvim_buf_is_valid(buf) or vim.bo[buf].buftype ~= "" then return nil end
  local name = api.nvim_buf_get_name(buf)
  if name == "" then return nil end
  return vim.fs.normalize(vim.fn.fnamemodify(name, ":p"))
end

--- Number of characters in the first `byte0` bytes of `line`.
local function charcol(line, byte0)
  local ok, n = pcall(vim.str_utfindex, line, "utf-32", byte0)
  return (ok and n) or byte0
end

--- Number of bytes in the first `char0` characters of `line` (nil if out of range).
local function bytecol(line, char0)
  local ok, n = pcall(vim.str_byteindex, line, "utf-32", char0)
  return ok and n or nil
end

-- ---------------------------------------------------------- staging file io

local function load(sid)
  local data = read_json(staging_path(sid)) or {}
  local ents = data.entries
  if type(ents) ~= "table" then
    ents = {}
  elseif not vim.islist(ents) then
    ents = vim.tbl_values(ents) -- an empty list may round-trip as {}
  end
  data.entries = ents
  data.version = 1
  data.session_id = data.session_id or sid
  return data
end

local function save(sid, data)
  data.updated_at = now_iso()
  data.window = window_key()
  data.cwd = vim.fn.getcwd()
  data.nvim_pid = vim.fn.getpid()
  write_json(staging_path(sid), data)
end

--- Read-modify-write so changes made by the Kiro side (update / mark-stale)
--- are never clobbered by Neovim's in-memory state.
local function mutate(sid, fn)
  local data = load(sid)
  local ret = fn(data)
  local ok, err = pcall(save, sid, data)
  if not ok then notify("could not write staging file: " .. tostring(err), ERROR) end
  return ret
end

-- ------------------------------------------------------------ text & ranges
-- A range is { start_row, start_col, end_row, end_col }: 0-based rows, byte
-- columns, end_col exclusive (the same convention as extmarks).

local function text_in(lines, mode, r, e)
  local sr, sc, er, ec = r[1], r[2], r[3], r[4]
  if mode == "line" then return table.concat(vim.list_slice(lines, sr + 1, er + 1), "\n") end
  if mode == "block" then
    local c1, c2 = e.start.col, e["end"].col
    local out = {}
    for i = sr + 1, er + 1 do
      out[#out + 1] = vim.fn.strcharpart(lines[i] or "", c1 - 1, c2 - c1 + 1)
    end
    return table.concat(out, "\n")
  end
  if sr == er then return (lines[sr + 1] or ""):sub(sc + 1, ec) end
  local out = { (lines[sr + 1] or ""):sub(sc + 1) }
  for i = sr + 2, er do out[#out + 1] = lines[i] end
  out[#out + 1] = (lines[er + 1] or ""):sub(1, ec)
  return table.concat(out, "\n")
end

--- Write 1-based line / character-column positions for range `r` into entry `e`.
local function set_positions(e, lines, r)
  local first, last = lines[r[1] + 1] or "", lines[r[3] + 1] or ""
  if e.mode == "char" then
    e.start = { line = r[1] + 1, col = charcol(first, r[2]) + 1 }
    e["end"] = { line = r[3] + 1, col = charcol(last, r[4]) }
  elseif e.mode == "line" then
    e.start = { line = r[1] + 1, col = 1 }
    e["end"] = { line = r[3] + 1, col = charcol(last, #last) }
  else -- block: columns are fixed at capture time
    e.start = { line = r[1] + 1, col = (e.start or {}).col or 1 }
    e["end"] = { line = r[3] + 1, col = (e["end"] or {}).col or 1 }
  end
end

--- The range an entry's recorded positions point at in `lines` (nil if invalid).
local function range_of(lines, e)
  local sl, el = e.start and e.start.line, e["end"] and e["end"].line
  if not sl or not el or sl < 1 or el < sl or el > #lines then return nil end
  if e.mode == "char" then
    local sc = bytecol(lines[sl], (e.start.col or 1) - 1)
    local ec = bytecol(lines[el], e["end"].col or 0)
    if not sc or not ec then return nil end
    return { sl - 1, sc, el - 1, ec }
  end
  return { sl - 1, 0, el - 1, #lines[el] }
end

--- Find the entry in `lines`: its recorded range if the text still matches,
--- otherwise the snapshot occurrence nearest the recorded line.
local function locate(lines, e)
  local snap = e.text or ""
  local r = range_of(lines, e)
  if r and text_in(lines, e.mode, r, e) == snap then return r end
  if snap == "" or e.mode == "block" then return nil end
  local want = ((e.start and e.start.line) or 1) - 1

  if e.mode == "line" then
    local sn = vim.split(snap, "\n", { plain = true })
    local n = #sn
    for _, norm in ipairs({ function(s) return s end, vim.trim }) do -- exact, then ignoring indentation
      local best, bestd
      for i = 1, #lines - n + 1 do
        local hit = true
        for j = 1, n do
          if norm(lines[i + j - 1]) ~= norm(sn[j]) then hit = false break end
        end
        local d = math.abs(i - 1 - want)
        if hit and (not best or d < bestd) then best, bestd = i, d end
      end
      if best then return { best - 1, 0, best + n - 2, #lines[best + n - 1] } end
    end
    return nil
  end

  -- char mode: plain substring search across the whole buffer
  local hay = table.concat(lines, "\n")
  local starts = { 0 }
  for i = 1, #lines - 1 do starts[i + 1] = starts[i] + #lines[i] + 1 end
  local function pos(off) -- 0-based byte offset -> 0-based row, col
    local lo, hi = 1, #starts
    while lo < hi do
      local mid = math.floor((lo + hi + 1) / 2)
      if starts[mid] <= off then lo = mid else hi = mid - 1 end
    end
    return lo - 1, off - starts[lo]
  end
  local best, bestd
  local init = 1
  while true do
    local s, f = hay:find(snap, init, true)
    if not s then break end
    local d = math.abs((pos(s - 1)) - want)
    if not best or d < bestd then best, bestd = { s, f }, d end
    init = s + 1
  end
  if not best then return nil end
  local sr, sc = pos(best[1] - 1)
  local er, ec = pos(best[2])
  return { sr, sc, er, ec }
end

--- Point entry `e` at range `r`, refreshing positions and text.
--- Returns true if anything stored in the entry changed.
local function apply_range(e, lines, r)
  if e.mode ~= "char" then r = { r[1], 0, r[3], #(lines[r[3] + 1] or "") } end
  local old = { e.start and e.start.line, e.start and e.start.col, e["end"] and e["end"].line,
    e["end"] and e["end"].col, e.text, e.state }
  set_positions(e, lines, r)
  e.text = text_in(lines, e.mode, r, e)
  e.sha = vim.fn.sha256(e.text)
  e.state = "ok"
  local new = { e.start.line, e.start.col, e["end"].line, e["end"].col, e.text, e.state }
  for i = 1, #new do
    if old[i] ~= new[i] then return true end
  end
  return false
end

-- ------------------------------------------------------------------ extmarks

local function clear_mark(id)
  local m = marks[id]
  if m and api.nvim_buf_is_valid(m.buf) then pcall(api.nvim_buf_del_extmark, m.buf, ns, m.id) end
  marks[id] = nil
end

local function set_mark(buf, e, r)
  clear_mark(e.id)
  local ok, id = pcall(api.nvim_buf_set_extmark, buf, ns, r[1], r[2], {
    end_row = r[3],
    end_col = r[4],
    right_gravity = false, -- text typed at either edge stays inside the range
    end_right_gravity = true,
    invalidate = true, -- flagged invalid if the whole range is deleted
    sign_text = cfg.sign,
    sign_hl_group = cfg.sign_hl,
    priority = 5,
  })
  if ok then marks[e.id] = { buf = buf, id = id } end
end

local function range_from_mark(m)
  if not api.nvim_buf_is_valid(m.buf) then return nil end
  local p = api.nvim_buf_get_extmark_by_id(m.buf, ns, m.id, { details = true })
  if not p or #p == 0 or (p[3] and p[3].invalid) then return nil end
  local r = { p[1], p[2], p[3].end_row or p[1], p[3].end_col or p[2] }
  if r[1] == r[3] and r[2] == r[4] then return nil end
  return r
end

--- After a save: copy extmark-tracked positions (and the saved text) into the
--- staging file, so it always describes the file as it is on disk.
local function refresh(buf)
  local sid = current_session()
  if not sid then return end
  local has = false
  for _, m in pairs(marks) do
    if m.buf == buf then has = true break end
  end
  if not has then return end
  local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
  mutate(sid, function(data)
    for _, e in ipairs(data.entries) do
      local m = marks[e.id]
      if m and m.buf == buf then
        local r = range_from_mark(m)
        if r then
          apply_range(e, lines, r)
        else
          e.state = "stale"
          clear_mark(e.id)
        end
      end
    end
  end)
end

--- Re-anchor entries in `bufs` by snapshot. Used when a buffer is (re)loaded
--- from disk, when the staging file changes, and after binding a session.
--- Buffers with unsaved changes are skipped; their save runs `refresh`.
local function sync(bufs, notify_stale)
  local sid = current_session()
  if not sid then return end
  local data = load(sid)
  local changed = false
  for _, buf in ipairs(bufs) do
    local path = api.nvim_buf_is_loaded(buf) and not vim.bo[buf].modified and buf_path(buf)
    if path then
      local lines
      for _, e in ipairs(data.entries) do
        if e.path == path and e.state ~= "stale" then
          lines = lines or api.nvim_buf_get_lines(buf, 0, -1, false)
          local r = locate(lines, e)
          if r then
            set_mark(buf, e, r)
            if apply_range(e, lines, r) then changed = true end
          else
            clear_mark(e.id)
            e.state = "stale"
            changed = true
            if notify_stale then
              notify(("staged %s:%d no longer matches the file — re-stage it with <leader>kk"):format(
                vim.fn.fnamemodify(path, ":t"), e.start.line), WARN)
            end
          end
        end
      end
    end
  end
  if changed then pcall(save, sid, data) end
end

-- ---------------------------------------------------------------- treesitter

local SCOPES = { "function", "method", "lambda", "class", "struct", "impl", "interface", "trait", "enum", "module" }
local SKIP = { "call", "body", "parameter", "argument", "signature", "identifier", "name", "keyword" }

local function scope_kind(t, kinds)
  for _, s in ipairs(SKIP) do
    if t:find(s, 1, true) then return nil end
  end
  for _, k in ipairs(kinds) do
    if t:find(k, 1, true) then return k end
  end
end

local function node_at(buf, row, col)
  local ok, parser = pcall(vim.treesitter.get_parser, buf, nil, { error = false })
  if not ok or not parser then return nil end
  pcall(function() parser:parse({ row, row }) end)
  local okn, node = pcall(vim.treesitter.get_node, { bufnr = buf, pos = { row, col } })
  return okn and node or nil
end

local function node_name(node, buf)
  for _, n in ipairs({ node, node:parent() }) do
    local f = n and n:field("name")[1]
    if f then return (vim.treesitter.get_node_text(f, buf):gsub("%s+", " ")) end
  end
end

--- e.g. "class UserService › method fetchUser" (innermost three scopes).
local function enclosing(buf, row, col)
  local chain = {}
  local node = node_at(buf, row, col)
  while node and node:parent() do -- the root node (program/module/chunk) is skipped
    local kind = scope_kind(node:type(), SCOPES)
    if kind then
      local name = node_name(node, buf)
      table.insert(chain, 1, name and (kind .. " " .. name) or kind)
    end
    node = node:parent()
  end
  if #chain == 0 then return nil end
  return table.concat(vim.list_slice(chain, math.max(1, #chain - 2), #chain), " › ")
end

local function function_node(buf, row, col)
  local node = node_at(buf, row, col)
  while node and node:parent() do
    if scope_kind(node:type(), { "function", "method", "lambda" }) then return node end
    node = node:parent()
  end
end

-- ----------------------------------------------------------------- capture

local function new_id(entries)
  local used = {}
  for _, e in ipairs(entries) do used[e.id or ""] = true end
  local id
  repeat
    id = ("%04x"):format(math.random(0, 0xffff))
  until not used[id]
  return id
end

--- Build an entry from the visual selection, or in normal mode from the
--- enclosing function (falling back to the current line).
local function capture()
  local buf = api.nvim_get_current_buf()
  local path = buf_path(buf)
  if not path then
    notify("open a file buffer to stage code", WARN)
    return nil
  end
  local e = { path = path, filetype = vim.bo[buf].filetype, staged_at = now_iso(), state = "ok" }
  local r
  local vmode = VISUAL[vim.fn.mode()]
  if vmode then
    local p1, p2 = vim.fn.getpos("v"), vim.fn.getpos(".")
    local opts = { type = vim.fn.mode() }
    local segs = vim.fn.getregionpos(p1, p2, opts)
    local text = vim.fn.getregion(p1, p2, opts)
    api.nvim_feedkeys(api.nvim_replace_termcodes("<Esc>", true, false, true), "nx", false)
    e.mode = vmode
    local sr, er = segs[1][1][2] - 1, segs[#segs][2][2] - 1
    if vmode == "char" then
      local sc = segs[1][1][3] - 1
      local ec = #text == 1 and sc + #text[1] or #text[#text]
      r = { sr, sc, sr + #text - 1, ec }
    else
      r = { sr, 0, er, #(api.nvim_buf_get_lines(buf, er, er + 1, false)[1] or "") }
      if vmode == "block" then
        local first = api.nvim_buf_get_lines(buf, sr, sr + 1, false)[1] or ""
        e.start = { col = charcol(first, segs[1][1][3] - 1) + 1 }
        e["end"] = { col = math.max(e.start.col, charcol(first, math.min(segs[1][2][3], #first))) }
      end
    end
  else
    local row, col = unpack(api.nvim_win_get_cursor(0))
    row = row - 1
    e.mode = "line"
    local node = function_node(buf, row, col)
    if node then
      local sr, _, er, ec = node:range()
      if ec == 0 and er > sr then er = er - 1 end
      r = { sr, 0, er, #(api.nvim_buf_get_lines(buf, er, er + 1, false)[1] or "") }
    else
      r = { row, 0, row, #api.nvim_get_current_line() }
    end
  end

  local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
  if r[3] >= #lines then r[3], r[4] = #lines - 1, #lines[#lines] end
  e.project_root = vim.fs.root(path, ROOT_MARKERS) or vim.fn.getcwd()
  apply_range(e, lines, r)
  e.enclosing = enclosing(buf, r[1], r[2])
  return e, buf, r
end

-- ------------------------------------------------------------ public api

local function same_range(a, b)
  return a.path == b.path and a.mode == b.mode and a.start and b.start and a.start.line == b.start.line
    and a.start.col == b.start.col and a["end"].line == b["end"].line and a["end"].col == b["end"].col
end

--- Stage the selection. append=false replaces everything staged for this
--- session; append=true adds to it (re-staging the same range replaces it).
function M.stage(append)
  local e, buf, r = capture()
  if not e then return end

  -- Save first so Kiro reads exactly what you selected. Format-on-save can
  -- move or reflow lines, so re-locate the selection afterwards.
  if vim.bo[buf].modified then
    local tick = vim.b[buf].changedtick
    if not pcall(api.nvim_buf_call, buf, function() vim.cmd("silent update") end) then
      notify("could not save the buffer — Kiro will read the version on disk", WARN)
    elseif vim.b[buf].changedtick ~= tick then
      local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
      local nr = locate(lines, e)
      if nr then
        r = nr
        apply_range(e, lines, nr)
      else
        notify("saving reformatted the selection; staged the text as it was before formatting", WARN)
      end
    end
  end

  local function go(sid)
    local count = mutate(sid, function(data)
      if not append then
        for _, old in ipairs(data.entries) do clear_mark(old.id) end
        data.entries = {}
      end
      for i = #data.entries, 1, -1 do
        if same_range(data.entries[i], e) then
          clear_mark(data.entries[i].id)
          table.remove(data.entries, i)
        end
      end
      e.id = new_id(data.entries)
      table.insert(data.entries, e)
      return #data.entries
    end)
    set_mark(buf, e, r)
    notify(("%s %s:%d-%d%s · %d staged"):format(append and "added" or "staged",
      vim.fn.fnamemodify(e.path, ":t"), e.start.line, e["end"].line,
      e.enclosing and (" (" .. e.enclosing .. ")") or "", count))
  end

  local sid = current_session()
  if sid then go(sid) else M.pick_session(go) end
end

function M.clear()
  local sid = current_session()
  if not sid then return notify("not bound to a Kiro session (<leader>ks)", WARN) end
  mutate(sid, function(data) data.entries = {} end)
  for id in pairs(marks) do clear_mark(id) end
  notify("cleared staged context")
end

function M.bind(sid)
  if sid == "none" then
    vim.g.kvim_session = nil
    return notify("unbound from Kiro session")
  end
  if not sid:match("^[%w%-]+$") then return notify("invalid session id: " .. sid, ERROR) end
  for id in pairs(marks) do clear_mark(id) end
  vim.g.kvim_session = sid
  notify("bound to Kiro session " .. sid:sub(1, 8))
  sync(api.nvim_list_bufs(), false)
end

--- Pick a Kiro session to stage into (needed when Neovim wasn't started by
--- /kvim). Sessions register themselves when /kplan or /kbuild runs, or when
--- a /kvim pane starts.
function M.pick_session(cb)
  local dir = vim.fs.joinpath(cfg.dir, "sessions")
  local items = {}
  if vim.fn.isdirectory(dir) == 1 then
    for name, kind in vim.fs.dir(dir) do
      if kind == "file" and name:match("%.json$") then
        local s = read_json(vim.fs.joinpath(dir, name))
        if s and type(s.session_id) == "string" then items[#items + 1] = s end
      end
    end
  end
  if #items == 0 then
    return notify("no Kiro sessions known yet. In Kiro run /kplan once (it prints the session id), "
      .. "then :KiroSession <id>", WARN)
  end
  table.sort(items, function(a, b) return (a.last_seen or "") > (b.last_seen or "") end)
  vim.ui.select(items, {
    prompt = "Stage into Kiro session",
    format_item = function(s)
      return ("%s  %s  %s"):format(s.session_id:sub(1, 8), vim.fn.fnamemodify(s.cwd or "?", ":~"), s.last_seen or "")
    end,
  }, function(choice)
    if not choice then return end
    M.bind(choice.session_id)
    if cb then cb(choice.session_id) end
  end)
end

-- ------------------------------------------------------------------- view

local VIEW = "kvim://staged"
local HEADER = "^## %[%d+%]"

local function fence_for(text)
  local longest = 0
  for run in text:gmatch("`+") do longest = math.max(longest, #run) end
  return ("`"):rep(math.max(3, longest + 1))
end

local function render(buf, sid, data)
  local n = #data.entries
  local out = {
    ("# kvim staged · session %s · %d %s"):format(sid:sub(1, 8), n, n == 1 and "entry" or "entries"),
    "<!-- dd: remove entry · :w save · <CR> jump to code · q close (code edits here are ignored) -->",
    "",
  }
  if n == 0 then out[#out + 1] = "_Nothing staged. Select code and press <leader>kk._" end
  for i, e in ipairs(data.entries) do
    out[#out + 1] = ("## [%d] %s:%d-%d%s · %s · id=%s"):format(i, vim.fn.fnamemodify(e.path, ":~:."),
      e.start.line, e["end"].line, e.enclosing and (" · " .. e.enclosing) or "", e.state or "ok", e.id)
    local fence = fence_for(e.text or "")
    out[#out + 1] = fence .. (e.filetype or "")
    vim.list_extend(out, vim.split(e.text or "", "\n", { plain = true }))
    out[#out + 1] = fence
    out[#out + 1] = ""
  end
  api.nvim_buf_set_lines(buf, 0, -1, false, out)
  vim.bo[buf].modified = false
end

--- Returns first line, last line and id of the entry block under the cursor.
local function entry_at_cursor(buf)
  local row = api.nvim_win_get_cursor(0)[1]
  local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
  local first
  for i = row, 1, -1 do
    if lines[i]:match(HEADER) then first = i break end
  end
  if not first then return nil end
  local last = #lines
  for i = first + 1, #lines do
    if lines[i]:match(HEADER) then last = i - 1 break end
  end
  return first, last, lines[first]:match("id=(%w+)%s*$")
end

--- Open the staged context in a tab. Delete entries you staged by mistake
--- (dd on an entry removes the whole block) and :w to save.
function M.view()
  local sid = current_session()
  if not sid then return notify("not bound to a Kiro session (<leader>ks)", WARN) end
  local existing = vim.fn.bufnr(VIEW)
  if existing ~= -1 then
    local win = vim.fn.win_findbuf(existing)[1]
    if win then api.nvim_set_current_win(win) else vim.cmd("tab sbuffer " .. existing) end
    return render(existing, sid, load(sid))
  end

  vim.cmd("tabnew")
  local buf = api.nvim_get_current_buf()
  api.nvim_buf_set_name(buf, VIEW)
  vim.bo[buf].buftype = "acwrite"
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].swapfile = false
  vim.bo[buf].filetype = "markdown"
  render(buf, sid, load(sid))

  api.nvim_create_autocmd("BufWriteCmd", {
    buffer = buf,
    callback = function()
      local order = {}
      for _, l in ipairs(api.nvim_buf_get_lines(buf, 0, -1, false)) do
        local id = l:match(HEADER) and l:match("id=(%w+)%s*$")
        if id then order[id] = vim.tbl_count(order) + 1 end
      end
      local before
      local data = mutate(sid, function(d)
        before = #d.entries
        local kept = {}
        for _, e in ipairs(d.entries) do
          if order[e.id] then kept[#kept + 1] = e else clear_mark(e.id) end
        end
        table.sort(kept, function(a, b) return order[a.id] < order[b.id] end)
        d.entries = kept
        return d
      end)
      render(buf, sid, data)
      notify(("%d removed · %d staged"):format(before - #data.entries, #data.entries))
    end,
  })

  local function map(lhs, fn, desc) vim.keymap.set("n", lhs, fn, { buffer = buf, desc = desc }) end
  map("dd", function()
    local first, last = entry_at_cursor(buf)
    if first then api.nvim_buf_set_lines(buf, first - 1, last, false, {}) else vim.cmd("normal! dd") end
  end, "Remove staged entry")
  map("<CR>", function()
    local _, _, id = entry_at_cursor(buf)
    for _, e in ipairs(load(sid).entries) do
      if e.id == id then
        vim.cmd("tab drop " .. vim.fn.fnameescape(e.path))
        pcall(api.nvim_win_set_cursor, 0, { e.start.line, 0 })
        return
      end
    end
  end, "Jump to staged code")
  map("q", function() vim.cmd(#api.nvim_list_tabpages() > 1 and "tabclose" or "bwipeout!") end, "Close")
end

-- ------------------------------------------------------------------ setup

local function cleanup()
  local cutoff = os.time() - cfg.max_age_days * 86400
  local keep = current_session()
  for _, dir in ipairs({ cfg.dir, vim.fs.joinpath(cfg.dir, "sessions") }) do
    if vim.fn.isdirectory(dir) == 1 then
      for name, kind in vim.fs.dir(dir) do
        local p = vim.fs.joinpath(dir, name)
        local st = kind == "file" and uv.fs_stat(p)
        if st and st.mtime.sec < cutoff and name ~= (keep or "") .. ".json" then os.remove(p) end
      end
    end
  end
end

local function register_self()
  local sid = vim.env.KIRO_SESSION_ID
  if not sid or sid == "" then return end
  pcall(write_json, vim.fs.joinpath(cfg.dir, "sessions", sid .. ".json"), {
    session_id = sid, window = window_key(), cwd = vim.fn.getcwd(), last_seen = now_iso(), source = "kvim-pane",
  })
end

function M.setup(opts)
  cfg = vim.tbl_deep_extend("force", vim.deepcopy(defaults), opts or {})
  cfg.dir = vim.fs.normalize(vim.fn.expand(cfg.dir))
  math.randomseed(uv.hrtime() % 2147483647)
  vim.fn.mkdir(cfg.dir, "p")
  cleanup()
  register_self()

  local group = api.nvim_create_augroup("kvim", { clear = true })
  api.nvim_create_autocmd("BufWritePost", { group = group, callback = function(a) refresh(a.buf) end })
  api.nvim_create_autocmd("BufReadPost", {
    group = group, callback = function(a) vim.schedule(function() sync({ a.buf }, false) end) end,
  })
  api.nvim_create_autocmd("FileChangedShellPost", { -- reloaded after an outside edit, e.g. /kbuild
    group = group, callback = function(a) vim.schedule(function() sync({ a.buf }, true) end) end,
  })

  -- Re-anchor when the Kiro side rewrites the staging file (/kbuild update).
  -- The directory is watched because atomic renames replace the file's inode.
  if watcher then watcher:stop() end
  if debounce then debounce:stop() end
  watcher, debounce = uv.new_fs_event(), uv.new_timer()
  if watcher and debounce then
    -- fs_event callbacks run in a fast context (no vim.env / vim.g / API), so
    -- only debounce here and do the session check on the main loop.
    watcher:start(cfg.dir, {}, function(err, fname)
      if err then return end
      debounce:stop()
      debounce:start(200, 0, vim.schedule_wrap(function()
        local sid = current_session()
        if sid and fname and fname ~= sid .. ".json" then return end
        sync(api.nvim_list_bufs(), false)
      end))
    end)
  end

  -- The /kvim pane gets no focus events, so poll for files changed on disk.
  if timer then timer:stop() end
  timer = nil
  if cfg.autoreload_ms > 0 then
    timer = uv.new_timer()
    timer:start(cfg.autoreload_ms, cfg.autoreload_ms, vim.schedule_wrap(function()
      if api.nvim_get_mode().mode == "n" and vim.fn.getcmdwintype() == "" then pcall(vim.cmd, "checktime") end
    end))
  end

  api.nvim_create_user_command("KiroSession", function(o)
    if o.args == "" then M.pick_session() else M.bind(o.args) end
  end, { nargs = "?", desc = "Bind to a Kiro session (no arg: pick; 'none': unbind)" })
  api.nvim_create_user_command("KiroStaged", M.view, { desc = "View staged Kiro context" })
  api.nvim_create_user_command("KiroClear", M.clear, { desc = "Clear staged Kiro context" })

  vim.schedule(function() sync(api.nvim_list_bufs(), false) end) -- buffers opened before load
end

return M
