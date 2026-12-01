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

"""The deployment states, the badges, and the model roll-up.

The names (lifecycle states, signals, skew badges) and the roll-up of one
model's deployments (``model_status``). The rules themselves (the
lifecycle, staleness, the badges) are methods of ``FleetDeployment`` in
``llmao/fleet.py``, which imports this module and reads its own fields;
the roll-up calls those reads on the deployments it is handed. This
module does not probe, and it does not read Fleet objects.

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

import time
from dataclasses import dataclass
from typing import Any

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
    """Roll up one model from its deployments (FleetDeployment), read at `now`.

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

    slots = []
    for d in healthy:
        if not d.self_hosted or d.kv_cache_tokens is None or not d.context_window:
            continue
        slots.append(d.kv_cache_tokens // d.context_window)
    concurrency = sum(slots) if slots else None

    return ModelStatus(
        model_name=model_name,
        rollup=rollup,
        privacy=privacy,
        context_window=context,
        concurrency=concurrency,
    )
