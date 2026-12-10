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

"""The seam, against the in-memory stand-in for LiteLLM (tests/mock_backend.py).

Who may do what, and how the seam puts together what the managers give it:
keys, the project list and a project's overview. Nothing here reaches
LiteLLM or needs a signed-in session.
"""

import asyncio
import time

import pytest
from box import Box

from llmao.proxy.client import (
    GRANTOR_FREE_TIER,
    PRETEND_PROJECTS,
    PROJECT_FREE_TIER,
    PROJECT_SERVICE,
    AccessRequestManager,
    BackendUnavailableError,
    LogManager,
    MemoryStore,
    SkewManager,
    pretend_project,
    resolve_budget_duration,
)
from llmao.seam import AuthzError, Identity, Seam
from tests.fake_transport import fake_memory
from tests.mock_backend import MockBackend


def _cfg():
    return Box(
        {
            "litellm": {
                "base_url": "http://127.0.0.1:4000",
                "master_key": "sk-test",
                "request_timeout_s": 30,
            },
            "budgets": {
                "default_team_budget_usd": 100.0,
                "duration": "30d",
            },
            "site_admins": ["root"],
            "models_path": "models.yaml",
        }
    )


def _seam():
    cfg = _cfg()
    backend = MockBackend(cfg)
    return Seam(cfg, backend), cfg, backend


def _seed_usage(backend: MockBackend, project: str, cost: float = 0.01) -> None:
    backend._data.setdefault("usage", []).append(
        {
            "ts": time.time(),
            "project": project,
            "model": "selfhost/gemma4-26b",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cost_usd": cost,
        }
    )
    teams = backend._data.setdefault("teams", {})
    if project in teams:
        teams[project]["spend"] = round(teams[project].get("spend", 0.0) + cost, 6)


def test_cfg_dotted_access():
    cfg = Box(
        {
            "litellm": {"base_url": "http://llm:4000", "master_key": "sk-x"},
            "budgets": {"default_team_budget_usd": 50, "duration": "7d"},
            "site_admins": ["alice"],
        }
    )
    assert cfg.litellm.base_url == "http://llm:4000"
    assert cfg.budgets.default_team_budget_usd == 50
    assert cfg.site_admins == ["alice"]


def test_create_key_provisions_project_team():
    """create_key ensures project team exists (mock: team_id == project)."""

    async def run():
        seam, cfg, _ = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        assert await seam.team_status(ident, "airflow") is None
        created = await seam.create_personal_key(ident, "airflow", "cli")
        assert created.info.project == "airflow"
        assert created.info.team_id == "airflow"
        info = await seam.team_status(ident, "airflow")
        assert info is not None
        assert info.team_id == "airflow"
        assert info.max_budget == float(cfg.budgets.default_team_budget_usd)

    asyncio.run(run())


def test_personal_key_create_list_revoke_mock():
    async def run():
        seam, _, _ = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        created = await seam.create_personal_key(ident, "airflow", "laptop-cli")
        assert created.secret.startswith("sk-")
        assert created.info.purpose == "laptop-cli"
        assert created.info.project == "airflow"
        assert created.info.user == "jdoe"
        assert created.info.tier == "project"
        assert not created.info.is_service
        keys = (await seam.person(ident, ident.uid)).keys
        assert len(keys) == 1
        await seam.revoke_key(ident, keys[0].token_id)
        assert (await seam.person(ident, ident.uid)).keys == []

    asyncio.run(run())


def test_a_service_key_carries_its_creator_as_its_user():
    """Who saw the secret is the key's user, on a service key as on any other; its tier makes it service."""

    async def run():
        seam, _, _ = _seam()
        admin = Identity(uid="chair", projects=[], committees=["airflow"])
        created = await seam.create_service_key(admin, "airflow", "INFRA-123-ci")
        assert created.info.is_service
        assert created.info.tier == "service"
        assert created.info.user == "chair"
        assert created.info.project == "airflow"
        assert created.info.purpose == "INFRA-123-ci"
        listed = await seam.list_service_keys(admin, "airflow")
        assert [k.user for k in listed] == ["chair"]
        # And it is among the keys the creator made.
        assert [k.purpose for k in (await seam.person(admin, admin.uid)).keys] == ["INFRA-123-ci"]

    asyncio.run(run())


