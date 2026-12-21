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

"""The two key tables render, from rows the page's own helper produced.

/keys and /keys/other both died on `result.keys = _key_rows(...)`: Box
refuses an attribute named after a dict method, nothing catches BoxKeyError,
and the 500 handler bounced the person home with a flash. Every test passed
throughout, because nothing rendered either template.

These tests go through `pages._key_rows` rather than hand-built rows, so the
row shape is the real one and a field the template reads cannot quietly stop
being produced.
"""

import io
import pathlib

import ezt
import pytest
from box import Box

from llmao.proxy.client import KeyInfo

THIS_DIR = pathlib.Path(__file__).resolve().parent.parent


def _pages():
    import asfquart

    if asfquart.APP is None:
        asfquart.construct(
            "llmao", app_dir=str(THIS_DIR), cfg_file="config.yaml.example", oauth=False, force_login=False
        )
    import pages

    return pages


def _chrome(**fields):
    """What header, footer, flashes and admin-nav read on every page."""
    base = Box(
        title="My Keys",
        nav="keys",
        admin_nav="keys",
        login_back="/keys",
        uid="someone@example.apache.org",
        name="Some One",
        is_site_admin=ezt.boolean(False),
        admin_at_heart=ezt.boolean(False),
        as_user=ezt.boolean(False),
        commit="deadbeef",
        repo="https://github.com/apache/tooling-llmao",
        restarted_at="2026-11-25 18:30 UTC",
        restarted_ago="1h ago",
        flashes=[],
        notices=[],
        work=None,
    )
    base.update(fields)
    return base


def _render(template_name, data):
    buf = io.StringIO()
    template = ezt.Template(
        str(THIS_DIR / "templates" / template_name), compress_whitespace=0, base_format=ezt.FORMAT_HTML
    )
    template.generate(buf, data)
    return buf.getvalue()


def _personal_key(**over):
    fields = dict(
        token_id="tok-personal",  # noqa: S106 -- an id, not a secret
        project="tooling",
        user="someone",
        purpose="laptop",
        team_id="team-1",
        spend=1.5,
        max_budget=10.0,
        created_at="2026-11-01T00:00:00Z",
        last_used="2026-11-24T00:00:00Z",
    )
    fields.update(over)
    return KeyInfo(**fields)


def _service_key(**over):
    fields = dict(
        token_id="tok-service",  # noqa: S106 -- an id, not a secret
        project="tooling",
        user="akm",
        purpose="gofannon",
        team_id="team-1",
        spend=0.25,
        max_budget=None,
        created_at="2026-11-02T00:00:00Z",
        last_used=None,
        tier="service",
    )
    fields.update(over)
    return KeyInfo(**fields)


def _person_page(*, subject="someone", is_self=True, in_full=True, scope_h=None, **fields):
    """The person page's own fields, as person_page sets them, over the chrome."""
    data = _chrome(
        subject=subject,
        after_path=f"/u/{subject}",
        is_self=ezt.boolean(is_self),
        in_full=ezt.boolean(in_full),
        scope_h=scope_h,
        has_project_keys=ezt.boolean(False),
        allowance=None,
        projects=[],
        approvals=[],
        requests=[],
    )
    data.update(fields)
    return data


def test_my_keys_table_renders_a_personal_key():
    pages = _pages()
    rows = pages._key_rows([_personal_key()], after_path="/u/someone", used_by_token={"tok-personal": 12345})
    data = _person_page(has_project_keys=ezt.boolean(True))
    data["keys"] = rows
    html = _render("keys.ezt", data)
    assert "My Keys" in html and "Create key" in html and "Request a key" in html
    assert "laptop" in html
    assert "tok-personal" in html
    # The used column came from used_by_token rather than the dash.
    assert "—" not in html.split("laptop")[1].split("</tr>")[0]
    # Revoking and requesting land back on this page, not a fixed address.
    assert 'name="after_path" value="/u/someone"' in html


@pytest.mark.parametrize("template", ["keys.ezt", "keys_other.ezt"])
def test_only_site_admins_see_the_rate_limits_for_each_key(template):
    pages = _pages()
    data = _person_page(is_self=False, can_create_service_key=ezt.boolean(True))
    key = _service_key if template == "keys_other.ezt" else _personal_key
    data["keys"] = pages._key_rows(
        [
            key(purpose="existing", rpm_limit=30, tpm_limit=90000, max_parallel_requests=2),
            key(purpose="partial", rpm_limit=0),
            key(purpose="unknown"),
        ]
    )
    html = _render(template, data)
    assert "Key rate limits" not in html and "requests/min" not in html

    data.is_site_admin = ezt.boolean(True)
    html = _render(template, data)
    assert "Key rate limits" in html
    assert "30 requests/min · 90,000 tokens/min · 2 concurrent" in html.split("existing")[1].split("</tr>")[0]
    partial = html.split("partial")[1].split("</tr>")[0]
    assert "0 requests/min" in partial and "tokens/min" not in partial and "concurrent" not in partial
    assert '<td class="small">—</td>' in html.split("unknown")[1].split("</tr>")[0]


def test_my_keys_table_renders_when_there_are_none():
    pages = _pages()
    data = _person_page()
    data["keys"] = pages._key_rows([])
    html = _render("keys.ezt", data)
    assert "No personal keys yet" in html


def test_a_pmc_member_sees_the_slice_and_none_of_the_buttons_that_are_not_theirs():
    pages = _pages()
    data = _person_page(subject="alice", is_self=False, in_full=False, scope_h="airflow")
    data["keys"] = pages._key_rows([_personal_key(user="alice")], after_path="/u/alice")
    html = _render("keys.ezt", data)
    assert '<h1 class="h3 mb-0">Keys for alice</h1>' in html
    assert "projects you administer: airflow" in html
    assert "Revoke" in html, "a PMC member may revoke a key of their project"
    for not_theirs in ("Create key", "Request a key", "My requests", "My draw"):
        assert not_theirs not in html, not_theirs


def test_a_site_admin_sees_everything_and_is_told_so():
    pages = _pages()
    data = _person_page(subject="alice", is_self=False, in_full=True)
    data["keys"] = pages._key_rows([])
    html = _render("keys.ezt", data)
    assert "You see all of it as a site admin" in html
    assert "No keys." in html
    assert "Create key" not in html and "Request a key" not in html


def test_service_keys_table_renders_a_service_key():
    pages = _pages()
    projectless = _service_key(token_id="tok-free", project="llmao:project:service", user="vishy", purpose="triage")  # noqa: S106
    rows = pages._key_rows([_service_key(), projectless], after_path="/keys/other")
    data = _chrome(title="Service keys", can_create_service_key=ezt.boolean(True))
    data["keys"] = rows
    html = _render("keys_other.ezt", data)
    assert "gofannon" in html
    assert "tok-service" in html
    # The creator is who saw the secret and who to ask, so it must show.
    assert "akm" in html
    # A key with no project says so, rather than naming the pretend project.
    assert "llmao:project:service" not in html
    assert "service, no project" in html
    assert "vishy" in html


def test_service_keys_table_renders_when_there_are_none():
    pages = _pages()
    data = _chrome(title="Service keys", can_create_service_key=ezt.boolean(False))
    data["keys"] = pages._key_rows([])
    html = _render("keys_other.ezt", data)
    assert "No service keys" in html
