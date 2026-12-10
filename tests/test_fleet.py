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

"""config_for_host: JSON for a client IP from fleet.hosts + models.yaml."""

import asyncio
import logging
from pathlib import Path

import httpx
import pytest
import yaml
from box import Box

from llmao.deployment import AWAITING, HEALTHY, LOADING, Deployment
from llmao.fleet import (
    Fleet,
    _is_dialable_host,
    normalize_peer_ip,
    validate_fleet,
)
from llmao.intent import UnknownHostError, derive_vllm_api_key, provider_intent, vllm_api_key
from llmao.models import VllmRecipe, load_models
from llmao.provisioning import HOST_HEADER, config_for_host, rental_name
from llmao.rentals import Listing, Rental
from tests.fake_http import StreamsViaGet

EXAMPLE = Path(__file__).resolve().parent.parent / "models.yaml"
EXAMPLE_CFG = Path(__file__).resolve().parent.parent / "config.yaml.example"

FLEET_KNOBS = {
    "health_interval_s": 45,
    "health_timeout_s": 3,
    "health_grace_s": 1800,
    "health_fail_threshold": 3,
    "skew_interval_s": 180,
    "litellm_health_interval_s": 14400,
}
# The four of them the rules read: what Fleet.from_cfg hands each deployment at construction.
THRESHOLDS = {
    k: FLEET_KNOBS[k]
    for k in ("health_grace_s", "health_fail_threshold", "health_interval_s", "litellm_health_interval_s")
}


def _cfg(hosts, models_path=EXAMPLE):
    return Box(
        {
            "fleet": {"hosts": hosts, "key": "test-fleet-key", "vllm_api_salt": "test-vllm-salt", **FLEET_KNOBS},
            "models_path": str(models_path),
        }
    )


def test_example_primary_host():
    cfg = Box(yaml.safe_load(EXAMPLE_CFG.read_text(encoding="utf-8")))
    cfg.fleet.key = "test-fleet-key"
    cfg.fleet.vllm_api_salt = "test-vllm-salt"
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    payload = config_for_host("127.0.0.1", models=models, cfg=cfg)
    assert payload["host"] == "127.0.0.1"
    assert "set_id" not in payload
    names = [s["name"] for s in payload["servers"]]
    assert "gemma4-26b" in names
    assert "qwen3-8b" in names
    gemma = next(s for s in payload["servers"] if s["name"] == "gemma4-26b")
    assert gemma["model"] == "google/gemma-4-26B-A4B-it"
    assert gemma["host"] == "127.0.0.1"
    assert gemma["port"] == 8001


def test_unknown_host():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    with pytest.raises(UnknownHostError):
        config_for_host("203.0.113.109", models=models, cfg=cfg)


