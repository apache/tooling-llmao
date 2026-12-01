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

"""The live fleet: the intended servers and deployments, the runners that observe them, and the joins.

GPU rentals fetch GET /vllm/config (llmao/provisioning.py). A server is named
by the id its provider gives the machine, which is what the rental sends as its
host (legacy and local rentals by their IP), and placed on its Rental by
address (docs/rental-lifecycle.md).

Terminology: **models.yaml** is admin definitions. A **model** is one row
(`model_name`). A **FleetDeployment** is one intended LiteLLM backend: one
vLLM process on one of our rentals (its public api_base, once a listing
places it) or a provider line (its static api_base). The self-hosted ones
are the fleet's **servers**. The LiteLLM **Router** is the whole proxy.
Rental JSON `servers[].model` is still the HF weights id.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import pathlib
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from box import Box

from llmao import fmt
from llmao.intent import (
    LEGACY_SERVERS,
    VLLM_LISTEN_PORTS,
    Approval,
    IntendedDeployment,
    gpu_host_api_key,
    host_intents,
    intended_deployments,
    parse_host_row,
    validate_providers,
    vllm_api_key,
)
from llmao.model_status import (
    AWAITING,
    CONFIGURED,
    FOREIGN,
    HEALTHY,
    LOADING,
    REJECTED,
    REJECTED_PASSES,
    SIGNAL_DOWN,
    SIGNAL_UNKNOWN,
    SIGNAL_UP,
    SKEW_DUPLICATED,
    SKEW_INTENDED_NOT_IN_LITELLM,
    SKEW_PHRASE,
    SKEW_VLLM_DOWN_LITELLM_UP,
    SKEW_VLLM_UP_LITELLM_DOWN,
    STALLED,
    UNHEALTHY,
    model_status,
)
from llmao.models import VllmRecipe, validate_models, warn_deprecated
from llmao.provisioning import ConfigFetch, ProvisioningRecord
from llmao.reconcile import DeploymentKey, norm_base, normalize_peer_ip
from llmao.rental import ProviderRentals, Rental, match_rental
from llmao.runpod_client import fetch_hardware, fetch_pods, rentals_from_pods
from llmao.vast_client import fetch_instances, rentals_from_body
from llmao.vllm_client import VllmProbe, probe

if TYPE_CHECKING:
    from llmao.proxy.deployments import LiteLLMDeployment, LiteLLMDeployments, LiteLLMHealth, LiteLLMHealthReport

_LOGGER = logging.getLogger(__name__)

_FLEET_NUMBERS = (
    "health_interval_s",
    "health_timeout_s",
    "health_grace_s",
    "health_fail_threshold",
    "skew_interval_s",
    "litellm_health_interval_s",
)


def _is_ip_literal(name: str) -> bool:
    """Whether a server's name is itself an address (a legacy or local rental), so it can be dialed as given."""
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


# How often the providers' lists of our machines are read (run_rentals), both
# on one clock. Placing a rental is not urgent: a new pod is still
# provisioning when the next read comes round. A read costs Vast one request
# and RunPod one plus one per running pod, against RunPod's 180 a minute.
RENTALS_INTERVAL_S = 60

# How long the first lifecycle pass waits for the first read of the listings,
# so that at startup a server keyed by a provider's id has its address before
# it is probed, rather than reading as unreached for one health interval.
FIRST_RENTALS_WAIT_S = 30.0

# Two hysteresis counts, one per clock. Each is a constant rather than a config
# key: no p6 change, no eyaml round-trip. Both mirror fleet.health_fail_threshold,
# which exists for the same reason: one failed vLLM probe does not mean a rental
# is down, and one absence does not mean a thing is gone.
#
# Consecutive provider listings that must omit a host before llmao calls it
# unlisted (the listing clock). Not one: a RunPod pod is absent from the pod
# list while it provisions -- measured at over 90 minutes after a recreate --
# and a single absence means "not yet" as often as "gone". The count does not
# have to outlast that gap: unlisted is an attention verdict, a serving rental
# keeps its route whatever the listing says, and a rental that is still coming
# up stays quiet (docs/fleet-reconcile-design.md). Counted on the lifecycle
# pass, against the listings run_rentals last read, so three passes is a few
# health intervals.
UNLISTED_PASSES = 3

# Listing intervals a provider may go unread before its set is stale: the
# staleness rule of the design's guards, the threshold times the source's own
# interval, with the threshold a constant like the two above (production's
# health_fail_threshold is 3). A stale set still places the servers on it, and
# concludes nothing about the hosts it lacks.
STALE_LISTING_PASSES = 3

# Consecutive reads of the LiteLLM deployments (skew_interval_s, 180s) on
# which a deployment no intent claims must persist before Work needed
# shows it (the skew clock). Absence has innocent causes -- a provider lookup
# that failed this pass, a rental mid-recreate, a deployment llmao is about to
# claim -- so the item waits this many passes. It is never deleted unattended:
# something instructed LiteLLM to serve it, and a human decides.
ORPHAN_PASSES = 3

# The servers hook (fleet.servers_hook): a script llmao runs with every
# server's address whenever one changes, so that something outside the
# portal (an uptime monitor) can follow the fleet without polling it or
# knowing a provider. How long one run may take before it is killed, and
# how long after a failed run the same servers are tried again.
HOOK_TIMEOUT_S = 120.0
HOOK_RETRY_S = 600.0

# The checkout: bin/ is beside the package, and a relative script path is
# relative to here, not to whatever the service's working directory is.
_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _set_public_port(srv: FleetDeployment, by_listen: Any, source: str) -> None:
    """Set srv.public_port from a listen port → public port map; said when it changes.

    ``by_listen`` is keyed by the listen port as a string, which is how both
    providers' maps are built. A map that lacks this server's listen port is
    a warning: the listing knows the rental but not this port, so the row or
    the rental is wrong. A listen port llmao does not allow is left alone.
    """
    if srv.listen_port not in VLLM_LISTEN_PORTS:
        return
    public = by_listen.get(str(srv.listen_port))
    if public is None:
        _LOGGER.warning("%s: no public port for %s", source, srv.label)
        return
    public = int(public)
    if srv.public_port != public:
        _LOGGER.info("%s: %s public port %s", source, srv.label, public)
        srv.public_port = public


def _require_listen_port(host: str, port: int) -> None:
    if port in VLLM_LISTEN_PORTS:
        return
    allowed = ", ".join(str(p) for p in VLLM_LISTEN_PORTS)
    raise ValueError(f"{host}: listen port {port} is not one of {allowed}")


def validate_fleet(cfg: Any, *, models: list) -> None:
    """Fail-fast if fleet.hosts or models.yaml cannot be joined. Call at startup, with the loaded models."""
    if "fleet" not in cfg:
        raise ValueError("config.yaml: missing fleet")
    if "hosts" not in cfg.fleet:
        raise ValueError("config.yaml: missing fleet.hosts")
    hosts = cfg.fleet.hosts
    if not hasattr(hosts, "items"):
        raise ValueError("config.yaml: fleet.hosts must be a mapping")
    for key in _FLEET_NUMBERS:
        if key not in cfg.fleet:
            raise ValueError(f"config.yaml: missing fleet.{key}")
        raw = cfg.fleet[key]
        try:
            val = int(raw) if key == "health_fail_threshold" else float(raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"config.yaml: fleet.{key} must be a number") from e
        if val <= 0:
            raise ValueError(f"config.yaml: fleet.{key} must be > 0")
    # The bearer salt is checked here, once; every mint after this trusts it
    # (intent.derive_vllm_api_key). An empty or placeholder salt would HMAC
    # to a public bearer and start vLLM with no auth on a public port.
    salt = cfg.fleet.get("vllm_api_salt")
    if not isinstance(salt, str) or not salt.strip() or salt.strip().startswith("CHANGE_ME"):
        raise ValueError("config.yaml: fleet.vllm_api_salt is missing or CHANGE_ME")
    # The fleet key likewise: provisioning.fetch_refusal compares against it
    # on every config fetch and trusts that it is set.
    key = cfg.fleet.get("key")
    if not isinstance(key, str) or not key.strip() or key.strip().startswith("CHANGE_ME"):
        raise ValueError("config.yaml: fleet.key is missing or CHANGE_ME")
    _validate_servers_hook(cfg.fleet.get("servers_hook"))
    validate_models(models)
    warn_deprecated(models)
    validate_providers(cfg, models)
    known = {str(model.model_name) for model in models}
    by_name = {str(model.model_name): model for model in models}
    for host, rows in hosts.items():
        host = str(host).strip()
        if not host:
            raise ValueError("fleet.hosts has an empty IP key")
        if not isinstance(rows, (list, tuple)):
            raise ValueError(f"fleet.hosts.{host} must be a list of [model, port] rows")
        if len(rows) > len(VLLM_LISTEN_PORTS):
            raise ValueError(f"fleet.hosts.{host}: at most {len(VLLM_LISTEN_PORTS)} servers")
        seen_names: set[str] = set()
        seen_ports: set[int] = set()
        legacy = False
        for i, raw in enumerate(rows):
            model_name, port, label, _ = parse_host_row(raw, host, i)
            _require_listen_port(host, port)
            if model_name not in known:
                raise ValueError(f"fleet.hosts.{host}[{i}]: unknown model {model_name!r}")
            if VllmRecipe.from_model(by_name[model_name]) is None:
                raise ValueError(f"fleet.hosts.{host}[{i}]: {model_name} has no vLLM recipe")
            if label in seen_names:
                raise ValueError(f"fleet.hosts.{host}: duplicate name {label!r}")
            if port in seen_ports:
                raise ValueError(f"fleet.hosts.{host}: duplicate port {port}")
            seen_names.add(label)
            seen_ports.add(port)
            if (normalize_peer_ip(host), port) in LEGACY_SERVERS:
                legacy = True
        if legacy:
            shared = str(getattr(cfg.fleet, "selfhost_api_key", "") or "").strip()
            if not shared or shared.startswith("CHANGE_ME"):
                raise ValueError(f"config.yaml: fleet.selfhost_api_key is required while {host} is a legacy rental")


