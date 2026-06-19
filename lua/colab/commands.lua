local M = {}

local GPU_ACCELERATORS = { "T4", "L4", "G4", "H100", "A100" }
local TPU_ACCELERATORS = { "v5e1", "v6e1" }
local NEW_OPTIONS = { "--gpu", "--tpu", "--session", "CPU" }

local function matching(candidates, arglead)
  return vim.tbl_filter(function(candidate)
    return vim.startswith(candidate:lower(), arglead:lower())
  end, candidates)
end

local function session_names()
  local path = require("colab").config.state_path
  local ok, lines = pcall(vim.fn.readfile, path)
  if not ok then return {} end
  local decoded_ok, state = pcall(vim.json.decode, table.concat(lines, "\n"))
  if not decoded_ok or type(state) ~= "table" then return {} end
  local names = vim.tbl_keys(state)
  table.sort(names)
  return names
end

local function complete_new(arglead, cmdline, cursorpos)
  local before_cursor = cmdline:sub(1, cursorpos)
  local words = vim.split(vim.trim(before_cursor), "%s+")
  local previous = words[#words - (arglead == "" and 0 or 1)]
  if previous == "--gpu" then
    return matching(GPU_ACCELERATORS, arglead)
  elseif previous == "--tpu" then
    return matching(TPU_ACCELERATORS, arglead)
  elseif previous == "--session" then
    return matching(session_names(), arglead)
  end
  return matching(NEW_OPTIONS, arglead)
end

local function parse_args(fargs)
  local variant = "DEFAULT"
  local accelerator = nil
  local session = nil
  local i = 1
  while i <= #fargs do
    local a = fargs[i]
    local u = a:upper()
    if u == "--GPU" then
      variant = "GPU"
      if fargs[i + 1] and not fargs[i + 1]:match("^%-%-") then
        accelerator = fargs[i + 1]:upper()
        i = i + 1
      end
    elseif u == "--TPU" then
      variant = "TPU"
      if fargs[i + 1] and not fargs[i + 1]:match("^%-%-") then
        accelerator = fargs[i + 1]
        i = i + 1
      end
    elseif u == "CPU" or u == "DEFAULT" then
      variant = "DEFAULT"
    elseif u == "GPU" or u == "TPU" then
      variant = u
    elseif u == "--SESSION" and fargs[i + 1] then
      session = fargs[i + 1]
      i = i + 1
    elseif a:match("^%-%-session=") then
      session = a:match("^%-%-session=(.+)$")
    else
      accelerator = u
    end
    i = i + 1
  end
  return variant, accelerator, session
end

function M.register()
  vim.api.nvim_create_user_command("ColabNew", function(opts)
    local variant, accelerator, session = parse_args(opts.fargs)
    require("colab.proxy").connect(variant, accelerator, session, true)
  end, {
    nargs = "*",
    complete = complete_new,
    desc = "Create a Colab runtime and attach molten",
  })

  vim.api.nvim_create_user_command("ColabAttach", function(opts)
    require("colab.proxy").connect("DEFAULT", nil, opts.args, false)
  end, {
    nargs = 1,
    complete = function(arglead)
      return matching(session_names(), arglead)
    end,
    desc = "Attach molten to an existing official Colab CLI session",
  })

  vim.api.nvim_create_user_command("ColabConnect", function(opts)
    local variant, accelerator, session = parse_args(opts.fargs)
    require("colab.proxy").connect(variant, accelerator, session, true)
  end, {
    nargs = "*",
    complete = complete_new,
    desc = "Allocate a Colab runtime and start the local proxy",
  })

  vim.api.nvim_create_user_command("ColabStop", function(opts)
    if opts.args and opts.args ~= "" then
      require("colab.proxy").stop_session(opts.args)
    else
      require("colab.proxy").disconnect()
    end
  end, {
    nargs = "?",
    complete = function(arglead)
      return matching(session_names(), arglead)
    end,
    desc = "Disconnect the current runtime, or stop a named session (even if not connected)",
  })

  vim.api.nvim_create_user_command("ColabDisconnect", function()
    require("colab.proxy").disconnect()
  end, {
    desc = "Release the current Colab runtime and stop the local proxy",
  })

  vim.api.nvim_create_user_command("ColabClean", function()
    require("colab.proxy").stop_all()
  end, {
    desc = "Stop ALL Colab sessions, connected or not",
  })

  vim.api.nvim_create_user_command("ColabList", function()
    require("colab.proxy").list_sessions()
  end, {
    desc = "List active Colab sessions",
  })

  vim.api.nvim_create_user_command("ColabStatus", function()
    require("colab.proxy").status()
  end, { desc = "Show current Colab session info" })

  vim.api.nvim_create_user_command("ColabLogin", function()
    require("colab.proxy").login()
  end, { desc = "Authenticate through the official Google Colab CLI" })

  vim.api.nvim_create_user_command("ColabDoctor", function()
    require("colab.proxy").doctor()
  end, { desc = "Validate prerequisites without allocating a runtime" })
end

return M
