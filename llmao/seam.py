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

"""The seam — ASF identity joined to LiteLLM teams and PATs.

Project names are LDAP/session names. PATs are project + user + purpose
(design §5.1); the user is whoever created the key, on a service key too,
and a key's kind is its tier (docs/ARCHITECTURE.md, "A key").

The seam speaks **project** only; mapping to LiteLLM team_id is the backend's job.
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass, field
from typing import Any

from box import Box

from . import access_requests as _access
from .proxy.client import (
    GRANTOR_FREE_TIER,
    PRETEND_PROJECTS,
    TIER_PROJECT,
    TIER_SERVICE,
    TIERS,
    BackendUnavailableError,
    CreatedKey,
    KeyInfo,
    LiteLLMBackend,
    TeamInfo,
    pretend_project,
)


def _log_revocation(identity: Identity, key: KeyInfo, basis: str) -> None:
    """Record who killed a key, and on what authority.

    A key that stops working generates a question, and the answer is usually
    "someone revoked it" -- which takes an investigation to establish and one
    log line to answer. Service keys can be revoked by any PMC member, so the
    person asking is often not the person who did it.
    """
    _LOGGER.info(
        "key revoked: token=%s purpose=%r project=%s owner=%s by=%s (%s)",
        (key.token_id or "")[:12],
        key.purpose or "",
        key.project or "-",
        key.user or "-",
        identity.uid,
        basis,
    )


_LOGGER = logging.getLogger("llmao")


class AuthzError(Exception):
    """Caller is not allowed to perform this action on the project."""


def require_member(fn):
    """Expects (self, identity, project, ...)."""

    @functools.wraps(fn)
    async def wrapper(self, identity: Identity, project: str, *args, **kwargs):
        if not (identity.is_site_admin or identity.member_of(project)):
            raise AuthzError(f"{identity.uid} is not a member of {project}")
        return await fn(self, identity, project, *args, **kwargs)

    return wrapper


def require_admin(fn):
    """Expects (self, identity, project, ...)."""

    @functools.wraps(fn)
    async def wrapper(self, identity: Identity, project: str, *args, **kwargs):
        if not identity.admin_of(project):
            raise AuthzError(f"{identity.uid} is not a PMC admin of {project}")
        return await fn(self, identity, project, *args, **kwargs)

    return wrapper


@dataclass
class Identity:
    """The subset of an asfquart ClientSession the seam needs."""

    uid: str
    projects: list[str]  # committer projects (LDAP names)
    committees: list[str]  # PMC memberships (admin within those projects)
    is_site_admin: bool = False

    def member_of(self, project: str) -> bool:
        return project in self.projects or project in self.committees

    def admin_of(self, project: str) -> bool:
        return self.is_site_admin or project in self.committees

    def all_projects(self) -> list[str]:
        return list(dict.fromkeys([*self.committees, *self.projects]))


@dataclass
class Person:
    """One person as a viewer may see them: what My Keys and /u/<uid> show.

    Built by ``Seam.person()``, which decides the viewer's standing once and
    fixes the scope here; every read below filters by it and decides nothing
    more. Three standings:

    - the person themself, or a site admin: ``scope`` is None and every read
      answers in full, the free-tier allowance and the requests included;
    - a PMC member of a project the person holds a key in: ``scope`` is the
      set of such projects, ``keys`` is already cut to it, and so is the
      draw. The allowance is personal and the requests are the person's own
      business, so both read as nothing;
    - anyone else never gets a Person: the constructor refuses.

    Approvals can only be exercised by the person they were granted to, so
    ``key_approvals`` is empty for every other viewer, a site admin too: a
    button they cannot press is worse than none.
    """

    uid: str
    viewer: Identity
    keys: list[KeyInfo]
    scope: frozenset[str] | None
    _backend: LiteLLMBackend = field(repr=False)

    @property
    def is_self(self) -> bool:
        return self.viewer.uid == self.uid

    @property
    def in_full(self) -> bool:
        return self.scope is None

    async def key_usage(self) -> dict[str, int]:
        """Tokens drawn per key, this week, for the keys in view.

        The allowance is per person; this is what each key contributed to
        it. Separate calls because they answer different questions and the
        spend log groups differently for each.
        """
        try:
            by_token = await self._backend.metering.by_key(self.uid)
        except BackendUnavailableError:
            # An empty map renders dashes rather than zeros. "0" claims the
            # key is idle; we only know we could not ask.
            return {}
        if self.in_full:
            return by_token
        shown = {k.token_id for k in self.keys}
        return {t: n for t, n in by_token.items() if t in shown}

    async def allowance(self):
        """The person's rolling free-tier allowance; None to a PMC viewer."""
        if not self.in_full:
            return None
        return await self._backend.metering.allowance(self.uid)

    async def requests(self) -> list:
        """The person's own requests, newest first; none to a PMC viewer.

        Shown where they asked, so an answer finds them without an email.
        """
        if not self.in_full:
            return []
        own = [r for r in await self._backend.requests.find_all() if r.requester == self.uid]
        return sorted(own, key=lambda r: r.created_at or "", reverse=True)

    def key_approvals(self, requests: list) -> list[Box]:
        """Approved key requests the person can still exercise, from their requests.

        Takes the list ``requests()`` returned so a page reads it once.
        Expired and consumed approvals are filtered here rather than in the
        template, so the page cannot offer a button that would fail.
        """
        if not self.is_self:
            return []
        return [
            Box(
                id=r.id,
                purpose=r.granted.get("purpose") or r.wanted.get("purpose") or "",
                tier=r.granted.get("tier") or r.wanted.get("tier") or TIER_SERVICE,
                project=r.project or "",
                token_cap=int(r.granted.get("token_cap") or 0),
                expires_at=r.expires_at(),
            )
            for r in requests
            if r.is_actionable()
        ]

    async def project_usage(self) -> list[Box]:
        """The person's draw per project, for the projects their keys in view belong to.

        Tokens and dollars are kept as separate fields deliberately. Tokens on
        self-hosted models are a share of capacity the Foundation has already
        paid for; dollars on commercial models are money that did not exist a
        second ago. Summing them would produce a figure with no meaning, and a
        single column invites exactly that.
        """
        out = []
        for project in sorted({k.project for k in self.keys if k.project not in PRETEND_PROJECTS}):
            try:
                rows = await self._backend.metering.rows(project)
            except BackendUnavailableError:
                continue
            tokens = 0
            spend = 0.0
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                if row.get("user") not in (None, self.uid):
                    continue
                tokens += int(row.get("total_tokens") or 0)
                # Only commercial rows carry real money. Self-hosted rows are
                # $0.00 in LiteLLM; skipping them keeps this a column of
                # dollars actually spent, whatever they are recorded at.
                if row.get("cost_basis") != "derived_capacity":
                    spend += float(row.get("total_cost_usd") or 0.0)
            # The project's own ceilings, so a personal figure has context.
            # "1.2M" says nothing about whether to start a big job; "1.2M of
            # 20M" does.
            cap = budget = None
            try:
                info = await self._backend.teams.info(project)
                if info is not None:
                    cap = getattr(info, "token_cap", None)
                    budget = info.max_budget
            except BackendUnavailableError:
                pass

            out.append(
                Box(
                    name=project,
                    tokens_h=_tokens_short(tokens),
                    cap_h=_tokens_short(cap) if cap else "—",
                    spend_h=f"${spend:,.2f}",
                    budget_h=f"${budget:,.0f}" if budget else "—",
                )
            )
        return out


