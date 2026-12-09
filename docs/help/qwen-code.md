# Qwen Code

This setup has been tested with Qwen Code 0.26.1 on macOS.

## Install

```shell
npm install -g @qwen-code/qwen-code@latest
```

(`brew install qwen-code` also works.)

## `~/.qwen/settings.json`

```json
{
  "modelProviders": {
    "openai": [[]
[for models]      {
        "id": "[models.id]",
        "name": "Apache LLMAO - [models.name]",
        "baseUrl": "https://llm.apache.org/v1",
        "envKey": "LLMAO_KEY"
      }[if-index models last][else],[end]
[end]    ]
  },
  "security": {
    "auth": {
      "selectedType": "openai"
    }
  },
  "model": {
    "name": "[for models][if-index models first][models.id][end][end]"
  }
}
```

The list above shows two models that are serving now; add any other model ID from the [[]Models page](https://llm.apache.org/models) as another entry of the same shape. Note that `baseUrl` needs the `/v1` suffix.

## API key

Qwen Code loads `~/.qwen/.env` automatically, so the personal access token from [[]My Keys](https://llm.apache.org/keys) can go there:

```
LLMAO_KEY=<your personal access token>
```

(`chmod 600 ~/.qwen/.env`). Running `export LLMAO_KEY=...` in the shell works too, the same way as in the Codex guide.

## Run

```shell
qwen
```

Use `/model` inside Qwen Code to switch between the configured models.
