# Claude Code

Point Claude Code at `https://llm.apache.org`. Use a model id from the [[]Models page](/models). This example uses `[model.id]`, an open-weight model the gateway is serving now. `$LLMAO_KEY` is the personal access token from [[]My Keys](/keys).

```sh
export ANTHROPIC_BASE_URL=https://llm.apache.org
export ANTHROPIC_AUTH_TOKEN="$LLMAO_KEY"
[if-any model.effort]export CLAUDE_CODE_EFFORT_LEVEL=[model.effort]
[end]export CLAUDE_CODE_MAX_CONTEXT_TOKENS=[model.claude_context]
export CLAUDE_CODE_MAX_OUTPUT_TOKENS=[model.claude_output]
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export ENABLE_TOOL_SEARCH=false
export MODEL=[model.id]
for v in ANTHROPIC_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL \
         ANTHROPIC_DEFAULT_HAIKU_MODEL CLAUDE_CODE_SUBAGENT_MODEL; do
  export "$v=$MODEL"
done
claude
```

Set `ANTHROPIC_AUTH_TOKEN`, not `ANTHROPIC_API_KEY`. The base URL has no `/v1`. Every role uses the same model, because the gateway answers only for the models it serves.

Once it starts, `/status` shows the address and the credentials the session is using. Check it if you have signed in to Claude Code before: the address should be `https://llm.apache.org`.

`CLAUDE_CODE_MAX_CONTEXT_TOKENS` matters. Claude Code assumes a 200k window for a model it does not recognise and compacts too late. Set it below the model's window. The [[]Models page](/models) lists each window.

`CLAUDE_CODE_MAX_OUTPUT_TOKENS` goes with it. Prompt and response share the window, and a request that asks for more than is left is rejected before it runs. The two settings must add up to less than the window: [model.claude_context] and [model.claude_output] against [model.context] for `[model.id]`.

Prefer a model that does not think before it answers. A model that reasons before it emits can sit silent long enough that Claude Code abandons the stream and retries. [if-any model.thinks]`[model.id]` thinks first, so expect the odd retry; when the [[]Models page](/models) shows a model that does not, use that.[else]`[model.id]` starts emitting immediately.[end]

`CLAUDE_CODE_EFFORT_LEVEL` is for a model that refuses Claude Code's default effort, `high`. The [[]Models page](/models) lists the levels each model accepts. [if-any model.effort]`[model.id]` accepts [model.levels], so the example sets `[model.effort]`.[else]`[model.id]` accepts the default, so the example leaves it out.[end] `claude --effort medium` sets a value for one run.

`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` turns off update checks, telemetry, and error reports, which do not go through the gateway.

`ENABLE_TOOL_SEARCH=false` turns off tool search, which has Claude Code hold back tool definitions for the model to load on demand. Before Claude Code v2.1.304, tool search was off behind an `ANTHROPIC_BASE_URL` gateway unless you turned it on. Since then it is on by default, and it has to be turned off here. With it off, every tool definition is sent with the request and counts against the context window.

## Keeping the settings

To avoid exporting these in every shell, put them in the `env` block of `~/.claude/settings.json`. Claude Code applies them each time it starts, and other tools in your shell do not see them.

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://llm.apache.org",
    "ANTHROPIC_AUTH_TOKEN": "<your personal access token>",
    "ANTHROPIC_MODEL": "[model.id]",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "[model.id]",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "[model.id]",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "[model.id]",
    "CLAUDE_CODE_SUBAGENT_MODEL": "[model.id]",
[if-any model.effort]    "CLAUDE_CODE_EFFORT_LEVEL": "[model.effort]",
[end]    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "[model.claude_context]",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "[model.claude_output]",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_TOOL_SEARCH": "false"
  }
}
```

That file holds your token, so keep it in your home directory and out of any repository.

## What does not work

Tools such as web search fail in Claude Code today. Conversation works.