def test_service_keys_of_the_whole_fleet_are_a_site_admins_view():
    """One listing, no project loop: the admin's own memberships have no say in what they see."""

    async def run():
        seam, _, _ = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        chair = Identity(uid="chair", projects=[], committees=["airflow"])
        other = Identity(uid="other", projects=[], committees=["maven"])
        await seam.create_service_key(chair, "airflow", "ci")
        await seam.create_service_key(other, "maven", "release-bot")
        await seam.create_personal_key(chair, "airflow", "laptop")
        # Only service keys, from every project, though root is in none.
        assert sorted(k.purpose for k in await seam.list_service_keys(root)) == ["ci", "release-bot"]
        # A PMC member sees their project's, and nothing fleet-wide.
        assert [k.purpose for k in await seam.list_service_keys(chair, "airflow")] == ["ci"]
        with pytest.raises(AuthzError):
            await seam.list_service_keys(chair)
        with pytest.raises(AuthzError):
            await seam.list_service_keys(chair, "maven")

    asyncio.run(run())


def test_a_person_is_seen_in_full_by_themself_and_a_site_admin_and_in_slice_by_a_pmc():
    """The one standing decision for a person, and the scope it fixes on every read."""

    async def run():
        seam, _, backend = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        chair = Identity(uid="chair", projects=[], committees=["airflow"])
        alice = Identity(uid="alice", projects=["airflow", "maven"], committees=["maven"])
        stranger = Identity(uid="stranger", projects=["spark"], committees=["spark"])
        in_airflow = await seam.create_personal_key(alice, "airflow", "laptop")
        in_maven = await seam.create_personal_key(alice, "maven", "desk")
        service = await seam.create_service_key(alice, "maven", "release-bot")
        backend.set_key_usage(in_airflow.info.token_id, 10)
        backend.set_key_usage(in_maven.info.token_id, 20)
        backend.set_key_usage("someone-elses-token", 99)

        # Herself: everything, service key included; the allowance is hers to see.
        me = await seam.person(alice, "alice")
        assert me.is_self and me.in_full
        assert sorted(k.purpose for k in me.keys) == ["desk", "laptop", "release-bot"]
        assert (await me.allowance()).user == "alice"
        assert await me.key_usage() == {
            in_airflow.info.token_id: 10,
            in_maven.info.token_id: 20,
            "someone-elses-token": 99,
        }
        assert [p.name for p in await me.project_usage()] == ["airflow", "maven"]

        # A site admin in none of her projects: the same view, but not her approvals.
        seen = await seam.person(root, "alice")
        assert seen.in_full and not seen.is_self
        assert sorted(k.purpose for k in seen.keys) == ["desk", "laptop", "release-bot"]
        assert (await seen.allowance()).user == "alice"
        assert seen.key_approvals([]) == []

        # The airflow chair: only what alice does in airflow. No allowance, no requests.
        sliced = await seam.person(chair, "alice")
        assert not sliced.in_full and sliced.scope == frozenset({"airflow"})
        assert [k.purpose for k in sliced.keys] == ["laptop"]
        assert await sliced.key_usage() == {in_airflow.info.token_id: 10}
        assert await sliced.allowance() is None
        assert await sliced.requests() == []
        assert [p.name for p in await sliced.project_usage()] == ["airflow"]

        # Nobody in common: refused, and the key list never reaches them.
        with pytest.raises(AuthzError, match="shares no project"):
            await seam.person(stranger, "alice")
        # A person with no keys at all is still visible to themself and to root.
        assert (await seam.person(stranger, "stranger")).keys == []
        assert (await seam.person(root, "nobody")).keys == []
        with pytest.raises(AuthzError):
            await seam.person(chair, "nobody")

    asyncio.run(run())