def hook_script(hook: Any) -> pathlib.Path | None:
    """The script fleet.servers_hook names, as a path under the checkout; None when no hook is configured."""
    if not hook:
        return None
    return _ROOT / str(hook.script).strip()


def _validate_servers_hook(hook: Any) -> None:
    """Fail-fast on a fleet.servers_hook that could not run: the script must exist, the settings must be a mapping.

    Optional, since a local fleet has nothing to tell anyone. The settings
    are whatever the script wants, passed through as given and never read
    here, so only their shape is checked.
    """
    if hook is None:
        return
    if not isinstance(hook, dict) or not str(hook.get("script") or "").strip():
        raise ValueError("config.yaml: fleet.servers_hook must be a mapping with script (and optionally settings)")
    script = hook_script(hook)
    if not script.is_file():
        raise ValueError(f"config.yaml: fleet.servers_hook.script {script} is not a file")
    if "settings" in hook and not isinstance(hook.settings, dict):
        raise ValueError("config.yaml: fleet.servers_hook.settings must be a mapping")


# What a deployment's cost figure means, when it is not simply money owed.
COST_BASIS_CAPACITY = "derived_capacity"

# The LiteLLM access group every deployment on our own rentals is put in. A
# LiteLLM team can be limited to a group in place of a list of models, and
# the group then follows the fleet: a rental added or removed changes what the
# group contains, and nothing that names the group has to be told.
ACCESS_GROUP_SELF_HOSTED = "llmao:self-hosted"


def _stale(read_at: float | None, now: float, interval_s: float, misses: int) -> bool:
    """A signal not refreshed for ``misses`` intervals is stale, as is one never read."""
    if read_at is None:
        return True
    return (now - read_at) > misses * float(interval_s)


def _tristate(up: bool | None, stale: bool) -> str:
    """A signal is a tristate: up, down, or unknown. Unknown is a stale read or none at all, never Down."""
    if stale or up is None:
        return SIGNAL_UNKNOWN
    return SIGNAL_UP if up else SIGNAL_DOWN


def _thresholds(cfg: Any) -> Box:
    """The four knobs the rules read, as values off config.yaml fleet.* (validate_fleet required them)."""
    fleet = cfg.fleet
    return Box(
        health_grace_s=float(fleet.health_grace_s),
        health_fail_threshold=int(fleet.health_fail_threshold),
        health_interval_s=float(fleet.health_interval_s),
        litellm_health_interval_s=float(fleet.litellm_health_interval_s),
    )


