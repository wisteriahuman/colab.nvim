# Status: implementation unblocked

**Updated:** 2026-06-06

## Current result

The project now uses Google's official `google-colab-cli` for authentication,
runtime provisioning, keep-alive, session persistence, and release.

The official CLI stores these fields in
`~/.config/colab-cli/sessions.json`:

- runtime endpoint
- runtime proxy URL
- runtime proxy token
- variant and accelerator

`colab.nvim` reads that state and refreshes runtime proxy tokens through the
official package's authenticated assignment listing. The local HTTP/WebSocket
bridge remains necessary because molten cannot send Colab's custom runtime
proxy header or connect directly to Colab's URL shape.

## Why the previous status said blocked

On 2026-05-13, the only implemented path used a separately registered OAuth
client against `colab.pa.googleapis.com`. Google rejected that client with
`403 PERMISSION_DENIED`, and the private API could not be enabled on the
user-owned project.

That conclusion changed when `google-colab-cli` became available with:

- an official bundled OAuth client
- public runtime provisioning commands
- endpoint and runtime proxy token persistence
- the required Colab consumer-project and API-key request envelope

The custom OAuth and provisioning modules have therefore been removed.

## Verified locally

- Python dependency resolution with `google-colab-cli 0.5.9`
- official CLI import and executable discovery
- official `sessions.json` parsing
- local HTTP forwarding with injected proxy token
- bidirectional text and binary WebSocket forwarding
- runtime proxy token replacement
- headless Neovim registration of `:ColabNew` and `:ColabStop`

Live account allocation still requires completing the Google OAuth flow.