def test_a_runpod_host_is_keyed_by_pod_id():
    """A RunPod rental names itself by pod id, so fleet.hosts holds one as a key."""
    cfg = _cfg({"podid0example": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    payload = config_for_host("podid0example", models=models, cfg=cfg)
    assert payload["host"] == "podid0example"
    assert [s["port"] for s in payload["servers"]] == [8001]


def _place(fleet, mapping) -> None:
    """Place servers from a host → {listen: public} map, as a provider's rentals would (matched by address)."""
    rentals = {}
    for i, (host, ports) in enumerate(mapping.items()):
        rentals[f"r{i}"] = Rental(
            provider="Vast",
            id=f"r{i}",
            label="x",
            url="",
            usd_per_hour=None,
            host=host,
            name=f"r{i}",
            status="running",
            ports=Box({str(k): int(v) for k, v in ports.items()}),
        )
    fleet.apply_rentals(Listing("Vast", rentals))


def test_only_a_public_address_is_dialable():
    assert _is_dialable_host("203.0.113.10")
    assert _is_dialable_host("198.51.100.8")
    assert _is_dialable_host("8.8.8.8")
    # A private range stays allowed. The documentation addresses above are
    # private to Python, and the fleet tests dial them.
    assert _is_dialable_host("10.1.2.3")
    assert not _is_dialable_host("127.0.0.1")
    assert not _is_dialable_host("::1")
    assert not _is_dialable_host("::ffff:127.0.0.1")
    assert not _is_dialable_host("169.254.169.254")
    assert not _is_dialable_host("0.0.0.0")
    assert not _is_dialable_host("224.0.0.1")
    # Not a literal IP. Providers report numeric addresses; a hostname, a
    # dotted shorthand and a bracketed loopback are refused rather than dialed.
    assert not _is_dialable_host("localhost")
    assert not _is_dialable_host("gpu.example")
    assert not _is_dialable_host("127.1")
    assert not _is_dialable_host("[::1]")
    # AWS IPv6 metadata. Private, so the checks above would allow it.
    assert not _is_dialable_host("fd00:ec2::254")
    assert not _is_dialable_host("FD00:EC2::254")


def test_a_listing_that_reports_a_metadata_address_leaves_the_server_unplaced():
    cfg = _cfg({"podid0example": [["qwen3-8b", 8001]]})
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)
    rental = Rental(
        provider="Vast",
        id="r0",
        label="x",
        url="",
        usd_per_hour=None,
        host="169.254.169.254",
        name="podid0example",
        status="running",
        ports=Box({"8001": 80}),
    )
    fleet.apply_rentals(Listing("Vast", {rental.id: rental}))
    assert fleet.servers[0].address is None

    called = []

    class _Client:
        async def get(self, *args, **kwargs):
            called.append(args)

    found = asyncio.run(fleet._discovery_probes(_Client(), rental, rental.host, 0.0))
    assert found == {}
    assert called == []


def test_a_refused_address_is_warned_once_per_rental(caplog):
    """The same bad listing is applied every reconcile; the warning is not."""
    cfg = _cfg({"podid0example": [["qwen3-8b", 8001]]})
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)

    def listing(host: str) -> Listing:
        rental = Rental(
            provider="Vast",
            id="r0",
            label="x",
            url="",
            usd_per_hour=None,
            host=host,
            name="podid0example",
            status="running",
            ports=Box({"8001": 80}),
        )
        return Listing("Vast", {rental.id: rental})

    with caplog.at_level(logging.DEBUG, logger="llmao.fleet"):
        fleet.apply_rentals(listing("localhost"))
        fleet.apply_rentals(listing("localhost"))
        fleet.apply_rentals(listing("127.1"))
    assert fleet.servers[0].address is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "refusing" in r.getMessage()]
    debugs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG and "refusing" in r.getMessage()]
    assert warnings == [
        "fleet: refusing an internal address for podid0example from Vast r0: 'localhost'",
        "fleet: refusing an internal address for podid0example from Vast r0: '127.1'",
    ]
    assert debugs == ["fleet: refusing an internal address for podid0example from Vast r0: 'localhost'"]


def _approvable(cfg, models):
    fleet = Fleet(cfg=cfg, deployments=[], models={m.model_name: m for m in models})
    return fleet


def test_approved_unknown_host_is_served():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    approval = fleet.approve_models("198.51.100.8", ["qwen3-8b", "gemma4-26b"], now=100.0)
    assert approval.models == ("qwen3-8b", "gemma4-26b")
    assert fleet.approvals["198.51.100.8"] == approval
    payload = config_for_host(
        "198.51.100.8",
        models=models,
        cfg=cfg,
        approved=list(approval.models),
    )
    assert [s["name"] for s in payload["servers"]] == ["qwen3-8b", "gemma4-26b"]
    assert [s["port"] for s in payload["servers"]] == [8001, 8002]
    assert payload["servers"][0]["model"] == "Qwen/Qwen3-8B-FP8"


