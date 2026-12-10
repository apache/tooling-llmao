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

// node --test clients/pi/   (run by tests/test_pi_extension.py)

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  describeModels,
  effortFor,
  loadModels,
  outputCeiling,
  parseCatalog,
  parseGateway,
  thinkingLevelMap,
  withReasoningEffort,
} from "./catalog.js";

// Shapes as llm.apache.org serves them.
const QWEN27 = {
  model_name: "qwen3.8-27b",
  display_name: "Qwen3.8 27B",
  context_window: 131072,
  modality: "text+vision",
  supports_thinking: true,
  thinks_by_default: true,
  reasoning_effort_levels: ["xhigh", "medium", "low"],
};
const GEMMA = {
  model_name: "gemma4-26b",
  display_name: "Gemma 4 26B-A4B",
  context_window: 131072,
  modality: "text+vision",
  supports_thinking: true,
  thinks_by_default: false,
};
const QWEN8 = {
  model_name: "qwen3-8b",
  display_name: "Qwen3 8B",
  context_window: 40960,
  modality: "text",
  supports_thinking: true,
};
const PLAIN = { model_name: "plain-1b", context_window: 8192, modality: "text", supports_thinking: false };

test("the output ceiling is Governor's", () => {
  assert.equal(outputCeiling(131072), 32768);
  assert.equal(outputCeiling(65536), 32768);
  assert.equal(outputCeiling(40960), 8192);
  assert.equal(outputCeiling(32768), 6553);
});

test("the gateway decides what is offered, in its order, and the catalog describes it", () => {
  const specs = describeModels(
    [{ id: "gemma4-26b", max_input_tokens: 131072 }, { id: "qwen3.8-27b", max_input_tokens: 131072 }],
    [QWEN27, GEMMA, QWEN8],
  );
  // qwen3-8b is in the catalog but not reachable with this token: not offered.
  assert.deepEqual(
    specs.map((s) => s.id),
    ["gemma4-26b", "qwen3.8-27b"],
  );
  const [gemma, qwen] = specs;
  assert.equal(gemma.name, "Gemma 4 26B-A4B");
  assert.deepEqual(gemma.input, ["text", "image"]);
  assert.equal(gemma.contextWindow, 131072);
  assert.equal(gemma.maxTokens, 32768);
  assert.equal(qwen.reasoning, true);
});

test("the window is the smaller of the catalog's and the gateway's", () => {
  const [served] = describeModels([{ id: "qwen3-8b", max_input_tokens: 32768 }], [QWEN8]);
  assert.equal(served.contextWindow, 32768);
  assert.equal(served.maxTokens, 6553);
  const [catalogued] = describeModels([{ id: "qwen3-8b", max_input_tokens: 131072 }], [QWEN8]);
  assert.equal(catalogued.contextWindow, 40960);
  // Neither says: the cautious window.
  const [unknown] = describeModels([{ id: "x" }], []);
  assert.equal(unknown.contextWindow, 32768);
});

test("a model the catalog does not describe is treated as one that thinks", () => {
  const [m] = describeModels([{ id: "mystery-1b", max_input_tokens: 16384 }], [QWEN27]);
  assert.equal(m.name, "mystery-1b");
  assert.equal(m.reasoning, true);
  assert.deepEqual(m.input, ["text"]);
  // On/off only, so "off" switches it off and nothing else is claimed.
  assert.equal(effortFor(m.thinkingLevelMap, "medium"), undefined);
});

test("with no catalog at all, the gateway's models are still offered", () => {
  const specs = describeModels([{ id: "qwen3.8-27b", max_input_tokens: 131072 }], undefined);
  assert.equal(specs.length, 1);
  assert.equal(specs[0].reasoning, true);
});

test("a model that does not think gets no thinking map", () => {
  const [m] = describeModels([{ id: "plain-1b" }], [PLAIN]);
  assert.equal(m.reasoning, false);
  assert.equal(m.thinkingLevelMap, undefined);
});

