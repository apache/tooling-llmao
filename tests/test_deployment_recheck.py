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

"""One admin-requested LiteLLM health check, without making a real completion."""

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from llmao.deployment import SKEW_VLLM_UP_LITELLM_DOWN
from llmao.intent import provider_intent
from llmao.proxy.errors import BackendUnavailableError
from tests.test_fleet_health import _deployment, _health, _registered, _skew_manager
from tests.test_pages_models import _app, _catalog, _fleet, _render, _server


def _pair():
    a = _server("gemma")
    b = _deployment(provider_intent("example", "gemma", "example/gemma", "https://api.example"))
    fleet = _fleet(a, b)
    _registered(a, id="rental")
    _registered(b, id="paid")
    return fleet, a, b


def _report(model_id, healthy=True):
    return {"healthy_endpoints" if healthy else "unhealthy_endpoints": [{"model_id": model_id}]}


def test_recheck_updates_one_verdict_and_its_badges():
    fleet, a, b = _pair()
    _health(a, False)
    fleet.refresh_skew()
    assert SKEW_VLLM_UP_LITELLM_DOWN in a.skew
    old = b.litellm_health
    manager, reply = _skew_manager(fleet, [], _report("rental"))
    asyncio.run(manager.check_deployment_health("rental"))
    (call,) = manager._transport.calls
    assert (call.method, call.path, call.params) == ("GET", "health", {"model_id": "rental"})
    assert a.litellm_healthy and not a.skew
    assert b.litellm_health is old

    # A targeted unhealthy endpoint comes back as 503 with a verdict.
    reply.health = (503, _report("paid", False))
    asyncio.run(manager.check_deployment_health("paid"))
    assert b.litellm_healthy is False and a.litellm_healthy


@pytest.mark.parametrize("body", [(503, {}), (404, {}), _report("different"), {}, (503, _report("rental"))])
def test_bad_or_missing_verdict_preserves_previous_health(body):
    fleet, a, _ = _pair()
    old = a.litellm_health
    manager, _ = _skew_manager(fleet, [], body)
    with pytest.raises(BackendUnavailableError):
        asyncio.run(manager.check_deployment_health("rental"))
    assert a.litellm_health is old


def test_unknown_or_ambiguous_deployment_never_calls_health():
    fleet, a, _ = _pair()
    a.litellm *= 2
    manager, _ = _skew_manager(fleet, [])
    for model_id in ("", "missing", "rental"):
        with pytest.raises(BackendUnavailableError):
            asyncio.run(manager.check_deployment_health(model_id))
    assert not manager._transport.calls


def test_reserve_before_sending_and_discard_a_stale_reply(monkeypatch):
    fleet, a, _ = _pair()
    manager, _ = _skew_manager(fleet, [], _report("rental", False))
    request = manager._transport.request

    async def answer(*args, **kwargs):
        with pytest.raises(BackendUnavailableError, match="five minutes"):
            await manager.check_deployment_health("rental")
        _registered(a, id="replacement")
        return await request(*args, **kwargs)

    monkeypatch.setattr(manager._transport, "request", answer)
    with pytest.raises(BackendUnavailableError, match="changed"):
        asyncio.run(manager.check_deployment_health("rental"))
    assert a.litellm_healthy


def test_admin_menu_limits_checks_to_registered_deployments_and_warns_about_cost():
    pages = _app()
    fleet, a, _ = _pair()
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert out.count("/do-check-litellm") == 2
    assert 'name="model_id" value="paid"' in out and 'name="model_id" value="rental"' in out
    assert out.count("uses billable tokens") == 1
    a.litellm = ()
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert out.count("/do-check-litellm") == 1
    assert "/do-check-litellm" not in _render(pages.model_catalog_rows(fleet, [_catalog("gemma")]))


def test_cooldown_expires_after_five_minutes(monkeypatch):
    fleet, _, _ = _pair()
    manager, _ = _skew_manager(fleet, [], _report("rental"))
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    monkeypatch.setattr("llmao.proxy.deployments.time", clock)
    now = 100
    asyncio.run(manager.check_deployment_health("rental"))
    now += 299
    with pytest.raises(BackendUnavailableError, match="five minutes"):
        asyncio.run(manager.check_deployment_health("rental"))
    now += 1
    asyncio.run(manager.check_deployment_health("rental"))
    assert len(manager._transport.calls) == 2


def test_models_post_reports_the_verdict_and_cooldown(monkeypatch):
    pages = _app()
    fleet, a, _ = _pair()
    manager, _ = _skew_manager(fleet, [], _report("rental", False))
    monkeypatch.setattr(pages.APP, "backend", SimpleNamespace(deployments=manager), raising=False)
    monkeypatch.setattr(pages, "current_identity", AsyncMock(return_value="admin"))
    monkeypatch.setattr(pages, "_done", AsyncMock())
    monkeypatch.setattr(pages, "flash_danger", AsyncMock())

    async def submit():
        async with pages.APP.test_request_context("/do-check-litellm", method="POST", form={"model_id": "rental"}):
            response = await inspect.unwrap(pages.do_check_litellm)()
            assert response.status_code == 303 and response.location == "/models"

    asyncio.run(submit())
    asyncio.run(submit())
    pages._done.assert_awaited_once_with("admin", "check_litellm", a.label, f"LiteLLM reports {a.label} as unhealthy.")
    assert "five minutes" in pages.flash_danger.await_args.args[0]
    assert len(manager._transport.calls) == 1