def test_who_may_revoke_a_key():
    """Its user; a site admin, any key; a PMC member, any key of their project."""

    async def run():
        seam, _, _ = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        chair = Identity(uid="chair", projects=[], committees=["airflow"])
        vice = Identity(uid="vice", projects=[], committees=["airflow"])
        alice = Identity(uid="alice", projects=["airflow"], committees=[])
        stranger = Identity(uid="stranger", projects=["maven"], committees=["maven"])
        service = await seam.create_service_key(chair, "airflow", "ci")
        personal = await seam.create_personal_key(alice, "airflow", "laptop")
        # A PMC member who did not create the service key may revoke it: the
        # project owns it. The same member may revoke a person's key there.
        with pytest.raises(AuthzError, match="not revocable"):
            await seam.revoke_key(stranger, service.info.token_id)
        assert (await seam.revoke_key(vice, service.info.token_id)).token_id == service.info.token_id
        assert (await seam.revoke_key(vice, personal.info.token_id)).token_id == personal.info.token_id
        # A site admin revokes a key in a project they are not in.
        other = await seam.create_personal_key(alice, "airflow", "desk")
        assert (await seam.revoke_key(root, other.info.token_id)).token_id == other.info.token_id
        assert (await seam.person(alice, alice.uid)).keys == []

    asyncio.run(run())


def test_team_status_requires_member():
    async def run():
        seam, _, _ = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        with pytest.raises(AuthzError):
            await seam.team_status(ident, "kafka")
        # Member of airflow may query; none provisioned yet.
        assert await seam.team_status(ident, "airflow") is None

    asyncio.run(run())


def test_activity_requires_pmc_admin():
    async def run():
        seam, _, backend = _seam()
        member = Identity(uid="jdoe", projects=["airflow"], committees=[])
        admin = Identity(uid="chair", projects=[], committees=["airflow"])
        backend._touch_team("airflow")
        _seed_usage(backend, "airflow")
        with pytest.raises(AuthzError):
            await seam.project_activity(member, "airflow")
        rows = await seam.project_activity(admin, "airflow")
        assert len(rows) == 1

    asyncio.run(run())


def test_site_admin_sees_any_project():
    async def run():
        seam, _, backend = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        backend._touch_team("airflow")
        _seed_usage(backend, "airflow")
        rows = await seam.project_activity(root, "airflow")
        assert len(rows) == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# The project list, and one project's overview
# ---------------------------------------------------------------------------


def test_resolve_budget_duration_prefers_raw_then_cfg():
    cfg = _cfg()
    assert resolve_budget_duration("7d", cfg) == "7d"
    assert resolve_budget_duration(None, cfg) == "30d"
    assert resolve_budget_duration("  ", cfg) == "30d"
    bad = Box({"budgets": {}})
    with pytest.raises(BackendUnavailableError):
        resolve_budget_duration(None, bad)


def test_list_projects_empty_membership():
    async def run():
        seam, _, _ = _seam()
        ident = Identity(uid="jdoe", projects=[], committees=[])
        assert await seam.list_projects_for(ident) == []

    asyncio.run(run())


def test_list_projects_ensures_team_and_budget():
    async def run():
        seam, cfg, backend = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        assert await backend.team_info("airflow") is None
        rows = await seam.list_projects_for(ident)
        assert len(rows) == 1
        r = rows[0]
        assert r.project == "airflow"
        assert r.is_steward is False
        assert r.max_budget == float(cfg.budgets.default_team_budget_usd)
        assert r.spend == 0.0
        assert r.remaining == r.max_budget
        assert r.pct_used == 0.0
        assert r.budget_duration == "30d"
        assert r.grantor == GRANTOR_FREE_TIER
        info = await backend.team_info("airflow")
        assert info is not None
        assert info.budget_duration == "30d"

    asyncio.run(run())


def test_list_projects_steward_flag():
    async def run():
        seam, _, _ = _seam()
        ident = Identity(
            uid="chair",
            projects=["kafka"],
            committees=["airflow"],
        )
        rows = await seam.list_projects_for(ident)
        by_name = {r.project: r for r in rows}
        assert by_name["airflow"].is_steward is True
        assert by_name["kafka"].is_steward is False
        assert sorted(by_name) == ["airflow", "kafka"]

    asyncio.run(run())


def test_overview_authz_outsider():
    async def run():
        seam, _, _ = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        with pytest.raises(AuthzError):
            await seam.project_overview(ident, "kafka")

    asyncio.run(run())


def test_overview_ensures_team():
    async def run():
        seam, cfg, backend = _seam()
        ident = Identity(uid="jdoe", projects=["airflow"], committees=[])
        ov = await seam.project_overview(ident, "airflow")
        assert ov.project == "airflow"
        assert ov.max_budget == float(cfg.budgets.default_team_budget_usd)
        assert ov.budget_duration == "30d"
        assert ov.grantor == GRANTOR_FREE_TIER
        assert ov.people_spend == 0.0
        assert ov.service_spend == 0.0
        assert ov.by_person == []
        assert ov.service_key_count == 0
        assert await backend.team_info("airflow") is not None

    asyncio.run(run())


