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

"""Fleet deployment health state machine (no real vLLM)."""

import asyncio
import time

from box import Box

from llmao.fleet import (
    Fleet,
    FleetDeployment,
    add_refusal,
)
from llmao.intent import HOSTS, IntendedDeployment
from llmao.model_status import (
    AVAILABLE,
    AWAITING,
    FOREIGN,
    HEALTHY,
    LOADING,
    REJECTED,
    SKEW_DUPLICATED,
    SKEW_IN_LITELLM_NOT_IN_CONFIG,
    SKEW_INTENDED_NOT_IN_LITELLM,
    SKEW_VLLM_DOWN_LITELLM_UP,
    SKEW_VLLM_UP_LITELLM_DOWN,
    STALLED,
    UNAVAILABLE,
    UNHEALTHY,
)
from llmao.models import VllmRecipe
from llmao.provisioning import FETCH_CAP, ConfigFetch, ProvisioningRecord
from llmao.proxy.deployments import DeploymentManager, LiteLLMDeployment, LiteLLMHealth
from llmao.reconcile import deployment_key, norm_base
from llmao.vllm_client import VllmProbe, fetch_served_models, parse_max_model_len
from tests.fake_http import StreamsViaGet
from tests.fake_transport import FakeTransport
from tests.test_fleet import FLEET_KNOBS


class _Resp:
    def __init__(self, status_code=200, text="", body=None):
        self.status_code = status_code
        self.text = text
        self.content = text.encode() if isinstance(text, str) else b""
        self._body = body

    def json(self):
        return self._body


def _intent(
    *,
    model_name="gemma4-26b",
    name=None,
    host="203.0.113.101",
    listen_port=8001,
    hf_model="google/gemma",
    api_key="sk-x",
    public_port=8001,
    max_model_len=None,
) -> IntendedDeployment:
    """One of our rentals' intents, as a fleet.hosts row mints it, with a recipe of the given length."""
    return IntendedDeployment(
        key=deployment_key(model_name, host=host, listen_port=listen_port),
        model_name=model_name,
        name=name or model_name,
        origin=HOSTS,
        host=host,
        listen_port=listen_port,
        recipe=VllmRecipe(hf_model=hf_model, served_name=model_name, max_model_len=max_model_len),
        api_key=api_key,
        public_port=public_port,
    )


def _server(**kwargs):
    return FleetDeployment(_intent(**kwargs))


def _record(
    srv,
    ok: bool,
    *,
    now: float,
    grace_s: float = 1800,
    fail_threshold: int = 3,
    err: str | None = None,
    reached: bool | None = None,
    key_rejected: bool | None = None,
    in_litellm: bool = False,
) -> None:
    """Record one probe on the server, built from what a test says it found.

    ``reached`` follows the error when not given: a 503 is an answer, a
    timeout or no connection is not. ``key_rejected`` stands in for what
    /v1/models answered: a 401, a 200, or not asked.
    """
    if reached is None:
        reached = ok or bool(err and err.startswith("HTTP"))
    status = {True: 401, False: 200, None: None}[key_rejected]
    found = VllmProbe(f"http://{srv.address}:{srv.public_port}", now, reached, ok, None if ok else err or "unhealthy")
    if status is not None:
        found = VllmProbe(found.url, now, reached, ok, found.error, served_status=status)
    srv.record_probe(found, grace_s=grace_s, fail_threshold=fail_threshold, in_litellm=in_litellm)


def _registered(dep, *, id: str = "id-1", api_base: str | None = None) -> None:
    """What a read of the LiteLLM deployments had for this one: a row stamped with its key at its dialable base."""
    base = norm_base(api_base or dep.api_base)
    dep.litellm = (LiteLLMDeployment(id=id, model_name=dep.model_name, api_base=base, key=dep.key),)


def _health(dep, healthy: bool, *, at: float | None = None) -> None:
    """LiteLLM's /health verdict on this deployment, as read."""
    dep.litellm_health = LiteLLMHealth(healthy, at or time.time())


