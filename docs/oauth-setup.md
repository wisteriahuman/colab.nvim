# Authentication

Authentication is handled by Google's official
[`google-colab-cli`](https://github.com/googlecolab/google-colab-cli).

Run:

```vim
:ColabLogin
```

The first invocation opens a browser and stores the official CLI token at:

```text
~/.config/colab-cli/token.json
```

No custom Google Cloud project, OAuth consent screen, client JSON, or private
API enablement is required.

To reset authentication:

```sh
rm ~/.config/colab-cli/token.json
```

Then run `:ColabLogin` again.