class FleetDeployment:
    """One intended LiteLLM deployment, and what has been observed of it.

    Self-hosted: one vLLM process on one of our rentals, built from its
    IntendedDeployment: the recipe it runs, the name and address it is dialed
    at (the public port may be unset until a listing places it), the probe
    history and the state named from it. Provider: one line of config.yaml
    providers, with the provider's own model string. What LiteLLM has and
    thinks of it (the two LiteLLM sources) is read onto it as well; the facts
    are derived from those reads.
    """

    def __init__(
        self,
        intent: IntendedDeployment,
        *,
        health_grace_s: float,
        health_fail_threshold: int,
        health_interval_s: float,
        litellm_health_interval_s: float,
    ):
        # What config.yaml and models.yaml call for (llmao/intent.py): the
        # identity, the recipe and the bearer of one of our rentals, or a
        # provider's base and model string. Everything configured is read
        # off it, through the properties below; everything else here is
        # observed.
        self.intent = intent
        # The four knobs the rules read (config.yaml fleet.*), handed in
        # once, as values: the grace a loading rental gets; the failed
        # probes that turn a healthy one Unhealthy, which is also the missed
        # intervals that make a signal stale; and the two intervals the
        # staleness is measured in. Not facts about the deployment, and
        # never the config object.
        self.health_grace_s = float(health_grace_s)
        self.health_fail_threshold = int(health_fail_threshold)
        self.health_interval_s = float(health_interval_s)
        self.litellm_health_interval_s = float(litellm_health_interval_s)
        # --- One of our rentals: the vLLM process. Unset on a provider's. ---
        # Where it is dialed, or None while unknown. A name that is an IP
        # literal is its own address; any other name has none until the
        # provider's listing places the server on a Rental with an address
        # (apply_rentals). Never the name: a pod id is not dialable.
        host = intent.host
        self.address: str | None = host if host and _is_ip_literal(host) else None
        # The port this server is dialed on: from the listing of the
        # provider that places it (Vast's HostPort, RunPod's live port map),
        # applied on every lifecycle pass. None until a listing names the
        # rental, unless a deprecated fourth host-row element seeds it, or the
        # fleet is local and public is listen (Fleet.from_cfg).
        self.public_port: int | None = intent.public_port
        # Observed from the rental, not configured. None until read: the KV
        # cache size by the sampler from /metrics, the served window (and
        # observed_at) by the fleet from /v1/models once SERVING.
        #
        # kv_cache_tokens is the figure that decides whether max_model_len is
        # safe: a serving length above the measured cache produces HANGS, not
        # errors, which is the sharpest failure mode in the stack. It has only
        # ever been visible by reading a vLLM startup log by hand.
        self.kv_cache_tokens: int | None = None
        # The machine this server runs on, as its provider reports it
        # (llmao/rental.py). None until a provider's set names this host,
        # which for a machine no provider lists is never. Once matched, the
        # same machine's Rental keeps it here through a stop or a restart
        # under a new address.
        self.rental: Rental | None = None
        # True when every provider we rent from has listed its instances and
        # none has this host, for UNLISTED_PASSES passes running: the rental
        # has most likely ended. See Fleet.place_servers.
        self.unlisted = False
        # Consecutive listings that have omitted this host. Reset by any
        # sighting, so a host that flaps never reaches the threshold.
        self.unlisted_passes = 0
        # The last probe of this server (llmao/vllm_client.py), None until
        # the first. What it found is read off it (last_probe_ok, reached,
        # last_error, vllm_probed_at); the roll-up re-runs the lifecycle at
        # the current time from it and the history below.
        self.probe: VllmProbe | None = None
        # History, kept across probes by record_probe. The served window
        # from the last /v1/models answer that carried one, and when; the
        # build from the last /version answer, read on the same asks, or
        # why the last ask for it got none (for the admin: a vLLM that
        # keeps its version to itself is still serving).
        self.observed_max_model_len: int | None = None
        self.observed_at: float | None = None
        self.observed_version: str = ""
        self.version_error: str = ""
        # Named by model_status. Awaiting contact until the rental fetches its
        # config (config_served_at) and the probes run; see lifecycle.
        self.state = AWAITING
        self.config_served_at: float | None = None
        self.last_ok = None
        self.fails = 0
        # The first probe attempt in this process: the grace clock for a server
        # with no loading start that never answers (see lifecycle).
        self.first_probed_at: float | None = None
        # The first probe in this process that vLLM answered (a 503 counts):
        # the other loading start, beside config_served_at.
        self.first_reached_at: float | None = None
        # The last /v1/models verdict on the working key (True: 401), standing
        # until a probe asks again, and how many passes running it has been
        # refused. Rejected and Foreign.
        self.key_rejected: bool | None = None
        self.rejected_passes = 0
        # --- LiteLLM's two sources, read onto every deployment. ---
        # What the last read of the LiteLLM deployments had under this one's
        # key, written by Fleet.update_litellm_deployments. One row is the
        # deployment; more than one is duplicates (model_status.SKEW_DUPLICATED).
        self.litellm: tuple[LiteLLMDeployment, ...] = ()
        # LiteLLM's own /health verdict on it, from the last read that said
        # anything (Fleet.update_litellm_health). None until one does.
        self.litellm_health: LiteLLMHealth | None = None
        self.skew: list[str] = []
        # The last registration (or removal) call to LiteLLM that failed, and
        # when; cleared by the next one that succeeds.
        self.litellm_error = ""
        self.litellm_error_at: float | None = None

    # --- What the intent says. ---

    @property
    def self_hosted(self) -> bool:
        """One of our rentals (an intent with a recipe), as against a provider line."""
        return self.intent.self_hosted

    @property
    def model_name(self) -> str:
        return self.intent.model_name

    @property
    def name(self) -> str:
        return self.intent.name

    @property
    def host(self) -> str | None:
        """The server's name: its fleet.hosts key, what the rental sends as its host, what the bearer
        is minted from. A provider's id for the machine (a Vast instance id, a RunPod pod id), or an
        address for a legacy or local rental; llmao does not care which. None on a provider's."""
        return self.intent.host

    @property
    def listen_port(self) -> int | None:
        return self.intent.listen_port

    @property
    def api_key(self) -> str:
        """The bearer minted with the intent: what the rental runs with, what /v1/models is asked
        with, what LiteLLM registers. Empty on a provider's."""
        return self.intent.api_key

    @property
    def max_model_len(self) -> int | None:
        """The serving length the recipe asks for; what vLLM reports is observed_max_model_len."""
        recipe = self.intent.recipe
        return recipe and recipe.max_model_len

    @property
    def provider(self) -> str | None:
        """A provider deployment's account (config.yaml providers.<name>); None on our rentals."""
        return self.intent.provider

    @property
    def litellm_model(self) -> str | None:
        """The provider's model, as LiteLLM names it; None on our rentals."""
        return self.intent.litellm_model

    # --- What the probes said. ---

    @property
    def last_probe_ok(self) -> bool | None:
        """Whether the last probe's /health gave a 200; None until the first probe."""
        return self.probe and self.probe.ok

    @property
    def reached(self) -> bool | None:
        """Whether the last probe got any answer from vLLM's HTTP server (a 503 counts); None until the first probe."""
        return self.probe and self.probe.reached

    @property
    def last_error(self) -> str | None:
        """Why the last probe was not ok; None when it was, or before the first probe."""
        return self.probe and self.probe.error

    @property
    def vllm_probed_at(self) -> float | None:
        return self.probe and self.probe.at

    @property
    def last_ok_display(self) -> str:
        """Human-readable 'last_ok' timestamp."""
        return fmt.ago_short(self.last_ok)

    @property
    def probe_display(self) -> str:
        """Last probe attempt, including a failure. Empty when never probed."""
        if self.vllm_probed_at is None:
            return ""
        age = fmt.ago_short(self.vllm_probed_at)
        if self.last_probe_ok:
            return f"probed {age}"
        if self.reached is False:
            return f"probed {age}, no connection"
        if self.last_error:
            return f"probed {age}, {self.last_error}"
        return f"probed {age}"

    @property
    def key(self) -> DeploymentKey:
        """The deployment's identity everywhere: the server's listen URL (never the public port), or the
        provider's base, plus our model name. The intent minted it."""
        return self.intent.key

    @property
    def label(self) -> str:
        """How a page or a log line names the deployment: the model, then where.

        Our own: "qwen3-8b on Vast 53865410:8001". The rental's provider and
        id (Rental.ident) are the stable part: an address changes when the
        provider moves the machine, and is gone once the rental ends.
        Before a provider's report places the server, the host it was
        configured under stands in, which for a named rental is already the
        provider's id and for a legacy rental is its address. A provider's:
        "grok-4 at xAI". The key stays the identity for joining records;
        this is what people read, one spelling for Work needed, the
        Deployments rows, the flashes, the action log and the log lines.
        """
        if not self.self_hosted:
            return f"{self.model_name} at {self.provider}"
        where = self.rental.ident if self.rental is not None else self.host
        return f"{self.model_name} on {where}:{self.listen_port}"

    @property
    def root_url(self) -> str | None:
        if self.public_port is None or self.address is None:
            return None
        return f"http://{self.address}:{self.public_port}"

    @property
    def health_url(self) -> str | None:
        if self.root_url is None:
            return None
        return f"{self.root_url}/health"

    @property
    def api_base(self) -> str | None:
        """Where LiteLLM dials it: the server's root plus /v1 (None until placed), or the provider's base."""
        if not self.self_hosted:
            return self.intent.api_base
        root = self.root_url
        return root and f"{root}/v1"

    @property
    def rental_usd_per_hour(self) -> float | None:
        """What this server's whole machine rents for, dollars per hour; None if unknown."""
        return self.rental and self.rental.usd_per_hour

    @property
    def oversized(self) -> bool:
        """Serving length exceeds the measured KV cache.

        This is the hang condition. vLLM accepts a --max-model-len above what
        the cache can hold and then stalls on a request that needs the space,
        rather than refusing at startup -- so it looks like a slow model, not
        a misconfiguration.

        False when either figure is unknown: an unscraped server is not a
        broken one.
        """
        if self.kv_cache_tokens is None:
            return False
        served = self.observed_max_model_len or self.max_model_len
        if served is None:
            return False
        return served > self.kv_cache_tokens

    def record_probe(self, found: VllmProbe) -> None:
        """One probe pass: keep the probe, step the history, name the state.

        ``found.ok`` is a 200 from /health: vLLM says it is up. Not "all is
        well": /health takes no key, so a rental that refuses ours is ok and
        Rejected. The /v1/models verdict and window are history: a probe
        that did not ask leaves the last ones standing. LiteLLM's fact
        (in_litellm, read by the rules) is whatever the last read of the
        LiteLLM deployments put here.
        """
        was = self.state
        now = found.at
        self.probe = found
        if found.ok:
            self.last_ok = now
            self.fails = 0
        else:
            self.fails += 1
        if self.first_probed_at is None:
            self.first_probed_at = now
        if found.reached and self.first_reached_at is None:
            self.first_reached_at = now
        if found.key_rejected is not None:
            if found.key_rejected and not self.key_rejected:
                # Logged on the flip, not on the probe. The lifecycle re-asks
                # /v1/models on every pass BECAUSE the key was refused, so a
                # line down in the probe would repeat every health_interval_s
                # for as long as the state lasts -- and a refused key lasts
                # until someone fixes it. Same reason `seen == ORPHAN_PASSES`
                # gates the skew warning below.
                _LOGGER.warning(
                    "%s refused our vLLM key for %s",
                    fmt.log_safe(self.name),
                    fmt.log_safe(self.model_name),
                )
            self.key_rejected = found.key_rejected
        if found.max_model_len is not None:
            self.observed_max_model_len = found.max_model_len
            self.observed_at = now
        if found.version:
            self.observed_version = found.version
            self.version_error = ""
        elif found.version_error:
            # Asked and not answered: the last build read stands, with the
            # reason this one was not, until an ask answers.
            self.version_error = found.version_error
        if found.ok and self.key_rejected:
            self.rejected_passes += 1
        else:
            self.rejected_passes = 0
        # The probe and the history above are the observation. The name comes from one place.
        self.state = self.lifecycle(now)
        if self.state == HEALTHY and was != HEALTHY:
            _LOGGER.info("fleet server %s healthy", self.label)
        elif self.state in (UNHEALTHY, STALLED) and was not in (UNHEALTHY, STALLED):
            _LOGGER.warning("fleet server %s %s (%s)", self.label, self.state, self.last_error)
        elif self.state == REJECTED and was != REJECTED:
            _LOGGER.warning("fleet server %s up but rejects our key", self.label)
        elif self.state == FOREIGN and was != FOREIGN:
            _LOGGER.warning("fleet server %s foreign: unlisted and rejects our key", self.label)

    @property
    def cost_basis(self) -> str | None:
        """Whether this deployment's cost is a capacity estimate or real money.

        A fact about where the deployment runs, and nothing else. The same
        model can be served from our own rentals or bought from a provider:
        on our rentals the dollars are derived from throughput and are a share
        of capacity already paid for, and from a provider they are a bill.
        None means real money.
        """
        return COST_BASIS_CAPACITY if self.self_hosted else None

    @property
    def access_groups(self) -> set[str]:
        """The LiteLLM access groups this deployment belongs in.

        Like cost_basis, decided by where it runs. A deployment bought from
        a provider is in none, which is what keeps a key limited to the
        self-hosted group from spending money.
        """
        return {ACCESS_GROUP_SELF_HOSTED} if self.self_hosted else set()

    @property
    def in_litellm(self) -> bool:
        """Whether LiteLLM has this deployment, as of the last read."""
        return bool(self.litellm)

    @property
    def litellm_healthy(self) -> bool | None:
        """LiteLLM's last /health verdict on it; None when it has said nothing."""
        return self.litellm_health and self.litellm_health.healthy

    @property
    def litellm_health_at(self) -> float | None:
        return self.litellm_health and self.litellm_health.at

    @property
    def litellm_health_display(self) -> str:
        """Human-readable 'litellm_health_at'; a dash when unknown."""
        if self.litellm_health is None:
            return "—"
        return fmt.ago_short(self.litellm_health.at)

    @property
    def litellm_error_display(self) -> str:
        """Human-readable 'litellm_error_at'; a dash when unknown."""
        if self.litellm_error_at is None:
            return "—"
        return fmt.ago_short(self.litellm_error_at)

    # --- The rules: what the observations above say, read at a clock. ---
    #
    # Each read takes `now` and nothing else: the thresholds came in at
    # construction and the observations are on the deployment. Read at the
    # current time, a Loading deployment that has since outlasted the grace
    # window reads Stalled without waiting for the next probe.

    @property
    def context_window(self) -> int | None:
        """The served window: as vLLM reported it, else as the recipe asks for it. None on a provider's."""
        return self.observed_max_model_len or self.max_model_len

    def vllm_signal(self, now: float | None = None) -> str:
        """vLLM's own word, a tristate: up, down, or unknown (never probed, stale, or not our rental)."""
        if not self.self_hosted:
            return SIGNAL_UNKNOWN
        now = now or time.time()
        stale = _stale(self.vllm_probed_at, now, self.health_interval_s, self.health_fail_threshold)
        return _tristate(self.last_probe_ok, stale)

    def litellm_signal(self, now: float | None = None) -> str:
        """LiteLLM's /health verdict, a tristate: up, down, or unknown (never said, or stale)."""
        now = now or time.time()
        stale = _stale(self.litellm_health_at, now, self.litellm_health_interval_s, self.health_fail_threshold)
        return _tristate(self.litellm_healthy, stale)

    def counted(self, now: float | None = None) -> bool:
        """Whether the roll-up counts this deployment: Healthy, Unhealthy or Rejected, on a fresh signal.

        The signal that decides "is this replica really up" is vLLM for a
        rental and LiteLLM for a commercial endpoint. A stale one drops out
        of the roll-up instead of reading as down.
        """
        now = now or time.time()
        driving = self.vllm_signal(now) if self.self_hosted else self.litellm_signal(now)
        return self.lifecycle(now) in (HEALTHY, UNHEALTHY, REJECTED) and driving != SIGNAL_UNKNOWN

    def badges(self, now: float | None = None) -> tuple[str, ...]:
        """The skew badges the observations earn now (SKEW_*). ``skew`` is what the last pass stored."""
        now = now or time.time()
        lifecycle = self.lifecycle(now)
        vllm_signal = self.vllm_signal(now)
        litellm_signal = self.litellm_signal(now)
        out: list[str] = []
        if not self.in_litellm and lifecycle in (HEALTHY, CONFIGURED):
            out.append(SKEW_INTENDED_NOT_IN_LITELLM)
        if vllm_signal == SIGNAL_UP and litellm_signal == SIGNAL_DOWN:
            out.append(SKEW_VLLM_UP_LITELLM_DOWN)
        if vllm_signal == SIGNAL_DOWN and litellm_signal == SIGNAL_UP:
            out.append(SKEW_VLLM_DOWN_LITELLM_UP)
        if len(self.litellm) > 1:
            out.append(SKEW_DUPLICATED)
        return tuple(out)

    def lifecycle(self, now: float | None = None) -> str:
        """Name the state the stored observations describe, read at `now`. A commercial one reads no clock."""
        if not self.self_hosted:
            return self._commercial_lifecycle()
        return self._self_hosted_lifecycle(now or time.time())

    @property
    def loading_start(self) -> float | None:
        """When the loading window began, or None when it has not.

        The config fetch or the first probe that reached vLLM, whichever is
        earlier. Either alone is a start: a rental that fetched its config is
        loading before vLLM listens, and a rental answering 503 is loading
        whether or not this process served its config.
        """
        starts = [t for t in (self.config_served_at, self.first_reached_at) if t is not None]
        if not starts:
            return None
        return min(starts)

    def _self_hosted_lifecycle(self, now: float) -> str:
        """Name the vLLM observation.

        A passing probe: Healthy, always -- including the first probe after a
        control-plane restart -- unless /v1/models refused the working key:
        Rejected, and Foreign once the refusal has run ``REJECTED_PASSES``
        passes at a host no listing names. Loading not started (no config
        fetch and no probe has reached vLLM, see ``loading_start``): Unhealthy
        if it is in LiteLLM and the probe failed (it was serving before a
        restart, now down); Stalled if nothing has answered at all for
        ``health_grace_s`` after the first probe attempt (a rental that died,
        with no deployment left to say so); otherwise Awaiting contact.
        Loading started but not yet up: Loading while inside the grace of
        the start, Stalled past it. After it has been Healthy,
        ``health_fail_threshold`` failures: Unhealthy; fewer keep Healthy
        (hold-over-the-threshold).

        The not-reached clock runs from the first attempt, not from unlisted's
        listing count: a new RunPod rental is unlisted within minutes but
        fetches its config only after its image pull, and must not read
        Stalled five minutes after the admin created it. A probe that reaches
        (a 503) is not on this clock: it is a loading start, and the grace
        runs from it.
        """
        probe_ok = self.last_probe_ok
        if probe_ok is True:
            if self.key_rejected is True:
                if self.unlisted and self.rejected_passes >= REJECTED_PASSES:
                    return FOREIGN
                return REJECTED
            return HEALTHY
        start = self.loading_start
        if start is None:
            if self.in_litellm and probe_ok is False:
                return UNHEALTHY
            not_reached = probe_ok is False and self.reached is False
            if not_reached and self.first_probed_at is not None and (now - self.first_probed_at) >= self.health_grace_s:
                return STALLED
            return AWAITING
        if self.last_ok is not None:
            return UNHEALTHY if self.fails >= self.health_fail_threshold else HEALTHY
        if probe_ok is None:
            return LOADING
        return LOADING if (now - start) < self.health_grace_s else STALLED

    def _commercial_lifecycle(self) -> str:
        if self.litellm_healthy is True:
            return HEALTHY
        if self.litellm_healthy is False:
            return UNHEALTHY
        return CONFIGURED


