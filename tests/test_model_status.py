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

"""The rules read at a fixed clock, and the status roll-up. No Fleet, no real probes."""

from types import SimpleNamespace

from llmao.fleet import FleetDeployment
from llmao.intent import provider_intent
from llmao.model_status import (
    AVAILABLE,
    AWAITING,
    CONFIGURED,
    DEGRADED,
    EXTERNAL,
    HEALTHY,
    LOADING,
    MIXED,
    PRIVATE,
    SKEW_DUPLICATED,
    SKEW_INTENDED_NOT_IN_LITELLM,
    SKEW_VLLM_DOWN_LITELLM_UP,
    SKEW_VLLM_UP_LITELLM_DOWN,
    STALLED,
    UNAVAILABLE,
    UNHEALTHY,
    model_status,
)
from llmao.proxy.deployments import LiteLLMDeployment, LiteLLMHealth
from llmao.vllm_client import VllmProbe
from tests.test_fleet_health import _intent

# Same keys config.yaml fleet.* already has. Not the design doc's round numbers.
CFG = SimpleNamespace(
    health_interval_s=45,
    litellm_health_interval_s=14400,
    health_grace_s=1800,
    health_fail_threshold=3,
)
NOW = 10_000.0
MODEL = "qwen3-8b"

# The counters record_probe keeps, and the listing's verdict, set as given.
_COUNTERS = {"fails", "last_ok", "config_served_at", "first_reached_at", "first_probed_at", "key_rejected"}
_COUNTERS |= {"rejected_passes", "unlisted", "kv_cache_tokens"}


def _observed(
    dep: FleetDeployment,
    *,
    probe_ok=None,
    reached=None,
    vllm_probed_at=None,
    in_litellm=False,
    litellm_copies=None,
    litellm_healthy=None,
    litellm_health_at=None,
    context_window=None,
    **counters,
) -> FleetDeployment:
    """The observations a test names, put where the runners put them.

    ``probe_ok``, ``reached`` and ``vllm_probed_at`` make the last probe
    (``probe_ok`` None: never probed; ``reached`` follows ``probe_ok`` when
    not given); ``in_litellm`` and ``litellm_copies`` make the LiteLLM rows;
    ``litellm_healthy`` and ``litellm_health_at`` its /health verdict;
    ``context_window`` is the served window as read. The rest are the
    counters record_probe keeps.
    """
    if probe_ok is not None:
        if reached is None:
            reached = probe_ok
        dep.probe = VllmProbe(
            dep.api_base or "", vllm_probed_at or NOW, reached, probe_ok, None if probe_ok else "down"
        )
    copies = int(in_litellm) if litellm_copies is None else litellm_copies
    row = LiteLLMDeployment(id="id", model_name=MODEL, api_base=dep.api_base or "", key=dep.key)
    dep.litellm = (row,) * copies
    if litellm_healthy is not None:
        dep.litellm_health = LiteLLMHealth(litellm_healthy, litellm_health_at or NOW)
    dep.observed_max_model_len = context_window
    unknown = set(counters) - _COUNTERS
    assert not unknown, unknown
    for field, value in counters.items():
        setattr(dep, field, value)
    return dep


def _self(**kw) -> FleetDeployment:
    """One of our rentals' deployments, healthy and in LiteLLM unless the test says otherwise."""
    base = dict(
        config_served_at=NOW - 10,
        probe_ok=True,
        fails=0,
        last_ok=NOW,
        vllm_probed_at=NOW,
        in_litellm=True,
        litellm_healthy=True,
        litellm_health_at=NOW,
        context_window=40960,
        kv_cache_tokens=40960 * 4,
    )
    base.update(kw)
    return _observed(FleetDeployment(_intent(model_name=MODEL), **vars(CFG)), **base)


def _commercial(**kw) -> FleetDeployment:
    """A provider line's deployment, with nothing observed unless the test says otherwise."""
    intent = provider_intent("example", MODEL, f"example/{MODEL}", "https://api.example/v1")
    return _observed(FleetDeployment(intent, **vars(CFG)), **kw)


