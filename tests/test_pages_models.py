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

"""model_catalog_rows + models.ezt stay in lockstep.

The user catalog reads the roll-up (status, honest context, privacy,
concurrency) rather than the models.yaml catalog figures. EZT raises
UnknownReference on a name the row does not carry, so this renders the real
template.
"""

import io
import pathlib
import time

import asfquart
import ezt
from box import Box

from llmao.deployment import (
    AVAILABLE,
    AWAITING,
    CONFIGURED,
    DEGRADED,
    HEALTHY,
    LOADING,
    SKEW_VLLM_UP_LITELLM_DOWN,
    STALLED,
    UNAVAILABLE,
    UNHEALTHY,
    WEDGED_AFTER_S,
    Deployment,
)
from llmao.fleet import ORPHAN_PASSES, Fleet, remove_refusal
from llmao.intent import Approval, provider_intent
from llmao.models import load_models
from llmao.provisioning import ConfigFetch
from llmao.proxy.deployments import LiteLLMDeployment, LiteLLMDeployments, LiteLLMHealthReport
from llmao.reconcile import deployment_key
from llmao.rentals import Listing, Rental
from llmao.vllm_client import Sample, VllmProbe
from tests.test_fleet import EXAMPLE
from tests.test_fleet_health import _deployment, _health, _intent, _record, _registered

THIS_DIR = pathlib.Path(__file__).resolve().parent.parent


def _app():
    if asfquart.APP is None:
        asfquart.construct(
            "llmao", app_dir=str(THIS_DIR), cfg_file="config.yaml.example", oauth=False, force_login=False
        )
    import pages

    return pages


def _server(name: str, *, host: str = "203.0.113.101", port: int = 8001, ok: bool = True) -> Deployment:
    srv = _deployment(
        _intent(
            model_name=name,
            name=name,
            host=host,
            listen_port=port,
            hf_model="org/model",
            public_port=port,
            max_model_len=40960,
        )
    )
    srv.observed_max_model_len = 40960
    srv.kv_cache_tokens = 40960 * 4
    srv.config_served_at = time.time() - 100
    # One success is Healthy. Three failures after that success is Unhealthy.
    if ok:
        _record(srv, True, now=time.time())
    else:
        _record(srv, True, now=time.time() - 1)
        for _ in range(3):
            _record(srv, False, now=time.time(), err="refused")
    return srv


def _fleet(*servers) -> Fleet:
    cfg = Box(
        {
            "fleet": {
                "hosts": {},
                "health_interval_s": 45,
                "health_grace_s": 1800,
                "health_fail_threshold": 3,
                "litellm_health_interval_s": 14400,
            }
        }
    )
    for dep in servers:
        _registered(dep)
        _health(dep, True)
    return Fleet(cfg=cfg, deployments=list(servers))


def _catalog(name: str, *, modality: str = "text+vision") -> dict:
    return {
        "model_name": name,
        "display_name": name.upper(),
        "good_for": "",
        "context_window": "999,999",
        "license": "Apache-2.0",
        "modality": modality,
        "supports_thinking": ezt.boolean(True),
        "thinks_by_default": ezt.boolean(False),
        "openness": "open",
        "notes": "",
        "reveal_supply": False,
        "weights_distribution": "",
        "training_data_provenance": "",
        "provenance_record": "",
    }


def test_catalog_shows_rollup_not_the_yaml_context():
    pages = _app()
    healthy = _server("gemma")
    down = _server("gemma", host="203.0.113.102", port=8002, ok=False)
    fleet = _fleet(healthy, down)
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")])
    assert len(rows) == 1
    row = rows[0]
    assert row.rollup == DEGRADED
    assert row.rollup_label == "Degraded"
    # nothing in the catalog says so; its deployments are on our rentals
    assert row.hosting_label == "Self-hosted"
    assert row.available
    assert row.degraded
    # The catalog said 999,999. The roll-up reports the served window.
    assert row.context_window == "40,960"
    # The unhealthy replica is not added. One healthy rental, four slots.
    assert row.concurrency == "4 long requests at once"
    assert row.private
    assert row.privacy_lead == "Private"
    assert "infrastructure the ASF controls" in row.privacy
    assert [c.label for c in row.chips] == ["Text", "Vision"]


def test_unavailable_self_hosted_has_no_concurrency():
    pages = _app()
    fleet = _fleet()
    rows = pages.model_catalog_rows(fleet, [_catalog("missing")])
    assert rows[0].rollup == UNAVAILABLE
    assert rows[0].unavailable
    assert not rows[0].available
    assert rows[0].concurrency == ""
    assert rows[0].context_window == "—"


def test_commercial_is_external_and_has_no_concurrency():
    pages = _app()
    dep = _deployment(provider_intent("example", "claude", "anthropic/claude", "https://api.example"))
    _registered(dep)
    _health(dep, True)
    cfg = Box(
        {
            "fleet": {
                "health_interval_s": 45,
                "health_grace_s": 1800,
                "health_fail_threshold": 3,
                "litellm_health_interval_s": 14400,
            }
        }
    )
    fleet = Fleet(cfg=cfg, deployments=[dep])
    rows = pages.model_catalog_rows(fleet, [_catalog("claude", modality="text")])
    assert rows[0].rollup == AVAILABLE
    assert not rows[0].private
    assert rows[0].privacy_lead == "External"
    assert rows[0].hosting_label == "External"
    assert "third-party provider" in rows[0].privacy
    assert rows[0].concurrency == ""
    assert [c.label for c in rows[0].chips] == ["Text"]