@dataclass(frozen=True)
class Orphan:
    """A LiteLLM deployment whose key no intent has: skew under the key it carries.

    Something instructed LiteLLM to serve it, so it is shown, never deleted
    unattended. Its stamp says who: llmao's own add whose intent has gone
    since (an approval lost in a restart, a ``fleet.hosts`` row removed), or,
    unstamped, a hand add in LiteLLM's UI. Remove from LiteLLM on /admin or
    /models deletes it. ``passes`` is how many reads running it has been one; Work needed
    shows it from ORPHAN_PASSES on, so a transient read is not an item.
    Fleet.update_litellm_deployments builds these.
    """

    deployment: LiteLLMDeployment
    passes: int


@dataclass(frozen=True)
class Discovered:
    """A rental nobody intends: a listed machine with no fleet.hosts row, no approval, no server.

    The account's inventory is not the fleet (another department may rent
    on the same account), so it is never added on sight. It is an attention
    item with what a probe found on it, and Approve. Recomputed every pass
    from the listings; gone when no listing names it.
    """

    rental: Rental
    # What each vLLM listen port the rental publishes answered, by listen
    # port; empty when it is not running, has no address, or publishes
    # none. Fleet.finding renders it as one line.
    probes: dict[int, VllmProbe]
    at: float

    @property
    def name(self) -> str:
        """What the rental sends as its host, and so what an approval is keyed by."""
        return self.rental.name