def test_fleet_fixture_rollup_is_degraded():
    """3 healthy, 3 loading, 1 unhealthy. One healthy row is skewed."""
    deps = []
    for i in range(3):
        extra = {}
        if i == 0:
            extra = {"litellm_healthy": False}
        deps.append(_self(context_window=40960 - i, **extra))
    for _ in range(3):
        deps.append(
            _self(
                probe_ok=None,
                last_ok=None,
                vllm_probed_at=None,
                in_litellm=False,
                litellm_healthy=None,
                litellm_health_at=None,
                config_served_at=NOW - 60,
            )
        )
    deps.append(_self(probe_ok=False, fails=CFG.health_fail_threshold, last_ok=NOW - 100, litellm_healthy=True))

    lifecycles = [v.lifecycle(NOW) for v in deps]
    assert lifecycles.count(HEALTHY) == 3
    assert lifecycles.count(LOADING) == 3
    assert lifecycles.count(UNHEALTHY) == 1
    assert deps[0].badges(NOW) == (SKEW_VLLM_UP_LITELLM_DOWN,)
    assert all(not v.badges(NOW) for v in deps[1:4])

    summary = model_status(MODEL, deps, now=NOW)
    assert summary.rollup == DEGRADED
    assert summary.privacy == PRIVATE
    assert summary.context_window == 40958
    # Three healthy replicas, four full-context slots each. The unhealthy one is not added.
    assert summary.concurrency == 12


def test_loading_is_not_a_missing_route_badge():
    dep = _self(
        probe_ok=False,
        fails=1,
        last_ok=None,
        in_litellm=False,
        litellm_healthy=None,
        litellm_health_at=None,
    )
    assert dep.lifecycle(NOW) == LOADING
    assert dep.badges(NOW) == ()
    assert dep.counted(NOW) is False


def test_grace_expired_without_success_is_stalled():
    dep = _self(probe_ok=False, fails=1, last_ok=None, config_served_at=NOW - CFG.health_grace_s)
    assert dep.lifecycle(NOW) == STALLED
    assert dep.counted(NOW) is False


def test_no_config_served_is_awaiting():
    # No GET /vllm/config since we started: the rental has not contacted us.
    dep = _self(config_served_at=None, probe_ok=None, last_ok=None, in_litellm=False)
    assert dep.lifecycle(NOW) == AWAITING
    assert dep.counted(NOW) is False
    assert dep.badges(NOW) == ()


def test_restart_recovery_was_serving_now_down():
    # We restarted, no config served yet, but LiteLLM still lists the route
    # and the probe fails: this was serving, so Unhealthy, not Awaiting.
    dep = _self(config_served_at=None, probe_ok=False, fails=CFG.health_fail_threshold, last_ok=None)
    assert dep.lifecycle(NOW) == UNHEALTHY
    assert dep.counted(NOW) is True
    assert dep.badges(NOW) == (SKEW_VLLM_DOWN_LITELLM_UP,)


def test_awaiting_needs_no_probe():
    # Same as awaiting, but the first probe already failed and the rental is not
    # in LiteLLM: still Awaiting contact, the failure is expected.
    dep = _self(config_served_at=None, probe_ok=False, fails=1, last_ok=None, in_litellm=False)
    assert dep.lifecycle(NOW) == AWAITING


def test_config_served_within_grace_is_loading():
    dep = _self(
        config_served_at=NOW - 10,
        probe_ok=False,
        fails=1,
        last_ok=None,
        in_litellm=False,
        litellm_healthy=None,
        litellm_health_at=None,
    )
    assert dep.lifecycle(NOW) == LOADING
    assert dep.counted(NOW) is False


def test_healthy_probe_wins_without_config_served():
    # The rental answers a health probe (e.g. it was booted out-of-band). Healthy
    # comes from the probe alone; the missing fetch does not hold it back.
    dep = _self(config_served_at=None, in_litellm=False, litellm_healthy=None)
    assert dep.lifecycle(NOW) == HEALTHY