def test_attention_items_lists_only_actionable_items():
    pages = _app()
    healthy = _server("gemma")  # not actionable on its own
    down = _server("qwen", host="203.0.113.102", port=8002, ok=False)
    fleet = _fleet(healthy, down)
    next(d for d in fleet.deployments if d is down).skew.append(SKEW_VLLM_UP_LITELLM_DOWN)
    fleet.provisioning.note("192.0.2.7", now=time.time() - 100)
    fleet.provisioning.fetches["192.0.2.7"] = ConfigFetch("192.0.2.7", time.time() - 100, time.time() - 5, 3)

    items = pages.attention_items(fleet)
    kinds = [i.kind for i in items]
    # One item per deployment. Skew text is on that item, not a second row.
    assert "unintended" in kinds
    assert "unhealthy" in kinds
    assert "healthy" not in kinds
    unhealthy = next(i for i in items if i.kind == "unhealthy")
    assert "vLLM up, LiteLLM down" in unhealthy.detail
    unknown = next(i for i in items if i.kind == "unintended")
    assert "192.0.2.7" in unknown.what
    # The items are Work needed on /admin; /models shows no list of them.
    out = _render([pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True)[0]], admin=True)
    assert "Work needed" not in out
    admin_out = _render_admin(attention=items)
    assert "Work needed" in admin_out
    assert "192.0.2.7" in admin_out


def test_models_template_renders_the_catalog_row():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")])
    out = _render(rows)
    assert "Available" in out
    assert "40,960 context" in out
    assert "infrastructure the ASF controls" in out
    assert "<strong>Private.</strong>" in out
    assert "4 long requests at once" in out
    assert 'title="Accepts images"' in out
    assert "Create a key" in out
    assert "Request a key" not in out


def test_admin_rows_carry_their_models_deployments_and_summary():
    pages = _app()
    healthy = _server("gemma")
    down = _server("gemma", host="203.0.113.102", port=8002, ok=False)
    # A fresh rental that has fetched config but not been probed: Loading.
    loading = _deployment(
        _intent(
            model_name="qwen",
            name="qwen",
            host="203.0.113.103",
            listen_port=8003,
            hf_model="org/model",
            public_port=8003,
            max_model_len=8192,
        )
    )
    loading.config_served_at = time.time() - 10
    fleet = _fleet(healthy, down, loading)
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma"), _catalog("qwen")], admin=True)
    by_name = {r.model_name: r for r in rows}
    assert len(by_name["gemma"].deployments) == 2
    assert len(by_name["qwen"].deployments) == 1
    assert by_name["gemma"].replica_summary == "1 healthy / 1 unhealthy"
    assert by_name["qwen"].replica_summary == "1 loading"
    # The rows are the deployment rows: same shape the drill-down renders.
    assert pages.deployment_rows(fleet, admin=True)[0].model_name


def test_non_admin_rows_have_no_admin_fields():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=False)
    assert not rows[0].keys() & {"deployments", "replica_summary"}


def test_awaiting_row_shows_the_last_probe():
    pages = _app()

    def fresh(host: str, port: int) -> Deployment:
        return _deployment(
            _intent(model_name="qwen", name="qwen", host=host, listen_port=port, hf_model="org/model", public_port=port)
        )

    refused = fresh("203.0.113.104", 8001)
    _record(refused, False, now=time.time() - 14, err="no connection", reached=False)
    # A 503 reaches vLLM, so that probe is the loading start: the row is Loading, not Awaiting.
    loading = fresh("203.0.113.105", 8001)
    _record(loading, False, now=time.time() - 14, err="HTTP 503", reached=True)
    quiet = fresh("203.0.113.106", 8001)
    fleet = _fleet(refused, loading, quiet)
    rows = {r.listen: r for r in pages.deployment_rows(fleet, admin=True)}
    assert rows["203.0.113.104:8001"].last_ok == "never"
    assert rows["203.0.113.104:8001"].detail.startswith("probed ")
    assert rows["203.0.113.104:8001"].detail.endswith(", no connection")
    assert rows["203.0.113.105:8001"].state == LOADING
    assert rows["203.0.113.105:8001"].detail == "vLLM up, model loading"
    assert rows["203.0.113.106:8001"].detail == "has not requested its config"
    assert rows["203.0.113.106:8001"].last_ok == "never"


def test_admin_rows_of_an_approved_host_say_so():
    """The one mark an approval leaves on a row: why it is here when fleet.hosts does not name it."""
    pages = _app()
    fleet = _fleet(_server("gemma"))
    fleet.approvals["203.0.113.101"] = Approval("203.0.113.101", ("gemma",), time.time() - 20)
    rows = pages.deployment_rows(fleet, admin=True)
    assert rows[0].flag == "Approved · 20s ago"
    # Non-admin rows never expose it.
    for r in pages.deployment_rows(fleet, admin=False):
        assert r.flag == ""