def test_the_build_is_kept_across_probes_and_a_failed_read_of_it_is_said():
    """The version is read on the edge into Healthy and stands through probes that do not ask; an ask that
    gets none keeps the last build and carries the reason, until an ask answers."""
    srv = _server()
    srv.address, srv.public_port = "203.0.113.5", 8001

    def probe(**fields):
        found = VllmProbe(f"http://{srv.address}:{srv.public_port}", 10.0, True, True, None, **fields)
        srv.record_probe(found, grace_s=60.0, fail_threshold=3, in_litellm=True)

    probe(served_status=200, max_model_len=4096, version="0.25.1")
    assert (srv.observed_version, srv.version_error) == ("0.25.1", "")
    probe()
    assert (srv.observed_version, srv.version_error) == ("0.25.1", ""), "a probe that did not ask changes nothing"
    probe(served_status=200, max_model_len=4096, version_error="HTTP 404")
    assert (srv.observed_version, srv.version_error) == ("0.25.1", "HTTP 404")
    probe(served_status=200, max_model_len=4096, version="0.26.0")
    assert (srv.observed_version, srv.version_error) == ("0.26.0", "")


def test_probe_serving():
    s = _server()
    _record(s, True, now=100.0, grace_s=1800, fail_threshold=3)
    assert s.state == HEALTHY
    assert s.last_ok == 100.0


def test_starting_inside_grace():
    s = _server()
    s.config_served_at = 0.0
    _record(s, False, now=10.0, grace_s=1800, fail_threshold=3, err="HTTP 503")
    assert s.state == LOADING


def test_down_after_grace():
    s = _server()
    s.config_served_at = 0.0
    _record(s, False, now=2000.0, grace_s=1800, fail_threshold=3, err="timeout")
    assert s.state == STALLED


def test_serving_needs_consecutive_fails():
    s = _server()
    s.config_served_at = 0.0  # rental has already fetched its config
    _record(s, True, now=1.0, grace_s=1800, fail_threshold=3)
    _record(s, False, now=2.0, grace_s=1800, fail_threshold=3)
    _record(s, False, now=3.0, grace_s=1800, fail_threshold=3)
    assert s.state == HEALTHY
    _record(s, False, now=4.0, grace_s=1800, fail_threshold=3)
    assert s.state == UNHEALTHY


def test_model_rollup_aggregate():
    a = _server(name="a", listen_port=1)
    b = _server(name="b", listen_port=2, model_name="qwen3-8b")
    # The roll-up recomputes the lifecycle from the stored observation, so the
    # state is set the way record_probe would.
    # Probed "now" so the roll-up's staleness check (3 x 45s) keeps the
    # signals fresh.
    _record(a, True, now=10_000.0, grace_s=1800, fail_threshold=3)
    b.config_served_at = 9_990.0
    _record(b, False, now=10_000.0, grace_s=1800, fail_threshold=3, err="refused")
    cfg = Box({"fleet": dict(FLEET_KNOBS)})
    fleet = Fleet(cfg=cfg, deployments=[a, b])
    assert fleet.model_rollup("gemma4-26b", now=10_000.0).rollup == AVAILABLE
    # Loading is not counted, so a model with only that replica is unavailable.
    assert fleet.model_rollup("qwen3-8b").rollup == UNAVAILABLE
    assert fleet.model_rollup("nope").rollup == UNAVAILABLE


def test_the_record_keeps_every_fetch_by_name():
    record = ProvisioningRecord()
    assert record.note("primary", now=42.0) == ConfigFetch("primary", 42.0, 42.0, 1)
    assert record.note("primary", now=50.0) == ConfigFetch("primary", 42.0, 50.0, 2)
    assert record.fetched_at("primary") == 50.0
    assert record.fetched_at("never") is None
    fleet = Fleet(cfg=None, deployments=[], provisioning=record)
    assert fleet.config_fetch_display("never") == "—"
    assert fleet.config_fetch_display("primary") != "—"


def test_a_stranger_is_a_fetch_whose_name_nothing_intends():
    """The record does not know membership; the fleet's join makes the split."""
    cfg = Box({"fleet": {"hosts": {"203.0.113.10": []}}})
    fleet = Fleet(cfg=cfg, deployments=[])
    fleet.provisioning.note("198.51.100.8", now=10)
    fleet.provisioning.note("198.51.100.8", now=20)
    fleet.provisioning.note("203.0.113.10", now=30)
    assert set(fleet.provisioning.fetches) == {"198.51.100.8", "203.0.113.10"}
    assert [(u.name, u.fetch) for u in fleet.unintended()] == [("198.51.100.8", ConfigFetch("198.51.100.8", 10, 20, 2))]


