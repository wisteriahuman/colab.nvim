local M = {}

local state = {
  job = nil,
  proxy_url = nil,
  info = nil,
  stopping = false,
  attached_bufnr = nil,
}

local function config()
  return require("colab").config
end

local function plugin_root()
  local source = debug.getinfo(1, "S").source:sub(2)
  return vim.fn.fnamemodify(source, ":h:h:h")
end

local function python_command()
  local cfg = config()
  if cfg.python and cfg.python ~= "" then
    return cfg.python
  end
  local bundled = plugin_root() .. "/.venv/bin/python"
  if vim.fn.executable(bundled) == 1 then
    return bundled
  end
  return "python3"
end

local function spawn(args, on_event)
  local cfg = config()
  local stderr = {}
  local emitted_error = false
  local cmd = {
    python_command(),
    "-m",
    "colab_nvim.cli",
    "--colab-command",
    cfg.colab_command,
    "--state-path",
    cfg.state_path,
    "--auth",
    cfg.auth,
  }
  vim.list_extend(cmd, args)
  local env = vim.fn.environ()
  env.PYTHONPATH = plugin_root() .. "/python"
    .. (env.PYTHONPATH and (":" .. env.PYTHONPATH) or "")

  return vim.fn.jobstart(cmd, {
    env = env,
    stdout_buffered = false,
    on_stdout = function(_, data)
      for _, line in ipairs(data) do
        if line ~= "" then
          local ok, msg = pcall(vim.json.decode, line)
          if ok and on_event then
            if msg.event == "error" then
              emitted_error = true
            end
            on_event(msg)
          end
        end
      end
    end,
    on_stderr = function(_, data)
      for _, line in ipairs(data) do
        if line ~= "" then
          table.insert(stderr, line)
        end
      end
    end,
    on_exit = function(_, code)
      vim.schedule(function()
        local attached_bufnr = state.attached_bufnr
        local was_attached = attached_bufnr
          and vim.api.nvim_buf_is_valid(attached_bufnr)
          and vim.b[attached_bufnr].colab_molten_attached
        if was_attached and vim.fn.exists(":MoltenDeinit") == 2 then
          vim.api.nvim_buf_call(attached_bufnr, function()
            pcall(vim.cmd, "MoltenDeinit")
            vim.b.colab_molten_attached = false
          end)
        end
        if code ~= 0 and not state.stopping and not emitted_error then
          local detail = table.concat(stderr, "\n")
          if detail ~= "" then
            vim.notify("[colab.nvim]\n" .. detail, vim.log.levels.ERROR)
          else
            vim.notify("[colab.nvim] sidecar exited with code " .. code, vim.log.levels.ERROR)
          end
        elseif not state.stopping and was_attached then
          vim.notify(
            "[colab.nvim] proxy stopped; use :ColabAttach <session> to reconnect",
            vim.log.levels.WARN
          )
        end
        state.job = nil
        state.proxy_url = nil
        state.info = nil
        state.attached_bufnr = nil
        state.stopping = false
      end)
    end,
  })
end

-- Run a one-shot CLI subcommand synchronously and return its combined output.
local function run_oneshot(subargs)
  local cfg = config()
  local env = vim.fn.environ()
  env.PYTHONPATH = plugin_root() .. "/python"
    .. (env.PYTHONPATH and (":" .. env.PYTHONPATH) or "")
  local cmd = {
    python_command(),
    "-m",
    "colab_nvim.cli",
    "--colab-command",
    cfg.colab_command,
    "--state-path",
    cfg.state_path,
    "--auth",
    cfg.auth,
  }
  vim.list_extend(cmd, subargs)
  local lines = {}
  local function collect(_, data)
    for _, line in ipairs(data) do
      if line ~= "" then table.insert(lines, line) end
    end
  end
  local job = vim.fn.jobstart(cmd, {
    env = env,
    stdout_buffered = true,
    stderr_buffered = true,
    on_stdout = collect,
    on_stderr = collect,
  })
  vim.fn.jobwait({ job })
  return lines
end

function M.login()
  vim.fn.jobwait({ spawn({ "login" }) })
end

