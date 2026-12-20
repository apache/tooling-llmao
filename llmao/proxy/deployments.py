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
"""LiteLLM's side of the fleet: what it has, what it thinks of it, and the writes that change it.

Two sources (docs/fleet-reconcile-design.md): ``LiteLLMDeployment``, one per
``GET /model/info`` entry, and ``LiteLLMHealth``, LiteLLM's own ``GET
/health`` verdict on a deployment. Each is a frozen snapshot of what LiteLLM
said, with nothing of ours on it; the fleet joins them to the intended
deployments (``Fleet.update_litellm_deployments``, ``Fleet.update_litellm_health``).

``DeploymentManager`` is the executor: it fetches the two sources, hands
them to the fleet, and sends ``/model/new`` and ``/model/delete`` for the
keys it is told to add or drop. A fetch only fetches; every place that
folds a fetch into the fleet says so on its own line, and the executor's
own decisions read the fetch, never the fleet's copy of it. Every write
is followed by a fetch that is folded, so presence is observed, not
assumed. This module never imports ``llmao.fleet``: the fleet is handed
in.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from llmao.deployment import FOREIGN, HEALTHY, REJECTED, STALLED, UNHEALTHY, Deployment
from llmao.intent import provider_api_key
from llmao.proxy.errors import BackendUnavailableError
from llmao.reconcile import DeploymentKey, deployment_key, norm_base

_LOGGER = logging.getLogger(__name__)

# LiteLLM's routing order: among a model name's healthy deployments it uses
# only those with the lowest order. Our rentals come first; a provider we pay
# serves only once none of them can -- llmao has removed them, or LiteLLM has
# put them in cooldown. A busy rental still takes the request: busy is not down.
# Every deployment carries one, because LiteLLM drops a deployment with no
# order as soon as any other deployment of the name has one.
ORDER_SELF_HOSTED = 1
ORDER_SPEND = 2

# How long LiteLLM waits on a deployment, per attempt, for a request or the
# next chunk of a stream. Apache's ProxyTimeout in front of the gateway is
# 1800, so a request past this has no caller left; LiteLLM's own default,
# 6000, kept every abandoned request on the model server for 100 minutes,
# where it held a slot and queued the retries behind it. (LiteLLM's retry
# policy in litellm.yaml stops it retrying a timeout itself.)
REQUEST_TIMEOUT_S = 1800


@dataclass(frozen=True)
class LiteLLMDeployment:
    """One deployment as ``GET /model/info`` reports it.

    ``key`` is the stamp llmao writes on its own adds (``model_info.llmao_key``,
    the listen URL) with the row's model name: which of ours this is, at
    whatever address it was registered, a remapped public port included.
    None on a row llmao did not add. ``api_base`` is the dialable base it was
    registered at, normalised. ``id`` is what ``/model/delete`` takes; empty
    when LiteLLM reported the row without one.
    """

    id: str
    model_name: str
    api_base: str
    key: DeploymentKey | None
    # What it was registered with, of the settings llmao keeps current: the
    # timeout and the cap on requests in flight. None when absent.
    timeout: float | None = None
    max_parallel_requests: int | None = None

    @property
    def host(self) -> str:
        return urlparse(self.api_base).hostname or ""

    @property
    def port(self) -> int | None:
        return urlparse(self.api_base).port

    @property
    def display(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True)
class LiteLLMDeployments:
    """One read of the LiteLLM deployments: every one it has, by key, and when it was read.

    The stamp is the only way a row is matched to a deployment of ours.
    Every row llmao adds is stamped, and the rows from before stamping were
    stamped in place on 2026-10-22; a row with no stamp is nobody's, an
    orphan, whatever address it sits at. One key can hold several rows:
    LiteLLM keeps a second copy when asked twice.
    """

    rows: tuple[LiteLLMDeployment, ...]
    read_at: float
    # The rows grouped by their stamp, built once from ``rows`` so that every
    # lookup by key is a dict hit and the two can never disagree. Build a
    # snapshot through from_rows, never by hand, so the index is always there.
    by_key: dict[DeploymentKey, tuple[LiteLLMDeployment, ...]]

    @classmethod
    def from_rows(cls, rows: tuple[LiteLLMDeployment, ...], *, now: float) -> LiteLLMDeployments:
        """The snapshot of one read, with its by-key index built from the rows.

        The parser calls this with what /model/info answered; a test calls
        it with rows it made up. The unstamped rows stay in ``rows`` and
        appear under no key.
        """
        by_key: dict[DeploymentKey, tuple[LiteLLMDeployment, ...]] = {}
        for row in rows:
            if row.key is not None:
                by_key[row.key] = (*by_key.get(row.key, ()), row)
        return cls(rows, now, by_key)

    def under(self, key: DeploymentKey) -> tuple[LiteLLMDeployment, ...]:
        """The rows stamped with this key, in the order LiteLLM listed them."""
        return self.by_key.get(key, ())

    def has(self, key: DeploymentKey) -> bool:
        return key in self.by_key


def deployments_from_model_info(body: Any, *, now: float) -> LiteLLMDeployments:
    """The one reader of a ``GET /model/info`` answer, whichever shape LiteLLM gave it."""
    out = []
    for row in _rows_of(body):
        if not isinstance(row, dict):
            continue
        params = row.get("litellm_params") or {}
        if not isinstance(params, dict) or not params.get("api_base"):
            continue
        info = row.get("model_info") or {}
        if not isinstance(info, dict):
            info = {}
        model_name = str(row.get("model_name") or "")
        stamp = info.get("llmao_key")
        key = deployment_key(model_name, api_base=str(stamp)) if stamp and model_name else None
        out.append(
            LiteLLMDeployment(
                id=str(info.get("id") or row.get("model_id") or ""),
                model_name=model_name,
                api_base=norm_base(params["api_base"]),
                key=key,
                timeout=_number(params.get("timeout")),
                max_parallel_requests=_whole(params.get("max_parallel_requests")),
            )
        )
    return LiteLLMDeployments.from_rows(tuple(out), now=now)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _rows_of(body: Any) -> list:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        return body.get("data") or body.get("models") or []
    return []


@dataclass(frozen=True)
class LiteLLMHealth:
    """LiteLLM's own ``GET /health`` verdict on one deployment (a real completion), and when."""

    healthy: bool
    at: float