def test_reached_does_not_change_lifecycle_once_loading_started():
    # 503 while the model loads versus no connection: with the config fetch as
    # the loading start both are Loading; the detail only changes what the page says.
    for reached in (True, False):
        dep = _self(probe_ok=False, fails=1, last_ok=None, in_litellm=False, reached=reached)
        assert dep.lifecycle(NOW) == LOADING
        assert dep.reached is reached


def test_under_fail_threshold_stays_healthy():
    dep = _self(probe_ok=False, fails=CFG.health_fail_threshold - 1, last_ok=NOW - 50)
    assert dep.lifecycle(NOW) == HEALTHY
    assert dep.counted(NOW) is True


def test_stale_vllm_is_excluded():
    age = CFG.health_fail_threshold * CFG.health_interval_s + 1
    dep = _self(vllm_probed_at=NOW - age)
    assert dep.lifecycle(NOW) == HEALTHY
    assert dep.vllm_signal(NOW) == "unknown"
    assert dep.counted(NOW) is False
    summary = model_status(MODEL, [dep], now=NOW)
    assert summary.rollup == UNAVAILABLE
    assert summary.concurrency is None
    assert summary.privacy == PRIVATE


def test_commercial_configured_is_not_counted_and_both_kinds_are_mixed():
    commercial = _commercial(context_window=200_000)
    assert commercial.lifecycle(NOW) == CONFIGURED
    assert commercial.counted(NOW) is False
    assert commercial.badges(NOW) == (SKEW_INTENDED_NOT_IN_LITELLM,)

    healthy_rental = _self()
    up_commercial = _commercial(
        in_litellm=True,
        litellm_healthy=True,
        litellm_health_at=NOW,
        context_window=8000,
    )
    summary = model_status(MODEL, [healthy_rental, up_commercial], now=NOW)
    assert summary.privacy == MIXED
    # The external row is configured even while LiteLLM does not have it.
    down_commercial = _commercial(context_window=200_000)
    assert model_status(MODEL, [healthy_rental, down_commercial], now=NOW).privacy == MIXED
    assert model_status(MODEL, [up_commercial], now=NOW).privacy == EXTERNAL
    assert summary.rollup == AVAILABLE
    # Minimum across healthy deployments. The commercial window is the smaller one.
    assert summary.context_window == 8000
    # Commercial capacity is not a KV-cache figure.
    assert summary.concurrency == 4


def test_duplicates_are_a_badge_only():
    doubled = _self(litellm_copies=2)
    assert doubled.lifecycle(NOW) == HEALTHY
    assert doubled.counted(NOW) is True
    assert doubled.badges(NOW) == (SKEW_DUPLICATED,)


def test_an_orphan_poisons_privacy():
    """LiteLLM sends requests somewhere nothing intends, so the name is MIXED until an admin acts."""
    hosted = _self()
    assert model_status(MODEL, [hosted], now=NOW).privacy == PRIVATE
    assert model_status(MODEL, [hosted], orphaned=True, now=NOW).privacy == MIXED
    assert model_status(MODEL, [], orphaned=True, now=NOW).privacy == MIXED


def test_vllm_down_litellm_up():
    dep = _self(probe_ok=False, fails=CFG.health_fail_threshold, last_ok=NOW - 20, litellm_healthy=True)
    assert dep.lifecycle(NOW) == UNHEALTHY
    assert dep.badges(NOW) == (SKEW_VLLM_DOWN_LITELLM_UP,)


