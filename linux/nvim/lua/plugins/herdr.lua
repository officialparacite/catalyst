-- Herdr colorschemes, drawn by aether.nvim (already installed):
--   herdr           Herdr's graphite theme, for the main layout
--   herdr-traveler  the Traveler layout's dusk colors, transparent
-- The palettes live in lua/plugins/herdr/colors/. config/herdr_theme.lua
-- switches to herdr-traveler while Herdr shows Traveler, and back after.
return {
  {
    dir = vim.fn.stdpath("config") .. "/lua/plugins/herdr",
    name = "herdr-theme",
    lazy = true, -- lazy.nvim loads it on `:colorscheme herdr` or `herdr-traveler`
    dependencies = { "aether" },
    init = function()
      require("config.herdr_theme").setup()
    end,
  },
}