def test_the_record_is_capped_at_the_oldest_last_seen():
    record = ProvisioningRecord()
    for i in range(FETCH_CAP):
        record.note(f"203.0.113.{100 + i}", now=100 + i)
    # The first name seen again is the newest; the second-seen is now the oldest.
    record.note("203.0.113.100", now=1000)
    record.note("203.0.113.99", now=2000)
    assert "203.0.113.101" not in record.fetches
    assert len(record.fetches) == FETCH_CAP
    assert record.fetches["203.0.113.100"].count == 2


def test_add_refusal_until_serving():
    dep = _server()
    assert add_refusal(dep) == "vLLM is not serving yet"
    dep.state = HEALTHY
    assert add_refusal(dep) is None
    _registered(dep)
    assert add_refusal(dep) == "already in LiteLLM"


def test_add_refusal_without_a_public_address():
    dep = _server(public_port=None)
    dep.state = HEALTHY
    assert add_refusal(dep) == "its public address is not known yet"


class _LiteLLM:
    """What the stand-in LiteLLM says. A test changes these as it goes."""

    def __init__(self, info, health):
        self.info = info
        self.health = health

    def __call__(self, call):
        return self.info if call.path == "model/info" else self.health


def _skew_manager(fleet, info, health=None):
    """A DeploymentManager, and the stand-in LiteLLM it is talking to."""
    litellm = _LiteLLM(info, health or {})
    return DeploymentManager(fleet.cfg, fleet, FakeTransport(litellm)), litellm


def test_skew_sentences_replace_old_phrases():
    dep = _server()
    # Loading: config served, first probe still failing. The skew runner
    # reads the stored observation, so the state is set via probes.
    # The skew runners compute signals at real time.time(), so the probe
    # observation must be fresh for it to count.
    dep.config_served_at = time.time() - 1.0
    _record(dep, False, now=time.time(), grace_s=1800, fail_threshold=3, err="refused")
    assert dep.state == LOADING
    dep.skew = ["missing from LiteLLM", "LiteLLM health disagrees"]
    fleet = Fleet(cfg=Box({"fleet": {"hosts": {}, **FLEET_KNOBS}}), deployments=[dep])
    backend, litellm = _skew_manager(fleet, [])
    asyncio.run(backend.check_config_skew())
    # Loading is not a missing-route badge. The old sentence is dropped.
    assert dep.skew == []
    assert "missing from LiteLLM" not in dep.skew
    _record(dep, True, now=time.time(), grace_s=1800, fail_threshold=3)
    assert dep.state == HEALTHY
    asyncio.run(backend.check_config_skew())
    assert dep.skew == [SKEW_INTENDED_NOT_IN_LITELLM]
    base = dep.api_base
    litellm.health = {"unhealthy_endpoints": [{"api_base": base}], "healthy_endpoints": []}
    asyncio.run(backend.check_health_skew())
    assert SKEW_VLLM_UP_LITELLM_DOWN in dep.skew
    for _ in range(3):
        _record(dep, False, now=time.time(), grace_s=1800, fail_threshold=3, err="refused")
    assert dep.state == UNHEALTHY
    litellm.health = {"healthy_endpoints": [{"api_base": base}], "unhealthy_endpoints": []}
    asyncio.run(backend.check_health_skew())
    assert SKEW_VLLM_DOWN_LITELLM_UP in dep.skew
    assert "LiteLLM health disagrees" not in dep.skew


def test_extra_routes_are_per_port_and_model():
    dep = _server()
    fleet = Fleet(cfg=Box({"fleet": {"hosts": {}, **FLEET_KNOBS}}), deployments=[dep])
    info = [
        {"model_name": "other-a", "litellm_params": {"api_base": "http://203.0.113.101:9001/v1"}},
        {"model_name": "other-b", "litellm_params": {"api_base": "http://203.0.113.101:9002/v1"}},
        {"model_name": "other-c", "litellm_params": {"api_base": "http://203.0.113.101:9002/v1"}},
    ]
    asyncio.run(_skew_manager(fleet, info)[0].check_config_skew())
    found = {(o.deployment.host, o.deployment.port, o.deployment.model_name) for o in fleet.orphans}
    assert found == {
        ("203.0.113.101", 9001, "other-a"),
        ("203.0.113.101", 9002, "other-b"),
        ("203.0.113.101", 9002, "other-c"),
    }
    assert all(o.passes == 1 for o in fleet.orphans)
    assert SKEW_IN_LITELLM_NOT_IN_CONFIG not in dep.skew


