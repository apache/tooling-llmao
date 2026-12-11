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
"""Memory keys stay one path segment, so a form field cannot retarget the master key."""

from __future__ import annotations

import asyncio

import httpx

from llmao.proxy.client import MemoryStore
from tests.fake_transport import fake_memory


def _on_the_wire(key: str) -> bytes:
    """The path httpx sends. LiteLLMTransport joins the same way: a base URL ending in /."""
    with httpx.Client(base_url="http://127.0.0.1:4000/") as client:
        return client.build_request("DELETE", MemoryStore._path(key)).url.raw_path


def test_a_normal_memory_key_is_unchanged():
    assert MemoryStore._path("llmao:tiers") == "v1/memory/llmao:tiers"
    assert _on_the_wire("llmao:tiers") == b"/v1/memory/llmao:tiers"


def test_a_dotdot_key_stays_inside_v1_memory():
    """httpx collapses an unencoded /../ out of /v1/memory. The encoded key stays one segment."""
    key = "llmao:log:user:alice:/../llmao:tiers"
    assert _on_the_wire(key) == b"/v1/memory/llmao:log:user:alice:%2F..%2Fllmao:tiers"


def test_a_key_aimed_at_another_admin_route_stays_inside_v1_memory():
    key = "llmao:log:user:alice:/../../../schedule/model_cost_map_reload"
    sent = _on_the_wire(key)
    assert sent == b"/v1/memory/llmao:log:user:alice:%2F..%2F..%2F..%2Fschedule%2Fmodel_cost_map_reload"
    assert not sent.startswith(b"/schedule/")


def test_get_put_and_delete_all_send_the_encoded_key():
    transport, rows = fake_memory()
    memory = MemoryStore(transport)
    key = "llmao:log:user:alice:/../llmao:tiers"
    asyncio.run(memory.put(key, "seen"))
    assert asyncio.run(memory.get(key)) == "seen"
    asyncio.run(memory.delete(key))
    assert asyncio.run(memory.get(key)) is None
    assert rows == {}
    assert [call.path for call in transport.calls] == [MemoryStore._path(key)] * 4