def test_overview_people_service_keys_and_by_person():
    async def run():
        seam, _, backend = _seam()
        admin = Identity(uid="chair", projects=[], committees=["airflow"])
        alice = Identity(uid="alice", projects=["airflow"], committees=[])
        bob = Identity(uid="bob", projects=["airflow"], committees=[])

        k_alice = await seam.create_personal_key(alice, "airflow", "cli")
        k_bob1 = await seam.create_personal_key(bob, "airflow", "a")
        k_bob2 = await seam.create_personal_key(bob, "airflow", "b")
        k_auto = await seam.create_service_key(admin, "airflow", "ci")

        backend.set_key_spend(k_alice.info.token_id, 10.0)
        backend.set_key_spend(k_bob1.info.token_id, 3.0)
        backend.set_key_spend(k_bob2.info.token_id, 4.0)
        backend.set_key_spend(k_auto.info.token_id, 2.5)
        backend.set_team_spend("airflow", 50.0)

        # Member (non-steward) sees transparency.
        ov = await seam.project_overview(alice, "airflow")
        assert ov.is_steward is False
        assert ov.spend == 50.0
        assert ov.people_spend == 17.0
        assert ov.service_spend == 2.5
        # The chair's service key is its own row, not a person row of theirs.
        assert [p.uid for p in ov.by_person] == ["alice", "bob"]
        assert ov.by_person[0].spend == 10.0
        assert ov.by_person[0].key_count == 1
        assert ov.by_person[1].spend == 7.0
        assert ov.by_person[1].key_count == 2
        assert ov.service_key_count == 1
        assert ov.service_keys[0].user == "chair"
        assert ov.service_keys[0].spend == 2.5
        assert ov.grantor == GRANTOR_FREE_TIER

    asyncio.run(run())


def test_site_admin_overview_without_membership():
    async def run():
        seam, _, _ = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        # Not on list (all_projects empty)
        assert await seam.list_projects_for(root) == []
        ov = await seam.project_overview(root, "airflow")
        assert ov.project == "airflow"
        assert ov.is_steward is True  # site admin
        assert ov.grantor == GRANTOR_FREE_TIER

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Which tier a key is minted on
#
# The tier decides a key's rate limits, and those are the only control there
# is on self-hosted capacity. Minting used to default to the project tier,
# so a path that did not say got project limits whatever it was for.
# ---------------------------------------------------------------------------


def _minted_tier(backend):
    return backend._data["keys"][-1]["metadata"]["tier"]


def test_a_persons_project_key_is_on_the_project_tier():
    async def run():
        seam, _, backend = _seam()
        await seam.create_personal_key(Identity(uid="jdoe", projects=["airflow"], committees=[]), "airflow", "cli")
        assert _minted_tier(backend) == "project"

    asyncio.run(run())


def test_a_service_key_is_on_the_service_tier():
    """No person at the keyboard is what the service tier is for."""

    async def run():
        seam, _, backend = _seam()
        await seam.create_service_key(Identity(uid="chair", projects=[], committees=["airflow"]), "airflow", "ci")
        assert _minted_tier(backend) == "service"

    asyncio.run(run())


def test_a_key_request_cannot_name_a_tier_that_does_not_exist():
    """The tier comes from a form post and ends up deciding a key's limits."""

    async def run():
        seam, _, _ = _seam()
        ident = Identity(uid="jdoe", projects=[], committees=[])
        with pytest.raises(AuthzError, match="no platinum tier"):
            await seam.request_key(ident, purpose="ci", tier="platinum", reason="because")

    asyncio.run(run())


def test_an_admin_cannot_change_a_tier_that_does_not_exist():
    async def run():
        seam, _, _ = _seam()
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        with pytest.raises(AuthzError, match="no platinum tier"):
            await seam.set_tier(root, "platinum", rpm_limit=1)

    asyncio.run(run())


