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

// llmao's models as Pi should see them. Governor's rules (its config/llmao),
// in Pi's shape, so the two read the gateway the same way:
//
//   - The gateway's GET /v1/models, asked with the person's own token,
//     decides which models are offered: the ones that token can reach.
//   - The portal's public GET /models.json, built from models.yaml,
//     describes them. A model it does not describe gets cautious defaults.
//   - A model's window is the smaller of the two.
//
// Nothing here names a model. A change to models.yaml reaches Pi at its
// next refresh, with no change to this file.
//
// Plain JavaScript with JSDoc types, so CI can test it with whatever Node
// the runner has; index.ts, which Pi loads, imports it.

/** @typedef {"minimal" | "low" | "medium" | "high" | "xhigh" | "max"} PiLevel */
/** @typedef {Partial<Record<PiLevel | "off", string | null>>} LevelMap */

/**
 * @typedef {object} GatewayModel  One entry of the gateway's /v1/models.
 * @property {string} id
 * @property {number} [max_input_tokens]  The window actually served.
 * @property {string} [mode]
 */

/**
 * @typedef {object} CatalogModel  One entry of the portal's /models.json.
 * @property {string} model_name
 * @property {string} [display_name]
 * @property {number} [context_window]
 * @property {string} [modality]  "text" or "text+vision".
 * @property {boolean} [supports_thinking]
 * @property {boolean} [thinks_by_default]
 * @property {string[]} [reasoning_effort_levels]
 */

/**
 * @typedef {object} ModelSpec  What Pi registers for one model.
 * @property {string} id
 * @property {string} name
 * @property {boolean} reasoning
 * @property {("text" | "image")[]} input
 * @property {number} contextWindow
 * @property {number} maxTokens
 * @property {LevelMap} [thinkingLevelMap]
 */

export const DEFAULT_BASE_URL = "https://llm.apache.org";

/** Pi's thinking levels above "off", in order. */
export const PI_LEVELS = /** @type {const} */ (["minimal", "low", "medium", "high", "xhigh", "max"]);

// Governor's output ceiling: 32,768 on windows of 64k or more, a fifth of
// the window on smaller ones.
const LARGE_WINDOW = 65536;
const LARGE_OUTPUT = 32768;

// Neither the catalog nor the gateway gave a window: a small one is the
// cautious guess, since a large one that is wrong fails every long request.
const FALLBACK_WINDOW = 32768;

/**
 * The largest output a call may ask for, by Governor's rule.
 * @param {number} window
 * @returns {number}
 */
export function outputCeiling(window) {
  return window >= LARGE_WINDOW ? LARGE_OUTPUT : Math.floor(window / 5);
}

/**
 * Pi's thinking levels for a model, from the reasoning_effort values the
 * catalog says it accepts. Each accepted level is offered as itself and every
 * other level is hidden, so the menu shows what the model really does:
 * qwen3.8-27b accepts xhigh, medium and low, and refuses high outright.
 *
 * A model that thinks but takes no levels is an on/off switch, and is offered
 * as "off" and "medium": medium stands for "on". Levels left unmapped are what
 * Pi shows by default, so the others are hidden explicitly.
 *
 * @param {readonly string[] | undefined} levels
 * @returns {LevelMap}
 */
export function thinkingLevelMap(levels) {
  const accepted = new Set((levels ?? []).filter((l) => /** @type {readonly string[]} */ (PI_LEVELS).includes(l)));
  if (accepted.size === 0) {
    return { minimal: null, low: null, high: null, xhigh: null, max: null };
  }
  /** @type {LevelMap} */
  const map = {};
  for (const level of PI_LEVELS) map[level] = accepted.has(level) ? level : null;
  return map;
}

/**
 * The top-level reasoning_effort to send for the session's thinking level,
 * or undefined to send none. Only a level the model accepts has a string in
 * its map; on/off models have none, and "off" never sends one.
 *
 * @param {LevelMap | undefined} map
 * @param {string | undefined} level
 * @returns {string | undefined}
 */
export function effortFor(map, level) {
  if (!map || !level || level === "off") return undefined;
  const value = map[/** @type {PiLevel} */ (level)];
  return typeof value === "string" ? value : undefined;
}

/**
 * @param {unknown} n
 * @returns {number | undefined}
 */
function positive(n) {
  return typeof n === "number" && Number.isFinite(n) && n > 0 ? Math.floor(n) : undefined;
}

/**
 * Combine the two lists, in the gateway's order.
 *
 * @param {readonly GatewayModel[]} gateway
 * @param {readonly CatalogModel[] | undefined} catalog
 * @returns {ModelSpec[]}
 */
export function describeModels(gateway, catalog) {
  /** @type {Map<string, CatalogModel>} */
  const byName = new Map();
  for (const entry of catalog ?? []) {
    if (entry && typeof entry.model_name === "string") byName.set(entry.model_name, entry);
  }

  /** @type {ModelSpec[]} */
  const specs = [];
  const seen = new Set();
  for (const g of gateway) {
    if (!g || typeof g.id !== "string" || seen.has(g.id)) continue;
    // Pi chats. A model the gateway lists for another purpose, such as plain
    // completion, would fail every request it was sent.
    if (typeof g.mode === "string" && g.mode !== "chat") continue;
    seen.add(g.id);

    const c = byName.get(g.id);
    const windows = [positive(c?.context_window), positive(g.max_input_tokens)].filter(
      /** @returns {n is number} */ (n) => n !== undefined,
    );
    const contextWindow = windows.length > 0 ? Math.min(...windows) : FALLBACK_WINDOW;

    // Not described: treated as a model that thinks, as Governor does, so
    // that "off" sends enable_thinking: false rather than nothing.
    const reasoning = c ? c.supports_thinking === true : true;
    const vision = typeof c?.modality === "string" && c.modality.split("+").includes("vision");

    specs.push({
      id: g.id,
      name: (typeof c?.display_name === "string" && c.display_name) || g.id,
      reasoning,
      input: vision ? ["text", "image"] : ["text"],
      contextWindow,
      maxTokens: outputCeiling(contextWindow),
      ...(reasoning ? { thinkingLevelMap: thinkingLevelMap(c?.reasoning_effort_levels) } : {}),
    });
  }
  return specs;
}

/**
 * The entries of a /v1/models body; throws on anything else, so a bad answer
 * leaves Pi on the list it already has.
 *
 * @param {unknown} body
 * @returns {GatewayModel[]}
 */
export function parseGateway(body) {
  const data = /** @type {{data?: unknown}} */ (body)?.data;
  if (!Array.isArray(data)) throw new Error("gateway /v1/models: no data array");
  return data;
}

/**
 * The entries of a /models.json body; throws on anything else.
 *
 * @param {unknown} body
 * @returns {CatalogModel[]}
 */
export function parseCatalog(body) {
  const models = /** @type {{models?: unknown}} */ (body)?.models;
  if (!Array.isArray(models)) throw new Error("catalog /models.json: no models array");
  return models;
}