def test_approve_rejects_bad_selections():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.models["claude"] = Box(
        model_name="claude", litellm_params=Box(api_base="https://api.example.com"), model_info=Box()
    )
    for names in ([], ["nope"], ["claude"]):
        with pytest.raises(ValueError):
            fleet.approve_models("198.51.100.8", names)
    assert fleet.approvals == {}
    assert fleet.servers == []
    with pytest.raises(ValueError, match="already in fleet"):
        fleet.approve_models("127.0.0.1", ["gemma4-26b"])


def test_an_approval_leaves_the_strip_and_joins_the_deployments_at_once():
    """Approved is intent: the host stops being unknown and its servers read Awaiting with the rest."""
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.provisioning.note("198.51.100.8", now=40.0)
    assert [u.name for u in fleet.unintended()] == ["198.51.100.8"]
    fleet.approve_models("198.51.100.8", ["qwen3-8b", "gemma4-26b"], now=45.0)
    # The fetch stays on record; the name is intended now, so it is no stranger.
    assert fleet.unintended() == []
    assert [(s.name, s.listen_port, s.state) for s in fleet.servers] == [
        ("qwen3-8b", 8001, AWAITING),
        ("gemma4-26b", 8002, AWAITING),
    ]
    assert len(fleet.deployments) == 2
    assert all(not d.in_litellm for d in fleet.deployments)
    assert fleet.approval_display("::ffff:198.51.100.8").startswith("Approved · ")
    assert fleet.approval_display("127.0.0.1") == ""
    # A second approval replaces the first; the servers it already has stay.
    fleet.approve_models("198.51.100.8", ["qwen3-8b"], now=46.0)
    assert fleet.approvals["198.51.100.8"].models == ("qwen3-8b",)
    assert len(fleet.servers) == 2


def test_config_fetch_starts_loading_on_the_approved_host():
    """The pass reads the fetch record: the last fetch by a server's name is its loading start."""
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.approve_models("198.51.100.8", ["qwen3-8b", "gemma4-26b"])
    fleet.provisioning.note("198.51.100.8", now=50.0)
    fleet.provisioning.note("198.51.100.8", now=60.0)
    assert all(s.config_served_at is None for s in fleet.servers)
    fleet.update_config_fetches()
    assert [s.listen_port for s in fleet.servers] == [8001, 8002]
    assert all(s.config_served_at == 60.0 for s in fleet.servers)
    assert fleet.deployments[0].lifecycle(60.0) == LOADING
    # Copied, not referenced: the record dropping the fetch leaves the start standing.
    fleet.provisioning.fetches.clear()
    fleet.update_config_fetches()
    assert all(s.config_served_at == 60.0 for s in fleet.servers)


def test_probe_moves_the_materialized_server_to_healthy():
    from tests.test_fleet_health import _record  # local: that module imports this one's knobs

    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.approve_models("198.51.100.8", ["qwen3-8b"])
    srv = fleet.servers[0]
    srv.public_port = 18001
    _record(srv, True, now=55.0, reached=True)
    assert srv.state == "healthy"
    assert fleet.deployments[0].api_base == "http://198.51.100.8:18001/v1"


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _rental(host="198.51.100.8", *, provider="Vast", id="1", status="running", ports=None) -> Rental:
    ports = {"8001": 18001, "22": 19022} if ports is None else ports
    # The name is what the provider's provision.sh sends: the provider's id for the machine.
    return Rental(
        provider=provider,
        id=id,
        label="1x RTX 4090",
        url="",
        usd_per_hour=0.4,
        host=host,
        name=id,
        status=status,
        ports=ports,
    )


def _discover(fleet, handler, *, vast=(), runpod=()):
    fleet.listing_reader.listings["Vast"] = Listing("Vast", {r.id: r for r in vast})
    fleet.listing_reader.listings["RunPod"] = Listing("RunPod", {r.id: r for r in runpod}) if runpod else None

    async def run():
        async with _client(handler) as client:
            await fleet.discover_rentals(client, now=10.0)

    asyncio.run(run())
    return fleet.discovered