@dataclass(frozen=True)
class Unintended:
    """A machine nobody intends, by the name its rental sends, joined from two sources.

    ``rental`` is what its provider reports about it (None when no provider
    reports a machine of that name), with ``finding`` the line its probes
    render to; ``fetch`` is its config fetches with the fleet key (None when
    it has not asked). A machine seen from both sides is one record, with
    one Approve. Fleet.unintended builds these; nothing stores them.
    """

    name: str
    rental: Rental | None
    finding: str
    fetch: ConfigFetch | None


def discovery_finding(rental: Rental, probes: dict[int, VllmProbe], name_of) -> str:
    """One line on a rental nobody intends: the provider's status when not running, else what its vLLM ports answered.

    ``name_of`` turns the weights a port serves into a models.yaml name,
    or "" when none runs them.
    """
    if rental.status and not rental.running:
        return rental.status
    if not rental.host:
        return "no address yet"
    if not probes:
        return "no vLLM port published"
    if not any(found.reached for found in probes.values()):
        return "nothing listening"
    parts = []
    for listen, found in sorted(probes.items()):
        if not found.reached:
            what = found.error
        elif not found.ok:
            what = f"vLLM answering, not serving ({found.error})"
        elif found.key_rejected:
            what = "refuses our key"
        elif found.served_status != 200:
            what = f"up, /v1/models answered {found.served_status or 'nothing usable'}"
        else:
            what = f"serving {name_of(found.hf_id) or found.hf_id or 'an unnamed model'} with our key"
        parts.append(f"{listen}: {what}")
    return "; ".join(parts)


def fetch_detail(fetch: ConfigFetch) -> str:
    """Work needed's line for a stranger's config fetches: 'seen 5s · 3 requests'."""
    return f"seen {fmt.ago_short(fetch.last_at)} · {fetch.count} requests"