def test_apply_rental_approval_reports_the_models_and_refuses_a_bad_form():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    fleet.cfg.fleet.hosts = {}
    fleet.cfg.fleet.vllm_api_salt = "test-vllm-salt"
    fleet.models = {m.model_name: m for m in load_models(EXAMPLE)}
    ok, msg = pages.apply_rental_approval(fleet, "", ["gemma4-26b"])
    assert not ok and "No host" in msg
    ok, msg = pages.apply_rental_approval(fleet, "192.0.2.7", [])
    assert not ok and "at least one" in msg
    ok, msg = pages.apply_rental_approval(fleet, "192.0.2.7", ["gemma4-26b"])
    assert ok and msg == "Approved 192.0.2.7 to load gemma4-26b."
    assert [s.host for s in fleet.servers] == ["203.0.113.101", "192.0.2.7"]


def test_admin_drill_down_renders_deployments_without_label_controls():
    pages = _app()
    healthy = _server("gemma")
    down = _server("gemma", host="203.0.113.102", port=8002, ok=False)
    fleet = _fleet(healthy, down)
    fleet.approvals["203.0.113.101"] = Approval("203.0.113.101", ("gemma",), time.time() - 20)
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True)
    out = _render(rows, admin=True)

    # The per-model deployment table is present, with one row per replica.
    assert "Approvals reset when the control plane restarts." in out
    assert "1 healthy / 1 unhealthy" in out
    assert "Approved ·" in out
    # Reboot is manual until a provider API can do it; there is no label to set or clear.
    assert "reboot" not in out.lower()
    assert "Clear flag" not in out
    assert "/do-set-admin-label" not in out


def test_work_needed_offers_approve_for_an_unknown_rental_and_nothing_else():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    fleet.provisioning.note("192.0.2.7", now=time.time() - 100)
    fleet.provisioning.fetches["192.0.2.7"] = ConfigFetch("192.0.2.7", time.time() - 100, time.time() - 5, 3)
    out = _render_admin(attention=pages.attention_items(fleet))
    assert "Fleet key presented from 192.0.2.7" in out
    assert "seen 5s · 3 requests" in out
    assert 'data-host="192.0.2.7"' in out
    assert 'data-bs-target="#approveRentalModal"' in out
    assert [a.label for a in pages.attention_items(fleet)[0].actions] == ["Approve"]
    out = _render_admin(
        attention=pages.attention_items(fleet),
        approve_choices=[Box(model_name="gemma", display_name="Gemma")],
    )
    assert 'action="/do-approve-rental"' in out
    assert 'value="gemma"' in out
    assert ">Gemma<" in out
    # The modal lives with the button, on /admin, not on /models.
    assert "approveRentalModal" not in _render(
        pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True
    )


def _orphan(fleet, passes: int, *, stamp: str = "", id: str = "orphan-1") -> None:
    """Read the LiteLLM deployments ``passes`` times running with one at an address nothing intends."""
    key = stamp and deployment_key("gemma", api_base=stamp)
    row = LiteLLMDeployment(id=id, model_name="gemma", api_base="http://198.51.100.9:18490", key=key or None)
    rows = (row, *(r for dep in fleet.deployments for r in dep.litellm))
    fleet.orphans = []
    for _ in range(passes):
        fleet.update_litellm_deployments(LiteLLMDeployments.from_rows(rows, now=time.time()))


def test_work_needed_shows_an_orphan_once_it_has_persisted_with_remove_from_litellm():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    fleet.cfg.fleet.hosts = {}
    # A debounce: one read is not an item.
    _orphan(fleet, ORPHAN_PASSES - 1)
    assert pages.attention_items(fleet) == []
    _orphan(fleet, ORPHAN_PASSES)
    (item,) = pages.attention_items(fleet)
    assert item.what == "gemma on 198.51.100.9:18490 is in LiteLLM, not in config"
    assert item.detail == "not added by llmao; someone added it in LiteLLM"
    assert [a.label for a in item.actions] == ["Remove from LiteLLM"]
    out = _render_admin(attention=[item])
    assert out.count("/do-remove-deployment") == 1
    assert 'name="host" value="198.51.100.9"' in out
    assert 'name="name" value="gemma"' in out
    assert 'name="port" value="18490"' in out
    assert 'data-confirm="Remove 198.51.100.9:18490 from LiteLLM?' in out
    # The post finds the orphan the way the form named it.
    assert pages._match_orphan(fleet, "gemma", "198.51.100.9", "18490") is fleet.orphans[0]
    assert pages._match_orphan(fleet, "gemma", "198.51.100.9", "8001") is None
    # No id to delete by: the button is there, disabled, with the reason as text.
    _orphan(fleet, ORPHAN_PASSES, id="")
    out = _render_admin(attention=pages.attention_items(fleet))
    assert "LiteLLM reported it without an id" in out
    assert "disabled" in out


def test_a_stamped_orphan_offers_remove_from_litellm_only_even_on_a_listed_host():
    """An approval is by a machine's name; an orphan carries only the address its route dials, and an
    approval by address keys the machine wrongly. The listed machine's own item carries the Approve."""
    pages = _app()
    fleet = _fleet(_server("gemma"))
    fleet.cfg.fleet.hosts = {}
    _orphan(fleet, ORPHAN_PASSES, stamp="http://198.51.100.9:8001")
    (item,) = pages.attention_items(fleet)
    assert item.detail.startswith("llmao added it")
    assert [a.label for a in item.actions] == ["Remove from LiteLLM"]
    rental = Rental(
        provider="vast",
        id="1",
        label="x",
        url="",
        usd_per_hour=None,
        host="198.51.100.9",
        name="1",
        status="running",
    )
    fleet.listing_reader.listings["Vast"] = Listing("vast", by_id={"1": rental})
    (item,) = pages.attention_items(fleet)
    assert [a.label for a in item.actions] == ["Remove from LiteLLM"]
    assert all(a.host != "198.51.100.9" or a.kind == "remove" for a in item.actions), "never an Approve by address"