def test_duplicates_survive_the_health_check_and_clear_with_the_extra_copy():
    dep = _server()
    dep.state = HEALTHY
    fleet = Fleet(cfg=Box({"fleet": {"hosts": {}, **FLEET_KNOBS}}), deployments=[dep])
    copy = {"model_name": dep.model_name, "litellm_params": {"api_base": dep.api_base}}
    stamped = [{**copy, "model_info": {"id": n, "llmao_key": dep.key.url}} for n in ("one", "two")]
    backend, litellm = _skew_manager(fleet, stamped)
    asyncio.run(backend.check_config_skew())
    assert SKEW_DUPLICATED in dep.skew
    litellm.health = {"healthy_endpoints": [{"api_base": dep.api_base}], "unhealthy_endpoints": []}
    asyncio.run(backend.check_health_skew())
    assert SKEW_DUPLICATED in dep.skew
    litellm.info = stamped[:1]
    asyncio.run(backend.check_config_skew())
    assert SKEW_DUPLICATED not in dep.skew
    assert dep.in_litellm is True
    assert fleet.orphans == []


def test_add_calls_deployment_only_when_serving():
    dep = _server()
    fleet = Fleet(cfg=Box({"fleet": {"hosts": {}}}), deployments=[dep])
    added = []

    def attempt():
        """What the Add button does: ask add_refusal, and add only if it does not object."""
        if add_refusal(dep):
            return
        added.append(dep)

    attempt()
    assert added == []
    dep.state = HEALTHY
    attempt()
    assert added == [dep]


def test_the_server_is_dialed_on_its_public_port():
    s = _server(public_port=41234)
    assert s.listen_port == 8001
    assert s.api_base == "http://203.0.113.101:41234/v1"


def test_local_from_cfg_public_equals_listen():
    from pathlib import Path

    from llmao.models import load_models

    example = Path(__file__).resolve().parent.parent / "models.yaml"
    cfg = Box(
        {
            "fleet": {
                "hosts": {"127.0.0.1": [["gemma4-26b", 8001]]},
                "key": "test-fleet-key",
                "vllm_api_salt": "test-vllm-salt",
                "health_interval_s": 45,
                "health_timeout_s": 3,
                "health_grace_s": 1800,
                "health_fail_threshold": 3,
                "skew_interval_s": 180,
                "litellm_health_interval_s": 14400,
            },
            "models_path": str(example),
        }
    )
    fleet = Fleet.from_cfg(cfg, models=load_models(example))
    assert fleet.servers[0].listen_port == 8001
    assert fleet.servers[0].public_port == 8001
    # A fresh server awaits contact; serving its config starts the load.
    assert fleet.servers[0].state == AWAITING
    fleet.provisioning.note("127.0.0.1", now=1.0)
    fleet.update_config_fetches()
    assert fleet.servers[0].config_served_at == 1.0
    _record(fleet.servers[0], False, now=2.0, grace_s=1800, fail_threshold=3, err="HTTP 503")
    assert fleet.servers[0].state == LOADING


def test_probe_skips_without_public_port():
    s = _server(public_port=None)
    assert s.health_url is None
    cfg = Box(
        {
            "fleet": Box(
                {
                    "health_timeout_s": 1,
                    "health_grace_s": 1800,
                    "health_fail_threshold": 3,
                }
            )
        }
    )

    class _Boom:
        async def get(self, url):
            raise AssertionError(f"must not probe {url}")

        async def aclose(self):
            return None

    fleet = Fleet(cfg=cfg, deployments=[s])
    asyncio.run(fleet.probe_all(client=_Boom(), now=1.0))
    assert s.state == AWAITING


