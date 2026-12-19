-- Languages worked in here: Rust, C and C++, Python, JavaScript, TypeScript, Lua.
-- Their LSP servers, formatters and linters come from LazyVim's extras
-- (lazyvim.json: lang.clangd, lang.python, lang.typescript, lang.json,
-- lang.toml; Lua is LazyVim's own) and Rust's from lua/plugins/rust.lua
-- (rustaceanvim with the rust-analyzer rustup installed). This file only makes
-- sure every one of them has its Tree-sitter parser.
return {
  {
    "nvim-treesitter/nvim-treesitter",
    opts = function(_, opts)
      opts.ensure_installed = opts.ensure_installed or {}
      for _, lang in ipairs({
        "rust", "ron", "toml",
        "c", "cpp", "make", "cmake",
        "python", "requirements",
        "javascript", "typescript", "tsx", "jsdoc", "json", "json5", "css", "html",
        "lua", "luadoc", "luap",
        "bash", "yaml", "markdown", "markdown_inline", "diff", "regex", "vim", "vimdoc", "query",
        "gitcommit", "git_rebase", "gitignore",
      }) do
        if not vim.tbl_contains(opts.ensure_installed, lang) then
          table.insert(opts.ensure_installed, lang)
        end
      end
    end,
  },
}
