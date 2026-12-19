-- bootstrap lazy.nvim, LazyVim and your plugins
require("config.lazy")

-- Auto indent rules for C
vim.api.nvim_create_autocmd("FileType", {
  pattern = "c",
  callback = function()
    vim.bo.tabstop = 8
    vim.bo.shiftwidth = 8
    vim.bo.softtabstop = 8
    vim.bo.expandtab = false
  end,
})

-- Filter: pipe the current line or visual selection through a shell
-- command and show the output in a new tab (async — Neovim stays responsive
-- while slow commands like `claude -p` run; original buffer untouched).
--
-- Usage:
--   Select lines in visual mode (or just place the cursor on a line), then:
--     :Filter sort
--     :Filter grep hello
--     :Filter claude -p "summarize this"
--     :Filter claude -p "explain" | tr 's' 'S'
vim.api.nvim_create_user_command("Filter", function(opts)
  -- Grab the selected lines (line1..line2 are the range bounds,
  -- or the current line when there's no selection).
  local lines = vim.api.nvim_buf_get_lines(0, opts.line1 - 1, opts.line2, false)
  local input = table.concat(lines, "\n")

  -- Run through the shell so pipes/redirects (|, >, &&) work.
  local cmd = { vim.o.shell, "-c", opts.args }

  vim.notify("Filter: running…", vim.log.levels.INFO)

  -- Async: spawn the process without blocking the editor.
  vim.system(cmd, { text = true, stdin = input }, function(obj)
    -- Callback runs off the main loop; schedule UI work back onto it.
    vim.schedule(function()
      if obj.code ~= 0 and (obj.stderr or "") ~= "" then
        vim.notify("Filter error: " .. obj.stderr, vim.log.levels.ERROR)
      end
      local out = vim.split(obj.stdout or "", "\n")

      -- Open a fresh tab and dump the output into it.
      vim.cmd("tabnew")
      vim.api.nvim_buf_set_lines(0, 0, -1, false, out)
      vim.bo.buftype = "nofile" -- scratch: no write prompts
      vim.bo.bufhidden = "hide" -- content persists across tab switches
    end)
  end)
end, { nargs = "+", range = true, complete = "shellcmd" })

-- Rust auto-Format on Save
vim.api.nvim_create_autocmd("BufWritePre", {
  pattern = "*.rs",
  callback = function()
    vim.lsp.buf.format({ async = false })
  end,
})
