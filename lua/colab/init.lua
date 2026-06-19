local M = {}

local default_config = {
  python = nil,
  colab_command = "colab",
  state_path = vim.fn.expand("~/.config/colab-cli/sessions.json"),
  auth = "oauth2",
  proxy_port = 0,
  default_accelerator = "T4",
  session_prefix = "nvim",
  auto_attach_molten = true,
}

M.config = default_config
M._commands_registered = false

function M.setup(opts)
  M.config = vim.tbl_deep_extend("force", default_config, opts or {})
  if not M._commands_registered then
    require("colab.commands").register()
    M._commands_registered = true
  end
end

return M
