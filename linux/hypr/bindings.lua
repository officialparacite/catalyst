-- Keep only your personal keybinding overrides here. Add new bindings or
-- unbind defaults before replacing them.

-- See current bindings and descriptions:
--   omarchy menu keybindings --print

-- To disable every Omarchy default binding, set this in
-- ~/.config/hypr/hyprland.lua before require("default.hypr.omarchy"), then add
-- only the bindings you want below:
--   omarchy_default_bindings = false

-- To disable all preinstalled app/webapp bindings, set:
--   omarchy_preinstalled_bindings = false

-- Add a new binding.
-- o.bind("SUPER + SHIFT + R", "SSH", "alacritty -e ssh your-server")

-- Change an existing binding by unbinding it first, then binding the key again.
-- This example changes SUPER+SPACE from the launcher to the Omarchy root menu.
-- hl.unbind("SUPER + SPACE")
-- o.bind("SUPER + SPACE", "Omarchy menu", "omarchy-menu toggle root")

-- Disable a default binding without replacing it.
-- hl.unbind("SUPER + SHIFT + B")

-- Logitech MX Keys examples:
-- o.bind("SUPER + SHIFT + S", nil, "omarchy-capture-screenshot")
-- o.bind("SUPER + H", nil, "voxtype record toggle")
-- o.bind("SUPER + PERIOD", nil, "omarchy-shell shell toggle omarchy.emojis")

-- Vim-style window keys, like OmniWM on the Mac. Super+arrows still work too.
-- The Omarchy keys they replace moved: window split to Super+Alt+J,
-- keybindings to Super+F1, layout cycling to Super+Alt+L (back:
-- Super+Alt+Shift+L), file manager to Super+E.
hl.unbind("SUPER + J")
hl.unbind("SUPER + K")
hl.unbind("SUPER + L")
hl.unbind("SUPER + ALT + L")
hl.unbind("SUPER + SHIFT + F")

o.bind("SUPER + H", "Focus on left window", hl.dsp.focus({ direction = "l" }))
o.bind("SUPER + J", "Focus on below window", hl.dsp.focus({ direction = "d" }))
o.bind("SUPER + K", "Focus on above window", hl.dsp.focus({ direction = "u" }))
o.bind("SUPER + L", "Focus on right window", hl.dsp.focus({ direction = "r" }))
o.bind("SUPER + SHIFT + H", "Swap window to the left", hl.dsp.window.swap({ direction = "l" }))
o.bind("SUPER + SHIFT + J", "Swap window down", hl.dsp.window.swap({ direction = "d" }))
o.bind("SUPER + SHIFT + K", "Swap window up", hl.dsp.window.swap({ direction = "u" }))
o.bind("SUPER + SHIFT + L", "Swap window to the right", hl.dsp.window.swap({ direction = "r" }))
-- Cycles the preset widths in looknfeel.lua: 85% and full width. Scrolling
-- workspaces have a native dispatcher for this; other layouts need the window
-- resized here, since colresize only works in the scrolling layout.
local function window_width_preset()
  local workspace = hl.get_active_workspace()
  local mode = nil

  -- Omarchy saves each workspace's layout under XDG_STATE_HOME. Read the file
  -- directly: hyprctl from inside the compositor's Lua VM would deadlock.
  if workspace then
    local id = tonumber(workspace.id)
    local state = os.getenv("XDG_STATE_HOME") or (os.getenv("HOME") .. "/.local/state")
    local path = state .. "/omarchy/workspace-layouts/"
    local file = id and io.open(path .. id .. ".lua")

    if file then
      mode = file:read("*a"):match('mode%s*=%s*"([%a]+)"')
      file:close()
    end

    if not mode then
      file = io.open(path .. "default.lua")
      if file then
        mode = file:read("*a"):match('default%s*=%s*"([%a]+)"')
        file:close()
      end
    end
  end

  mode = mode or hl.get_config("general:layout") or "dwindle"

  if mode == "scrolling" then
    hl.dispatch(hl.dsp.layout("colresize +conf"))
    return
  end

  local window = hl.get_active_window()
  local monitor = window and window.monitor or hl.get_active_monitor()
  if not window or not monitor or not monitor.width then
    return
  end

  -- A fullscreen or maximized window ignores resize dispatchers. Leave that
  -- state first; the geometry is updated synchronously by the dispatch.
  local fullscreen = window.fullscreen or 0
  if fullscreen ~= 0 then
    hl.dispatch(hl.dsp.window.fullscreen({
      mode = fullscreen == 2 and "fullscreen" or "maximized",
      action = "unset",
      window = window,
    }))
    window = hl.get_active_window()
  end

  local reserved = monitor.reserved or {}
  local usable = math.floor(monitor.width / monitor.scale)
    - (reserved.left or 0) - (reserved.right or 0)
  local width = window and window.size and window.size.x

  if not width or usable <= 0 or width <= 0 then
    return
  end

  local target = width > usable * 0.9
    and math.floor(usable * 0.85)
    or math.floor(usable)

  hl.dispatch(hl.dsp.window.resize({ x = target - width, y = 0, relative = true }))
end

o.bind("SUPER + SHIFT + F", "Window width 85% / full", window_width_preset)

o.bind("SUPER + ALT + J", "Toggle window split", hl.dsp.layout("togglesplit"))
o.bind("SUPER + F1", "Keybindings", "omarchy-menu-keybindings")
o.bind("SUPER + ALT + L", "Cycle workspace layout", "omarchy-hyprland-workspace-layout-toggle")
o.bind("SUPER + ALT + SHIFT + L", "Cycle workspace layout back", "omarchy-hyprland-workspace-layout-toggle back")
o.bind("SUPER + E", "File manager", { omarchy = "nautilus" })

-- Super+Return opens the Herdr app, or goes to it when it's already open,
-- instead of a new foot terminal.
hl.unbind("SUPER + RETURN")
o.bind("SUPER + RETURN", "Herdr", { focus = "^herdr-app$", launch = os.getenv("HOME") .. "/.local/bin/herdr-app" })
