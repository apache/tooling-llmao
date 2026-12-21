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

"""The project meters use distinct periods, even when recent activity is unavailable."""

import asyncio
import inspect
from unittest.mock import AsyncMock

from llmao.proxy.client import BackendUnavailableError, TeamInfo
from llmao.seam import Identity
from tests.test_keys_pages import _chrome, _pages, _render
from tests.test_page_bounce import _get, _signed_in
from tests.test_seam import _seam
from tests.test_usage import TODAY, YESTERDAY, _day, _entry, _usage


def _project(monkeypatch, window):
    pages = _pages()
    import api

    seam, _, backend = _seam()
    ident = Identity(uid="alice", projects=[], committees=["tooling"])
    for module in (pages, api):
        monkeypatch.setattr(module, "current_identity", AsyncMock(return_value=ident))
    monkeypatch.setattr(pages.APP, "seam", seam, raising=False)
    monkeypatch.setattr(seam, "project_requests", AsyncMock(return_value=[]))
    info = TeamInfo("team-tooling", 100, 80, "30d", token_cap=100, token_window_days=window)
    backend.teams.info = AsyncMock(return_value=info)
    backend.metering = _usage(
        [
            _day(date, {"opus": {"k": _entry(n, user="alice", project="tooling", spend=cost)}})
            for date, n, cost in [(TODAY, 10, 2), (YESTERDAY, 5, 4), ("2026-09-29", 41, 6), ("2026-09-28", 90, 50)]
        ]
    )
    return pages, api, backend


def test_project_page_and_api_agree_on_periods(monkeypatch):
    pages, api, backend = _project(monkeypatch, 14)
    data = asyncio.run(inspect.unwrap(pages.project_overview)(_chrome(), "tooling"))
    assert data.spend_pct == 80
    assert data.tokens_pct == 56
    html = _render("project.ezt", data)
    assert "$80.00" in html and "30d" in html
    assert "last 14 days (UTC)" in html and "$12.00" in html
    activity = asyncio.run(inspect.unwrap(api.project_usage)("tooling"))
    assert activity["token_window_days"] == 14
    assert activity["total_cost_usd"] == 12
    assert activity["entries"][0].total_tokens == 56
    budget = asyncio.run(inspect.unwrap(api.project_budget)("tooling"))
    assert budget["budget_duration"] == "30d"
    assert budget["remaining_usd"] == 20
    assert budget["token_cap"] == 100 and budget["token_window_days"] == 14
    # The weekly reports still cover just seven days, even with more days cached.
    assert asyncio.run(backend.metering.by_key("alice")) == {"k": 15}


def test_one_day_window_starts_at_utc_midnight(monkeypatch):
    pages, _, _ = _project(monkeypatch, 1)
    data = asyncio.run(inspect.unwrap(pages.project_overview)(_chrome(), "tooling"))
    assert data.window_h == "1 day"
    assert data.tokens_pct == 10
    assert data.members[0].spend_h == "$2.00"


def test_unavailable_activity_keeps_budget_and_does_not_claim_zero(monkeypatch):
    pages, _, backend = _project(monkeypatch, 14)
    backend.metering.rows = AsyncMock(side_effect=BackendUnavailableError("offline"))
    data = asyncio.run(inspect.unwrap(pages.project_overview)(_chrome(), "tooling"))
    html = _render("project.ezt", data)
    assert "$80.00" in html and data.spend_pct == 80
    assert "No usage" not in html and "Project capacity used" not in html


def test_budget_reset_does_not_reset_rolling_usage(monkeypatch):
    pages, _, backend = _project(monkeypatch, 14)
    backend.teams.info.return_value.spend = 0
    data = asyncio.run(inspect.unwrap(pages.project_overview)(_chrome(), "tooling"))
    assert data.spend_pct == 0 and data.spend_h == "$0.00"
    assert data.tokens_pct == 56 and data.members[0].spend_h == "$12.00"


def test_no_activity_uses_configured_window(monkeypatch):
    pages, _, backend = _project(monkeypatch, 14)
    backend.metering = _usage([])
    data = asyncio.run(inspect.unwrap(pages.project_overview)(_chrome(), "tooling"))
    assert "No usage recorded in the last 14 days" in _render("project.ezt", data)


def test_missing_team_redirects_before_loading_project_activity(monkeypatch):
    pages, api, backend = _project(monkeypatch, 14)
    _signed_in(monkeypatch)
    backend.teams.info.return_value = None
    monkeypatch.setattr(pages, "_work_pointer", AsyncMock(return_value=None))
    monkeypatch.setattr(pages, "_notice_rows", AsyncMock(return_value=[]))
    usage = AsyncMock(return_value=[])
    monkeypatch.setattr(pages.APP.seam, "project_usage", usage)
    response, flashes = asyncio.run(_get("/projects/tooling"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/projects"
    assert flashes == [("warning", "Project not found.")]
    usage.assert_not_awaited()
    pages.APP.seam.project_requests.assert_not_awaited()
    assert asyncio.run(inspect.unwrap(api.project_budget)("tooling"))["provisioned"] is False