def test_work_needed_shows_a_machine_nobody_intends_once_with_approve_by_name():
    """A rental and a stranger's fetch under one name are one machine: one item, one Approve."""
    from llmao.fleet import Discovered

    pages = _app()
    fleet = _fleet(_server("gemma"))
    vast = Rental(
        provider="Vast",
        id="1",
        label="1x RTX 4090",
        url="",
        usd_per_hour=0.4,
        host="198.51.100.8",
        name="1",
        status="running",
    )
    pod = Rental(
        provider="RunPod",
        id="pod-1",
        label="llmao-q",
        url="",
        usd_per_hour=0.6,
        host="203.0.113.7",
        name="pod-1",
        status="running",
    )
    now = time.time()
    serving = VllmProbe(
        "http://198.51.100.8:18001", now, reached=True, ok=True, error=None, served_status=200, hf_id="gemma"
    )
    dead = VllmProbe("http://203.0.113.7:18001", now, reached=False, ok=False, error="no connection")
    fleet.discovered = {
        "1": Discovered(vast, {8001: serving}, now),
        "pod-1": Discovered(pod, {8001: dead}, now),
    }
    # The pod also asked for its config: the same machine, seen by the rental protocol too.
    fleet.provisioning.fetches["pod-1"] = ConfigFetch("pod-1", time.time() - 100, time.time() - 5, 3)
    items = pages.attention_items(fleet)
    assert [i.what for i in items] == [
        "RunPod pod-1 (llmao-q) is rented, nobody intends it",
        "Vast 1 (1x RTX 4090) is rented, nobody intends it",
    ]
    assert items[0].detail == "nothing listening; fleet key presented, seen 5s · 3 requests"
    assert items[1].detail == "8001: serving gemma with our key"
    # Approve is by the name the rental sends: the provider's id for the machine.
    assert [[a.label for a in i.actions] for i in items] == [["Approve"], ["Approve"]]
    out = _render_admin(attention=items)
    assert out.count('data-bs-target="#approveRentalModal"') == 2
    assert 'data-host="1"' in out
    assert 'data-host="pod-1"' in out


def test_remove_refusal_gate():
    # self-hosted, in LiteLLM, still healthy: too early to drop.
    healthy = _fleet(_server("gemma"))
    assert remove_refusal(healthy.deployments[0]) == "vLLM is still healthy"

    # self-hosted, in LiteLLM, unhealthy: the drop is allowed.
    down = _fleet(_server("gemma", ok=False))
    assert remove_refusal(down.deployments[0]) is None

    # self-hosted but not in LiteLLM: there is nothing to drop.
    absent = _fleet(_server("gemma"))
    absent.deployments[0].litellm = ()
    assert remove_refusal(absent.deployments[0]) == "not in LiteLLM"

    # a commercial row is never manually removed.
    commercial = _fleet(_deployment(provider_intent("example", "gemma", "example/gemma", "https://api.example")))
    assert remove_refusal(commercial.deployments[0]) == "not a self-hosted deployment"


def test_drill_down_renders_add_and_remove_actions():
    pages = _app()
    a = _server("gemma", host="203.0.113.101")  # healthy, in LiteLLM -> disabled Remove
    b = _server("gemma", host="203.0.113.102")  # healthy, not in LiteLLM -> enabled Add
    c = _server("gemma", host="203.0.113.103", ok=False)  # unhealthy, in LiteLLM -> enabled Remove
    d = _server("gemma", host="203.0.113.104", ok=False)  # unhealthy, not in LiteLLM -> disabled Add
    fleet = _fleet(a, b, c, d)
    for dep in fleet.deployments:  # _fleet defaults every rental into LiteLLM
        if dep.host in ("203.0.113.102", "203.0.113.104"):
            dep.litellm = ()
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True)
    out = _render(rows, admin=True)

    # Exactly one enabled Add (the healthy rental not yet in LiteLLM) posts the row.
    assert out.count("/do-add-deployment") == 1
    assert 'name="host" value="203.0.113.102"' in out
    assert 'aria-label="Add gemma on 203.0.113.102:8001"' in out
    # The yellow badge says why, and Add says what it does.
    assert "Not in LiteLLM yet, so no traffic. llmao adds it on its next pass; Add does it now." in out
    assert 'title="Register this server in LiteLLM now, so it gets traffic"' in out

    # Exactly one enabled Remove from LiteLLM (the unhealthy rental still in LiteLLM) posts the row.
    assert out.count("/do-remove-deployment") == 1
    assert 'name="host" value="203.0.113.103"' in out
    assert "Remove from LiteLLM" in out
    assert 'data-confirm="Remove gemma on 203.0.113.103:8001 from LiteLLM?' in out

    # Actions that do not apply are not rendered in the Deployments list.
    assert "disabled" not in out
    assert "vLLM is not serving yet" not in out
    assert "vLLM is still healthy" not in out

    # Work needed on /admin keeps them, disabled, with the reason as text.
    out = _render_admin(attention=pages.attention_items(fleet))
    assert "vLLM is not serving yet" in out