test("a model the gateway lists for something other than chat is left out", () => {
  const specs = describeModels(
    [
      { id: "trashpanda-110m-apache", mode: "completion" },
      { id: "qwen3-8b", mode: "chat" },
      { id: "qwen3-8b" },
    ],
    [QWEN8],
  );
  assert.deepEqual(
    specs.map((s) => s.id),
    ["qwen3-8b"],
  );
});

test("a model offers exactly the levels it accepts", () => {
  const map = thinkingLevelMap(QWEN27.reasoning_effort_levels);
  assert.deepEqual(map, { minimal: null, low: "low", medium: "medium", high: null, xhigh: "xhigh", max: null });
  assert.equal(effortFor(map, "low"), "low");
  assert.equal(effortFor(map, "xhigh"), "xhigh");
  // Refused by the model, so never sent.
  assert.equal(effortFor(map, "high"), undefined);
  assert.equal(effortFor(map, "off"), undefined);
  assert.equal(effortFor(map, undefined), undefined);
});

test("a model that thinks without levels is an on/off switch", () => {
  const map = thinkingLevelMap(undefined);
  // medium is left unmapped, so Pi offers off and medium; nothing is sent as an effort.
  assert.deepEqual(map, { minimal: null, low: null, high: null, xhigh: null, max: null });
  assert.equal(effortFor(map, "medium"), undefined);
  // Levels Pi does not have are ignored rather than offered.
  assert.deepEqual(thinkingLevelMap(["none", "disable"]), map);
});

test("a malformed answer is refused, so Pi keeps the list it has", () => {
  assert.throws(() => parseGateway({ error: "no key" }), /no data array/);
  assert.throws(() => parseGateway(null), /no data array/);
  assert.throws(() => parseCatalog({ data: [] }), /no models array/);
  assert.deepEqual(parseGateway({ data: [{ id: "a" }] }), [{ id: "a" }]);
  assert.deepEqual(parseCatalog({ models: [GEMMA] }), [GEMMA]);
});

test("junk entries are skipped rather than registered", () => {
  const specs = describeModels(
    [null, { id: 7 }, { id: "qwen3-8b", max_input_tokens: -1 }, { id: "qwen3-8b" }],
    [null, { model_name: 3 }, QWEN8],
  );
  assert.deepEqual(
    specs.map((s) => [s.id, s.contextWindow]),
    [["qwen3-8b", 40960]],
  );
});

// ---- one refresh: the two requests and their failures ------------------

const API = "https://llm.example/v1";
const CATALOG = "https://llm.example/models.json";

/** A fetchJson that answers from `routes` and records every call. */
function fakeFetch(routes) {
  const calls = [];
  const fetchJson = async (url, token) => {
    calls.push({ url, token });
    const answer = routes[url];
    if (answer instanceof Error) throw answer;
    if (answer === undefined) throw new Error(`${url}: HTTP 404`);
    return answer;
  };
  return { fetchJson, calls };
}

const GATEWAY_BODY = { data: [{ id: "qwen3.8-27b", max_input_tokens: 131072 }] };

test("a refresh asks the gateway with the token and the catalog without it", async () => {
  const { fetchJson, calls } = fakeFetch({ [`${API}/models`]: GATEWAY_BODY, [CATALOG]: { models: [QWEN27] } });
  const { specs, catalog } = await loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: "pat", lastCatalog: undefined });
  assert.deepEqual(calls, [
    { url: `${API}/models`, token: "pat" },
    { url: CATALOG, token: undefined },
  ]);
  assert.equal(specs[0].name, "Qwen3.8 27B");
  assert.deepEqual(catalog, [QWEN27]);
});

test("without a token nothing is fetched", async () => {
  const { fetchJson, calls } = fakeFetch({});
  await assert.rejects(
    loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: undefined, lastCatalog: undefined }),
    /not logged in/,
  );
  assert.equal(calls.length, 0);
});

test("a gateway that refuses the token rejects, so Pi keeps the list it has", async () => {
  const { fetchJson } = fakeFetch({ [`${API}/models`]: new Error(`${API}/models: HTTP 401`), [CATALOG]: { models: [QWEN27] } });
  await assert.rejects(
    loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: "revoked", lastCatalog: [QWEN27] }),
    /HTTP 401/,
  );
});

