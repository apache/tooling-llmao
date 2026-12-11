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

"""A server that answers /health but has stopped working, and the limits LiteLLM holds on each deployment.

2026-12-11: qwen3.5-9b's vLLM on a shared GB10 stopped finishing requests
for six hours while /health answered 200 and the Models page read Healthy.
LiteLLM waited 6000 s on each request (its default), retried each twice, and
callers retried on top, so every abandoned request stayed queued on the one
server. These pin the three changes: a server busy with no token processed
for WEDGED_AFTER_S reads Stalled and leaves LiteLLM; every deployment is
registered with a timeout matching the vhost and, on our rentals, a cap on
requests in flight from its KV cache; and a deployment registered before
either is registered again.
"""

import asyncio

from box import Box

from llmao.deployment import HEALTHY, STALLED, WEDGED_AFTER_S
from llmao.fleet import Fleet
from llmao.proxy.deployments import REQUEST_TIMEOUT_S, DeploymentManager, deployments_from_model_info
from llmao.vllm_client import Sample
from tests.test_deployments import CFG, _litellm, _manager, _paths
from tests.test_fleet_health import _record, _server

T0 = 1_800_000_000.0
MODELS = {"gemma4-26b": Box(litellm_params=Box(model="hosted_vllm/gemma4-26b"))}


def _sample(ts, *, running=0, waiting=0, prompt=0.0, generated=0.0, kv_cache_tokens=None):
    return Sample(
        ts=ts,
        running=running,
        waiting=waiting,
        counters={"prompt_tokens": prompt, "generation_tokens": generated},
        kv_cache_tokens=kv_cache_tokens,
    )


def _serving(**kwargs):
    srv = _server(**kwargs)
    _record(srv, True, now=T0)
    assert srv.state == HEALTHY
    return srv


# ---------------------------------------------------------------- the wedge


def test_busy_with_no_token_for_the_window_reads_stalled():
    srv = _serving()
    srv.record_progress(_sample(T0, running=4, waiting=20, prompt=1000, generated=500))
    srv.record_progress(_sample(T0 + WEDGED_AFTER_S - 1, running=4, waiting=30, prompt=1000, generated=500))
    _record(srv, True, now=T0 + WEDGED_AFTER_S - 1)
    assert srv.state == HEALTHY
    srv.record_progress(_sample(T0 + WEDGED_AFTER_S, running=4, waiting=30, prompt=1000, generated=500))
    _record(srv, True, now=T0 + WEDGED_AFTER_S)
    assert srv.state == STALLED
    assert srv.in_flight == 34


def test_tokens_moving_keep_a_slow_server_healthy():
    srv = _serving()
    for i in range(0, 3 * WEDGED_AFTER_S, 60):
        srv.record_progress(_sample(T0 + i, running=4, waiting=40, generated=float(i)))
    _record(srv, True, now=T0 + 3 * WEDGED_AFTER_S)
    assert srv.state == HEALTHY


def test_idle_is_not_a_wedge_and_resets_the_clock():
    srv = _serving()
    srv.record_progress(_sample(T0, running=2, generated=10))
    srv.record_progress(_sample(T0 + 300, running=0, waiting=0, generated=10))
    srv.record_progress(_sample(T0 + 301, running=1, generated=10))
    # Past the window from the first busy reading, inside it from the idle one.
    _record(srv, True, now=T0 + 300 + WEDGED_AFTER_S - 1)
    assert srv.state == HEALTHY


def test_a_restarted_vllm_counts_as_progress():
    srv = _serving()
    srv.record_progress(_sample(T0, running=4, generated=9000))
    srv.record_progress(_sample(T0 + WEDGED_AFTER_S - 10, running=1, generated=5))
    _record(srv, True, now=T0 + WEDGED_AFTER_S + 10)
    assert srv.state == HEALTHY


def test_a_stalled_server_comes_back_when_it_moves():
    srv = _serving()
    srv.record_progress(_sample(T0, running=4, generated=500))
    srv.record_progress(_sample(T0 + WEDGED_AFTER_S, running=4, generated=500))
    _record(srv, True, now=T0 + WEDGED_AFTER_S)
    assert srv.state == STALLED
    srv.record_progress(_sample(T0 + WEDGED_AFTER_S + 15, running=4, generated=501))
    _record(srv, True, now=T0 + WEDGED_AFTER_S + 15)
    assert srv.state == HEALTHY


def test_a_wedged_server_leaves_litellm():
    """Stalled is one of the states sync_selfhost deletes, so a hung engine stops taking requests."""
    dep, be = _registered_before(timeout=REQUEST_TIMEOUT_S, max_parallel_requests=4)
    dep.record_progress(_sample(T0, running=3, generated=7))
    dep.record_progress(_sample(T0 + WEDGED_AFTER_S, running=3, generated=7))
    _record(dep, True, now=T0 + WEDGED_AFTER_S)
    assert dep.state == STALLED
    asyncio.run(be.sync_selfhost())
    assert "model/delete" in _paths(be)
    assert "model/new" not in _paths(be)
    assert dep.litellm == ()