def test_serving_but_not_in_litellm_says_why():
    pages = _app()
    failed = _server("gemma", host="203.0.113.102")
    unplaced = _server("gemma", host="203.0.113.103")
    unplaced.public_port = None
    fleet = _fleet(failed, unplaced)
    for dep in fleet.deployments:
        dep.litellm = ()
    fleet.deployments[0].litellm_error = "LiteLLM said no"
    fleet.deployments[0].litellm_error_at = time.time() - 120
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True)
    out = _render(rows, admin=True)
    assert "Adding it failed 2m ago: LiteLLM said no" in out
    assert "Added once its public address is known." in out
    # No address, no Add: there is nothing it could register.
    assert out.count("/do-add-deployment") == 1


def test_two_ports_on_one_host_are_two_deployments():
    pages = _app()
    up = _server("gemma", host="203.0.113.109", port=8001)
    down = _server("qwen", host="203.0.113.109", port=8003, ok=False)
    also_down = _server("gemma", host="203.0.113.109", port=8005, ok=False)
    fleet = _fleet(up, down, also_down)

    items = pages.attention_items(fleet)
    assert [i.ident for i in items] == ["qwen on 203.0.113.109:8003", "gemma on 203.0.113.109:8005"]
    assert items[0].what == "qwen on 203.0.113.109:8003 is unhealthy"
    assert items[0].anchor == "dep-203-0-113-109-8003"

    rows = pages.deployment_rows(fleet, admin=True)
    assert len({r.anchor for r in rows}) == 3
    assert [bool(r.attention) for r in rows] == [False, True, True]

    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma"), _catalog("qwen")], admin=True), admin=True)
    assert 'id="dep-203-0-113-109-8003"' in out
    assert 'id="dep-203-0-113-109-8001"' in out
    # The Work needed item on /admin links to that row.
    assert 'href="/models#dep-203-0-113-109-8003">qwen on 203.0.113.109:8003</a> is unhealthy' in _render_admin(
        attention=items
    )

    # host + name alone still finds a deployment; the port tells two apart.
    assert len(pages._match_deployments(fleet, "qwen", "203.0.113.109")) == 1
    assert len(pages._match_deployments(fleet, "gemma", "203.0.113.109")) == 2
    assert pages._match_deployments(fleet, "gemma", "203.0.113.109", "8005") == [also_down]


def test_healthy_row_has_one_menu_entry_and_no_clutter():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    row = pages.deployment_rows(fleet, admin=True)[0]
    assert row.primary == []
    assert [action.label for action in row.menu] == ["Check LiteLLM now"]
    assert row.badge_class == "text-bg-success"
    # The diagnostics line leaves out anything it has no value for.
    assert all(d.value and d.value != "—" for d in row.diags)
    assert "Context" in [d.label for d in row.diags]
    facts = {d.label: d for d in row.diags}
    assert facts["vLLM"].value.startswith("last healthy ") and facts["vLLM"].value.endswith(" ago")
    assert not any(d.bad for d in row.diags)


def test_the_vllm_fact_opens_with_the_build_or_says_why_it_is_unknown():
    pages = _app()
    srv = _server("gemma")
    fleet = _fleet(srv)
    srv.observed_version = "0.25.1"
    facts = {d.label: d for d in pages.deployment_rows(fleet, admin=True)[0].diags}
    assert facts["vLLM"].value.startswith("0.25.1, last healthy ")
    # No rental, or one with no hardware listed: no Machine fact.
    assert "Machine" not in facts
    srv.rental = Rental(
        provider="RunPod", id="p", label="n", url="", usd_per_hour=1.0, host="203.0.113.101", name="p", status="running"
    )
    assert "Machine" not in {d.label for d in pages.deployment_rows(fleet, admin=True)[0].diags}
    srv.rental = Rental(
        provider="RunPod",
        id="p",
        label="n",
        url="",
        usd_per_hour=1.0,
        host="203.0.113.101",
        name="p",
        status="running",
        gpu="RTX PRO 6000",
        gpus=1,
        vram_gb=96.0,
        disk_gb=5.0,
        volume_gb=60.0,
    )
    facts = {d.label: d for d in pages.deployment_rows(fleet, admin=True)[0].diags}
    assert facts["Machine"].value == "RTX PRO 6000 x1, 96 GB, 5 GB disk + 60 GB volume"
    # Asked and not given: the admin is told, and it is not a failure.
    srv.observed_version, srv.version_error = "", "HTTP 404"
    facts = {d.label: d for d in pages.deployment_rows(fleet, admin=True)[0].diags}
    assert facts["vLLM"].value.startswith("version not read (HTTP 404), last healthy ")
    assert not facts["vLLM"].bad


def test_diagnostics_say_a_failed_litellm_check_plainly():
    pages = _app()
    fleet = _fleet(_server("gemma"))
    dep = fleet.deployments[0]
    _health(dep, False, at=time.time() - 300)
    row = pages.deployment_rows(fleet, admin=True)[0]
    facts = {d.label: d for d in row.diags}
    assert facts["LiteLLM"].value == "check failed 5m ago"
    assert facts["LiteLLM"].bad
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert "health unhealthy" not in out
    assert "dep-fact-bad" in out
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert "disabled" not in out
    assert "<table" not in out
    assert "—" not in out.split('<div class="list-group dep-list')[1].split("modelDetailModal")[0]