def test_an_orphan_serving_the_name_makes_the_model_mixed_once_the_strip_shows_it():
    from llmao.fleet import ORPHAN_PASSES
    from llmao.model_status import MIXED, PRIVATE
    from llmao.proxy.deployments import LiteLLMDeployments

    s = _server()
    _record(s, True, now=time.time(), grace_s=1800, fail_threshold=3)
    fleet = Fleet(cfg=Box({"fleet": {"hosts": {}, **FLEET_KNOBS}}), deployments=[s])
    _registered(fleet.deployments[0])
    assert fleet.model_rollup("gemma4-26b").privacy == PRIVATE
    stranger = LiteLLMDeployment(id="x", model_name="gemma4-26b", api_base="http://198.51.100.9:18490", key=None)
    rows = (stranger, *fleet.deployments[0].litellm)
    for n in range(1, ORPHAN_PASSES + 1):
        fleet.update_litellm_deployments(LiteLLMDeployments.from_rows(rows, now=time.time()))
        expected = MIXED if n >= ORPHAN_PASSES else PRIVATE
        assert fleet.model_rollup("gemma4-26b").privacy == expected
    # Another name's orphan says nothing about this one.
    assert fleet.model_rollup("other").privacy == PRIVATE


def test_model_in_litellm():
    s = _server()
    fleet = Fleet(cfg=None, deployments=[s])
    assert fleet.model_in_litellm("gemma4-26b") is False
    _registered(fleet.deployments[0])
    assert fleet.model_in_litellm("gemma4-26b") is True
    assert fleet.model_in_litellm("other") is False