class Fleet:
    """Live fleet: vLLM servers, intended deployments, lifecycle probes."""

    def __init__(
        self,
        cfg: Any,
        deployments: list[FleetDeployment],
        models: dict[str, Any] | None = None,
        after_probe=None,
        provisioning: ProvisioningRecord | None = None,
    ):
        self.cfg = cfg
        # Every intended deployment: our rentals' vLLM processes and the
        # provider lines. The self-hosted ones are also `servers`.
        self.deployments = deployments
        # model_name → models.yaml row. POST /model/new copies litellm_params
        # from here; LiteLLM /model/info encrypts them on the way back.
        self.models = models or {}
        # Awaitable after each vLLM probe tick (DeploymentManager.sync_selfhost).
        # Wired from create_app so this module does not import the LiteLLM client.
        self.after_probe = after_probe
        # Set when the first lifecycle pass is over: public ports looked up,
        # every server probed, registrations synced. Whatever compares the
        # fleet with LiteLLM waits for it; before then no Vast server has an
        # address, and a comparison reads every one of them as missing.
        self.ready = asyncio.Event()
        # Every name that fetched its config (llmao/provisioning.py). The
        # config route writes it; main.py builds the one record and hands it
        # to both. Each probe pass reads it (update_config_fetches), and
        # unintended() shows the names nothing intends.
        self.provisioning = provisioning or ProvisioningRecord()
        # What an admin told an unknown rental to load (intent.Approval), keyed by
        # normalized host. Process memory only; config.yaml is not written.
        self.approvals: dict[str, Approval] = {}
        # The last read of the LiteLLM deployments (llmao/proxy/deployments.py),
        # None until one; and the deployments in it no intent claims, with
        # their pass counts. Both set by update_litellm_deployments.
        self.litellm: LiteLLMDeployments | None = None
        self.orphans: list[Orphan] = []
        # What each provider we rent from last reported (llmao/rental.py).
        # None until read, by run_rentals, the one place the providers are
        # asked; the lifecycle applies the latest sets it finds here.
        self.vast_rentals: ProviderRentals | None = None
        self.runpod_rentals: ProviderRentals | None = None
        # Set once run_rentals has made its first read, answered or not. The
        # first lifecycle pass waits for it (FIRST_RENTALS_WAIT_S at most).
        self.rentals_read = asyncio.Event()
        # Why the last read of a provider failed, by provider name, while it
        # keeps failing; cleared by a read that answers. With the set's age
        # it is what /admin shows for a listing that has gone stale.
        self.listing_errors: dict[str, str] = {}
        # Rentals nobody intends, by the name the rental sends (discover_rentals, every pass).
        self.discovered: dict[str, Discovered] = {}
        # The servers hook (run_servers_hook): what the last run that
        # succeeded was given, the run in progress if any, and, after a run
        # that failed, what it was given and when the same may be tried again.
        self.hook_sent: list[Box] | None = None
        self.hook_task: asyncio.Task | None = None
        self.hook_failed: list[Box] | None = None
        self.hook_retry_at = 0.0
        # How a run happens; a test hands in a recorder instead.
        self.hook_runner = run_hook

    @property
    def servers(self) -> list[FleetDeployment]:
        """The self-hosted deployments: one per vLLM process on our rentals, the ones that are placed and probed."""
        return [dep for dep in self.deployments if dep.self_hosted]

    @classmethod
    def from_cfg(cls, cfg: Any, models: list, *, provisioning: ProvisioningRecord | None = None) -> Fleet:
        """The fleet config intends: one deployment per intended vLLM process and one per provider line.
        ``models`` is the list loaded at startup; the fleet keeps it, and nothing reads models.yaml
        again. Requires validate_fleet() already ran on cfg."""
        by_name = {model.model_name: model for model in models}
        local = not gpu_host_api_key(cfg, "vast")
        knobs = _thresholds(cfg)
        deployments: list[FleetDeployment] = []
        for intended in intended_deployments(cfg, models):
            dep = FleetDeployment(intended, **knobs)
            if intended.self_hosted and intended.public_port is not None:
                # Deprecated: the listing supplies the public port now.
                # The value seeds it (the deployment took it from the intent)
                # until the rental is placed; it is not refused, so a stale
                # row never stops llmao.
                index = sum(1 for d in deployments if d.self_hosted and d.host == dep.host)
                _LOGGER.warning(
                    "fleet.hosts.%s[%s]: the fourth element (public port %s) is deprecated; "
                    "the provider listing supplies it. Drop it from the row.",
                    dep.host,
                    index,
                    intended.public_port,
                )
            elif intended.self_hosted and local:
                dep.public_port = dep.listen_port
            deployments.append(dep)
        return cls(cfg, deployments, models=by_name, provisioning=provisioning)

    def update_config_fetches(self) -> None:
        """Each pass reads the ConfigFetch source: the last fetch by a server's name is its loading start.

        ``config_served_at`` on the server is the lifecycle fact the fetch
        sets, moving it from awaiting contact into the Loading window; the
        probe that follows re-derives the state from it. Copied, not
        referenced: the record may drop the fetch under its cap, the start
        once seen stands.
        """
        for srv in self.servers:
            at = self.provisioning.fetched_at(srv.host)
            if at is not None:
                srv.config_served_at = at

    def update_litellm_deployments(self, snapshot: LiteLLMDeployments) -> None:
        """One read of the LiteLLM deployments, joined to the intended ones; the rest are orphans.

        The one place the LiteLLM deployments are written onto the fleet.
        Each intended deployment gets the rows under its key. A row whose
        key no intent has, the unstamped included, is an orphan, counted
        across reads: one absent from a read drops out, so a flapping one
        never reaches ORPHAN_PASSES, and one that reaches it is logged once,
        with who added it.
        """
        self.litellm = snapshot
        intended = set()
        for dep in self.deployments:
            dep.litellm = snapshot.under(dep.key)
            intended.add(dep.key)
        before = {(o.deployment.api_base, o.deployment.model_name): o.passes for o in self.orphans}
        orphans = []
        for row in snapshot.rows:
            if row.key in intended:
                continue
            seen = before.get((row.api_base, row.model_name), 0) + 1
            orphans.append(Orphan(row, seen))
            if seen == ORPHAN_PASSES:
                _LOGGER.warning(
                    "skew: in LiteLLM, not in config %s %s (%s)",
                    row.display,
                    # The only value on this line that is not ours: it comes
                    # back from LiteLLM's /model/info with no character
                    # filtering on the way in. row.display is host:port off
                    # urlparse and cannot carry a newline.
                    fmt.log_safe(row.model_name),
                    "llmao added it" if row.key else "not added by llmao",
                )
        self.orphans = orphans

    def deployment(self, key: DeploymentKey) -> FleetDeployment:
        """The intended deployment under this key: what the executor is handed to act on."""
        dep = next((d for d in self.deployments if d.key == key), None)
        if dep is None:
            raise KeyError(key)
        return dep

    def update_litellm_health(self, report: LiteLLMHealthReport) -> None:
        """One read of LiteLLM's own /health, onto each deployment it spoke of.

        A deployment with no address this pass has nothing to match the
        answer to, and keeps its last verdict rather than being wiped for the
        four hours until the next check.
        """
        for dep in self.deployments:
            if not dep.api_base:
                continue
            base = norm_base(dep.api_base)
            dep.litellm_health = report.verdict(base, dep.provider and dep.litellm_model)

    def refresh_skew(self, now: float | None = None) -> None:
        """Replace each deployment's stored badges with the ones it earns now; a new one is logged."""
        stamp = now or time.time()
        for dep in self.deployments:
            badges = dep.badges(stamp)
            fresh = [badge for badge in badges if badge not in dep.skew]
            dep.skew = list(badges)
            for badge in fresh:
                _LOGGER.warning("skew: %s %s", dep.label, SKEW_PHRASE[badge])

    def _materialize_approved(self, host: str) -> None:
        """Servers and deployments for an approved IP that config.yaml does not list.

        One server per approved model, on VLLM_LISTEN_PORTS in order. A port this
        host already has is left alone, so a later approval can add the next one.
        """
        host = normalize_peer_ip(host)
        approval = self.approvals.get(host)
        if not approval:
            return
        members = {normalize_peer_ip(str(ip)) for ip in self.cfg.fleet.hosts}
        if host in members:
            return
        have = {s.listen_port for s in self.servers if s.host == host}
        for intended in host_intents(self.cfg, self.models, host, approved=list(approval.models)):
            if intended.listen_port not in have:
                self._add_server(intended)

    def _add_server(self, intended: IntendedDeployment) -> FleetDeployment:
        dep = FleetDeployment(intended, **_thresholds(self.cfg))
        self.deployments.append(dep)
        return dep

    def approval_display(self, host: str) -> str:
        """'Approved · 15h ago' beside the rows of an approved host; "" for a fleet.hosts member."""
        approval = self.approvals.get(normalize_peer_ip(host))
        return (approval and f"Approved · {fmt.ago_short(approval.at)} ago") or ""

    def config_fetch_display(self, host: str) -> str:
        """Human-readable age of the last config fetch for a host, "—" if never."""
        at = self.provisioning.fetched_at(host)
        if at is None:
            return "—"
        return fmt.ago_short(at)

    def approve_models(self, host: str, names: list[str], *, now: float | None = None) -> Approval:
        """An admin names the models an unknown rental loads: the host is intended from here on.

        It leaves Work needed and gets its servers at once (Awaiting, one per
        model on VLLM_LISTEN_PORTS in order), so it reads with the other
        deployments; its next config fetch is served. Replaces any
        previous approval. Raises, changing nothing, when the host is already
        in fleet.hosts, the selection is empty, or a name is unknown or not
        self-hosted. Lost on restart.
        """
        host = normalize_peer_ip(host)
        members = {normalize_peer_ip(str(ip)) for ip in self.cfg.fleet.hosts}
        if host in members:
            raise ValueError(f"{host} is already in fleet.hosts")
        chosen = [str(n).strip() for n in names if str(n).strip()]
        if not chosen:
            raise ValueError("Select at least one model")
        if len(chosen) > len(VLLM_LISTEN_PORTS):
            raise ValueError(f"{host}: at most {len(VLLM_LISTEN_PORTS)} servers")
        for name in chosen:
            model = self.models.get(name)
            if model is None:
                raise ValueError(f"Unknown model: {name}")
            if VllmRecipe.from_model(model) is None:
                raise ValueError(f"{name} has no vLLM recipe, so a rental cannot load it")
        approval = self.approvals[host] = Approval(host, tuple(chosen), now or time.time())
        self._materialize_approved(host)
        return approval

    def intended_names(self) -> set[str]:
        """Every name intent covers: the fleet.hosts keys, the approvals, and the hosts of the servers."""
        names = {normalize_peer_ip(str(key)) for key in self.cfg.fleet.hosts} | set(self.approvals)
        return names | {s.host for s in self.servers}

    def unintended(self) -> list[Unintended]:
        """Every machine nobody intends, one record per name: discovered rentals and stranger fetches, joined.

        A stranger is a ConfigFetch whose name nothing intends; the record
        keeps every fetch and the split is made here. A name both sources
        know is one record. The ones that asked for their config come
        first, latest ask first; then the rest by name.
        """
        names = self.intended_names()
        strangers = {name: fetch for name, fetch in self.provisioning.fetches.items() if name not in names}
        out = []
        for name in set(self.discovered) | set(strangers):
            found = self.discovered.get(name)
            out.append(
                Unintended(name, found and found.rental, (found and self.finding(found)) or "", strangers.get(name))
            )
        return sorted(out, key=lambda u: (u.fetch is None, -((u.fetch and u.fetch.last_at) or 0.0), u.name))

    def model_rollup(self, model_name: str, *, now: float | None = None):
        """Available / Degraded / Unavailable, and privacy. validate_fleet already required the intervals.

        An orphan serving the name, once Work needed shows it (ORPHAN_PASSES),
        poisons its privacy to MIXED: requests go somewhere nothing intends.
        """
        stamp = now or time.time()
        deployments = [dep for dep in self.deployments if dep.model_name == model_name]
        orphaned = any(o.deployment.model_name == model_name and o.passes >= ORPHAN_PASSES for o in self.orphans)
        return model_status(model_name, deployments, orphaned=orphaned, now=stamp)

    def cost_basis(self, model_name: str) -> str | None:
        """How to read a cost recorded against this model name.

        Usage is recorded per model name, not per deployment, so this is as
        fine as it can be told apart. A capacity estimate only when every
        deployment of the name is one: where a name is served both ways,
        some of its dollars are real, and calling the lot an estimate would
        hide a bill. A name with no deployment is likewise treated as money.
        """
        bases = {d.cost_basis for d in self.deployments if d.model_name == model_name}
        return COST_BASIS_CAPACITY if bases == {COST_BASIS_CAPACITY} else None

    def model_in_litellm(self, model_name: str) -> bool:
        """True if any vLLM for this model_name has a LiteLLM deployment (skew)."""
        return any(d.model_name == model_name and d.in_litellm for d in self.deployments)

    async def probe_all(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        now: float | None = None,
    ) -> None:
        timeout = float(self.cfg.fleet.health_timeout_s)
        stamp = now or time.time()
        own = client is None
        if own:
            client = httpx.AsyncClient(timeout=httpx.Timeout(timeout))
        self.update_config_fetches()
        try:
            for srv in self.servers:
                root = srv.root_url
                if root is None:
                    # No public port: nothing to probe. Leave the state alone.
                    # An unlisted host has no port because it has no instance,
                    # which place_servers has already said once; its probe is
                    # the attempt that reached nothing (VllmProbe.no_address).
                    if srv.unlisted:
                        nothing = VllmProbe.no_address(stamp)
                        srv.record_probe(nothing)
                        continue
                    _LOGGER.warning(
                        "fleet: no health url for %s@%s listen %s",
                        srv.name,
                        srv.host,
                        srv.listen_port,
                    )
                    continue
                # /v1/models with the working key, when /health passes: the
                # served window on the edge into Healthy, and again if an
                # earlier read came back empty (it is fixed at engine init,
                # so every probe would be waste); and on every pass while the
                # key was refused, so Rejected ends the pass the key is
                # fixed, or while no listing names the host, so a reassigned
                # address is caught. The KV cache size comes from the sampler.
                ask = srv.state != HEALTHY or srv.observed_max_model_len is None or srv.key_rejected or srv.unlisted
                found = await probe(client, root, srv.api_key, ask_models=bool(ask), now=stamp)
                srv.record_probe(found)
        finally:
            if own:
                await client.aclose()

    async def read_vast_rentals(self, client: httpx.AsyncClient) -> None:
        """Read what Vast reports about our instances into vast_rentals. Nothing when Vast is not configured."""
        key = gpu_host_api_key(self.cfg, "vast")
        if not key:
            return
        self.vast_rentals = ProviderRentals("Vast", rentals_from_body(await fetch_instances(key, client=client)))

    async def read_runpod_rentals(self, client: httpx.AsyncClient) -> None:
        """Read what RunPod reports about our pods into runpod_rentals. Nothing when RunPod is not configured."""
        key = gpu_host_api_key(self.cfg, "runpod")
        if not key:
            return
        pods = await fetch_pods(key, client=client)
        hardware = await fetch_hardware(key, pods, client=client)
        self.runpod_rentals = ProviderRentals("RunPod", rentals_from_pods(pods, hardware=hardware))

    async def read_rentals(self, client: httpx.AsyncClient) -> None:
        """One read of every provider we rent from, each on its own: an outage at one leaves the other read.

        A provider that does not answer keeps its last set, which the
        outage only makes older, and is logged. Raises nothing.
        """
        for provider, read in (("Vast", self.read_vast_rentals), ("RunPod", self.read_runpod_rentals)):
            try:
                await read(client)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Logged on the first failure of a run of them, not on each:
                # an outage lasts, and /admin carries the error meanwhile.
                if provider not in self.listing_errors:
                    _LOGGER.warning("the %s rentals could not be read: %s", provider, fmt.log_safe(e))
                self.listing_errors[provider] = f"{type(e).__name__}: {fmt.log_safe(e)}"
            else:
                if self.listing_errors.pop(provider, None):
                    _LOGGER.info("the %s rentals are read again", provider)

    def listings(self, *, now: float | None = None) -> list[Box]:
        """Each provider we rent from, with how long since its listing was last read, and whether that is stale.

        ``Box(provider, ago, stale, error)``: ``ago`` reads "32s ago",
        "26h ago" or "never"; ``stale`` when no read has answered
        within STALE_LISTING_PASSES listing intervals, the one staleness
        rule (docs/fleet-reconcile-design.md, guards), which a read that
        keeps failing reaches in a few minutes; ``error`` is why the last
        read failed, "" while reads answer. A stale set is still applied to
        the servers on it, since the machines have not moved, but it
        concludes nothing about hosts it lacks (place_servers), and /admin
        says so.
        """
        stamp = now or time.time()
        limit = STALE_LISTING_PASSES * RENTALS_INTERVAL_S
        out = []
        for provider, rentals in (("Vast", self.vast_rentals), ("RunPod", self.runpod_rentals)):
            if not gpu_host_api_key(self.cfg, provider.lower()):
                continue
            read_at = rentals and rentals.fetched_at
            out.append(
                Box(
                    provider=provider,
                    ago=f"{fmt.ago_short(read_at, now=stamp)} ago" if read_at else "never",
                    stale=read_at is None or stamp - read_at > limit,
                    error=self.listing_errors.get(provider, ""),
                )
            )
        return out

    async def run_rentals(self) -> None:
        """Runner: keep vast_rentals and runpod_rentals current, reading both providers every RENTALS_INTERVAL_S.

        This is the only place llmao asks a provider about our machines.
        The lifecycle never asks; on each pass it places servers from
        whatever sets are here (place_servers), so a provider's clock and
        the probe clock are independent. The interval is enough: a new
        machine is still provisioning when the next read places it, and a
        machine never moves. With no provider key configured (a local
        fleet) there is nothing to read, and the runner returns at once.
        """
        if not (gpu_host_api_key(self.cfg, "vast") or gpu_host_api_key(self.cfg, "runpod")):
            self.rentals_read.set()
            return
        while True:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                    await self.read_rentals(client)
            finally:
                self.rentals_read.set()
            await asyncio.sleep(RENTALS_INTERVAL_S)

    def place_servers(self) -> None:
        """Put each server on its Rental from the latest provider sets, and decide which are unlisted.

        Unlisted means every provider we rent from has answered with its
        list and none has this host for UNLISTED_PASSES passes running. With
        a list missing or stale (an outage, or a provider not read yet)
        nothing is concluded, and the last verdict stands. Logged when the
        verdict changes, not on every pass.

        A single absence is not a conclusion, learned from one incident: a
        RunPod pod is missing from the pod list while it provisions, over 90
        minutes in the case measured. Before unlisted drove deletion that was
        cosmetic. Then it deleted the route of a rental that was up and serving,
        which the next pass re-added -- the add fires on healthy-and-absent,
        the delete on unlisted -- so the two alternated for as long as the
        listing gap lasted. Observed on qwen3.8-27b at 47 seconds a cycle, 33
        times in an hour, unroutable through the gateway for half of each
        cycle while /fleet showed it serving and a direct completion against
        the rental passed.

        A host no list has ever named is unlisted like any other once the
        passes run. A provider with no key configured is not one we rent
        from, so a host rented there would be called unlisted for ever; the
        cost is a sentence in Work needed, never a deletion, since
        the delete fires on unlisted-and-not-Healthy and a rental that is
        Unhealthy, Stalled, Rejected or Foreign is deleted by the probe gate
        anyway. Guarding against it cost a restart hole: a rental that ended
        while llmao was down was, after the restart, a host no listing had
        ever named, and the sentence never showed.
        """
        placed = self.apply_rentals(self.runpod_rentals, self.vast_rentals)
        # Every provider we rent from has a fresh set: only then does a host
        # none of them names count as absent. A set that is unread or stale
        # (listings) says nothing, so an outage at a provider leaves the
        # verdicts standing rather than calling its hosts unlisted. Neither
        # provider configured (a local fleet): nothing is unlisted.
        listings = self.listings()
        complete = bool(listings) and not any(listing.stale for listing in listings)
        if not complete:
            return
        for srv in self.servers:
            listed = srv in placed
            srv.unlisted_passes = 0 if listed else srv.unlisted_passes + 1
            unlisted = srv.unlisted_passes >= UNLISTED_PASSES
            if unlisted != srv.unlisted:
                if unlisted:
                    _LOGGER.warning("fleet: no provider lists %s; the rental may have ended", srv.host)
                else:
                    _LOGGER.info("fleet: %s is listed again", srv.host)
            srv.unlisted = unlisted
            if unlisted:
                # Its old machine, and that machine's price, no longer apply.
                srv.rental = None

    def apply_rentals(self, *sets: ProviderRentals | None) -> list[FleetDeployment]:
        """Put each server on its Rental from the providers' sets; the servers some provider names.

        The matching rule is rental.match_rental: by address, else the same
        machine as last time. A server that matches is placed even when its
        Rental is stopped or initializing and names no address; only a
        server no provider names at all is unplaced this pass.
        """
        placed = []
        for srv in self.servers:
            rental = match_rental(srv.host, srv.rental, *sets)
            if rental is None:
                continue
            placed.append(srv)
            # The provider's report is where the address and the public port
            # come from. A Rental with no address or no map (a stopped pod)
            # says nothing; the last values stand until the report has them
            # again.
            if rental.host:
                srv.address = rental.host
            if rental.ports:
                _set_public_port(srv, rental.ports, rental.provider.lower())
            if srv.rental != rental:
                _LOGGER.info(
                    "rental: %s is %s %s (%s), %s at %s, $%s/hr",
                    srv.host,
                    rental.provider,
                    rental.id,
                    rental.label,
                    rental.status or "status unknown",
                    rental.host or "no address",
                    rental.usd_per_hour,
                )
                srv.rental = rental
        return placed

    # --- the servers hook ------------------------------------------------

    def servers_payload(self) -> list[Box]:
        """Each server as the hook sees it: the model, the name, the listen port, and where it is dialed.

        ``health_url`` is None until a listing places the server, and stays
        the last known value while its rental is listed without an address
        (apply_rentals). ``provider`` is the rental's, None while unplaced.
        """
        return [
            Box(
                model=srv.model_name,
                host=srv.host,
                listen_port=srv.listen_port,
                provider=srv.rental and srv.rental.provider,
                health_url=srv.health_url,
            )
            for srv in self.servers
        ]

    def run_servers_hook(self, *, now: float | None = None) -> None:
        """Start the hook when the servers differ from what its last run was given. Every lifecycle pass, after placing.

        One run at a time: a change during a run is caught on the next
        pass, since the comparison is against what was sent, not against
        the pass before. A run that fails is tried again with the same
        servers after HOOK_RETRY_S, and at once with different ones; a
        monitor that is down for an hour costs a warning every ten minutes,
        not every pass.
        """
        hook = self.cfg.fleet.get("servers_hook")
        if not hook:
            return
        if self.hook_task is not None and not self.hook_task.done():
            return
        stamp = now or time.time()
        payload = self.servers_payload()
        if payload == self.hook_sent:
            return
        if payload == self.hook_failed and stamp < self.hook_retry_at:
            return
        self.hook_task = asyncio.create_task(self._servers_hook(hook, payload, stamp))

    async def _servers_hook(self, hook: Any, payload: list[Box], stamp: float) -> None:
        """One run of the hook with these servers; records how it went for run_servers_hook."""
        script = hook_script(hook)
        document = Box(settings=hook.get("settings") or {}, servers=payload)
        try:
            code, output = await self.hook_runner(script, document)
        except OSError as e:
            # The interpreter or the script could not be started: a failed
            # run like any other, retried on the same clock.
            code, output = -1, str(e)
        last = output.strip().splitlines()[-1:] or ["no output"]
        if code == 0:
            self.hook_sent = payload
            self.hook_failed = None
            _LOGGER.info("fleet: %s ran for %d servers: %s", script.name, len(payload), fmt.log_safe(last[0]))
            return
        self.hook_failed = payload
        self.hook_retry_at = stamp + HOOK_RETRY_S
        _LOGGER.warning(
            "fleet: %s exited %s for %d servers: %s", script.name, code, len(payload), fmt.log_safe(last[0])
        )

    async def discover_rentals(self, client: httpx.AsyncClient, *, now: float | None = None) -> None:
        """Rentals nobody intends, with what a probe finds on each: Fleet.discovered, rebuilt every pass.

        A listed machine that no server sits on and whose name (what its rental
        sends as its host) and address are neither in fleet.hosts nor
        approved. Adoption requires an admin's approval, so nothing here
        adds a server: the /models strip shows the finding with Approve,
        keyed by the name. A rental with no name yet (a Vast instance
        without an address) has nothing to approve and is not listed.
        """
        stamp = now or time.time()
        names = self.intended_names()
        on = {(s.rental.provider, s.rental.id) for s in self.servers if s.rental is not None}
        found: dict[str, Discovered] = {}
        for rentals in (self.vast_rentals, self.runpod_rentals):
            for rental in rentals or ():
                # The name is the provider client's word, not a peer address:
                # it is compared as given. Only an address is normalized.
                name = rental.name
                address = normalize_peer_ip(rental.host)
                if not name or name in names or (address and address in names) or (rental.provider, rental.id) in on:
                    continue
                found[name] = Discovered(rental, await self._discovery_probes(client, rental, address, stamp), stamp)
        if set(found) != set(self.discovered):
            _LOGGER.info("fleet: rentals nobody intends: %s", sorted(found) or "none")
        self.discovered = found

    async def _discovery_probes(
        self, client: httpx.AsyncClient, rental: Rental, host: str, now: float
    ) -> dict[int, VllmProbe]:
        """Probe each vLLM listen port a running rental publishes, by listen port; empty when nothing can be dialed."""
        if not host or (rental.status and not rental.running):
            return {}
        out = {}
        for listen, public in rental.ports.items():
            if int(listen) not in VLLM_LISTEN_PORTS:
                continue
            # The bearer is minted from the name the rental sends, not from where it is dialed.
            key = vllm_api_key(self.cfg, rental.name, int(listen))
            out[int(listen)] = await probe(client, f"http://{host}:{int(public)}", key, ask_models=True, now=now)
        return out

    def finding(self, found: Discovered) -> str:
        """The strip's line for a rental nobody intends, its probes rendered with the models this fleet knows."""
        return discovery_finding(found.rental, found.probes, self._model_name_for)

    def _model_name_for(self, hf_id: str) -> str:
        """The models.yaml name whose recipe runs these weights, or ""."""
        for model in self.models.values():
            recipe = VllmRecipe.from_model(model)
            if recipe is not None and recipe.hf_model == hf_id:
                return str(model.model_name)
        return ""

    async def run_lifecycle(self) -> None:
        interval = float(self.cfg.fleet.health_interval_s)
        timeout = float(self.cfg.fleet.health_timeout_s)
        # The listings are read by run_rentals, not here. The first pass
        # waits for its first read so that a server keyed by a provider's id
        # has an address to probe; a provider that is slow to answer costs
        # the wait, not the pass. A local fleet rents from nobody and has
        # nothing to wait for.
        #
        # TO DISCUSS: this handshake between two runners, the event, the
        # timeout and the keys checked in two places, is brittle. How the
        # Rentals are managed wants a rethink.
        if gpu_host_api_key(self.cfg, "vast") or gpu_host_api_key(self.cfg, "runpod"):
            try:
                await asyncio.wait_for(self.rentals_read.wait(), FIRST_RENTALS_WAIT_S)
            except TimeoutError:
                _LOGGER.warning("fleet: no listing read within %.0fs of start; probing without", FIRST_RENTALS_WAIT_S)
        while True:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
                    self.place_servers()
                    self.run_servers_hook()
                    await self.discover_rentals(client)
                    await self.probe_all(client=client)
                    if self.after_probe is not None:
                        await self.after_probe()
            except Exception:
                _LOGGER.exception("fleet lifecycle probe failed")
            # Even after a failed pass: waiting on a fleet that never answers
            # would stop the comparisons for good, and they report the failure.
            self.ready.set()
            await asyncio.sleep(interval)


