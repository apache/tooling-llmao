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

"""One intended deployment and what has been observed of it: the Deployment, its rules, the model roll-up.

A **Deployment** is one intended LiteLLM backend: one vLLM process on one
of our rentals, or one provider line of config.yaml. It holds its intent
(``IntendedDeployment``) and what the runners have observed of it: the
placement a listing gave it, the last probe and the counters kept across
probes, the two LiteLLM reads. The *rules* are its methods, read at a
clock: the lifecycle (the state names below), the two signals (each a
tristate), ``counted`` and ``badges``. ``model_status`` rolls up the
deployments of one name.

This module imports the source records and nothing of ``fleet.py``, which
builds the deployments, runs the observers and writes what they find onto
them. The lifecycle's decision order and its history are in
docs/rental-lifecycle.md.

The lifecycle splits into two kinds of thing:

- **Computed state** -- derived here from probes, ``in_litellm`` and
  ``config_served_at``. Recomputed after a control-plane restart; that is what
  this module owns. "Config served" is one of those facts: it is recorded as
  the in-memory ``config_served_at`` timestamp. It and ``first_reached_at``
  (the first probe vLLM answered) are the loading starts, which separate the
  Loading window from the Awaiting pre-state.
- **Intent** -- ``fleet.hosts`` and the in-memory approvals (``Fleet.approvals``,
  ``intent.Approval``) say what should run. An approval creates servers; it
  never changes a computed state. Retirement is the manual removal of a rental
  (drop it from ``fleet.hosts`` and delete its LiteLLM route), not a state.

``health_fail_threshold`` is both the number of failed probes that turn a
healthy server Unhealthy and the number of missed intervals after which a
signal is stale. Stale is Unknown, not Down.

"vLLM is not up yet, so there is no LiteLLM route" is Loading, not skew.
"""

from __future__ import annotations

import ipaddress
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from llmao import fmt

if TYPE_CHECKING:
    from llmao.intent import IntendedDeployment
    from llmao.proxy.deployments import LiteLLMDeployment, LiteLLMHealth
    from llmao.reconcile import DeploymentKey
    from llmao.rentals import Rental
    from llmao.vllm_client import VllmProbe

_LOGGER = logging.getLogger(__name__)

# Lifecycle. One per deployment.
AWAITING = "awaiting"
LOADING = "loading"
HEALTHY = "healthy"
UNHEALTHY = "unhealthy"
STALLED = "stalled"
# vLLM answers /health but refuses the key we believe it has on /v1/models.
# Our rental with the wrong key, or the salt changed: a person fixes it, and
# nothing but a 200 (or /health going away) ends it. The deployment is
# deleted on the first 401, since every request through it would fail.
REJECTED = "rejected"
# Rejected for REJECTED_PASSES passes running at an address no provider
# listing names any more: something else is serving there. The "remove it
# from fleet.hosts" sentence shows. A host a listing still names is ours
# whatever it answers, so it is never Foreign.
FOREIGN = "foreign"
CONFIGURED = "configured"

# How long a server may hold requests without producing a token before it
# reads Stalled: vLLM answers /health, so only its counters show that it has
# stopped working. Ten minutes: longer than the longest prefill a slow card
# does on a full window with others waiting, and no longer than a client's
# usual read timeout, so a hung engine is out of routing before its callers
# have given up twice.
WEDGED_AFTER_S = 600

# Consecutive probe passes a 401 must persist, with the host unlisted, before
# Rejected becomes Foreign. A debounce for a transient refusal (vLLM
# restarting before its key is in place), not time for an admin: about two
# minutes at the 45-second interval. The admin's time comes from Rejected
# having no clock. The third of the pass counts, with fleet.py's
# UNLISTED_PASSES (listing clock) and ORPHAN_PASSES (skew clock).
REJECTED_PASSES = 3

# User-facing roll-up. Only Healthy, Unhealthy and Rejected count, and only
# when the signal that drives them is fresh. Rejected is our rental, down for
# traffic; Foreign is not our rental, and is left out.
AVAILABLE = "available"
DEGRADED = "degraded"
UNAVAILABLE = "unavailable"

PRIVATE = "private"
EXTERNAL = "external"
MIXED = "mixed"