@dataclass
class ProjectListRow:
    """One project on the Projects list (budget summary)."""

    project: str
    is_steward: bool
    max_budget: float
    spend: float
    remaining: float
    pct_used: float | None
    budget_duration: str
    grantor: str = GRANTOR_FREE_TIER


@dataclass
class PersonSpendRow:
    uid: str
    spend: float
    key_count: int


@dataclass
class ServiceKeyRow:
    """Secret-free service key summary for project overview."""

    token_id: str
    purpose: str
    spend: float
    user: str | None  # who created it and saw the secret
    blocked: bool


@dataclass
class ProjectOverview:
    """Read-only project budget + people/service-key usage (key spend aggregates)."""

    project: str
    is_steward: bool
    max_budget: float
    spend: float
    remaining: float
    pct_used: float | None
    budget_duration: str
    grantor: str
    people_spend: float
    service_spend: float
    by_person: list[PersonSpendRow] = field(default_factory=list)
    service_keys: list[ServiceKeyRow] = field(default_factory=list)
    service_key_count: int = 0


def _pct_used(spend: float, max_budget: float) -> float | None:
    if max_budget <= 0:
        return None
    return round(100.0 * spend / max_budget, 2)


def _remaining(spend: float, max_budget: float) -> float:
    return round(max(0.0, max_budget - spend), 6)


