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

"""models.yaml rows against LiteLLM's own Deployment type.

Apart from test_models.py on purpose: these two tests import LiteLLM, which
costs 8 s, and they read nothing of llmao's code. Their inputs are models.yaml
and the LiteLLM version, so the pre-push hook runs this file only when one of
those changed (.pre-commit-config.yaml, pytest-models-yaml); CI always does.
"""

from __future__ import annotations

import pathlib

import yaml
from litellm.types.router import Deployment

ROOT = pathlib.Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "models.yaml"


def test_litellm_deployment_preserves_model_info_extras():
    """Regression: LiteLLM Deployment/ModelInfo must accept ASF metadata fields.

    Inventory UX stores governance fields under model_info (flat). If a future
    litellm version rejects extras, this test fails and we must revisit.
    """
    entry = {
        "model_name": "gemma4-26b",
        "litellm_params": {
            "model": "openai/gemma4-26b",
            "api_base": "http://127.0.0.1:8001",
            "api_key": "sk-test",
        },
        "model_info": {
            "display_name": "Gemma test",
            "license": "Apache-2.0",
            "openness": "open-weight",
            "weights_distribution": "google/gemma",
            "training_data_provenance": "undisclosed",
            "provenance_record": "absent",
            "self_hosted": True,
            "supports_thinking": True,
            "thinks_by_default": False,
            "notes": "regression probe",
        },
    }
    dep = Deployment(**entry)
    info = dep.model_info
    assert info is not None
    assert getattr(info, "display_name", None) == "Gemma test"
    assert getattr(info, "license", None) == "Apache-2.0"
    assert getattr(info, "openness", None) == "open-weight"
    assert getattr(info, "provenance_record", None) == "absent"
    assert getattr(info, "self_hosted", None) is True
    assert getattr(info, "supports_thinking", None) is True


def test_roundtrip_yaml_through_deployment():
    """models.yaml rows must construct as LiteLLM Deployments."""
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for entry in data["models"]:
        # Deployment requires api_key etc.; example has CHANGE_ME placeholders — fine.
        dep = Deployment(**entry)
        assert dep.model_name
        assert dep.model_info is not None
        assert getattr(dep.model_info, "license", None)