SIGNAL_UP = "up"
SIGNAL_DOWN = "down"
SIGNAL_UNKNOWN = "unknown"

SKEW_INTENDED_NOT_IN_LITELLM = "intended_not_in_litellm"
SKEW_VLLM_UP_LITELLM_DOWN = "vllm_up_litellm_down"
SKEW_VLLM_DOWN_LITELLM_UP = "vllm_down_litellm_up"
SKEW_IN_LITELLM_NOT_IN_CONFIG = "in_litellm_not_in_config"
# LiteLLM holds more than one deployment under this key: it keeps a second
# copy when asked twice, and every copy takes traffic.
SKEW_DUPLICATED = "litellm_duplicates"

# Display and log text for a badge. The stored value is the badge id.
SKEW_PHRASE = {
    SKEW_INTENDED_NOT_IN_LITELLM: "intended, not in LiteLLM",
    SKEW_VLLM_UP_LITELLM_DOWN: "vLLM up, LiteLLM down",
    SKEW_VLLM_DOWN_LITELLM_UP: "vLLM down, LiteLLM up",
    SKEW_IN_LITELLM_NOT_IN_CONFIG: "in LiteLLM, not in config",
    SKEW_DUPLICATED: "duplicated in LiteLLM",
}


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


def _is_ip_literal(name: str) -> bool:
    """Whether a server's name is itself an address (a legacy or local rental), so it can be dialed as given."""
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class Deployment:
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
        # Progress, from the same readings: whether vLLM had requests running
        # or waiting, the tokens it had processed (prompt and generated, its
        # totals since start), and when that total last moved or the server
        # was last idle. See record_progress and wedged.
        self.busy = False
        self.progress_tokens: float | None = None
        self.progress_at: float | None = None
        self.in_flight = 0
        # The machine this server runs on, as its provider reports it
        # (llmao/rentals). None until a provider's set names this host,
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
        # Named by lifecycle. Awaiting contact until the rental fetches its
        # config (config_served_at) and the probes run; see lifecycle.
        self.state = AWAITING
        # Keep a short history in memory like the probes, even on a flapping server.
        self.state_history: deque[tuple[str, float]] = deque(maxlen=20)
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
        # deployment; more than one is duplicates (SKEW_DUPLICATED).
        self.litellm: tuple[LiteLLMDeployment, ...] = ()
        # LiteLLM's own /health verdict on it, from the last read that said
        # anything (Fleet.update_litellm_health). None until one does.
        self.litellm_health: LiteLLMHealth | None = None
        # Monotonic deadline for the next manual check. Independent of the
        # scheduled health read, which can be hours apart.
        self.next_health_check = 0.0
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

    @property
    def parallel_cap(self) -> int | None:
        """How many requests one LiteLLM may send this server at once: full-window requests its KV cache holds.

        The Models page's "long requests at once", per server. A request past
        it waits in vLLM's queue for a slot, and on a slow card that wait
        outlasts every client's timeout, so LiteLLM answers 429 at once
        instead. Each proxy keeps its own count, so with two proxies up to
        twice this reach vLLM, which still fits shorter requests. At least 1;
        None until the sampler has read the cache, and then no cap is set.
        """
        if self.kv_cache_tokens is None or not self.context_window:
            return None
        return max(1, self.kv_cache_tokens // self.context_window)

    def record_progress(self, sample: Any) -> None:
        """One /metrics reading: is vLLM busy, and has it processed a token since the last one.

        Idle counts as progress, and so does a total that went down (vLLM
        restarted). Only a busy server whose total stands still runs the
        wedged clock.
        """
        counters = sample.counters
        tokens = float(counters.get("prompt_tokens", 0.0)) + float(counters.get("generation_tokens", 0.0))
        self.in_flight = int(sample.running + sample.waiting)
        busy = self.in_flight > 0
        if not busy or self.progress_tokens is None or tokens != self.progress_tokens:
            self.progress_at = sample.ts
        self.progress_tokens = tokens
        self.busy = busy

    def wedged(self, now: float | None = None) -> bool:
        """vLLM holds requests and has processed no token for WEDGED_AFTER_S: up, but not working.

        /health keeps answering 200 from a hung engine, so without this the
        server reads Healthy and LiteLLM keeps queueing requests that never
        finish.
        """
        if not self.busy or self.progress_at is None:
            return False
        return ((now or time.time()) - self.progress_at) >= WEDGED_AFTER_S

    @property
    def wedged_display(self) -> str:
        """How long the wedge has lasted, for the page and the log."""
        return fmt.ago_short(self.progress_at) if self.progress_at is not None else ""

    @property
    def display_state(self) -> str:
        """The Models row uses the last probe for rentals and registration plus health for providers."""
        if self.self_hosted:
            return self.state
        if not self.in_litellm:
            return "no deployment"
        if self.litellm_healthy is None:
            return "pending"
        return HEALTHY if self.litellm_healthy else UNHEALTHY

    def record_state(self, at: float) -> None:
        """Keep the first observation of each state, including a return to an earlier one."""
        state = self.display_state
        if not self.state_history or self.state_history[-1][0] != state:
            self.state_history.append((state, at))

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
        self.record_state(now)
        if self.state == HEALTHY and was != HEALTHY:
            _LOGGER.info("fleet server %s healthy", self.label)
        elif self.state in (UNHEALTHY, STALLED) and was not in (UNHEALTHY, STALLED):
            if self.wedged(now):
                why = f"{self.in_flight} requests, no tokens since {self.wedged_display}"
            else:
                why = self.last_error
            _LOGGER.warning("fleet server %s %s (%s)", self.label, self.state, why)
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
    def health_check_id(self) -> str:
        """Only a single, still intended LiteLLM registration can be checked by id."""
        if self.unlisted or len(self.litellm) != 1:
            return ""
        return self.litellm[0].id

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
        passes at a host no listing names; or unless vLLM has held requests
        without processing a token for ``WEDGED_AFTER_S`` (``wedged``):
        Stalled, so it leaves LiteLLM, and Healthy again once it moves. Loading not started (no config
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
            if self.wedged(now):
                return STALLED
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
class ModelStatus:
    model_name: str
    rollup: str
    privacy: str
    context_window: int | None
    concurrency: int | None


def _privacy(deployments: list[Any], *, orphaned: bool) -> str:
    """Where requests for this model can be handled.

    Every configured deployment counts, including one that is down and
    therefore not in the roll-up. An orphan serving the name poisons it:
    LiteLLM sends requests somewhere nothing intends, so the model is MIXED
    until an admin removes the orphan from LiteLLM or approves its host,
    whichever it is.
    """
    if orphaned:
        return MIXED
    if not deployments:
        # A provider's model always has its deployment. One with none is
        # waiting for a rental of ours.
        return PRIVATE
    hosted = any(d.self_hosted for d in deployments)
    external = any(not d.self_hosted for d in deployments)
    if hosted and external:
        return MIXED
    if hosted:
        return PRIVATE
    return EXTERNAL


def model_status(
    model_name: str,
    deployments: list[Any],
    *,
    orphaned: bool = False,
    now: float | None = None,
) -> ModelStatus:
    """Roll up one model from its deployments (Deployment), read at `now`.

    ``deployments`` are the ones of this name; the caller picked them.
    ``orphaned``: LiteLLM has a deployment of this name that nothing intends
    (Fleet.orphans), which poisons the privacy.
    """
    now = now or time.time()
    counted = [d for d in deployments if d.counted(now)]
    healthy = [d for d in counted if d.lifecycle(now) == HEALTHY]
    if not counted or not healthy:
        rollup = UNAVAILABLE
    elif any(d.lifecycle(now) in (UNHEALTHY, REJECTED) for d in counted):
        rollup = DEGRADED
    else:
        rollup = AVAILABLE

    privacy = _privacy(deployments, orphaned=orphaned)

    contexts = [d.context_window for d in healthy if d.context_window is not None]
    context = min(contexts) if contexts else None

    slots = [d.kv_cache_tokens // d.context_window for d in healthy if d.self_hosted and d.parallel_cap is not None]
    concurrency = sum(slots) if slots else None

    return ModelStatus(
        model_name=model_name,
        rollup=rollup,
        privacy=privacy,
        context_window=context,
        concurrency=concurrency,
    )