@dataclass(frozen=True)
class LiteLLMHealthReport:
    """One ``GET /health`` read: each endpoint as (normalised api_base, LiteLLM model), up or down."""

    healthy: frozenset[tuple[str, str]]
    unhealthy: frozenset[tuple[str, str]]
    read_at: float

    def verdict(self, base: str, litellm_model: str | None = None) -> LiteLLMHealth | None:
        """What the read said about one base, or one (base, model); None when it said nothing.

        Our rentals match on the base alone: one rental serves one model. A
        provider's base is shared by every model on the account, so a
        provider deployment matches on both.
        """

        def hit(pairs) -> bool:
            return any(b == base and (litellm_model is None or m == litellm_model) for b, m in pairs)

        if hit(self.healthy):
            return LiteLLMHealth(True, self.read_at)
        if hit(self.unhealthy):
            return LiteLLMHealth(False, self.read_at)
        return None


def health_from_body(body: Any, *, now: float) -> LiteLLMHealthReport:
    """Read the fleet-wide ``GET /health`` answer by address and model."""
    body = body if isinstance(body, dict) else {}

    def pairs(name: str) -> frozenset[tuple[str, str]]:
        return frozenset(
            (norm_base(x.get("api_base")), x.get("model"))
            for x in (body.get(name) or [])
            if isinstance(x, dict) and x.get("api_base")
        )

    return LiteLLMHealthReport(pairs("healthy_endpoints"), pairs("unhealthy_endpoints"), now)