def test_a_committer_cannot_decide_a_request():
    """Reading the queue is admin-only; deciding has to be at least as tight.

    The route behind this one is decorated for authentication only, so a
    signed-in committer reaching decide_request is the whole exposure: it
    sets a project's token cap.
    """

    async def run():
        seam, _, backend = _seam()
        backend.requests = AccessRequestManager(MemoryStore(fake_memory()[0]))
        jdoe = Identity(uid="jdoe", projects=[], committees=[])
        req = await seam.request_key(jdoe, purpose="ci", tier="service", reason="because")
        with pytest.raises(AuthzError, match="limited to site admins"):
            await seam.decide_request(jdoe, req.id, approve=True)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# A key for no project
#
# It still has to be in a LiteLLM team. There are two pretend projects for
# that, one per kind of projectless key, so their usage can be told apart
# and their models restricted in one place.
# ---------------------------------------------------------------------------


def _approved_key(tier):
    """Ask for a projectless key on `tier`, have it approved, and create it."""

    async def run():
        seam, _, backend = _seam()
        # the mock has no requests of its own; the real manager will do
        backend.requests = AccessRequestManager(MemoryStore(fake_memory()[0]))
        jdoe = Identity(uid="jdoe", projects=[], committees=[])
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        req = await seam.request_key(jdoe, purpose="ci", tier=tier, reason="because")
        await seam.decide_request(root, req.id, approve=True)
        return (await seam.create_approved_key(jdoe, req.id)).info

    return asyncio.run(run())


def test_a_projectless_free_tier_key_goes_in_the_free_tier_project():
    assert _approved_key("free_tier").project == PROJECT_FREE_TIER


def test_a_projectless_service_key_goes_in_the_service_project():
    assert _approved_key("service").project == PROJECT_SERVICE


def test_a_service_key_made_by_approval_is_a_service_key_with_its_requester_as_user():
    """The bug of 2026-12: such a key was 'personal' by the no-user rule and no admin page listed it."""
    info = _approved_key("service")
    assert info.is_service
    assert info.user == "jdoe"
    assert not _approved_key("free_tier").is_service


def test_a_pretend_project_cannot_be_an_ldap_one():
    """LDAP names have no colon, which is what keeps these from colliding."""
    assert all(":" in name for name in PRETEND_PROJECTS)
    assert pretend_project("free_tier") == PROJECT_FREE_TIER
    assert pretend_project("service") == PROJECT_SERVICE


# ---------------------------------------------------------------------------
# Acknowledging
#
# The key comes from a form post and names a row to delete.
# ---------------------------------------------------------------------------


def _with_log():
    seam, _, backend = _seam()
    transport, store = fake_memory()
    backend.log = LogManager(MemoryStore(transport))
    backend.skew = SkewManager(MemoryStore(transport))
    return seam, backend, store


ALICE = Identity(uid="alice", projects=[], committees=[])
BOB = Identity(uid="bob", projects=[], committees=[])
ROOT = Identity(uid="root", projects=[], committees=[], is_site_admin=True)


def test_a_person_acknowledges_what_was_addressed_to_them():
    async def run():
        seam, backend, store = _with_log()
        await backend.log.note("a site admin revoked your key ci", user="alice")
        (entry,) = await seam.notices(ALICE)
        await seam.acknowledge(ALICE, entry.key)
        assert store == {}

    asyncio.run(run())


def test_nobody_acknowledges_what_was_addressed_to_someone_else():
    async def run():
        seam, backend, store = _with_log()
        await backend.log.note("yours", user="alice")
        await backend.log.note("for the admins")
        mine = next(k for k in store if ":user:alice:" in k)
        admins = next(k for k in store if ":admin:" in k)
        for who, key in ((BOB, mine), (ALICE, admins), (ROOT, mine)):
            with pytest.raises(AuthzError):
                await seam.acknowledge(who, key)
        assert len(store) == 2
        await seam.acknowledge(ROOT, admins)
        assert list(store) == [mine]

    asyncio.run(run())


def test_skew_cannot_be_acknowledged_away():
    """It goes when the work is done, and by no other route."""

    async def run():
        seam, backend, store = _with_log()
        await backend.skew.reconcile("key", {"t1": {"what": "limits differ"}})
        with pytest.raises(AuthzError):
            await seam.acknowledge(ROOT, "llmao:skew:key:t1")
        assert list(store) == ["llmao:skew:key:t1"]

    asyncio.run(run())