def test_not_reached_with_no_loading_start_runs_out_of_grace():
    # No config fetch, not in LiteLLM, and nothing answers at the address: a
    # rental that died before a restart, or one whose deployment is already
    # gone. Awaiting until health_grace_s after the first attempt, then
    # Stalled, so the unlisted sentence has a lifecycle to hang on.
    def dep(**kw):
        base = dict(config_served_at=None, probe_ok=False, fails=3, last_ok=None, in_litellm=False, reached=False)
        base.update(kw)
        return _self(**base)

    assert dep(first_probed_at=None).lifecycle(NOW) == AWAITING
    assert dep(first_probed_at=NOW - CFG.health_grace_s + 1).lifecycle(NOW) == AWAITING
    assert dep(first_probed_at=NOW - CFG.health_grace_s).lifecycle(NOW) == STALLED
    # A 503 reaches: the rental is there, so it is not on this clock. That probe
    # is a loading start, and the grace runs from it instead.
    reached = dict(first_probed_at=NOW - CFG.health_grace_s, reached=True)
    assert dep(first_reached_at=NOW - 1, **reached).lifecycle(NOW) == LOADING
    assert dep(first_reached_at=NOW - CFG.health_grace_s, **reached).lifecycle(NOW) == STALLED
    # In LiteLLM and down is Unhealthy at once, as before; the clock is for after the delete.
    assert dep(first_probed_at=NOW - 1, in_litellm=True).lifecycle(NOW) == UNHEALTHY


def test_a_reached_probe_starts_loading_without_a_config_fetch():
    # An approved host that fetched its config before a restart never fetches
    # again. Its 503 is the loading start: Loading inside the grace of it,
    # Stalled past it. With both starts, the earlier one is the start.
    def dep(**kw):
        base = dict(config_served_at=None, probe_ok=False, fails=1, last_ok=None, in_litellm=False, reached=True)
        base.update(kw)
        return _self(**base)

    assert dep(first_reached_at=NOW - 10).lifecycle(NOW) == LOADING
    assert dep(first_reached_at=NOW - CFG.health_grace_s).lifecycle(NOW) == STALLED
    assert dep(first_reached_at=NOW - 10, config_served_at=NOW - CFG.health_grace_s).lifecycle(NOW) == STALLED
    assert dep(first_reached_at=NOW - CFG.health_grace_s, config_served_at=NOW - 10).lifecycle(NOW) == STALLED
    # In LiteLLM too: a rental that answers is loading, not down; Stalled deletes it later.
    assert dep(first_reached_at=NOW - 10, in_litellm=True).lifecycle(NOW) == LOADING


def test_a_refused_key_is_rejected_until_unlisted_and_the_passes_run():
    from llmao.model_status import FOREIGN, REJECTED, REJECTED_PASSES

    def lifecycle(**kw):
        return _self(probe_ok=True, key_rejected=True, **kw).lifecycle(NOW)

    assert lifecycle() == REJECTED
    assert lifecycle(rejected_passes=REJECTED_PASSES * 10) == REJECTED, "a listed host is ours, never Foreign"
    assert lifecycle(unlisted=True, rejected_passes=REJECTED_PASSES - 1) == REJECTED
    assert lifecycle(unlisted=True, rejected_passes=REJECTED_PASSES) == FOREIGN
    # A 200 is Healthy whatever the count says.
    assert _self(key_rejected=False, rejected_passes=9, unlisted=True).lifecycle(NOW) == HEALTHY


def test_rejected_counts_as_down_and_foreign_does_not():
    from llmao.model_status import FOREIGN, REJECTED

    healthy = _self()
    rejected = _self(probe_ok=True, key_rejected=True, in_litellm=False)
    foreign = _self(probe_ok=True, key_rejected=True, unlisted=True, rejected_passes=3)
    assert (rejected.lifecycle(NOW), rejected.counted(NOW), rejected.badges(NOW)) == (REJECTED, True, ())
    assert (foreign.lifecycle(NOW), foreign.counted(NOW)) == (FOREIGN, False)
    assert model_status(MODEL, [healthy, rejected], now=NOW).rollup == DEGRADED
    assert model_status(MODEL, [rejected], now=NOW).rollup == UNAVAILABLE
    assert model_status(MODEL, [healthy, foreign], now=NOW).rollup == AVAILABLE