def test_awaiting_row_has_no_diagnostics_line():
    pages = _app()
    quiet = _deployment(
        _intent(
            model_name="qwen",
            name="qwen",
            host="203.0.113.106",
            listen_port=8001,
            hf_model="org/model",
            public_port=8001,
        )
    )
    fleet = _fleet(quiet)
    fleet.deployments[0].litellm = ()
    row = pages.deployment_rows(fleet, admin=True)[0]
    assert row.state == AWAITING
    assert row.diags == []
    assert row.detail == "has not requested its config"
    out = _render(pages.model_catalog_rows(fleet, [_catalog("qwen")], admin=True), admin=True)
    assert "dep-diag" not in out
    assert "KV cache" not in out


def test_every_state_has_a_badge_class():
    pages = _app()
    for state in (AWAITING, LOADING, HEALTHY, UNHEALTHY, STALLED, CONFIGURED, "pending", "no deployment"):
        assert pages._badge_class(state).startswith("text-bg-")
    # Serving but not routed is a warning, not a success.
    assert pages._badge_class(HEALTHY, routed=False) == "text-bg-warning"


def test_card_copies_the_model_id_from_an_icon():
    pages = _app()
    rows = pages.model_catalog_rows(_fleet(_server("gemma")), [_catalog("gemma")])
    out = _render(rows)
    button = out[out.index("js-copy-model") :]
    button = button[: button.index("</button>")]
    assert 'title="Copy gemma to the clipboard"' in button
    assert 'aria-label="Copy gemma to the clipboard"' in button
    assert 'data-copy="gemma"' in button
    assert "bi-clipboard" in button
    # The icon is the whole content; the name is in the attributes.
    assert button.rstrip().endswith("</i>")


def test_mixed_card_and_unavailable_card():
    pages = _app()
    rental = _server("gemma")
    fleet = _fleet(rental)
    commercial = _deployment(provider_intent("example", "gemma", "example/gemma", "https://api.example"))
    fleet.deployments.append(commercial)
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma"), _catalog("missing")])
    out = _render(rows)
    assert "<strong>Mixed.</strong>" in out
    assert "you can't choose which" in out
    assert "model-privacy-mixed" in out
    # The unavailable card keeps its button, disabled, and says why once.
    assert "disabled>Create a key</button>" in out
    assert out.count(">Unavailable<") == 1
    assert "Unavailable right now" not in out


def test_thinking_chip_says_when_it_is_the_default():
    pages = _app()
    quiet = _catalog("gemma")
    loud = _catalog("qwen")
    loud["thinks_by_default"] = ezt.boolean(True)
    out = _render(pages.model_catalog_rows(_fleet(_server("gemma"), _server("qwen")), [quiet, loud]))
    assert out.count('unless you turn it off">Thinks by default<') == 1
    assert out.count('only when asked">Thinking<') == 1


def test_cards_put_degraded_after_available_and_unavailable_last():
    pages = _app()
    fleet = _fleet(_server("alpha"), _server("beta"), _server("beta", host="203.0.113.109", ok=False))
    rows = pages.model_catalog_rows(fleet, [_catalog("aaa-missing"), _catalog("beta"), _catalog("alpha")])
    assert [r.model_name for r in rows] == ["alpha", "beta", "aaa-missing"]
    assert rows[1].degraded


def _render_admin(*, attention, approve_choices=()) -> str:
    """The /admin page with these fleet items in Work needed."""
    from tests.test_admin import _render as render_admin

    return render_admin(running="1.0.0", expected="1.0.0", attention=attention, approve_choices=approve_choices)


def _render(rows, *, admin=False) -> str:
    data = Box(
        title="Models",
        is_site_admin=ezt.boolean(admin),
        admin_at_heart=ezt.boolean(admin),
        as_user=ezt.boolean(False),
        nav="models",
        login_back="/models",
        restarted_at="2026-10-08 14:30 UTC",
        restarted_ago="3d ago",
        reveal_supply=False,
        uid="u@example.apache.org",
        name="N",
        can_create_service_key=ezt.boolean(False),
        projects=[],
        projects_label=None,
        admin_projects=[],
        flashes=[],
        work=None,
        notices=[],
        repo="https://github.com/apache/tooling-llmao",
        commit="deadbeef",
        models=rows,
    )
    t = ezt.Template(str(THIS_DIR / "templates" / "models.ezt"))
    buf = io.StringIO()
    t.generate(buf, data)
    return buf.getvalue()


def test_a_card_says_what_its_model_is_good_for():
    pages = _app()
    catalog = _catalog("qwen3-8b")
    catalog["good_for"] = "Simple questions, quick edits, classification and other routine calls. Fast and cheap."
    rows = pages.model_catalog_rows(_fleet(_server("qwen3-8b")), [catalog], admin=False)
    out = _render(rows)
    assert "Good for:</span> Simple questions, quick edits" in out
    # No line at all when a model says nothing.
    assert "Good for:" not in _render(
        pages.model_catalog_rows(_fleet(_server("qwen3-8b")), [_catalog("qwen3-8b")], admin=False)
    )