def test_a_person_is_shown_what_was_addressed_to_them_and_no_more():
    async def run():
        seam, backend, _ = _with_log()
        await backend.log.note("yours", user="alice")
        await backend.log.note("bob's", user="bob")
        await backend.log.note("for the admins")
        assert [n.what for n in await seam.notices(ALICE)] == ["yours"]
        assert [n.what for n in await seam.notices(BOB)] == ["bob's"]

    asyncio.run(run())


def test_a_site_admin_is_shown_the_admins_entries_as_well_as_their_own():
    """One list, because it is shown in one place."""

    async def run():
        seam, backend, _ = _with_log()
        await backend.log.note("yours", user="root")
        await backend.log.note("bob's", user="bob")
        await backend.log.note("for the admins")
        assert [n.what for n in await seam.notices(ROOT)] == ["yours", "for the admins"]

    asyncio.run(run())


def test_only_a_site_admin_reads_the_work_needed():
    async def run():
        seam, backend, _ = _with_log()
        await backend.skew.reconcile("key", {"t1": {"what": "limits differ"}})
        with pytest.raises(AuthzError):
            await seam.work_needed(ALICE)
        assert [n.subject for n in await seam.work_needed(ROOT)] == ["t1"]

    asyncio.run(run())


def test_work_is_counted_for_whoever_is_the_one_to_do_it():
    """A site admin answers for all of it; anyone else for what names them."""

    async def run():
        seam, backend, _ = _with_log()
        await backend.skew.reconcile(
            "key",
            {
                "t1": {"what": "limits differ from the service tier", "owner": "alice"},
                "t2": {"what": "no tier recorded", "owner": "alice"},
                "t3": {"what": "no tier recorded", "owner": "bob"},
            },
        )
        await backend.skew.reconcile("deployment", {"gemma": {"what": "not marked self-hosted"}})
        assert await seam.work_count(ALICE) == 2
        assert await seam.work_count(BOB) == 1
        assert await seam.work_count(ROOT) == 4
        assert await seam.work_count(Identity(uid="carol", projects=[], committees=[])) == 0

    asyncio.run(run())


def test_a_site_admin_puts_a_pretend_project_back_and_the_work_is_gone():
    async def run():
        seam, backend, store = _with_log()
        restricted = []

        async def restrict(project):
            restricted.append(project)

        backend.teams.restrict_pretend_project = restrict
        await backend.skew.reconcile("project", {PROJECT_FREE_TIER: {"what": "allows any model"}})

        for who, project in ((ALICE, PROJECT_FREE_TIER), (ROOT, "airflow")):
            with pytest.raises(AuthzError):
                await seam.restrict_pretend_project(who, project)
        assert restricted == [] and len(store) == 1

        await seam.restrict_pretend_project(ROOT, PROJECT_FREE_TIER)
        assert restricted == [PROJECT_FREE_TIER]
        assert store == {}

    asyncio.run(run())


def test_a_half_applied_capacity_approval_is_reported():
    """Cap raised, save failed: the queue must not be the only record.

    The request still reads as pending, so the queue invites a second
    decision on something that has half happened -- and a deny would leave
    the cap up. The save is what failed, so the record cannot carry this.
    """

    async def run():
        seam, _, backend = _seam()
        backend.requests = AccessRequestManager(MemoryStore(fake_memory()[0]))
        jdoe = Identity(uid="jdoe", projects=["tooling"], committees=["tooling"])
        root = Identity(uid="root", projects=[], committees=[], is_site_admin=True)
        req = await seam.request_capacity(jdoe, "tooling", token_cap=5_000_000, reason="growth")

        applied = []

        async def update_entitlement(project, **kw):
            applied.append((project, kw))

        backend.teams.update_entitlement = update_entitlement

        noted = []

        async def note(what, **detail):
            noted.append((what, detail))

        backend.log = Box(note=note)

        async def boom(_req):
            raise BackendUnavailableError("the LiteLLM backend is unreachable")

        backend.requests.save = boom

        with pytest.raises(BackendUnavailableError):
            await seam.decide_request(root, req.id, approve=True)

        assert applied == [("tooling", {"token_cap": 5000000})]
        assert len(noted) == 1
        what, detail = noted[0]
        assert "not recorded" in what
        assert detail["subject"] == f"half-applied-{req.id}"
        assert detail["token_cap"] == 5000000

    asyncio.run(run())
