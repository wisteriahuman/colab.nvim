# colab.nvim

Run Neovim notebook cells on official Google Colab runtimes through
[molten-nvim](https://github.com/benlubas/molten-nvim).

`colab.nvim` delegates authentication, runtime allocation, keep-alive, and
release to Google's
[google-colab-cli](https://github.com/googlecolab/google-colab-cli). A small
local HTTP/WebSocket bridge presents the Colab runtime as a normal Jupyter
server and injects the runtime proxy token required by Colab.

## Commands

```vim
:ColabLogin
:ColabDoctor
:ColabNew
:ColabNew --gpu T4
:ColabNew --gpu L4
:ColabNew --tpu v5e1
:ColabAttach SESSION_NAME
:ColabStatus
:ColabList
:ColabStop
:ColabStop SESSION_NAME
:ColabClean
```

`:ColabNew` allocates a runtime, starts the bridge, and runs:

```vim
:MoltenInit http://127.0.0.1:PORT?token=local
```

`:ColabStop` (no argument) stops the bridge and releases the currently connected
session. `:ColabStop SESSION_NAME` stops any session by name — including ones
with no attached bridge (tab-completes from local session names). `:ColabClean`
stops every local session at once. Sessions whose runtime is already gone on the
server are pruned from the local state file instead of erroring.

`:ColabList` shows the active sessions (and prunes stale local records).

## Requirements

- Neovim 0.10+
- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- [molten-nvim](https://github.com/benlubas/molten-nvim)
- [jupytext.nvim](https://github.com/goerz/jupytext.nvim) and the `jupytext`
  executable for `.ipynb` editing

Install the Python sidecar and its official CLI dependency:

```sh
uv sync
uv tool install jupytext
```

The first `:ColabLogin` or `:ColabNew` opens Google's OAuth consent flow. No
custom Google Cloud project or OAuth client is required.

## Lazy.nvim

```lua
{
  "goerz/jupytext.nvim",
  version = "0.2.0",
  opts = { format = "py:percent" },
},
{
  "wisteriahuman/colab.nvim",
  lazy = false,
  build = "uv sync",
  opts = {
    default_accelerator = "T4",
    auto_attach_molten = true,
  },
}
```

## Architecture

```text
Neovim
  jupytext.nvim  .ipynb <-> py:percent
  molten-nvim    Jupyter execution and inline output
  colab.nvim     sidecar lifecycle and MoltenInit
       |
       v
127.0.0.1 HTTP/WS bridge
  strips the local Authorization header
  injects X-Colab-Runtime-Proxy-Token
  refreshes tokens through google-colab-cli
       |
       v
Google Colab Jupyter runtime
```

The bridge supports REST streaming, WebSocket text/binary frames, Jupyter
subprotocol negotiation, proactive token refresh, and one refresh/retry after
an upstream `401` or `403`.

## Development

```sh
uv sync --group dev
uv run pytest -q
uv run python tests/test_proxy_smoke.py
uv run python -m colab_nvim.cli doctor
```

The integration currently targets `google-colab-cli >=0.5.9,<0.6` because it
uses that package's session models and authenticated assignment listing to
refresh runtime proxy tokens.

## License

MIT
