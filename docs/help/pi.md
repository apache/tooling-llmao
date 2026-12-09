# Pi

This connects the [Pi coding agent](https://pi.dev) to `https://llm.apache.org/v1`. You need Pi installed (`pi --version`) and a personal access token from [My Keys](/keys). Written against Pi 1.8; run `pi update` if you are on an older version.

There are two ways to set it up. Declaring the provider yourself takes a minute longer and is the only way to get thinking levels; the extension is quicker but every model shows thinking as **off**.

## Declare the provider (recommended)

N.B. this config is correct as of today, as served models change you will need to edit to suit.

Pi cannot ask the gateway which models think or how to switch it on, so each model says so in Pi's own config. Create `~/.pi/agent/models.json`:

```json
{
  "providers": {
    "llmao": {
      "baseUrl": "https://llm.apache.org/v1",
      "api": "openai-completions",
      "apiKey": "YOUR-PERSONAL-ACCESS-TOKEN",
      "models": [
        {
          "id": "gemma4-26b",
          "name": "Gemma 4 26B-A4B",
          "reasoning": true,
          "input": ["text", "image"],
          "contextWindow": 131072,
          "maxTokens": 32768,
          "compat": {
            "thinkingFormat": "chat-template",
            "chatTemplateKwargs": { "enable_thinking": { "$var": "thinking.enabled" } }
          }
        },
        {
          "id": "qwen3.8-27b",
          "name": "Qwen3.8 27B",
          "reasoning": true,
          "input": ["text", "image"],
          "contextWindow": 131072,
          "maxTokens": 32768,
          "compat": { "thinkingFormat": "qwen" },
          "thinkingLevelMap": { "high": "medium", "xhigh": null, "max": null }
        },
        {
          "id": "qwen3.8-27b-int4",
          "name": "Qwen3.8 27B INT4",
          "reasoning": true,
          "input": ["text", "image"],
          "contextWindow": 131072,
          "maxTokens": 32768,
          "compat": { "thinkingFormat": "qwen" },
          "thinkingLevelMap": { "high": "medium", "xhigh": null, "max": null }
        },
        {
          "id": "qwen3.5-9b",
          "name": "Qwen3.5 9B",
          "reasoning": true,
          "input": ["text", "image"],
          "contextWindow": 131072,
          "maxTokens": 32768,
          "compat": { "thinkingFormat": "qwen" }
        },
        {
          "id": "qwen3-8b",
          "name": "Qwen3 8B",
          "reasoning": true,
          "input": ["text"],
          "contextWindow": 40960,
          "maxTokens": 32768,
          "compat": { "thinkingFormat": "qwen" }
        }
      ]
    }
  }
}
```

Put your token in place of `YOUR-PERSONAL-ACCESS-TOKEN` with an editor, not on a command line, and make the file readable only by you:

```shell
chmod 600 ~/.pi/agent/models.json
```

If you already have a `models.json`, add the `llmao` entry to its `providers` rather than replacing the file.

Then start Pi, run `/model`, and pick a model under `llmao`. **Shift+Tab** cycles thinking levels.

### What the settings do

- **`reasoning: true`** tells Pi the model can think. Left out, Pi offers only "off", and shows *Current model does not support thinking*.
- **`thinkingFormat`** is how Pi asks for it. The Qwen models take a level; `gemma4-26b` is on or off, so it shows as a switch rather than a ladder.
- **`thinkingLevelMap`** on the two 27B models sends `medium` when you choose `high`. These models reject `high`, and without the map Pi passes it straight through and the request fails.
- **`contextWindow`** and **`maxTokens`** are the real limits. Without them Pi assumes about 33k of context and compacts your session too early.

The models change. The [Models page](/models) is the current list; a model it shows as Unavailable fails whatever this file says. When one is added, copy the entry closest to it and change the `id`, `name` and limits.

## Or use the extension

Quicker, but thinking stays off for every model.

```text
pi install npm:pi-localllm-provider
```

Start Pi, run `/localllm`, choose **Add server**, and give it a name, the base URL `https://llm.apache.org/v1`, and your token. Pi lists the models the gateway offers; enable the ones you want.

Don't use both for the same models, or each appears twice in `/model`.

## If it does not work

Check the token itself, without it going into your shell history:

```shell
read -rsp 'Token: ' T; echo
printf 'Authorization: Bearer %s\n' "$T" | curl -sS -H @- https://llm.apache.org/v1/models
unset T
```

A list of model IDs means the token is fine and the problem is in Pi's config. `Authentication Error` means the token is wrong or revoked; make a new one on [My Keys](/keys).