test("a gateway answer that is not a model list rejects too", async () => {
  const { fetchJson } = fakeFetch({ [`${API}/models`]: { error: "maintenance" }, [CATALOG]: { models: [] } });
  await assert.rejects(
    loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: "pat", lastCatalog: undefined }),
    /no data array/,
  );
});

test("an unreachable catalog falls back to the last one read", async () => {
  const { fetchJson } = fakeFetch({ [`${API}/models`]: GATEWAY_BODY, [CATALOG]: new Error("timeout") });
  const { specs, catalog } = await loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: "pat", lastCatalog: [QWEN27] });
  assert.equal(specs[0].name, "Qwen3.8 27B");
  assert.deepEqual(specs[0].thinkingLevelMap?.xhigh, "xhigh");
  assert.deepEqual(catalog, [QWEN27]);
});

test("with no catalog ever read, the gateway's models still come, cautiously", async () => {
  const { fetchJson } = fakeFetch({ [`${API}/models`]: GATEWAY_BODY, [CATALOG]: { nope: true } });
  const { specs, catalog } = await loadModels({ fetchJson, apiBase: API, catalogUrl: CATALOG, token: "pat", lastCatalog: undefined });
  assert.equal(specs[0].name, "qwen3.8-27b");
  assert.equal(specs[0].reasoning, true);
  assert.equal(effortFor(specs[0].thinkingLevelMap, "xhigh"), undefined);
  assert.equal(catalog, undefined);
});

// ---- adding reasoning_effort to a request -------------------------------

const PROVIDER = "llmao";
const QWEN_MODEL = { provider: PROVIDER, id: "qwen3.8-27b", thinkingLevelMap: thinkingLevelMap(QWEN27.reasoning_effort_levels) };
const GEMMA_MODEL = { provider: PROVIDER, id: "gemma4-26b", thinkingLevelMap: thinkingLevelMap(undefined) };
const BODY = { model: "qwen3.8-27b", messages: [], chat_template_kwargs: { enable_thinking: true } };

test("a level the model accepts is added as reasoning_effort, on a copy", () => {
  const body = structuredClone(BODY);
  const out = withReasoningEffort(body, QWEN_MODEL, "low", PROVIDER);
  assert.deepEqual(out, { ...BODY, reasoning_effort: "low" });
  // Pi's payload itself is untouched.
  assert.deepEqual(body, BODY);
});

test("another provider's requests are never touched", () => {
  const other = { provider: "openrouter", id: "qwen3.8-27b", thinkingLevelMap: QWEN_MODEL.thinkingLevelMap };
  assert.equal(withReasoningEffort(BODY, other, "low", PROVIDER), undefined);
  assert.equal(withReasoningEffort(BODY, undefined, "low", PROVIDER), undefined);
});

test("a request for a different model than the session's is left alone", () => {
  // A side call, such as a summary, made with another model.
  assert.equal(withReasoningEffort({ ...BODY, model: "qwen3-8b" }, QWEN_MODEL, "low", PROVIDER), undefined);
});

test("off, a refused level, and an on/off model send no reasoning_effort", () => {
  assert.equal(withReasoningEffort(BODY, QWEN_MODEL, "off", PROVIDER), undefined);
  assert.equal(withReasoningEffort(BODY, QWEN_MODEL, undefined, PROVIDER), undefined);
  assert.equal(withReasoningEffort(BODY, QWEN_MODEL, "high", PROVIDER), undefined);
  assert.equal(withReasoningEffort({ ...BODY, model: "gemma4-26b" }, GEMMA_MODEL, "medium", PROVIDER), undefined);
});

test("a payload that is not a request body is left alone", () => {
  for (const payload of [undefined, null, "text", 3, [BODY]]) {
    assert.equal(withReasoningEffort(payload, QWEN_MODEL, "low", PROVIDER), undefined);
  }
});
