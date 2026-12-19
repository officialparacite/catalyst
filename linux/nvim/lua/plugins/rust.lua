return {
  -- 1. Manage LSP, DAP, and Linters automatically
  {
    "mason-org/mason.nvim",
    opts = {
      ensure_installed = { "codelldb" }, -- Automatically handles the debugger
    },
  },

  -- 2. The core Rust powerhouse plugin
  {
    "mrcjkb/rustaceanvim",
    version = "^5", -- Generates breaking updates less frequently
    lazy = false, -- This plugin already lazy-loads automatically
    config = function()
      vim.g.rustaceanvim = {
        server = {
          capabilities = require("blink.cmp").get_lsp_capabilities(),
          default_settings = {
            ["rust-analyzer"] = {
              cargo = {
                allFeatures = true,
              },
              checkOnSave = true,
              check = {
                command = "clippy", -- Use clippy instead of cargo check
              },
            },
          },
        },
      }
    end,
  },

  -- 3. Visual Debugging Interface
  {
    "rcarriga/nvim-dap-ui",
    dependencies = { "mfussenegger/nvim-dap", "nvim-neotest/nvim-nio" },
    config = function()
      local dap, dapui = require("dap"), require("dapui")
      dapui.setup()
      dap.listeners.before.attach.dapui_config = function()
        dapui.open()
      end
      dap.listeners.before.event_terminated.dapui_config = function()
        dapui.close()
      end
      dap.listeners.before.event_exited.dapui_config = function()
        dapui.close()
      end
    end,
  },

  -- 4. Cargo.toml dependency autocompletion & versions
  {
    "saecki/crates.nvim",
    tag = "stable",
    event = { "BufRead Cargo.toml" },
    config = function()
      require("crates").setup()
    end,
  },
}