def test_a_rental_nobody_intends_is_discovered_not_added():
    """Adoption requires an approval: the finding is shown, and no server appears on sight."""
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    fleet = _approvable(cfg, load_models(EXAMPLE))

    def serving(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "Qwen/Qwen3-8B-FP8"}]})
        return httpx.Response(200)

    found = _discover(fleet, serving, vast=[_rental()])
    # Keyed by the name the rental sends, the instance id; the address is only dialed.
    assert list(found) == ["1"]
    assert fleet.finding(found["1"]) == "8001: serving qwen3-8b with our key"
    assert found["1"].rental.host == "198.51.100.8"
    assert fleet.servers == []

    def refusing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401 if request.url.path == "/v1/models" else 200)

    assert fleet.finding(_discover(fleet, refusing, vast=[_rental()])["1"]) == "8001: refuses our key"

    def loading(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    finding = fleet.finding(_discover(fleet, loading, vast=[_rental()])["1"])
    assert finding == "8001: vLLM answering, not serving (HTTP 503)"

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    assert fleet.finding(_discover(fleet, dead, vast=[_rental()])["1"]) == "nothing listening"
    # Not running: the provider's word, no probe. A machine is named by its
    # id before it has an address, on either provider.
    assert fleet.finding(_discover(fleet, dead, vast=[_rental(status="exited")])["1"]) == "exited"
    assert fleet.finding(_discover(fleet, dead, vast=[_rental(host="", status="loading")])["1"]) == "loading"
    starting = _rental("", provider="RunPod", id="pod-2", ports={})
    assert fleet.finding(_discover(fleet, dead, runpod=[starting])["pod-2"]) == "no address yet"
    assert fleet.finding(_discover(fleet, dead, vast=[_rental(ports={"22": 19022})])["1"]) == "no vLLM port published"


def test_a_machine_seen_by_both_sources_is_one_unintended_record():
    """Discovery and the rental protocol each know a name; the join is one record with both, asks first."""
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    fleet = _approvable(cfg, load_models(EXAMPLE))

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _discover(fleet, dead, vast=[_rental(id="1"), _rental(host="198.51.100.9", id="2")])
    fleet.provisioning.note("2", now=50.0)
    fleet.provisioning.note("stranger", now=40.0)
    records = fleet.unintended()
    assert [(r.name, r.rental and r.rental.id, r.finding, r.fetch and r.fetch.count) for r in records] == [
        ("2", "2", "nothing listening", 1),
        ("stranger", None, "", 1),
        ("1", "1", "nothing listening", None),
    ]
    # Approving the name settles both sides at once.
    fleet.approve_models("2", ["qwen3-8b"])
    _discover(fleet, dead, vast=[_rental(id="1"), _rental(host="198.51.100.9", id="2")])
    assert [r.name for r in fleet.unintended()] == ["stranger", "1"]


def test_intended_hosts_are_not_discovered():
    """A fleet.hosts member, an approved host, or any host with a server is intended already."""
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    fleet = _approvable(cfg, load_models(EXAMPLE))
    fleet.approve_models("198.51.100.8", ["qwen3-8b"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    assert _discover(fleet, handler, vast=[_rental(), _rental(host="127.0.0.1", id="2")]) == {}
    # The approval's server is there, untouched: discovery never probes it.
    (srv,) = fleet.servers
    assert (srv.state, srv.public_port, srv.vllm_probed_at) == (AWAITING, None, None)
    # A pod a server sits on is intended, even when the row is keyed by its address.
    pod = _rental("127.0.0.1", provider="RunPod", id="pod-9")
    fleet.apply_rentals(Listing("RunPod", {"pod-9": pod}))
    assert _discover(fleet, handler, runpod=[pod]) == {}


def test_a_runpod_rental_is_discovered_with_the_bearer_minted_from_its_pod_id():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    fleet = _approvable(cfg, load_models(EXAMPLE))
    bearers = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            bearers.append(request.headers["Authorization"])
            return httpx.Response(200, json={"data": [{"id": "org/unlisted-weights"}]})
        return httpx.Response(200)

    pod = _rental(host="203.0.113.7", provider="RunPod", id="pod-1")
    found = _discover(fleet, handler, runpod=[pod])
    assert list(found) == ["pod-1"]
    assert fleet.finding(found["pod-1"]) == "8001: serving org/unlisted-weights with our key"
    assert bearers == [f"Bearer {vllm_api_key(cfg, 'pod-1', 8001)}"]


def test_probe_hits_both_vllm_ports_and_skips_the_rest():
    cfg = _cfg(
        {
            "198.51.100.8": [
                ["qwen3-8b", 8001, "a"],
                ["qwen3-8b", 8002, "b"],
            ]
        }
    )
    cfg.providers = Box(vast=Box(api_key="vast-test"))
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)
    _place(fleet, {"198.51.100.8": {"8001": 18001, "8002": 18002, "22": 19022}})
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200)

    async def run():
        async with _client(handler) as client:
            await fleet.probe_all(client=client, now=10.0)

    asyncio.run(run())
    assert "http://198.51.100.8:18001/health" in seen
    assert "http://198.51.100.8:18002/health" in seen
    assert not any(":19022/" in url for url in seen)
    assert [s.state for s in fleet.servers] == [HEALTHY, HEALTHY]
    assert all(s.config_served_at is None for s in fleet.servers)


def test_missing_hostport_stays_awaiting_while_sibling_is_healthy():
    cfg = _cfg(
        {
            "198.51.100.8": [
                ["qwen3-8b", 8001, "a"],
                ["qwen3-8b", 8002, "b"],
            ]
        }
    )
    cfg.providers = Box(vast=Box(api_key="vast-test"))
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)
    _place(fleet, {"198.51.100.8": {"8001": 18001}})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async def run():
        async with _client(handler) as client:
            await fleet.probe_all(client=client, now=10.0)

    asyncio.run(run())
    by_port = {s.listen_port: s for s in fleet.servers}
    assert by_port[8001].state == HEALTHY
    assert by_port[8002].state == AWAITING
    assert by_port[8002].last_ok is None


