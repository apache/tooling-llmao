# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""GET /models.json: what each model is and how to call it, for services
built on the gateway, so they need not keep their own copy of models.yaml."""

from __future__ import annotations

import asyncio
import json
import pathlib

import asfquart

from llmao.models import catalog, load_models

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODELS = load_models(ROOT / "models.yaml")


def _by_name(rows):
    return {r["model_name"]: r for r in rows}


def test_the_catalog_says_how_each_model_thinks_and_its_window():
    rows = _by_name(catalog(MODELS))
    assert {"gemma4-26b", "qwen3.8-27b", "qwen3-8b"} <= set(rows)
    gemma, qwen27, qwen8 = rows["gemma4-26b"], rows["qwen3.8-27b"], rows["qwen3-8b"]
    assert gemma["context_window"] == 131072 and qwen8["context_window"] == 40960
    assert gemma["supports_thinking"] is True and gemma["thinks_by_default"] is False
    assert qwen27["thinks_by_default"] is True
    assert qwen27["reasoning_effort_levels"] == ["xhigh", "medium", "low"]
    assert "reasoning_effort_levels" not in gemma


def test_effort_levels_are_written_as_strings():
    # YAML 1.1 reads a bare off, no or yes as a boolean, and the catalog
    # then serves "False": a level no model accepts. Quote such a level.
    for model in MODELS:
        for level in model.model_info.get("reasoning_effort_levels") or ():
            assert isinstance(level, str), (model.model_name, level)


def test_the_catalog_names_nothing_about_where_or_how_a_model_is_served():
    for row in catalog(MODELS):
        assert set(row) <= {
            "model_name",
            "display_name",
            "good_for",
            "context_window",
            "modality",
            "supports_thinking",
            "thinks_by_default",
            "reasoning_effort_levels",
            "tool_use",
            "license",
            "openness",
        }
    text = json.dumps(catalog(MODELS))
    for secret in (
        "vllm",
        "hf_home",
        "api_base",
        "api_key",
        "weights_distribution",
        "training_data_provenance",
        "provenance_record",
        "--max-num-batched-tokens",
    ):
        assert secret not in text


def _app():
    if asfquart.APP is None:
        asfquart.construct("llmao", app_dir=str(ROOT), cfg_file="config.yaml.example", oauth=False, force_login=False)
    import api

    return api


def test_models_json_needs_no_sign_in(monkeypatch):
    api = _app()
    monkeypatch.setattr(api.APP, "models", MODELS, raising=False)

    async def get():
        response = await api.APP.test_client().get("/models.json")
        return response.status_code, json.loads(await response.get_data())

    status, body = asyncio.run(get())
    assert status == 200
    assert _by_name(body["models"])["qwen3.8-27b"]["context_window"] == 131072
