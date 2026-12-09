# Grok Build

Grok Build checks a model id against its own catalog, so each of the
gateway's models is a `[[]model.<id>]` block on chat completions. Put
these in `~/.grok/config.toml`. Two models that are serving now are
shown; any other on the [[]Models page](/models) takes a block of the
same shape, with its own context window. The key is
the personal access token from [[]My Keys](/keys).

```toml
[for models][[]model."[models.id]"]
name = "[models.id]"
model = "[models.id]"
base_url = "https://llm.apache.org/v1"
api_key = "<your personal access token>"
api_backend = "chat_completions"
context_window = [models.context]
[if-index models last][else]
[end][end]```

Use the `/model` command within Grok Build, or start it with your
selected model:

```sh
grok --model [for models][if-index models first][models.id][end][end]  # or -m
```

The TOML blocks carry the address and the key, so no environment
variables are needed.

## Multiple Models and Keys

Each TOML block specifies a single model and the key to provide to
LLMAO to use that model. If you want to access multiple models, then
you'll want to multiple blocks. Something like:

```toml
[[]model."llmao-httpd-qwen3.8"]
...
[[]model."llmao-rai-gemma4"]
...
```

## Potential Issues

* If you're having problems authenticating with LLMAO and your key, then look for
  `~/.grok/auth.json` left by `grok login`. It might be interfering, so set that aside
  and pull back when you return to the default Grok model(s) served by xAI.
