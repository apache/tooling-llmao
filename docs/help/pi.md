# Pi

This connects the [Pi coding agent](https://pi.dev) to Apache LLMAO. You need Pi 1.8 or later (`pi --version`; `pi update` to upgrade) and a personal access token from [My Keys](/keys).

There are two ways to set it up. Pick one, not both: they each add a provider called `llmao`.

- **With the ASF extension.** Pi asks the gateway which models your token can use and what each can do, so there is nothing to keep up to date, and models that support thinking levels offer them. The extension is a few hundred lines of code kept in this service's own repository, [`clients/pi`](https://github.com/apache/tooling-llmao/tree/main/clients/pi), and installed straight from there; nothing comes from npm.
- **Without it.** You list the models yourself in Pi's own config file. No code of ours runs in Pi, but thinking is only on or off, and the list is yours to update when the models change.

## With the extension

Install it:

```text
pi install git:github.com/apache/tooling-llmao@main
```

Then start Pi and, inside Pi, type its `/login` command. This is Pi's own sign-in, not a page on this site. Choose **Apache LLMAO** and paste your personal access token. Pi keeps the token in its own credential store, so it is not written to your shell history or to a file of yours.

Run `/model` and pick one under **llmao**. Only the models your token can use are listed, with their real context windows and image support. The [Models page](/models) says what each is good for.

**Shift+Tab** changes how much the model thinks before answering. Each model offers only the levels it supports:

- Models with thinking levels, such as `qwen3.8-27b`, show just the levels they accept.
- Models that can only think or not, such as `gemma4-26b`, show **off** and **medium**, where medium means on.
- **off** switches thinking off on every model, which makes it answer sooner.

Pi updates the extension each time it starts, and refreshes the model list at startup, when you open `/model`, and after `/login`. A new or changed model appears without you doing anything. `pi update --models` does not refresh this list; open `/model` instead.

## Without the extension

Create `~/.pi/agent/models.json` with an editor, putting your token in place of `YOUR-PERSONAL-ACCESS-TOKEN`:

```json
{
  "providers": {
    "llmao": {
      "baseUrl": "https://llm.apache.org/v1",
      "api": "openai-completions",
      "apiKey": "YOUR-PERSONAL-ACCESS-TOKEN",
      "compat": {
        "thinkingFormat": "chat-template",
        "chatTemplateKwargs": { "enable_thinking": { "$var": "thinking.enabled" } },
        "supportsDeveloperRole": false
      },
      "models": [
        { "id": "gemma4-26b",       "name": "Gemma 4 26B-A4B",  "reasoning": true, "input": ["text", "image"], "contextWindow": 131072, "maxTokens": 32768 },
        { "id": "qwen3.8-27b",      "name": "Qwen3.8 27B",      "reasoning": true, "input": ["text", "image"], "contextWindow": 131072, "maxTokens": 32768 },
        { "id": "qwen3.8-27b-int4", "name": "Qwen3.8 27B INT4", "reasoning": true, "input": ["text", "image"], "contextWindow": 131072, "maxTokens": 32768 },
        { "id": "qwen3.5-9b",       "name": "Qwen3.5 9B",       "reasoning": true, "input": ["text", "image"], "contextWindow": 131072, "maxTokens": 32768 },
        { "id": "qwen3-8b",         "name": "Qwen3 8B",         "reasoning": true, "input": ["text"],          "contextWindow": 40960,  "maxTokens": 8192 },
        { "id": "qwen3-8b-bf16",    "name": "Qwen3 8B BF16",    "reasoning": true, "input": ["text"],          "contextWindow": 40960,  "maxTokens": 8192 }
      ]
    }
  }
}
```

Then make it readable only by you:

```shell
chmod 600 ~/.pi/agent/models.json
```

If you already have a `models.json`, add the `llmao` entry to its `providers` rather than replacing the file.

Start Pi, run `/model`, and pick a model under **llmao**. **Shift+Tab** turns thinking on or off: any level other than **off** turns it on, and the levels do not differ from each other.

What the settings do:

- **`compat`** is how Pi switches thinking. These models read it from `chat_template_kwargs`; Pi's own `"qwen"` format puts it somewhere they do not look.
- **`contextWindow`** is the model's real window. Without it Pi assumes about 33k and compacts your session too early.
- **`maxTokens`** is the longest answer Pi asks for: 32,768 on the large models, a fifth of the window on the 40,960 ones.
- **`input`** with `"image"` lets you attach images.

The models change. The [Models page](/models) is the current list: add a line for a new model, copying the closest one and changing its `id`, `name` and window, and remove one that has gone. A model shown there as Unavailable fails whatever this file says.

## If you set Pi up before

Earlier instructions used the `pi-localllm-provider` extension. If you set that up, remove its server so each model appears once: in Pi, run `/localllm` and delete the server for `llm.apache.org`.

## If it does not work

No **llmao** models under `/model` usually means the token was not accepted. With the extension, run `/login` again; without it, check the token in `models.json`.

To check a token on its own, without it going into your shell history:

```shell
read -rsp 'Token: ' T; echo
printf 'Authorization: Bearer %s\n' "$T" | curl -sS -H @- https://llm.apache.org/v1/models
unset T
```

A list of model IDs means the token is fine. `Authentication Error` means it is wrong or revoked; make a new one on [My Keys](/keys).