def test_approved_siblings_are_probed_without_another_fetch():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    cfg.providers = Box(vast=Box(api_key="vast-test"))
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.approve_models("198.51.100.8", ["qwen3-8b", "gemma4-26b"])
    mapping = {"198.51.100.8": {"8001": 18001, "8002": 18002}}
    _place(fleet, mapping)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async def run():
        async with _client(handler) as client:
            await fleet.probe_all(client=client, now=10.0)

    asyncio.run(run())
    assert sorted(s.listen_port for s in fleet.servers) == [8001, 8002]
    assert [s.state for s in fleet.servers] == [HEALTHY, HEALTHY]
    assert all(s.config_served_at is None for s in fleet.servers)


def test_approved_host_gains_the_sibling_port():
    cfg = _cfg({"127.0.0.1": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    fleet = _approvable(cfg, models)
    fleet.approve_models("198.51.100.8", ["qwen3-8b", "gemma4-26b"])
    fleet.deployments = [d for d in fleet.deployments if d.listen_port == 8001]
    fleet._materialize_approved("198.51.100.8")
    assert sorted(s.listen_port for s in fleet.servers) == [8001, 8002]


def test_optional_name_two_copies():
    cfg = _cfg(
        {
            "203.0.113.101": [
                ["qwen3-8b", 8001],
                ["qwen3-8b", 8002, "qwen3-8b-b"],
            ]
        }
    )
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    payload = config_for_host("203.0.113.101", models=models, cfg=cfg)
    assert [s["name"] for s in payload["servers"]] == ["qwen3-8b", "qwen3-8b-b"]
    assert [s["port"] for s in payload["servers"]] == [8001, 8002]


def test_duplicate_name():
    cfg = _cfg(
        {
            "203.0.113.101": [
                ["qwen3-8b", 8001],
                ["qwen3-8b", 8002],
            ]
        }
    )
    with pytest.raises(ValueError, match="duplicate name"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


@pytest.fixture
def legacy_pair(monkeypatch):
    """LEGACY_SERVERS with a test-net pair, so the tests do not depend on which real rental is left.

    fleet imports the set by name, so both modules are patched.
    """
    import llmao.fleet
    import llmao.intent

    pairs = llmao.intent.LEGACY_SERVERS | {("192.0.2.9", 8001)}
    monkeypatch.setattr(llmao.intent, "LEGACY_SERVERS", pairs)
    monkeypatch.setattr(llmao.fleet, "LEGACY_SERVERS", pairs)
    return ("192.0.2.9", 8001)


def test_legacy_rentals_need_the_shared_key(legacy_pair):
    """The shared key is required while a legacy pair is configured; the listen port rule is the same for all."""
    models = load_models(EXAMPLE)
    host, port = legacy_pair
    hosts = {host: [["gemma4-26b", port]]}
    with pytest.raises(ValueError, match="selfhost_api_key"):
        validate_fleet(_cfg(hosts), models=models)
    cfg = _cfg(hosts)
    cfg.fleet.selfhost_api_key = "sk-shared"
    validate_fleet(cfg, models=models)
    assert vllm_api_key(cfg, host, port) == "sk-shared"
    assert vllm_api_key(cfg, "203.0.113.101", port) == derive_vllm_api_key("test-vllm-salt", "203.0.113.101", port)
    # A legacy pair on another port is no longer allowed: the last odd-port rental went in 2026-11.
    with pytest.raises(ValueError, match="not one of"):
        validate_fleet(_cfg({host: [["gemma4-26b", 10100]]}), models=models)


def test_the_bearer_is_minted_once_with_the_intent(legacy_pair):
    """One rule for the bearer a rental runs with, applied when the intent is minted.

    Shared for LEGACY_SERVERS, derived from the salt for every other rental.
    The server carries it, so the probe asks /v1/models with it and the
    executor registers it (deployment_body reads dep.api_key); neither
    derives anything.
    """
    cfg = _cfg({"192.0.2.9": [["gemma4-26b", 8001]], "203.0.113.101": [["qwen3-8b", 8001]]})
    cfg.fleet.selfhost_api_key = "sk-shared"
    cfg.litellm = Box(base_url="http://127.0.0.1:4000", master_key="sk-m", request_timeout_s=5)
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)
    legacy, other = fleet.deployments
    assert legacy.api_key == "sk-shared"
    assert other.api_key == derive_vllm_api_key("test-vllm-salt", "203.0.113.101", 8001)
    assert vllm_api_key(cfg, "213.173.110.78", 8003) == "sk-shared"


def test_served_window_is_asked_for_with_the_working_key(legacy_pair):
    """The /v1/models read on the edge into Healthy sends what the rental accepts.

    It used to send the derived key to every rental, so a legacy rental answered
    401 on every pass and its context window stayed unknown for good.
    """
    cfg = _cfg({"192.0.2.9": [["gemma4-26b", 8001]]})
    cfg.fleet.selfhost_api_key = "sk-shared"
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models=models)
    _place(fleet, {"192.0.2.9": {"8001": 40000}})
    (srv,) = fleet.servers
    bearers = []

    class _Resp:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body
            self.text = "OK"

        def json(self):
            return self._body

    class _Client(StreamsViaGet):
        async def get(self, url, headers=None):
            if url.endswith("/health"):
                return _Resp(200)
            bearers.append((headers or {}).get("Authorization"))
            if headers and headers.get("Authorization") == "Bearer sk-shared":
                return _Resp(200, {"data": [{"max_model_len": 8192}]})
            return _Resp(401)

    asyncio.run(fleet.probe_all(client=_Client(), now=1.0))
    # /v1/models, then /version once that passed: both with the shared key.
    assert bearers == ["Bearer sk-shared", "Bearer sk-shared"]
    assert srv.observed_max_model_len == 8192


def test_listen_port_outside_the_set_fails():
    cfg = _cfg({"203.0.113.101": [["qwen3-8b", 8004]]})
    with pytest.raises(ValueError, match="not one of 8001, 8002, 8003"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


def test_fourth_server_fails():
    cfg = _cfg(
        {
            "203.0.113.101": [
                ["qwen3-8b", 8001, "a"],
                ["qwen3-8b", 8002, "b"],
                ["gemma4-26b", 8003, "c"],
                ["qwen3-8b", 8001, "d"],
            ]
        }
    )
    with pytest.raises(ValueError, match="at most 3"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


def test_duplicate_port():
    cfg = _cfg(
        {
            "203.0.113.101": [
                ["gemma4-26b", 8001],
                ["qwen3-8b", 8001],
            ]
        }
    )
    with pytest.raises(ValueError, match="duplicate port"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


def test_unknown_model():
    cfg = _cfg({"203.0.113.101": [["nope", 8001]]})
    with pytest.raises(ValueError, match="unknown model"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


def test_normalize_peer_ip():
    assert normalize_peer_ip("::ffff:203.0.113.10") == "203.0.113.10"
    assert normalize_peer_ip("203.0.113.10") == "203.0.113.10"


def test_rental_name_is_the_corrected_peer_not_a_sent_header():
    """ProxyFixMiddleware has already put the real caller in remote_addr.

    A rental that sends its own X-Forwarded-For must not be able to name
    itself by it: the leftmost entry is the one a caller controls.
    """
    assert rental_name(claimed=None, remote_addr="203.0.113.10") == "203.0.113.10"


def test_rental_name_no_xff():
    assert rental_name(claimed=None, remote_addr="203.0.113.10") == "203.0.113.10"
    assert rental_name(claimed="", remote_addr="::ffff:203.0.113.10") == "203.0.113.10"


def test_rental_name_claimed_not_peer():
    """Vast transparent proxy: the TCP peer is not the instance. The header is the name, as given."""
    assert rental_name(claimed="58020031", remote_addr="203.0.113.109") == "58020031"
    assert rental_name(claimed=" pod-1 ", remote_addr="203.0.113.109") == "pod-1"
    assert HOST_HEADER == "X-LLMAO-Host"


def test_the_payload_carries_the_salt_hmac():
    """The payload carries the salt HMAC, not the legacy shared bearer."""
    cfg = _cfg({"203.0.113.101": [["qwen3-8b", 8003]]})
    cfg.fleet.selfhost_api_key = "sk-fleet"
    models = load_models(EXAMPLE)  # definitions carry no api_key
    payload = config_for_host("203.0.113.101", models=models, cfg=cfg)
    assert payload["servers"][0]["api_key"] == derive_vllm_api_key("test-vllm-salt", "203.0.113.101", 8003)
    assert payload["servers"][0]["api_key"] != "sk-fleet"


def test_the_payload_requires_the_salt():
    """A fleet config that never defines the salt fails at attribute access."""
    cfg = Box(
        {
            "fleet": {"hosts": {"203.0.113.101": [["qwen3-8b", 8003]]}, **FLEET_KNOBS},
            "models_path": str(EXAMPLE),
        }
    )
    with pytest.raises(AttributeError):
        config_for_host("203.0.113.101", models=load_models(EXAMPLE), cfg=cfg)


def test_a_fourth_element_warns_seeds_the_port_and_yields_to_the_listing(caplog):
    """A stale pinned row is a warning at load, not a refusal, and the listing wins over it.

    The seed keeps a RunPod rental dialable from startup until its listing is
    first read; after that the listing's port is the port, as for Vast.
    """
    cfg = _cfg({"203.0.113.4": [["qwen3-8b", 8003, None, 15601]]})
    with caplog.at_level("WARNING", logger="llmao.fleet"):
        fleet = Fleet.from_cfg(cfg, models=load_models(EXAMPLE))
    assert "fleet.hosts.203.0.113.4[0]: the fourth element (public port 15601) is deprecated" in caplog.text
    srv = fleet.servers[0]
    assert srv.public_port == 15601
    assert srv.api_base == "http://203.0.113.4:15601/v1"

    # A map that knows nothing about this host leaves the seed; one that does, replaces it.
    _place(fleet, {})
    assert srv.public_port == 15601
    _place(fleet, {"203.0.113.4": {"8003": 12711}})
    assert srv.public_port == 12711


def test_a_port_follows_the_provider_map():
    cfg = _cfg({"203.0.113.4": [["qwen3-8b", 8003]]})
    fleet = Fleet.from_cfg(cfg, models=load_models(EXAMPLE))
    srv = fleet.servers[0]
    assert srv.public_port == 8003, "no GPU provider configured: a local fleet, public is listen"
    _place(fleet, {"203.0.113.4": {"8003": 12711}})
    assert srv.public_port == 12711


def test_a_rental_serves_the_name_litellm_asks_for():
    """vLLM's default name is the Hugging Face id; LiteLLM asks for ours.

    Three rentals served Qwen/Qwen3-8B while LiteLLM asked for qwen3-8b-bf16:
    /health passed and every request was a 404.
    """
    models = load_models(EXAMPLE)
    hosts = {}
    for i, model in enumerate(m for m in models if VllmRecipe.from_model(m) is not None):
        hosts[f"203.0.113.{101 + i}"] = [[model.model_name, 8001]]
    cfg = _cfg(hosts)
    validate_fleet(cfg, models=models)
    by_name = {m.model_name: m for m in models}
    for host, rows in hosts.items():
        (server,) = config_for_host(host, models=models, cfg=cfg)["servers"]
        # LiteLLM sends litellm_params.model with its provider prefix removed.
        asked = str(by_name[rows[0][0]].litellm_params.model).split("/", 1)[1]
        assert server["served_model_name"] == asked
        assert server["served_model_name"] != server["model"]


def test_the_rental_is_told_the_kv_cache_its_context_needs():
    models = load_models(EXAMPLE)
    cfg = _cfg({"203.0.113.101": [["qwen3-8b", 8001]]})
    validate_fleet(cfg, models=models)
    (server,) = config_for_host("203.0.113.101", models=models, cfg=cfg)["servers"]
    assert server["kv_bytes_per_token"] == 73728
    assert server["max_model_len"] == 40960


def test_a_deployment_is_named_by_its_model_and_its_rental():
    """One spelling for pages and logs: the model, then where. The rental's provider and id
    outlive its address; before a provider places the server, its configured host stands in."""
    cfg = _cfg({"53865410": [["qwen3-8b", 8001]], "203.0.113.101": [["gemma4-26b", 8001]]})
    models = load_models(EXAMPLE)
    validate_fleet(cfg, models=models)
    fleet = Fleet.from_cfg(cfg, models)
    legacy, named = sorted(fleet.servers, key=lambda s: s.host)
    assert named.label == "qwen3-8b on 53865410:8001"
    assert legacy.label == "gemma4-26b on 203.0.113.101:8001"
    rental = _rental("203.0.113.9", id="53865410")
    assert rental.ident == "Vast 53865410"
    fleet.apply_rentals(Listing("Vast", {rental.id: rental}))
    assert named.label == "qwen3-8b on Vast 53865410:8001"
    assert sorted(d.label for d in fleet.deployments) == sorted([named.label, legacy.label])
    bought = Deployment(provider_intent("xAI", "grok-4", "xai/grok-4", "https://api.x.ai/v1"), **THRESHOLDS)
    assert bought.label == "grok-4 at xAI"
