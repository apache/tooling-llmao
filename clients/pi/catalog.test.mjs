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
  outputCeiling,
  parseCatalog,
  parseGateway,
  thinkingLevelMap,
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