function M.doctor()
  local cfg = config()
  local env = vim.fn.environ()
  env.PYTHONPATH = plugin_root() .. "/python"
    .. (env.PYTHONPATH and (":" .. env.PYTHONPATH) or "")
  local lines = {}
  local function collect(_, data)
    for _, line in ipairs(data) do
      if line ~= "" then table.insert(lines, line) end
    end
  end
  local job = vim.fn.jobstart({
    python_command(),
    "-m",
    "colab_nvim.cli",
    "--colab-command",
    cfg.colab_command,
    "--state-path",
    cfg.state_path,
    "--auth",
    cfg.auth,
    "doctor",
  }, {
    env = env,
    stdout_buffered = true,
    stderr_buffered = true,
    on_stdout = collect,
    on_stderr = collect,
  })
  vim.fn.jobwait({ job })
  for _, l in ipairs(lines) do print(l) end
end

function M.connect(variant, accelerator, session, create)
  if state.job then
    vim.notify("[colab.nvim] already connected; run :ColabDisconnect first", vim.log.levels.WARN)
    return
  end

  local cfg = config()
  if variant == "GPU" and not accelerator then
    accelerator = cfg.default_accelerator
  end
  local args = { "serve", "--variant", variant }
  if create then
    table.insert(args, "--create")
  end
  if not session or session == "" then
    session = ("%s-%s"):format(cfg.session_prefix, os.date("%Y%m%d-%H%M%S"))
  end
  table.insert(args, "--session")
  table.insert(args, session)
  if accelerator then
    table.insert(args, "--accelerator")
    table.insert(args, accelerator)
  end
  if cfg.proxy_port and cfg.proxy_port > 0 then
    table.insert(args, "--port")
    table.insert(args, tostring(cfg.proxy_port))
  end

  state.stopping = false
  state.job = spawn(args, function(event)
    if event.event == "ready" then
      state.proxy_url = event.url
      state.info = event
      vim.schedule(function()
        vim.notify(
          ("[colab.nvim] runtime ready: %s @ %s"):format(event.accelerator or "CPU", event.url),
          vim.log.levels.INFO
        )
        if cfg.auto_attach_molten then
          M._attach_molten(event.url)
        end
      end)
    elseif event.event == "log" then
      vim.schedule(function()
        vim.notify("[colab.nvim] " .. (event.message or ""), vim.log.levels.INFO)
      end)
    elseif event.event == "error" then
      vim.schedule(function()
        vim.notify("[colab.nvim] " .. (event.message or "error"), vim.log.levels.ERROR)
      end)
    end
  end)
end

function M._attach_molten(url)
  if vim.fn.exists(":MoltenInit") == 0 then
    vim.notify("[colab.nvim] molten-nvim not available; skipping auto-attach", vim.log.levels.WARN)
    return
  end
  if vim.b.colab_molten_attached then
    pcall(vim.cmd, "MoltenDeinit")
  end
  vim.api.nvim_cmd({
    cmd = "MoltenInit",
    args = { url .. "?token=local" },
  }, {})
  vim.b.colab_molten_attached = true
  state.attached_bufnr = vim.api.nvim_get_current_buf()
end

function M.disconnect()
  if not state.job then
    vim.notify("[colab.nvim] not connected", vim.log.levels.WARN)
    return
  end
  if vim.b.colab_molten_attached and vim.fn.exists(":MoltenDeinit") == 2 then
    pcall(vim.cmd, "MoltenDeinit")
    vim.b.colab_molten_attached = false
    state.attached_bufnr = nil
  end
  state.stopping = true
  vim.fn.jobstop(state.job)
end

-- Stop a session by name, even when no local proxy is attached to it.
function M.stop_session(name)
  if not name or name == "" then
    vim.notify("[colab.nvim] session name required", vim.log.levels.WARN)
    return
  end
  -- If this is the session we are actively serving, tear the proxy down so the
  -- runtime is released cleanly instead of stopped out from under the bridge.
  if state.job and state.info and state.info.session == name then
    M.disconnect()
    return
  end
  for _, l in ipairs(run_oneshot({ "stop", "--session", name })) do
    print(l)
  end
end

-- Stop every local session, including ones with no attached proxy.
function M.stop_all()
  -- Release the live runtime first; the rest are stopped via the CLI.
  if state.job then
    M.disconnect()
  end
  for _, l in ipairs(run_oneshot({ "stop", "--all" })) do
    print(l)
  end
end

function M.list_sessions()
  local lines = run_oneshot({ "sessions" })
  if #lines == 0 then
    print("colab.nvim: no local sessions")
    return
  end
  for _, l in ipairs(lines) do
    print(l)
  end
end

function M.is_ready()
  return state.job ~= nil and state.proxy_url ~= nil
end

function M.status()
  if not state.job then
    print("colab.nvim: disconnected")
    return
  end
  print(vim.inspect({
    proxy_url = state.proxy_url,
    info = state.info,
  }))
end

return M