class DeploymentManager:
    """Keeps LiteLLM's deployments in step with the fleet.

    Handed the transport to LiteLLM and the fleet. It holds no state of its
    own: what it reads goes to the fleet, which joins it.
    """

    def __init__(self, cfg: Any, fleet: Any, transport: Any):
        self._cfg = cfg
        self.fleet = fleet
        self._transport = transport
        # The limits each deployment was last registered again for. A LiteLLM
        # that does not report them back would otherwise read as stale on
        # every pass, and every pass would delete and add the row.
        self._refreshed: dict[DeploymentKey, tuple] = {}

    def deployment_body(self, dep) -> dict:
        """POST /model/new payload for one deployment.

        Our rentals: models.yaml litellm_params as the template, plus this
        server's api_base and the key its intent was minted with. A provider:
        all of it from config.yaml providers, since models.yaml says nothing
        about who serves a model.
        """
        entry = self.fleet.models.get(dep.model_name)
        if entry is None:
            raise BackendUnavailableError(f"models.yaml missing {dep.model_name}; cannot POST /model/new")
        if not dep.api_base:
            raise BackendUnavailableError(f"{dep.name}: no api_base for /model/new")
        if dep.provider is not None:
            params = {
                "model": dep.litellm_model,
                "api_base": dep.api_base,
                "api_key": provider_api_key(self._cfg, dep.provider),
                "order": ORDER_SPEND,
            }
        else:
            params = dict(entry.litellm_params)
            params["api_base"] = dep.api_base
            if dep.self_hosted and dep.api_key:
                params["api_key"] = dep.api_key
            params["order"] = ORDER_SELF_HOSTED
        params.update(self.limits(dep))

        info: dict[str, Any] = {
            "self_hosted": dep.self_hosted,
            # The dialable base this deployment was registered at, normalised.
            "asf_api_base": norm_base(dep.api_base),
            # The stamp: the deployment's key, so a LiteLLM row says which of
            # ours it is without translating its public port back to the
            # listen port. Built from the LISTEN port, so a remap keeps it.
            # The row's model_name is the other half of the key.
            "llmao_key": dep.key.url,
        }
        if dep.access_groups:
            # What LiteLLM reads to decide which teams may use this
            # deployment. The pretend projects are limited to the
            # self-hosted group, so a key with no project can reach our own
            # rentals and nothing that costs money.
            info["access_groups"] = sorted(dep.access_groups)

        # No price. LiteLLM has no cost-map entry for our own models, so a
        # self-hosted request is recorded at $0.00, and that is kept on
        # purpose: a price here would count against team budgets, and
        # self-hosted use must never block. What a rental really costs is its
        # rental, which the capacity report sets against the tokens it served.

        return {
            "model_name": dep.model_name,
            "litellm_params": params,
            "model_info": info,
        }

    @staticmethod
    def limits(dep) -> dict[str, Any]:
        """The settings llmao keeps current on a deployment: its timeout, and on our rentals its cap.

        The cap is ``Deployment.parallel_cap``, left out until the sampler
        has read the server's KV cache. A row registered without one, or
        with an older figure, is registered again by ``sync_selfhost``.
        """
        out: dict[str, Any] = {"timeout": REQUEST_TIMEOUT_S, "stream_timeout": REQUEST_TIMEOUT_S}
        if dep.self_hosted and dep.parallel_cap is not None:
            out["max_parallel_requests"] = dep.parallel_cap
        return out

    @staticmethod
    def stale_limits(dep, rows: tuple[LiteLLMDeployment, ...]) -> bool:
        """Whether any LiteLLM row for this deployment carries a timeout or cap other than ``limits`` gives now."""
        want = DeploymentManager.limits(dep)
        for row in rows:
            if row.timeout != float(want["timeout"]):
                return True
            if row.max_parallel_requests != want.get("max_parallel_requests"):
                return True
        return False

    async def fetch_deployments(self) -> LiteLLMDeployments:
        """GET /model/info as a snapshot. Fetches only; the fleet is not touched. Raises when LiteLLM is down."""
        resp = await self._transport.request("GET", "model/info")
        self._transport.raise_http(resp)
        return deployments_from_model_info(resp.json(), now=time.time())

    async def add_deployment(self, key: DeploymentKey) -> bool:
        """POST /model/new for the deployment under this key. No serving check. True when a write was sent.

        Callers decide the gate. sync_selfhost waits until vLLM is SERVING.
        POST /do-add-deployment uses add_refusal for the same gate, then calls
        this. A fresh fetch first, so a deployment already present under this
        key is not posted again (a 400 or 409 means the same thing); the
        fetch is folded for everything that reads the fleet, but the decision
        is made on the fetch itself. A fetch after, so presence is observed.
        """
        dep = self.fleet.deployment(key)
        snapshot = await self.fetch_deployments()
        self.fleet.update_litellm_deployments(snapshot)
        if snapshot.has(key):
            _LOGGER.info("model/new already present %s", dep.label)
            return False
        body = self.deployment_body(dep)
        resp = await self._transport.request("POST", "model/new", json=body)
        if resp.status_code in (400, 409):
            _LOGGER.info("model/new already present %s", dep.label)
        else:
            self._transport.raise_http(resp)
            _LOGGER.info("model/new %s", dep.label)
        await self._confirm()
        return True

    async def delete_deployment(self, key: DeploymentKey) -> bool:
        """POST /model/delete for every LiteLLM id under this key. True when a write was sent.

        The ids come from a fresh fetch, by the stamp: a row stamped with
        this key is this deployment at whatever address it was registered,
        including a public port that has since been remapped, and every copy
        goes, since each would take traffic. The fetch is folded either way,
        so a deployment LiteLLM no longer has stops reading as present.
        """
        dep = self.fleet.deployment(key)
        snapshot = await self.fetch_deployments()
        self.fleet.update_litellm_deployments(snapshot)
        ids = [row.id for row in snapshot.under(key) if row.id]
        if not ids:
            _LOGGER.warning("model/delete: no LiteLLM id for %s", dep.label)
            return False
        for found in ids:
            resp = await self._transport.request("POST", "model/delete", json={"id": found})
            self._transport.raise_http(resp)
            _LOGGER.info("model/delete %s id=%s", dep.label, found)
        await self._confirm()
        return True

    async def _each(self, action, dep) -> bool:
        """Run `action` on one deployment's key; a failure is logged on the deployment and goes no further.

        The callers walk every deployment. Unguarded, the first one to raise
        ended the walk, and every deployment after it was never registered:
        vLLM up and Healthy, nothing in LiteLLM, the same on every pass.
        Returns whether the action sent a write to LiteLLM.
        """
        try:
            wrote = await action(dep.key)
        except Exception as e:
            _LOGGER.exception("%s failed for %s", action.__name__, dep.label)
            # Kept for /models, which otherwise shows only that it is missing.
            dep.litellm_error = str(e) or type(e).__name__
            dep.litellm_error_at = time.time()
            return False
        dep.litellm_error = ""
        dep.litellm_error_at = None
        return bool(wrote)

    async def _confirm(self) -> None:
        """Fetch the LiteLLM deployments straight after a write and fold them, so presence is observed, not assumed.

        LiteLLM updates its router inside the /model/new and /model/delete
        handlers before answering (1.105.0: add_new_model awaits
        proxy_config.add_deployment; delete_model calls
        llm_router.delete_deployment), so the fetch that follows sees the
        write. If the fetch fails, the last fold stands and the next pass
        fetches again; a failure here never raises out of the probe tick.
        """
        try:
            snapshot = await self.fetch_deployments()
        except Exception as e:
            _LOGGER.warning("the LiteLLM deployments could not be re-read after a write: %s", e)
            return
        self.fleet.update_litellm_deployments(snapshot)

    async def ensure_providers(self) -> None:
        """At startup: POST /model/new for each config.yaml providers deployment."""
        for dep in self.fleet.deployments:
            if dep.provider is None or not dep.api_base:
                continue
            if dep.in_litellm:
                continue
            await self._each(self.add_deployment, dep)

    async def sync_selfhost(self) -> None:
        """After vLLM probes: register serving backends, drop down ones.

        Down is Unhealthy or Stalled. A rental no provider lists any more counts
        too -- the deployment points at nothing -- but ONLY while it is not
        serving, which is the gate remove_refusal states and the Fleet Remove
        button has always honoured: a rental that answers keeps its route.

        e1567cb dropped that condition, and a RunPod pod absent from the pod
        list while it provisioned then had its route deleted and re-added on
        alternating passes for as long as the gap lasted. The rental was serving
        throughout. Hysteresis on `unlisted` is the other half of that fix;
        this is the half that says a serving rental is never dropped, whatever
        a provider's listing claims.
        """
        for dep in self.fleet.deployments:
            if not dep.self_hosted:
                continue
            if dep.state == HEALTHY and dep.api_base and not dep.in_litellm:
                await self._each(self.add_deployment, dep)
            elif dep.in_litellm and (
                dep.state in (UNHEALTHY, STALLED, REJECTED, FOREIGN) or (dep.unlisted and dep.state != HEALTHY)
            ):
                await self._each(self.delete_deployment, dep)
            elif (
                dep.state == HEALTHY
                and dep.in_litellm
                and self.stale_limits(dep, dep.litellm)
                and self._refreshed.get(dep.key) != self._wanted(dep)
            ):
                await self._each(self.refresh_limits, dep)

    async def refresh_limits(self, key: DeploymentKey) -> bool:
        """Register a serving deployment again, so LiteLLM holds its current timeout and cap.

        Delete, then add: the two writes llmao already trusts, rather than
        LiteLLM's PATCH, which reloads every model. Between them, about a
        second, LiteLLM has no row for it; requests already running go on.
        It happens once per deployment when these settings first arrive, and
        again only if the server's KV cache changes size, which takes a vLLM
        restart. The second proxy follows from the database.
        """
        dep = self.fleet.deployment(key)
        _LOGGER.info("model/new again for %s: timeout or cap out of date", dep.label)
        self._refreshed[key] = self._wanted(dep)
        await self.delete_deployment(key)
        wrote = await self.add_deployment(key)
        if self.stale_limits(dep, dep.litellm):
            # Once per figure: LiteLLM took the write but reports something
            # else, and doing it again would only repeat the gap.
            _LOGGER.warning("LiteLLM does not report the timeout or cap registered for %s", dep.label)
        return wrote

    @classmethod
    def _wanted(cls, dep) -> tuple:
        return tuple(sorted(cls.limits(dep).items()))

    async def check_config_skew(self) -> None:
        """Fetch the LiteLLM deployments, fold them into the fleet, and refresh every deployment's badges."""
        self.fleet.update_litellm_deployments(await self.fetch_deployments())
        self.fleet.refresh_skew()

    async def delete_orphan(self, orphan) -> None:
        """POST /model/delete for an orphan, on an admin's Remove from LiteLLM. orphan_refusal is the gate."""
        row = orphan.deployment
        resp = await self._transport.request("POST", "model/delete", json={"id": row.id})
        self._transport.raise_http(resp)
        _LOGGER.info("model/delete orphan %s@%s id=%s", row.model_name, row.api_base, row.id)
        await self._confirm()

    async def check_deployment_health(self, model_id: str) -> Deployment:
        """Request a single verdict without replacing the rest of the fleet's health."""
        matches = [d for d in self.fleet.deployments if model_id and d.health_check_id == model_id]
        if len(matches) != 1:
            raise BackendUnavailableError("No single deployment matches this LiteLLM id. Refresh the Models page.")
        dep = matches[0]
        # Reserve before yielding. Even an unanswered check may have spent tokens.
        now = time.monotonic()
        if now < dep.next_health_check:
            raise BackendUnavailableError("Wait five minutes between checks of this deployment.")
        dep.next_health_check = now + 300
        resp = await self._transport.request("GET", "health", params={"model_id": model_id})
        if dep not in self.fleet.deployments or dep.health_check_id != model_id:
            raise BackendUnavailableError("The deployment changed while LiteLLM was checking it.")
        # A targeted request returns 503 for an unhealthy endpoint. A 503
        # from the proxy itself, or an empty cache, says nothing about it.
        if resp.status_code != 503:
            self._transport.raise_http(resp)
        try:
            body = resp.json() if resp.content else {}
        except ValueError as exc:
            raise BackendUnavailableError("LiteLLM returned an invalid health report.") from exc
        # LiteLLM includes model_id on both successful and failed checks.
        # Providers can share an address, so require the exact id.
        verdicts = [
            healthy
            for healthy, field in ((True, "healthy_endpoints"), (False, "unhealthy_endpoints"))
            if isinstance(body, dict) and isinstance(body.get(field), list)
            for row in body[field]
            if isinstance(row, dict) and row.get("model_id") == model_id
        ]
        if len(verdicts) != 1 or (resp.status_code == 503 and verdicts[0]):
            raise BackendUnavailableError("LiteLLM returned no clear verdict for this deployment.")
        dep.litellm_health = LiteLLMHealth(verdicts[0], time.time())
        self.fleet.refresh_skew(only=dep)
        return dep

    async def check_health_skew(self) -> None:
        """Fetch LiteLLM's own GET /health (real completions; tokens), fold it into the fleet, refresh the badges."""
        resp = await self._transport.request("GET", "health")
        self._transport.raise_http(resp)
        body = resp.json() if resp.content else {}
        self.fleet.update_litellm_health(health_from_body(body, now=time.time()))
        self.fleet.refresh_skew()