def test_each_deployment_says_where_to_find_it():
    pages = _app()
    vast, runpod, lost = (
        _server("gemma", host="203.0.113.101"),
        _server("gemma", host="203.0.113.102"),
        _server("gemma", host="203.0.113.103"),
    )
    vast.rental = Rental(
        provider="Vast",
        id="53865410",
        label="RTX 3060 x2",
        url="https://cloud.vast.ai/instances/",
        usd_per_hour=0.14,
        host="203.0.113.101",
        name="53865410",
        status="running",
        ports=Box({"8001": 41234}),
        gpu="RTX 3060",
        gpus=2,
        vram_gb=12.0,
        disk_gb=40.0,
        disk_used_gb=9.0,
    )
    runpod.rental = Rental(
        provider="RunPod",
        id="6jqrsngxdor2mc",
        label="llmao-qwen3-8b",
        url="",
        usd_per_hour=0.89,
        host="",
        name="6jqrsngxdor2mc",
        status="exited",
        gpu="NVIDIA GeForce RTX 4090",
        gpus=1,
        vram_gb=24.0,
        disk_gb=25.0,
        volume_gb=30.0,
    )
    rows = pages.model_catalog_rows(_fleet(vast, runpod, lost), [_catalog("gemma")], admin=True)
    out = _render(rows, admin=True)
    # The label names the rental; the line under it says what the rental is.
    # The hardware is a fact on the row's second line, not here, where the
    # column is narrow.
    assert "gemma on Vast 53865410:8001" in out
    assert '<a href="https://cloud.vast.ai/instances/"' in out
    assert "RTX 3060 x2</a>" in out
    assert "12 GB each</a>" not in out
    assert "RTX 3060 x2, 12 GB each, 40 GB disk, 9 used" in out
    # No link for RunPod yet; the pod is named so it can be found. Listed,
    # not running: the provider's status follows the label.
    assert "gemma on RunPod 6jqrsngxdor2mc:8001" in out
    assert "llmao-qwen3-8b, exited" in out
    assert "llmao-qwen3-8b, exited</a>" not in out
    # A host no provider lists stands out.
    assert "location unknown: no provider lists this host" in out
    assert "text-warning-emphasis" in out


def test_a_host_no_provider_lists_says_so_differently_when_a_listing_is_stale():
    """When RunPod's v1 API was retired the last report stood for a day and a new pod read as a rental that
    may have ended. A listing not read lately is the likelier reason, and the line says which one."""
    pages = _app()
    lost = _server("gemma", host="203.0.113.103")
    fleet = _fleet(lost)
    fleet.listing_reader.freshness = lambda now=None: [
        Box(provider="RunPod", ago="26h ago", stale=True, error="HTTP 404")
    ]
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert "location unknown: a listing is stale (RunPod last read 26h ago)" in out
    assert "no provider lists this host" not in out


def test_where_a_deployment_lives_is_for_admins_only():
    pages = _app()
    srv = _server("gemma", host="203.0.113.101")
    srv.rental = Rental(
        provider="Vast",
        id="53865410",
        label="RTX 3060 x2",
        url="https://cloud.vast.ai/instances/",
        usd_per_hour=0.14,
        host="203.0.113.101",
        name="53865410",
        status="running",
        ports=Box({"8001": 41234}),
    )
    out = _render(pages.model_catalog_rows(_fleet(srv), [_catalog("gemma")], admin=False))
    assert "53865410" not in out


def test_an_unlisted_host_says_why_and_is_work_needed():
    pages = _app()
    gone = _server("gemma", host="203.0.113.109", ok=False)
    gone.unlisted = True
    fleet = _fleet(gone)
    reason = "No Vast or RunPod instance has this address; the rental may have ended."
    assert pages._deployment_reason(fleet.deployments[0]) == reason
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert item.kind == "unlisted"
    assert item.detail == reason + " If so, remove it from fleet.hosts."
    out = _render(pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True), admin=True)
    assert "has not requested its config" not in out


def test_a_gone_rental_has_no_buttons():
    """Nothing to reboot or add; llmao drops its LiteLLM deployment by itself."""
    pages = _app()
    gone = _server("gemma", host="203.0.113.109")
    gone.unlisted = True
    fleet = _fleet(gone)
    dep = fleet.deployments[0]
    assert pages.admin_actions(fleet, dep) == []
    dep.litellm = ()
    assert pages.admin_actions(fleet, dep) == []


def test_an_unlisted_host_still_serving_gets_no_remove_sentence():
    # A listing gap with the rental answering: the listing is in doubt, not the
    # rental. The item shows, the deployment stays, nothing says "remove".
    pages = _app()
    srv = _server("gemma", host="203.0.113.109", ok=True)
    srv.unlisted = True
    fleet = _fleet(srv)
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert item.kind == "unlisted"
    assert item.detail == "No Vast or RunPod instance has this address, but it is serving; the listing may be behind."
    assert pages.admin_actions(fleet, fleet.deployments[0]) == []


