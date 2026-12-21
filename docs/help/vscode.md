# VS Code

1. Run **Chat: Manage Language Models** from the Command Palette and select
   **Add Models** → **Custom Endpoint**.
2. Name the group **Apache LLMAO**. When VS Code asks for the API key,
   use a personal access token from [[]My Keys](/keys). Choose **Messages**
   as the API type.
3. In `chatLanguageModels.json`, replace just the value of `models` in the new
   group with the array below. Keep the `apiKey` reference VS Code created.

```json
[vscode_models]
```

Save the file and select a model in chat. For agent mode, choose one with
`toolCalling` set to `true`. The input limit leaves room for the output
within each model’s context window.

The examples prefer models that are serving now. Check [[]Models](/models)
for availability and the [[]VS Code Custom Endpoint guide](https://code.visualstudio.com/docs/agent-customization/model-providers#_add-a-custom-endpoint-model)
for provider settings.