async def run_hook(script: pathlib.Path, document: Box, *, timeout_s: float = HOOK_TIMEOUT_S) -> tuple[int, str]:
    """Run the hook script under the portal's own interpreter with the document as JSON on stdin.

    The exit status and everything it printed, both streams in one. Killed
    at the timeout, which reads as exit -9 with what it said so far. The
    document carries the hook's settings from config.yaml, which is how a
    secret reaches the script without a second file on disk.
    """
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(document).encode()), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return proc.returncode or -9, f"killed after {timeout_s:g}s"
    return proc.returncode or 0, out.decode("utf-8", "replace")


def add_refusal(dep) -> str | None:
    """Why the Fleet Add button must not call add_deployment.

    None means the row is self-hosted, not already in LiteLLM, and vLLM is
    SERVING. add_deployment itself does not apply this gate.
    """
    if not dep.self_hosted:
        return "not a self-hosted deployment"
    if dep.in_litellm:
        return "already in LiteLLM"
    if dep.state in (REJECTED, FOREIGN):
        return "vLLM rejects our key"
    if dep.state != HEALTHY:
        return "vLLM is not serving yet"
    if not dep.api_base:
        return "its public address is not known yet"
    return None


def remove_refusal(dep) -> str | None:
    """Why the Fleet Remove button must not call delete_deployment.

    None means the row is self-hosted, is already in LiteLLM, and vLLM is
    Unhealthy, Stalled, Rejected or Foreign — the same gate the automatic
    sync_selfhost applies. delete_deployment itself does not apply this gate.

    "The same gate" is load-bearing, and was briefly untrue: e1567cb let
    sync_selfhost delete an unlisted server's route while it was still
    serving, which this function would have refused. A serving rental keeps its
    route in both paths.
    """
    if not dep.self_hosted:
        return "not a self-hosted deployment"
    if not dep.in_litellm:
        return "not in LiteLLM"
    if dep.state not in (UNHEALTHY, STALLED, REJECTED, FOREIGN):
        return "vLLM is still healthy"
    return None


def orphan_refusal(orphan: Orphan) -> str | None:
    """Why Remove from LiteLLM must not delete an orphan: only when LiteLLM reported it without an id."""
    return (not orphan.deployment.id and "LiteLLM reported it without an id") or None