# ---------------------------------------------------------------- the limits


def test_the_cap_is_full_window_requests_the_cache_holds():
    srv = _serving(max_model_len=131072)
    assert srv.parallel_cap is None
    srv.kv_cache_tokens = 645_354
    assert srv.parallel_cap == 4
    srv.kv_cache_tokens = 100_000
    assert srv.parallel_cap == 1


def test_a_rental_is_registered_with_the_timeout_and_its_cap():
    srv = _serving(max_model_len=131072)
    srv.kv_cache_tokens = 1_526_260
    fleet = Fleet(CFG, [srv], models=MODELS)
    params = DeploymentManager(CFG, fleet, None).deployment_body(fleet.deployments[0])["litellm_params"]
    assert params["timeout"] == REQUEST_TIMEOUT_S == 1800
    assert params["stream_timeout"] == REQUEST_TIMEOUT_S
    assert params["max_parallel_requests"] == 11


def test_without_a_cache_reading_there_is_no_cap():
    srv = _serving(max_model_len=131072)
    fleet = Fleet(CFG, [srv], models=MODELS)
    params = DeploymentManager(CFG, fleet, None).deployment_body(fleet.deployments[0])["litellm_params"]
    assert "max_parallel_requests" not in params
    assert params["timeout"] == REQUEST_TIMEOUT_S


def test_the_registered_limits_are_read_back():
    body = {
        "data": [
            {
                "model_name": "m",
                "litellm_params": {"api_base": "http://h:1/v1", "timeout": 1800.0, "max_parallel_requests": 4},
                "model_info": {"id": "a"},
            },
            {"model_name": "m", "litellm_params": {"api_base": "http://h:2/v1"}, "model_info": {"id": "b"}},
        ]
    }
    rows = deployments_from_model_info(body, now=T0).rows
    assert (rows[0].timeout, rows[0].max_parallel_requests) == (1800.0, 4)
    assert (rows[1].timeout, rows[1].max_parallel_requests) == (None, None)


def _old_row(dep, **params):
    """A row LiteLLM holds for this deployment, registered with `params` on top of the basics."""
    return {
        "model_name": dep.model_name,
        "litellm_params": {"api_base": dep.api_base, **params},
        "model_info": {"id": "old", "llmao_key": dep.key.url},
    }


def _registered_before(**params):
    """A serving rental whose cache holds four full windows, with one LiteLLM row registered with `params`."""
    srv = _serving(max_model_len=131072)
    srv.kv_cache_tokens = 645_354
    fleet = Fleet(CFG, [srv], models=MODELS)
    dep = fleet.deployments[0]
    rows = [_old_row(dep, **params)]
    be = _manager(fleet, _litellm(rows))
    fleet.update_litellm_deployments(deployments_from_model_info({"data": rows}, now=T0))
    return dep, be


def test_a_row_from_before_the_limits_is_registered_again():
    dep, be = _registered_before()
    asyncio.run(be.sync_selfhost())
    paths = _paths(be)
    assert paths.index("model/delete") < paths.index("model/new")
    (row,) = dep.litellm
    assert (row.timeout, row.max_parallel_requests) == (float(REQUEST_TIMEOUT_S), 4)


def test_a_cap_that_no_longer_matches_the_cache_is_registered_again():
    dep, be = _registered_before(timeout=REQUEST_TIMEOUT_S, max_parallel_requests=9)
    asyncio.run(be.sync_selfhost())
    assert "model/new" in _paths(be)
    assert dep.litellm[0].max_parallel_requests == 4


def test_current_limits_leave_the_row_alone():
    _, be = _registered_before(timeout=REQUEST_TIMEOUT_S, max_parallel_requests=4)
    asyncio.run(be.sync_selfhost())
    assert "model/delete" not in _paths(be)
    assert "model/new" not in _paths(be)


def test_a_litellm_that_drops_the_limits_is_not_asked_again_and_again():
    """A row that still reads stale after it was registered again is left, once per figure: no delete-add loop."""
    srv = _serving(max_model_len=131072)
    srv.kv_cache_tokens = 645_354
    fleet = Fleet(CFG, [srv], models=MODELS)
    dep = fleet.deployments[0]
    remember = _litellm([_old_row(dep)])

    def forgetful(call):
        answer = remember(call)
        if call.path == "model/info":
            return {"data": [{**r, "litellm_params": {"api_base": dep.api_base}} for r in answer["data"]]}
        return answer

    be = _manager(fleet, forgetful)
    fleet.update_litellm_deployments(deployments_from_model_info(forgetful(Box(path="model/info")), now=T0))
    asyncio.run(be.sync_selfhost())
    asyncio.run(be.sync_selfhost())
    assert _paths(be).count("model/new") == 1
    # A new figure is worth one more try.
    dep.kv_cache_tokens = 1_526_260
    asyncio.run(be.sync_selfhost())
    assert _paths(be).count("model/new") == 2
