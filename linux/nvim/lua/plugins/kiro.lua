-- <leader>k: stage code for Kiro's /kplan (advise) and /kbuild (change + verify).
-- Module lives in local/kvim.nvim; staging is kept per Kiro session in ~/.cache/kvim/.
return {
  {
    dir = vim.fn.stdpath("config") .. "/local/kvim.nvim",
    name = "kvim.nvim",
    main = "kvim",
    event = "VeryLazy",
    opts = {},
    keys = {
      { "<leader>kk", function() require("kvim").stage(false) end, mode = { "n", "x" }, desc = "Stage for Kiro (replace)" },
      { "<leader>ka", function() require("kvim").stage(true) end, mode = { "n", "x" }, desc = "Add to Kiro staging" },
      { "<leader>kv", function() require("kvim").view() end, desc = "View/edit staged" },
      { "<leader>kc", function() require("kvim").clear() end, desc = "Clear staged" },
      { "<leader>ks", function() require("kvim").pick_session() end, desc = "Bind Kiro session" },
    },
  },
  {
    "folke/which-key.nvim",
    optional = true,
    opts = { spec = { { "<leader>k", group = "kiro", icon = { icon = "󰚩 ", color = "orange" }, mode = { "n", "x" } } } },
  },
}
