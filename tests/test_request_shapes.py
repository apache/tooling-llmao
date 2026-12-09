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

"""Request shapes clients send that a chat template must still accept.

The unit tests cover the Gemini tool-turn fix in litellm_hooks.py. The
proxy test sends both shapes the gateway launcher used to rewrite on the
client's machine, and checks what reaches the model server: a Gemini tool
result in a model turn (fixed by the hook), and an Anthropic system-role
message in the middle of the conversation (fixed by LiteLLM itself; pinned
so a LiteLLM upgrade that stops doing it is caught here).
"""

import asyncio
import copy
import json
import pathlib
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import httpx
import pytest
import yaml

from litellm_hooks import gemini_tool_turns, move_function_responses

CALL = {"functionCall": {"name": "ls", "args": {}}}
RESULT = {"functionResponse": {"name": "ls", "response": {"out": "a b"}}}
ASK = {"role": "user", "parts": [{"text": "list files"}]}


def _hook(data, call_type="agenerate_content"):
    return asyncio.run(
        gemini_tool_turns.async_pre_call_hook(user_api_key_dict=None, cache=None, data=data, call_type=call_type)
    )


def test_result_in_its_own_model_turn_becomes_a_user_turn():
    contents = [ASK, {"role": "model", "parts": [CALL]}, {"role": "model", "parts": [RESULT]}]
    assert move_function_responses(contents) == [
        ASK,
        {"role": "model", "parts": [CALL]},
        {"role": "user", "parts": [RESULT]},
    ]


def test_result_beside_the_call_is_split_out_after_it():
    contents = [ASK, {"role": "model", "parts": [{"text": "looking"}, CALL, RESULT]}]
    assert move_function_responses(contents) == [
        ASK,
        {"role": "model", "parts": [{"text": "looking"}, CALL]},
        {"role": "user", "parts": [RESULT]},
    ]


def test_well_formed_contents_come_back_untouched():
    contents = [ASK, {"role": "model", "parts": [CALL]}, {"role": "user", "parts": [RESULT]}]
    before = copy.deepcopy(contents)
    assert move_function_responses(contents) is contents
    assert contents == before


def test_the_input_is_not_edited_in_place():
    contents = [ASK, {"role": "model", "parts": [CALL, RESULT]}]
    before = copy.deepcopy(contents)
    move_function_responses(contents)
    assert contents == before


def test_other_fields_of_the_model_turn_survive():
    turn = {"role": "model", "parts": [CALL, RESULT], "extra": 1}
    assert move_function_responses([turn])[0] == {"role": "model", "parts": [CALL], "extra": 1}


@pytest.mark.parametrize("call_type", ["agenerate_content", "agenerate_content_stream"])
def test_hook_rewrites_both_gemini_routes(call_type):
    data = {"contents": [ASK, {"role": "model", "parts": [CALL, RESULT]}]}
    assert _hook(data, call_type)["contents"][-1] == {"role": "user", "parts": [RESULT]}


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses"])
def test_hook_leaves_other_routes_alone(call_type):
    # A chat request never has "contents"; this one does, to prove the hook
    # goes by the route and not by the shape of the body.
    data = {"contents": [{"role": "model", "parts": [RESULT]}]}
    before = copy.deepcopy(data)
    assert _hook(data, call_type) == before


@pytest.mark.parametrize("contents", [None, "text", [], ["not a turn"], [{"role": "model", "parts": "x"}]])
def test_hook_passes_odd_bodies_through(contents):
    data = {"contents": contents}
    assert _hook(data) == {"contents": contents}


class _Backend(BaseHTTPRequestHandler):
    received: ClassVar[list[dict]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Backend.received.append(json.loads(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        reply = {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "created": 1677858288,
            "model": "mock",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def backend_url():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        _, port = s.getsockname()
    server = ThreadingHTTPServer(("127.0.0.1", port), _Backend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


# CI only: boots LiteLLM's proxy in-process, which takes seconds.
@pytest.mark.ci_only
def test_what_reaches_the_model_server(backend_url):
    async def run():
        _Backend.received.clear()
        config = {
            "litellm_settings": {"drop_params": True, "callbacks": ["litellm_hooks.gemini_tool_turns"]},
            "general_settings": {"master_key": "sk-test"},
            "model_list": [
                {
                    "model_name": "qwen",
                    "litellm_params": {"model": "hosted_vllm/Qwen/Qwen", "api_base": backend_url, "api_key": "sk-vllm"},
                }
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config, f)
            config_path = f.name

        # Imported here: importing litellm costs seconds, and this module is
        # collected on every pre-push run with this test deselected.
        import litellm
        from litellm.proxy.proxy_server import app, initialize

        saved = (litellm.drop_params, list(litellm.callbacks))
        try:
            await initialize(config=config_path)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://proxy.test") as client:
                auth = {"Authorization": "Bearer sk-test"}

                resp = await client.post(
                    "/v1beta/models/qwen:generateContent",
                    headers=auth,
                    json={"contents": [ASK, {"role": "model", "parts": [CALL]}, {"role": "model", "parts": [RESULT]}]},
                )
                assert resp.status_code == 200, resp.text
                last = _Backend.received[-1]["messages"][-1]
                assert last["role"] == "tool", last
                assert json.loads(last["content"]) == {"out": "a b"}

                resp = await client.post(
                    "/v1/messages",
                    headers=auth,
                    json={
                        "model": "qwen",
                        "max_tokens": 10,
                        "system": "top",
                        "messages": [
                            {"role": "user", "content": "hi"},
                            {"role": "system", "content": "a reminder"},
                            {"role": "user", "content": "again"},
                        ],
                    },
                )
                assert resp.status_code == 200, resp.text
                roles = [m["role"] for m in _Backend.received[-1]["messages"]]
                # Qwen's chat templates refuse a system message anywhere but first.
                assert roles[0] == "system"
                assert "system" not in roles[1:], roles
                assert "a reminder" in json.dumps(_Backend.received[-1]["messages"][1:])
        finally:
            litellm.drop_params, litellm.callbacks = saved[0], saved[1]
            pathlib.Path(config_path).unlink(missing_ok=True)

    asyncio.run(run())
