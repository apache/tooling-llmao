# OpenCode

This is written against OpenCode 2.x, which changed the shape of the provider
config. The gateway is not in OpenCode's model catalog, so the provider and its
models are declared by hand.

The key does not go in the config file. OpenCode keeps credentials in its own
store, and `/connect` is how they get there. Setting the key in the config — as
a literal, as `{env:LLMAO_KEY}`, or by naming the variable under `env` — does
not work: the provider loads, the models appear, and then every request comes
back `Authentication Error, No api key passed in.` from the gateway, because
nothing was attached to it.

## Install

See [[]opencode.ai](https://opencode.ai) for the CLI and the desktop build. Both
read the same config file and share the same credential store.

## `~/.config/opencode/opencode.json`

```json
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "llmao": {
      "name": "Apache LLMAO",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "https://llm.apache.org/v1" },
      "models": {
[for models]        "[models.id]": {
          "name": "[models.name]",
          "limit": { "context": [models.context], "output": [models.output] },
          "capabilities": { [if-any models.tools]"tools": true, [end]"input": [[]"text"[if-any models.vision], "image"[end]] }
        }[if-index models last][else],[end]
[end]      }
    }
  },
  "model": "[for models][if-index models first]llmao/[models.id][end][end]"
}
```

`settings.baseURL` needs the `/v1` suffix. No credential appears anywhere in
this file.

## The key

Create a personal access token on [[]My Keys](/keys). Then, in OpenCode, run:

```
/connect
```

Pick the provider and paste the token. The same flow works in the terminal
interface and in the desktop app.

This is the only way to give OpenCode the key, and it is also the way you would
want to. The token is stored once and persists, so there is no
`export LLMAO_KEY=…` to put the secret into shell history, nothing on a command
line for `ps` to show, and no environment variable whose value you later have to
reason about. A config file would have the same properties, but OpenCode will
not read the key from one — see above — so connecting is both the only option
and the safe one.

## More than one project key

A personal access token belongs to one project, and the credential store holds
one credential per provider entry. Two projects therefore mean two provider
entries, each connected separately. Name them so the picker is readable:

```json
"providers": {
  "llmao-netbeans": {
    "name": "Apache LLMAO - NetBeans",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": { "baseURL": "https://llm.apache.org/v1" },
    "models": { "gemma4-26b": { "name": "Gemma 4 26B-A4B" } }
  },
  "llmao-tooling": {
    "name": "Apache LLMAO - Tooling",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": { "baseURL": "https://llm.apache.org/v1" },
    "models": { "gemma4-26b": { "name": "Gemma 4 26B-A4B" } }
  }
}
```

Run `/connect` once for each. Models are then selected as
`llmao-netbeans/gemma4-26b`, so the project is visible in the model name.

## Which model

The block shows two models that are serving now, to give the shape; add any
other from the [[]Models page](/models) the same way, with its context window as
`limit.context`. The first is the default, and a model whose tool calls have been
checked through the gateway comes first, because OpenCode is an interactive agent
that calls tools. Only such a model is declared with `"tools": true`.

OpenCode cannot ask the gateway what it serves — model discovery works only for
a few local servers, not for a custom provider, so anything not in the `models`
map is invisible to it. A model that reads Unavailable on the Models page will fail
whatever the config says.

The `limit` values matter more than they look. OpenCode cannot detect them for a
declared model and falls back to its own defaults, so leaving them out lets it
send a prompt longer than the model's context, or ask for more output than the
model will give.

## Run

```shell
opencode
```

`/models` switches between the configured models.

## If the provider does not appear

`/models` lists a provider declared this way, and connecting is about the
credential rather than the listing. If it is missing from the picker anyway,
switching any other provider group off and back on in the providers UI forces
the list to rebuild — a display bug reported upstream as
[[]#50726](https://github.com/anomalyco/opencode/issues/50726).