def _aggregate_keys(
    keys: list[KeyInfo],
) -> tuple[float, float, list[PersonSpendRow], list[ServiceKeyRow]]:
    """People's spend, service keys' spend, and the rows of each.

    A service key is its own row, not folded into its creator: the member
    figures must sum to the project total, and a pipeline is often the
    largest single consumer, which hiding it in a person's row would obscure.
    """
    people = 0.0
    service = 0.0
    by_uid: dict[str, list] = {}
    service_rows: list[ServiceKeyRow] = []
    for k in keys:
        if k.is_service:
            service += k.spend
            service_rows.append(
                ServiceKeyRow(
                    token_id=k.token_id,
                    purpose=k.purpose or "",
                    spend=k.spend,
                    user=k.user,
                    blocked=k.blocked,
                )
            )
        else:
            people += k.spend
            uid = k.user or ""
            if uid not in by_uid:
                by_uid[uid] = [0.0, 0]
            by_uid[uid][0] += k.spend
            by_uid[uid][1] += 1
    by_person = [PersonSpendRow(uid=uid, spend=round(vals[0], 6), key_count=vals[1]) for uid, vals in by_uid.items()]
    by_person.sort(key=lambda r: (-r.spend, r.uid))
    service_rows.sort(key=lambda r: (-r.spend, r.token_id))
    return round(people, 6), round(service, 6), by_person, service_rows


def _tokens_short(n) -> str:
    """340k reads faster than 340,000, and these are glanced at."""
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n // 1_000}k"
    return str(n)