def test_an_unlisted_host_never_reached_gets_the_sentence_once_the_grace_is_out():
    pages = _app()
    srv = _server("gemma", host="203.0.113.109")
    # Never reached: no loading start of either kind, and no probe yet.
    srv.config_served_at = None
    srv.first_reached_at = None
    srv.last_ok = None
    srv.probe = None
    srv.unlisted = True
    fleet = _fleet(srv)
    dep = fleet.deployments[0]
    dep.litellm = ()  # the deployment is already gone
    reason = "No Vast or RunPod instance has this address; the rental may have ended."

    _record(srv, False, now=time.time() - 60, err="no connection", reached=False)
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert "awaiting" in item.rest
    assert item.detail == reason

    srv.first_probed_at = time.time() - 1801
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert "stalled" in item.rest
    assert item.detail == reason + " If so, remove it from fleet.hosts."


def test_a_rental_that_rejects_our_key_is_work_needed_with_the_fix_named():
    from llmao.deployment import FOREIGN, REJECTED

    pages = _app()
    srv = _server("gemma", host="203.0.113.109", ok=True)
    _record(srv, True, now=time.time(), key_rejected=True)
    assert srv.state == REJECTED
    fleet = _fleet(srv)
    dep = fleet.deployments[0]
    dep.litellm = ()  # the first 401 dropped it
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert item.kind == "rejected"
    assert "rejected" in item.rest
    assert (
        item.detail
        == "vLLM is up but rejects our key, so it was dropped from LiteLLM. Check the api key on the rental."
    )
    (add,) = [a for a in pages.admin_actions(fleet, dep) if a.kind == "add"]
    assert (add.kind, add.enabled, add.reason) == ("add", ezt.boolean(False), "vLLM rejects our key")

    # Unlisted as well, for long enough: Foreign, and the sentence.
    srv.unlisted = True
    for n in (1, 2, 3):
        _record(srv, True, now=time.time() + n, key_rejected=True)
    assert srv.state == FOREIGN
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.109:8001"]
    assert item.kind == "unlisted"
    assert item.detail == (
        "No Vast or RunPod instance has this address, and the vLLM there rejects our key; "
        "it may be someone else's now. If so, remove it from fleet.hosts."
    )
    assert pages.admin_actions(fleet, dep) == []


def test_a_hung_engine_says_so_and_is_work_needed():
    """/health answers from a hung vLLM; the reason names the requests going nowhere."""
    pages = _app()
    srv = _server("gemma", host="203.0.113.110")
    now = time.time()
    srv.record_progress(Sample(ts=now - WEDGED_AFTER_S - 60, running=4, waiting=9, counters={"generation_tokens": 5.0}))
    srv.record_progress(Sample(ts=now, running=4, waiting=9, counters={"generation_tokens": 5.0}))
    srv.state = srv.lifecycle(now)
    assert srv.state == STALLED
    fleet = _fleet(srv)
    reason = pages._deployment_reason(fleet.deployments[0])
    assert reason.startswith("vLLM answers, but its 13 requests have processed no token since ")
    assert "Restarting its vLLM clears a hung engine." in reason
    (item,) = [i for i in pages.attention_items(fleet) if i.ident == "gemma on 203.0.113.110:8001"]
    assert item.kind == STALLED


def test_deployment_history_dates_changes_not_repeat_probes():
    pages = _app()
    dep = _deployment(_intent(model_name="gemma"))
    fleet = _fleet(dep)
    assert not pages.deployment_rows(fleet, admin=True)[0].latest
    _record(dep, False, now=60, err="HTTP 503")
    _record(dep, False, now=90, err="HTTP 503")
    assert pages.deployment_rows(fleet, admin=True)[0].latest == "loading since 1970-01-01 00:01 UTC"
    _record(dep, True, now=120)
    _record(dep, True, now=180)
    rows = pages.model_catalog_rows(fleet, [_catalog("gemma")], admin=True)
    out = _render(rows, admin=True)
    assert "healthy since 1970-01-01 00:02 UTC" in out
    assert "loading since 1970-01-01 00:01 UTC" in out
    public = pages.deployment_rows(fleet, admin=False)[0]
    assert not public.history and not public.latest
    assert len(dep.state_history) == 2


def test_provider_history_tracks_registration_and_health():
    dep = _deployment(provider_intent("example", "claude", "anthropic/claude", "https://api.example"))
    fleet = _fleet()
    fleet.deployments.append(dep)
    _registered(dep)
    fleet.update_litellm_deployments(LiteLLMDeployments.from_rows(dep.litellm, now=60))
    pair = (dep.api_base, dep.litellm_model)
    fleet.update_litellm_health(LiteLLMHealthReport(frozenset([pair]), frozenset(), 120))
    fleet.update_litellm_health(LiteLLMHealthReport(frozenset([pair]), frozenset(), 180))
    fleet.update_litellm_health(LiteLLMHealthReport(frozenset(), frozenset([pair]), 240))
    fleet.update_litellm_deployments(LiteLLMDeployments.from_rows((), now=300))
    assert list(dep.state_history) == [("pending", 60), (HEALTHY, 120), (UNHEALTHY, 240), ("no deployment", 300)]


def test_flapping_deployment_keeps_only_recent_transitions():
    dep = _deployment(_intent())
    for at in range(1, 31):
        _record(dep, True, now=at, key_rejected=bool(at % 2))
    assert len(dep.state_history) == 20
    assert dep.state_history[0][1] == 11
    assert dep.state_history[-1] == (HEALTHY, 30)