def test_grace_boundary_is_exclusive():
    """A slow start must not be marked down one second early.

    health_grace_s is 1800, sized for a cold Gemma pull -- ~50GB of weights
    before vLLM listens. The comparison is `(now - config_served_at) < grace_s`,
    so 1799 is still Loading and 1800 is Stalled. Pinned because moving to <= would
    shave a second off a window that was chosen deliberately, and the failure
    would look like a flaky rental rather than an off-by-one.
    """
    s = _server()
    s.config_served_at = 0.0
    _record(s, False, now=1799.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == LOADING

    _record(s, False, now=1800.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == STALLED


def test_recovers_from_down_on_a_single_probe():
    """DOWN -> SERVING takes one success, and clears the fail counter.

    Asymmetric on purpose: three failures to go down, one success to come
    back. That is the right bias for health-gated registration -- withholding
    a working server is worse than briefly trusting a flaky one -- but it is
    worth stating rather than leaving as an accident of the code.
    """
    s = _server()
    s.config_served_at = 0.0
    for _ in range(3):
        _record(s, False, now=2000.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == STALLED
    assert s.fails == 3

    _record(s, True, now=2100.0, grace_s=1800, fail_threshold=3)
    assert s.state == HEALTHY
    assert s.fails == 0
    assert s.last_error is None


def test_flapping_settles_rather_than_oscillating_per_probe():
    """A rental that alternates ok/fail stays SERVING.

    Each success resets fails to 0, so an alternating rental never accumulates
    the three consecutive failures needed to go down. It reports SERVING
    throughout.

    That is the intended behaviour of a consecutive-fail threshold, but it
    means a rental failing half its probes looks entirely healthy -- worth
    knowing before trusting this signal to gate route registration.
    """
    s = _server()
    s.config_served_at = 0.0
    now = 100.0
    for _ in range(10):
        _record(s, False, now=now, grace_s=1800, fail_threshold=3, err="refused")
        now += 45.0
        _record(s, True, now=now, grace_s=1800, fail_threshold=3)
        now += 45.0

    assert s.state == HEALTHY
    assert s.fails == 0


def test_down_stays_down_while_failing():
    """Once DOWN, further failures do not reset the grace window.

    The grace branch is only reached when state is not SERVING, and by then
    now - config_served_at is far past grace_s -- so a long-dead rental cannot
    slip back into Loading and look like it is merely booting.
    """
    s = _server()
    s.config_served_at = 0.0
    for _ in range(3):
        _record(s, False, now=2000.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == STALLED

    _record(s, False, now=9999.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == STALLED
    assert s.fails == 4


def test_never_healthy_rental_goes_starting_then_down():
    """The provisioning failure case: wrong port, or vLLM crash-looping.

    Stays STARTING for the whole grace window so a genuinely slow start is
    not misreported, then goes DOWN once. Registration should therefore never
    have fired for it.
    """
    s = _server()
    s.config_served_at = 0.0
    now = 45.0
    while now < 1800.0:
        _record(s, False, now=now, grace_s=1800, fail_threshold=3, err="refused")
        assert s.state == LOADING, f"flipped early at {now}s"
        now += 45.0

    _record(s, False, now=1800.0, grace_s=1800, fail_threshold=3, err="refused")
    assert s.state == STALLED


def test_parse_max_model_len():
    body = {"data": [{"id": "gemma4-26b", "max_model_len": 131072}]}
    assert parse_max_model_len(body) == 131072
    assert parse_max_model_len({"data": []}) is None
    assert parse_max_model_len({}) is None
    assert parse_max_model_len(None) is None


def test_oversized_flags_the_hang_condition():
    """A served window above the measured cache makes vLLM hang, not error.

    The A100 measures ~856k tokens of KV cache, so 131072 is safe. A rental whose
    cache came out smaller -- a co-resident model, a different card than
    ordered -- would serve the same config and stall on a long request.
    """
    s = _server()
    s.kv_cache_tokens = 855952
    s.observed_max_model_len = 131072
    assert s.oversized is False

    s.kv_cache_tokens = 98304
    assert s.oversized is True


def test_oversized_false_when_unmeasured():
    """An unscraped server is not a broken one."""
    s = _server()
    s.observed_max_model_len = 131072
    assert s.kv_cache_tokens is None
    assert s.oversized is False

    s.kv_cache_tokens = 1000
    s.observed_max_model_len = None
    assert s.oversized is False


def test_oversized_falls_back_to_configured_length():
    """Before a scrape lands, the configured value is what we have."""
    s = _server(max_model_len=131072)
    s.kv_cache_tokens = 40960
    s.observed_max_model_len = None
    assert s.oversized is True


def test_the_served_window_is_read_from_the_root():
    """fetch_served_models takes the server root, not a /v1-suffixed api_base.

    A /v1-suffixed base would ask for root/v1/v1/models, 404, and leave the
    window unknown -- oversized detection quietly dead while the rest of the
    suite stays green.
    """
    calls = []
    root = "http://203.0.113.101:8001"

    class _Client(StreamsViaGet):
        async def get(self, url, headers=None):
            calls.append(url)
            if url == f"{root}/v1/models":
                return _Resp(200, body={"data": [{"max_model_len": 131072}]})
            return _Resp(404)

    served = asyncio.run(fetch_served_models(_Client(), root, "sk-x"))
    assert (served.status, served.max_model_len) == (200, 131072)
    assert calls == [f"{root}/v1/models"]


def test_probe_all_scrapes_from_root_not_api_base():
    """The SERVING-transition read must be handed root_url, not api_base.

    Catches the regression one layer up from fetch_served_models: if
    probe_all ever passes the /v1-suffixed base, the read 404s on every
    transition and oversized stays unknown without any other test failing.
    /metrics is the sampler's, so the fleet no longer asks for it.
    """
    s = _server()
    calls = []
    root = f"http://{s.host}:{s.public_port}"

    class _Client(StreamsViaGet):
        async def get(self, url, headers=None):
            calls.append(url)
            if url.endswith("/health"):
                return _Resp(200, text="OK")
            if url.endswith("/v1/models"):
                return _Resp(200, body={"data": [{"max_model_len": 131072}]})
            return _Resp(404)

    cfg = Box({"fleet": Box({"health_timeout_s": 1, "health_grace_s": 1800, "health_fail_threshold": 3})})
    fleet = Fleet(cfg=cfg, deployments=[s])
    asyncio.run(fleet.probe_all(client=_Client(), now=1.0))

    assert s.state == HEALTHY
    assert s.observed_max_model_len == 131072
    # /version follows on the same root; this vLLM's 404 reaches the admin, and nothing else changes.
    assert calls == [f"{root}/health", f"{root}/v1/models", f"{root}/version"]
    assert (s.observed_version, s.version_error) == ("", "HTTP 404")


def test_the_fleet_is_ready_after_its_first_pass_even_a_failed_one():
    """A comparison that waited on a fleet whose first pass failed would never run."""
    fleet = Fleet(Box(fleet=Box(FLEET_KNOBS)), [])

    async def fail(*_args, **_kwargs):
        raise RuntimeError("Vast API unreachable")

    fleet.read_vast_rentals = fail
    fleet.probe_all = fail

    async def scenario():
        task = asyncio.create_task(fleet.run_lifecycle())
        try:
            await asyncio.wait_for(fleet.ready.wait(), timeout=5)
        finally:
            task.cancel()

    assert fleet.ready.is_set() is False
    asyncio.run(scenario())
    assert fleet.ready.is_set()


def test_litellm_is_not_compared_with_the_fleet_before_its_first_pass():
    from llmao.proxy.client import LiteLLMBackend

    fleet = Fleet(Box(fleet=Box(FLEET_KNOBS)), [])
    fake = FakeTransport(lambda call: {"data": []} if call.path == "model/info" else {})
    backend = LiteLLMBackend(Box(fleet=Box(FLEET_KNOBS)), fleet, transport=fake)

    async def scenario():
        task = asyncio.create_task(backend.run_skew())
        try:
            for _ in range(20):
                await asyncio.sleep(0)
            assert fake.calls == []
            fleet.ready.set()
            for _ in range(20):
                await asyncio.sleep(0)
            assert [c.path for c in fake.calls][:2] == ["model/info", "health"]
        finally:
            task.cancel()

    asyncio.run(scenario())


def test_the_first_probe_starts_the_not_reached_clock():
    s = _server()
    assert s.first_probed_at is None
    _record(s, False, now=10.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False)
    assert (s.state, s.first_probed_at) == (AWAITING, 10.0)
    _record(s, False, now=1000.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False)
    assert (s.state, s.first_probed_at) == (AWAITING, 10.0)
    _record(s, False, now=1810.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False)
    assert s.state == STALLED


def test_the_first_reached_probe_is_a_loading_start():
    """A 503 with no config fetch: Loading from that answer, Stalled past the grace of it."""
    s = _server()
    _record(s, False, now=10.0, grace_s=1800, fail_threshold=3, err="503", reached=True)
    assert (s.state, s.first_reached_at, s.config_served_at) == (LOADING, 10.0, None)
    # The start does not move with later answers, nor with a lost connection.
    _record(s, False, now=1000.0, grace_s=1800, fail_threshold=3, err="503", reached=True)
    assert (s.state, s.first_reached_at) == (LOADING, 10.0)
    _record(s, False, now=1810.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False)
    assert (s.state, s.first_reached_at) == (STALLED, 10.0)


def test_a_rental_healthy_once_in_this_process_has_the_hold_over():
    """After a restart the first Healthy probe is a loading start, so a blip is held over the threshold."""
    s = _server()
    _record(s, True, now=10.0, grace_s=1800, fail_threshold=3, reached=True, in_litellm=True)
    assert s.state == HEALTHY
    _record(s, False, now=55.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False, in_litellm=True)
    assert s.state == HEALTHY
    for now in (100.0, 145.0):
        _record(s, False, now=now, grace_s=1800, fail_threshold=3, err="no connection", reached=False, in_litellm=True)
    assert s.state == UNHEALTHY


def test_an_unlisted_host_with_no_address_is_still_an_attempt():
    """Nothing to dial counts as not reached: the clock runs and Stalled follows."""
    s = _server(public_port=None)
    s.unlisted = True
    cfg = Box({"fleet": Box({"health_timeout_s": 1, "health_grace_s": 1800, "health_fail_threshold": 3})})

    class _Boom:
        async def get(self, url):
            raise AssertionError(f"must not probe {url}")

        async def aclose(self):
            return None

    fleet = Fleet(cfg=cfg, deployments=[s])
    asyncio.run(fleet.probe_all(client=_Boom(), now=1.0))
    assert (s.state, s.first_probed_at, s.last_error) == (AWAITING, 1.0, "no address to dial")
    asyncio.run(fleet.probe_all(client=_Boom(), now=1801.0))
    assert s.state == STALLED


class _KeyClient(StreamsViaGet):
    """/health always 200; /v1/models answers `status`, settable between passes."""

    def __init__(self, status=401):
        self.status = status
        self.models_calls = 0

    async def get(self, url, headers=None):
        if url.endswith("/health"):
            return _Resp(200, text="OK")
        if url.endswith("/v1/models"):
            self.models_calls += 1
            if self.status == 200:
                return _Resp(200, body={"data": [{"max_model_len": 131072}]})
            return _Resp(self.status)
        return _Resp(404)

    async def aclose(self):
        return None


def _key_fleet(s):
    cfg = Box({"fleet": Box({"health_timeout_s": 1, "health_grace_s": 1800, "health_fail_threshold": 3})})
    return Fleet(cfg=cfg, deployments=[s])


def test_a_refused_key_is_rejected_and_asked_again_every_pass():
    s = _server()
    fleet, client = _key_fleet(s), _KeyClient(401)
    for n in (1, 2, 3, 4, 5):
        asyncio.run(fleet.probe_all(client=client, now=float(n)))
        assert (s.state, s.key_rejected, s.rejected_passes) == (REJECTED, True, n)
    # Listed, so never Foreign, however long it goes on.
    assert client.models_calls == 5
    assert s.observed_max_model_len is None
    # The admin fixes the key: Healthy on that pass, the window read, the count gone.
    client.status = 200
    asyncio.run(fleet.probe_all(client=client, now=6.0))
    assert (s.state, s.key_rejected, s.rejected_passes, s.observed_max_model_len) == (HEALTHY, False, 0, 131072)
    # Healthy with the window known: /v1/models is not asked again.
    asyncio.run(fleet.probe_all(client=client, now=7.0))
    assert client.models_calls == 6


def test_rejected_at_an_unlisted_host_becomes_foreign_after_the_passes():
    s = _server()
    s.unlisted = True
    fleet, client = _key_fleet(s), _KeyClient(401)
    asyncio.run(fleet.probe_all(client=client, now=1.0))
    asyncio.run(fleet.probe_all(client=client, now=2.0))
    assert s.state == REJECTED
    asyncio.run(fleet.probe_all(client=client, now=3.0))
    assert s.state == FOREIGN
    # Listed again (the provider's gap closed): ours after all, back to Rejected.
    s.unlisted = False
    asyncio.run(fleet.probe_all(client=client, now=4.0))
    assert s.state == REJECTED


def test_a_failed_probe_interrupts_the_rejected_run():
    s = _server()
    s.unlisted = True
    _record(s, True, now=1.0, grace_s=1800, fail_threshold=3, key_rejected=True)
    _record(s, True, now=2.0, grace_s=1800, fail_threshold=3, key_rejected=True)
    assert (s.state, s.rejected_passes) == (REJECTED, 2)
    _record(s, False, now=3.0, grace_s=1800, fail_threshold=3, err="no connection", reached=False)
    assert s.rejected_passes == 0
    assert s.state != FOREIGN


def test_rejected_and_foreign_may_be_removed_but_not_added():
    from llmao.fleet import remove_refusal

    dep = _server()
    for state in (REJECTED, FOREIGN):
        dep.state = state
        dep.litellm = ()
        assert add_refusal(dep) == "vLLM rejects our key"
        _registered(dep)
        assert remove_refusal(dep) is None


class _FloodingClient:
    """A rental that answers /health and then floods the body.

    Not a slow trickle: httpx's timeout is per-read, so it bounds the wait
    between chunks and never the total. A peer that answers FAST and large
    stays inside any time budget and is the case a timeout cannot catch.
    """

    def __init__(self, chunk=b"x" * 65536, chunks=64):
        self._chunk = chunk
        self._chunks = chunks
        self.bytes_offered = 0

    async def get(self, url, headers=None):
        return _Resp(200, text="OK")

    def stream(self, method, url, headers=None):
        client = self

        class _Ctx:
            async def __aenter__(self):
                class _R:
                    status_code = 200

                    async def aiter_bytes(self):
                        for _ in range(client._chunks):
                            client.bytes_offered += len(client._chunk)
                            yield client._chunk

                return _R()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def aclose(self):
        return None


def test_a_flooding_rental_is_cut_off_rather_than_held():
    """The portal is one process: holding an unbounded body loses the admin UI."""
    from llmao.vllm_client import READ_CAP_BYTES, fetch_served_models

    client = _FloodingClient()
    served = asyncio.run(fetch_served_models(client, "http://203.0.113.101:8001", "sk-x"))
    # Never raises, and the window stays unknown rather than the rental being trusted.
    assert served.max_model_len is None
    assert client.bytes_offered <= READ_CAP_BYTES + 65536


def test_the_metrics_read_is_capped_too():
    import httpx
    import pytest

    from llmao.vllm_client import fetch_metrics

    client = _FloodingClient()
    with pytest.raises(httpx.HTTPError):
        asyncio.run(fetch_metrics(client, "http://203.0.113.101:8001", "sk-x"))