class Seam:
    def __init__(self, cfg: Any, backend: LiteLLMBackend):
        self._cfg = cfg
        self._backend = backend

    def _row_from_team(self, project: str, identity: Identity, info: TeamInfo) -> ProjectListRow:
        return ProjectListRow(
            project=project,
            is_steward=identity.admin_of(project),
            max_budget=info.max_budget,
            spend=info.spend,
            remaining=_remaining(info.spend, info.max_budget),
            pct_used=_pct_used(info.spend, info.max_budget),
            budget_duration=info.budget_duration,
            grantor=info.grantor,
        )

    async def proxy_version(self) -> str | None:
        """Running LiteLLM version from GET /health/readiness/details."""
        return await self._backend.proxy_version()

    async def list_projects_for(self, identity: Identity) -> list[ProjectListRow]:
        """Projects from identity membership; ensures LiteLLM team (project budget)."""
        names = sorted(identity.all_projects())
        rows: list[ProjectListRow] = []
        for project in names:
            info = await self._backend.teams.ensure(project)
            rows.append(self._row_from_team(project, identity, info))
        return rows

    @require_member
    async def project_overview(self, identity: Identity, project: str) -> ProjectOverview:
        """Read-only project budget + key-based people/service-key breakdown."""
        project = (project or "").strip()
        info = await self._backend.teams.ensure(project)
        keys = await self._backend.keys.find(project=project, size=100)
        people, service, by_person, service_keys = _aggregate_keys(keys)
        return ProjectOverview(
            project=project,
            is_steward=identity.admin_of(project),
            max_budget=info.max_budget,
            spend=info.spend,
            remaining=_remaining(info.spend, info.max_budget),
            pct_used=_pct_used(info.spend, info.max_budget),
            budget_duration=info.budget_duration,
            grantor=info.grantor,
            people_spend=people,
            service_spend=service,
            by_person=by_person,
            service_keys=service_keys,
            service_key_count=len(service_keys),
        )

    @require_member
    async def team_status(self, identity: Identity, project: str) -> TeamInfo | None:
        return await self._backend.teams.info(project)

    # ---- requests -------------------------------------------------------

    @require_member
    async def request_capacity(self, identity: Identity, project: str, *, token_cap: int, reason: str):
        """A PMC asks for a larger weekly allocation.

        Member-gated, not admin-gated: asking is not a privilege. Granting
        is, and that lives on the other side.
        """
        if token_cap <= 0:
            raise AuthzError("Requested allocation must be a positive number of tokens.")
        if not (reason or "").strip():
            # The approver's first question is why. Asking for it here saves
            # a round trip and makes the queue readable.
            raise AuthzError("Say what the extra capacity is for.")
        req = _access.AccessRequest.new(
            kind=_access.KIND_CAPACITY,
            requester=identity.uid,
            project=project,
            reason=reason,
            wanted={"token_cap": int(token_cap)},
        )
        return await self._backend.requests.add(req)

    async def request_key(
        self,
        identity: Identity,
        *,
        purpose: str,
        tier: str,
        reason: str,
        project: str | None = None,
    ):
        """Someone asks for a key outside a project, or for a service.

        No project gate: a projectless key belongs to nobody but the asker.
        A key FOR a project still goes through the admin queue, because the
        thing being approved is an allowance on shared capacity.
        """
        purpose = (purpose or "").strip()
        if not purpose:
            raise AuthzError("A key needs a purpose so it can be told from your others.")
        if not (reason or "").strip():
            raise AuthzError("Say what the key is for.")
        if project and project not in (identity.committees or []):
            raise AuthzError(f"You are not on the {project} PMC.")
        tier = (tier or "").strip() or TIER_SERVICE
        if tier not in TIERS:
            # The tier arrives in a form post and ends up deciding a key's
            # limits. An unknown one would mint a key on the defaults, under
            # a name no page lists.
            raise AuthzError(f"There is no {tier} tier.")
        req = _access.AccessRequest.new(
            kind=_access.KIND_KEY,
            requester=identity.uid,
            project=project,
            reason=reason,
            wanted={"purpose": purpose, "tier": tier},
        )
        return await self._backend.requests.add(req)

    @require_member
    async def project_requests(self, identity: Identity, project: str) -> list:
        """Requests against one project, newest first."""
        reqs = await self._backend.requests.find_all(project)
        return sorted(reqs, key=lambda r: r.created_at or "", reverse=True)

    async def tiers(self, identity: Identity) -> list[dict]:
        """Every tier's effective limits: config, with any override applied."""
        if not identity.is_site_admin:
            raise AuthzError("Tiers are limited to site admins.")
        out = []
        for tier in TIERS:
            out.append({"tier": tier, **(await self._backend.tiers.limits(tier))})
        return out

    async def set_tier(self, identity: Identity, tier: str, **limits) -> dict:
        """Change a tier's ceilings for everyone on it.

        The lever for "the free tier is too generous" or "nobody can get
        anything done" -- one change, every key on that tier, no redeploy.
        """
        if not identity.is_site_admin:
            raise AuthzError("Changing tiers is limited to site admins.")
        if tier not in TIERS:
            raise AuthzError(f"There is no {tier} tier.")
        named = {k: v for k, v in limits.items() if v is not None}
        if not named:
            raise AuthzError("Nothing to change.")
        return await self._backend.tiers.set_limits(tier, by=identity.uid, **named)

    # ---- what people are told ------------------------------------------

    async def work_needed(self, identity: Identity) -> list:
        """Everything that is out of line and needs somebody to act. Site admins."""
        if not identity.is_site_admin:
            raise AuthzError("That is limited to site admins.")
        return await self._backend.skew.open()

    async def restrict_pretend_project(self, identity: Identity, project: str) -> None:
        """Put a pretend project back to our own rentals only. Site admins.

        The button on its "Work needed" row. The row is cleared here rather
        than left for the next check to find gone.
        """
        if not identity.is_site_admin:
            raise AuthzError("That is limited to site admins.")
        if project not in PRETEND_PROJECTS:
            raise AuthzError("There is no such project to restrict.")
        await self._backend.teams.restrict_pretend_project(project)
        await self._backend.skew.clear("project", project)

    async def work_count(self, identity: Identity) -> int:
        """How many things are out of line that this person is the one to act on.

        For a site admin, all of them. For anyone else, the ones that name
        them as owner: a key of theirs that has to be revoked and reissued.
        Only a number, because every page shows it -- as one line saying
        where to go, not as the list.
        """
        rows = await self._backend.skew.open()
        if identity.is_site_admin:
            return len(rows)
        return sum(1 for row in rows if row.get("owner") == identity.uid)

    async def notices(self, identity: Identity) -> list:
        """What this person should see and has not yet acknowledged.

        What was addressed to them, and, for a site admin, what was
        addressed to the admins as well. One list, because it is shown in
        one place: at the top of whatever page they are on.
        """
        log = self._backend.log
        entries = await log.unseen(identity.uid)
        if identity.is_site_admin:
            entries = entries + await log.unseen()
        return entries

    async def acknowledge(self, identity: Identity, key: str) -> None:
        """Mark a log entry seen, which removes it.

        The key comes from a form post and names a row to delete, so it is
        checked against who is asking: a person may clear what was addressed
        to them, a site admin what was addressed to the admins, and nobody
        anything else. Skew cannot be acknowledged at all -- it goes when
        the work is done.
        """
        log = self._backend.log
        key = (key or "").strip()
        if log.is_for(key, identity.uid) or (identity.is_site_admin and log.is_for(key)):
            await log.ack(key)
            return
        raise AuthzError("That is not yours to acknowledge.")

    async def pending_requests(self, identity: Identity) -> list:
        """Everything awaiting a decision, oldest first.

        Oldest first because the queue is a to-do list: the request that has
        been waiting three days is the one someone is wondering about.
        """
        if not identity.is_site_admin:
            raise AuthzError("The request queue is limited to site admins.")
        pending = [r for r in await self._backend.requests.find_all() if r.state == _access.STATE_PENDING]
        return sorted(pending, key=lambda r: r.created_at or "")

    async def decide_request(
        self,
        identity: Identity,
        request_id: str,
        *,
        approve: bool,
        reason: str = "",
        granted: dict | None = None,
    ):
        """Approve, adjust or deny. Capacity approvals apply immediately.

        A capacity bump takes effect on approval rather than waiting for the
        PMC to do anything -- there is nothing for them to exercise, and a
        grant that needs a second step is a grant that sits unapplied.
        """
        if not identity.is_site_admin:
            # The seam is where this is decided, not the route. Reading the
            # queue is already admin-only above; deciding what is in it is
            # the half that changes a project's limits, so it cannot be the
            # looser of the two.
            raise AuthzError("Deciding requests is limited to site admins.")
        req = await self._backend.requests.find(request_id)
        if req is None:
            raise AuthzError("No such request.")
        req.decide(
            state=_access.STATE_APPROVED if approve else _access.STATE_DENIED,
            by=identity.uid,
            reason=reason,
            granted=granted,
        )
        raised = False
        if approve and req.kind == _access.KIND_CAPACITY:
            await self._backend.teams.update_entitlement(req.project, token_cap=int(req.granted.get("token_cap") or 0))
            raised = True
        try:
            return await self._backend.requests.save(req)
        except Exception:
            # The cap is already up and the request still reads as pending,
            # so the queue invites a second decision on something that has
            # half happened -- and a deny would leave the cap raised. The
            # save is what failed, so the record cannot carry this; the
            # admin notice can.
            if raised:
                await self._backend.log.note(
                    "a capacity approval was applied but not recorded",
                    subject=f"half-applied-{req.id}",
                    project=req.project,
                    request_id=req.id,
                    token_cap=int(req.granted.get("token_cap") or 0),
                    by=identity.uid,
                )
            raise

    @require_member
    async def project_usage(self, identity: Identity, project: str, *, days: int = 7) -> list[Box]:
        """Per-principal draw for one project, service keys separated out.

        Member-gated: a project's internal breakdown is not public, and the
        decorator is the same one every other project read uses.

        A service key becomes its own row rather than being folded into
        whoever created it. Two reasons: the member figures must sum to the
        project total or the page reads as broken, and a pipeline is often
        the largest single consumer -- which is the thing a PMC most needs to
        see and the thing hiding it inside a person's row would obscure.
        """
        rows = await self._backend.metering.rows(project, days=days)
        keys = await self._backend.keys.find(project=project)
        # token_id -> (display name, is_service). A service key is named by
        # its purpose, since the work is the script's, not its creator's;
        # any other key belongs to its user.
        owner: dict[str, tuple[str, bool]] = {}
        key_count: dict[str, int] = {}
        for k in keys:
            name = (k.purpose or k.token_id[:8]) if k.is_service else (k.user or k.token_id[:8])
            owner[k.token_id] = (name, k.is_service)
            key_count[name] = key_count.get(name, 0) + 1

        acc: dict[str, Box] = {}
        for r in rows:
            token = r.get("token_id")
            name, is_service = owner.get(token, (r.get("user") or "unknown", False))
            e = acc.setdefault(
                name,
                Box(
                    name=name,
                    is_service=is_service,
                    tokens=0,
                    spend=0.0,
                    key_count=key_count.get(name, 0),
                ),
            )
            e.tokens += int(r.get("total_tokens") or 0)
            # Only commercial rows carry real money. A capacity estimate in a
            # column headed dollars is how the two get added together later.
            if r.get("cost_basis") != "derived_capacity":
                e.spend += float(r.get("total_cost_usd") or 0.0)

        # Largest first: the row a PMC is looking for is the one at the top.
        return sorted(acc.values(), key=lambda e: -e.tokens)

    async def person(self, identity: Identity, uid: str) -> Person:
        """One person, as this viewer may see them; the one authz decision for a person.

        A key's user is its creator, so one question to LiteLLM lists all of
        a person's keys, service keys included, and that list is also what
        the decision needs: a PMC member stands toward a person through the
        projects the person holds keys in. The person themself and a site
        admin see everything. Anyone with no shared project is refused;
        the uid itself is no secret, every committer's is public.
        """
        keys = await self._backend.keys.find(user=uid, size=100)
        if identity.uid == uid or identity.is_site_admin:
            return Person(uid, identity, keys, None, self._backend)
        shared = frozenset(k.project for k in keys if k.project and identity.admin_of(k.project))
        if not shared:
            raise AuthzError(f"{identity.uid} shares no project with {uid}")
        return Person(uid, identity, [k for k in keys if k.project in shared], shared, self._backend)

    # The home page's two questions about a person's progress: has a key,
    # has made a request. Each asks LiteLLM for one record, not the list.
    async def has_keys(self, identity: Identity) -> bool:
        return bool(await self._backend.keys.find(user=identity.uid, size=1, limit=1))

    async def has_requests(self, identity: Identity) -> bool:
        return await self._backend.metering.has_requests(identity.uid)

    async def create_approved_key(self, identity: Identity, request_id: str) -> CreatedKey:
        """Exercise an approval: create the key, consume the approval.

        An admin approved the RIGHT to create a key with fixed parameters.
        The requester creates it and sees the secret once, so it never passes
        through the admin -- there is no moment where a credential sits in a
        message somewhere.

        Four things are checked rather than trusted to the UI, because this
        takes a request id from a form post: the approval belongs to the
        caller, it is approved, it has not been used, and it has not lapsed.

        The key is created with the APPROVED parameters, never with anything
        the form carries. A form that could name its own tier would make the
        approval decorative.
        """
        req = await self._backend.requests.find(request_id)
        if req is None or req.requester != identity.uid:
            # Same message either way: whether a request exists is not
            # something a stranger should be able to probe for.
            raise AuthzError("No such approval.")
        if not req.is_actionable():
            if req.consumed_at:
                raise AuthzError("That approval has already been used.")
            if req.is_expired():
                raise AuthzError("That approval has expired. Please request again.")
            raise AuthzError("That request has not been approved.")

        granted = {**req.wanted, **req.granted}
        tier = granted.get("tier") or TIER_SERVICE
        if tier not in TIERS:
            # request_key validates this before it is stored, so a bad tier
            # here means the stored record is wrong, not the form. Minting a
            # key on the defaults under a name no page lists is the one
            # outcome worth refusing.
            raise AuthzError(f"There is no {tier} tier.")
        created = await self._backend.keys.create(
            # A key for no project goes in the pretend project for its tier.
            project=req.project or pretend_project(tier),
            purpose=granted.get("purpose") or "",
            user=identity.uid,
            tier=tier,
            token_cap=int(granted.get("token_cap") or 0) or None,
        )

        # Consumed AFTER the key exists. The other order burns the approval
        # on a failed creation and leaves the person with nothing and no way
        # to retry.
        req.consume()
        await self._backend.requests.save(req)
        return created

    async def list_service_keys(self, identity: Identity, project: str | None = None) -> list[KeyInfo]:
        """The service keys of one project, to its PMC; of the whole fleet, to a site admin.

        With no project, every service key there is, projectless ones
        included: an admin's own memberships have no say in what they see.
        """
        if project is None:
            if not identity.is_site_admin:
                raise AuthzError("Only a site admin sees every project's service keys.")
            keys = await self._backend.keys.find()
        else:
            if not identity.admin_of(project):
                raise AuthzError(f"{identity.uid} is not a PMC admin of {project}")
            keys = await self._backend.keys.find(project=project)
        return [k for k in keys if k.is_service]

    @require_member
    async def create_personal_key(
        self,
        identity: Identity,
        project: str,
        purpose: str,
    ) -> CreatedKey:
        purpose = (purpose or "").strip()
        return await self._backend.keys.create(
            project=project,
            purpose=purpose,
            user=identity.uid,
            # A person's key in a project draws on the project's share.
            tier=TIER_PROJECT,
        )

    @require_admin
    async def create_service_key(
        self,
        identity: Identity,
        project: str,
        purpose: str,
    ) -> CreatedKey:
        """A PMC member's key for a project's scripts, made directly rather than by approval.

        The creator is the key's user, as on every key: who saw the secret
        and who to ask about it. The project's PMC owns the key all the same
        (revoke_key).
        """
        purpose = (purpose or "").strip()
        return await self._backend.keys.create(
            project=project,
            purpose=purpose,
            user=identity.uid,
            # No person at the keyboard: this is what the service tier is for.
            tier=TIER_SERVICE,
        )

    async def revoke_key(self, identity: Identity, token_id: str) -> KeyInfo:
        """Revoke a key the caller may revoke, and return the key that was revoked."""
        token_id = (token_id or "").strip()
        if not token_id:
            raise AuthzError("key id required")
        # Find the key first; whether the caller may revoke it comes after.
        keys = await self._backend.keys.find(size=100)
        match = next((k for k in keys if k.token_id == token_id), None)
        if match is None:
            mine = await self._backend.keys.find(user=identity.uid, size=100)
            match = next((k for k in mine if k.token_id == token_id), None)
        if match is None:
            raise AuthzError("key not found or not revocable")
        # Three who may: the key's own user; a site admin, for any key at
        # all; any PMC member of the key's project, not only whoever created
        # it. A credential the project owns and cannot stop -- because the
        # creator is away at 2am -- is the failure mode worth avoiding.
        if match.user == identity.uid:
            await self._backend.keys.delete(token_id)
            _log_revocation(identity, match, "own key")
            return match
        if identity.is_site_admin:
            await self._backend.keys.delete(token_id)
            _log_revocation(identity, match, "site admin")
            return match
        if match.project and identity.admin_of(match.project):
            await self._backend.keys.delete(token_id)
            _log_revocation(identity, match, f"PMC member of {match.project}")
            return match
        # Same words as the not-found case above. Two different messages told
        # the caller which of the two it was, and "it exists but is not yours"
        # is a fact about someone else's key. "Not revocable" is true of both
        # and of nothing else, which is the pattern create_approved_key
        # already follows with "No such approval."
        raise AuthzError("key not found or not revocable")

    @require_admin
    async def project_activity(self, identity: Identity, project: str, *, days: int = 7) -> list[dict]:
        return await self._backend.metering.rows(project, days=days)
