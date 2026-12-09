// Licensed to the Apache Software Foundation (ASF) under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  The ASF licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing,
// software distributed under the License is distributed on an
// "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
// KIND, either express or implied.  See the License for the
// specific language governing permissions and limitations
// under the License.

// Apache LLMAO as a Pi provider (docs/help/pi.md).
//
//   pi install git:github.com/apache/tooling-llmao@main
//   /login   -> Apache LLMAO -> paste a personal access token
//
// The token goes into Pi's own credential store through /login, never a
// shell variable or a file of ours. The model list is fetched rather than
// declared: Pi refreshes a dynamic provider in the background at startup,
// when /model opens and after /login, and keeps the last list for offline
// use. What each model can do comes from llmao's catalog (catalog.js says
// how), so nothing here needs changing when models.yaml does.
//
// Thinking is switched the way Governor switches it: chat_template_kwargs
// with enable_thinking, which every llmao model reads. A model whose catalog
// entry lists reasoning_effort_levels also gets the chosen level as a
// top-level reasoning_effort, added by the before_provider_request handler,
// because Pi's chat-template format has no way to send both.

import { createProvider, type Model } from "@earendil-works/pi-ai";
import { openAICompletionsApi } from "@earendil-works/pi-ai/compat";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import {
  type CatalogModel,
  DEFAULT_BASE_URL,
  describeModels,
  effortFor,
  type ModelSpec,
  parseCatalog,
  parseGateway,
} from "./catalog.js";

const PROVIDER = "llmao";
// For testing against another llmao; everyone else wants the default.
const BASE = (process.env.LLMAO_BASE_URL || DEFAULT_BASE_URL).replace(/\/+$/, "");
const API_BASE = `${BASE}/v1`;
const CATALOG_URL = `${BASE}/models.json`;
const FETCH_TIMEOUT_MS = 15_000;

// The last catalog read in this process. If the portal cannot be reached,
// the gateway's list is still described from this rather than from
// defaults, as Governor does.
let lastCatalog: CatalogModel[] | undefined;

async function getJson(url: string, signal: AbortSignal, token?: string): Promise<unknown> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(url, { headers, signal });
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  return res.json();
}

function toModel(spec: ModelSpec): Model<"openai-completions"> {
  return {
    id: spec.id,
    name: spec.name,
    api: "openai-completions",
    provider: PROVIDER,
    baseUrl: API_BASE,
    reasoning: spec.reasoning,
    input: spec.input,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: spec.contextWindow,
    maxTokens: spec.maxTokens,
    compat: {
      thinkingFormat: "chat-template",
      chatTemplateKwargs: { enable_thinking: { $var: "thinking.enabled" } },
      // The level travels as reasoning_effort only through the handler
      // below, and only for models that accept one.
      supportsReasoningEffort: false,
      // These chat templates handle "system"; "developer" is OpenAI's.
      supportsDeveloperRole: false,
    },
    ...(spec.thinkingLevelMap ? { thinkingLevelMap: spec.thinkingLevelMap } : {}),
  };
}

export default function (pi: ExtensionAPI) {
  const provider = createProvider({
    id: PROVIDER,
    name: "Apache LLMAO",
    baseUrl: API_BASE,
    auth: {
      apiKey: {
        name: "Apache LLMAO personal access token",
        async login(interaction) {
          const key = await interaction.prompt({
            type: "secret",
            message: `Personal access token (create one at ${BASE}/keys)`,
          });
          return { type: "api_key", key: key.trim() };
        },
        async resolve({ credential }) {
          return credential?.key ? { auth: { apiKey: credential.key }, source: "stored token" } : undefined;
        },
      },
    },
    models: [],
    api: openAICompletionsApi(),
    // A throw keeps the list Pi already has: an unreachable gateway or a
    // revoked token must not empty the model picker.
    async fetchModels(context) {
      const token = context.credential?.type === "api_key" ? context.credential.key : undefined;
      if (!token) throw new Error("not logged in: run /login and choose Apache LLMAO");
      const signal = AbortSignal.any([context.signal, AbortSignal.timeout(FETCH_TIMEOUT_MS)]);
      const gateway = parseGateway(await getJson(`${API_BASE}/models`, signal, token));
      try {
        lastCatalog = parseCatalog(await getJson(CATALOG_URL, signal));
      } catch {
        // Keep lastCatalog; with none, models get catalog.js's cautious defaults.
      }
      return describeModels(gateway, lastCatalog).map(toModel);
    },
  });

  pi.registerProvider(provider);

  // Add the thinking level as reasoning_effort, for this provider's requests
  // only and only for models that accept levels. Checked against both the
  // session's model and the payload's, so a request to anything else -- or
  // a side call made with another model -- passes through untouched.
  pi.on("before_provider_request", (event, ctx) => {
    const model = ctx.model;
    if (!model || model.provider !== PROVIDER) return undefined;
    const payload = event.payload;
    if (!payload || typeof payload !== "object" || (payload as { model?: unknown }).model !== model.id) {
      return undefined;
    }
    const effort = effortFor(model.thinkingLevelMap, ctx.thinkingLevel);
    if (!effort) return undefined;
    return { ...(payload as Record<string, unknown>), reasoning_effort: effort };
  });
}
