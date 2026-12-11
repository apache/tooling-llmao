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

"""A page that cannot be shown bounces the person somewhere with a flash.

Three ways out of a page: @asfquart.auth.require refuses before the handler
runs (the AuthenticationFailed handler), the handler raises something @page
catches (a redirect), and the handler raises something nothing catches (the
500 handler).
"""

import asyncio
import logging
import pathlib
import types

import asfquart
import asfquart.auth
import asfquart.session

from llmao import auth
from llmao.proxy.errors import BackendRequestError, BackendUnavailableError
from llmao.seam import AuthzError

THIS_DIR = pathlib.Path(__file__).resolve().parent.parent


def _app():
    if asfquart.APP is None:
        asfquart.construct(
            "llmao", app_dir=str(THIS_DIR), cfg_file="config.yaml.example", oauth=False, force_login=False
        )
    import pages

    return pages


def _signed_in(monkeypatch, *, pmcs=(), root=False):
    async def read(*_a, **_kw):
        return asfquart.session.ClientSession(
            {"uid": "someone", "pmcs": list(pmcs), "projects": ["tooling"], "isRoot": root}
        )

    monkeypatch.setattr(asfquart.session, "read", read)


def _nobody(monkeypatch):
    async def read(*_a, **_kw):
        return None

    monkeypatch.setattr(asfquart.session, "read", read)


async def _get(path, *, session=None, **headers):
    client = _app().APP.test_client()
    if session:
        async with client.session_transaction() as sess:
            sess.update(session)
    response = await client.get(path, headers=headers)
    async with client.session_transaction() as sess:
        flashes = list(sess.get("_flashes", []))
    return response, flashes


async def _post(path, form, **headers):
    client = _app().APP.test_client()
    response = await client.post(path, form=form, headers=headers)
    async with client.session_transaction() as sess:
        flashes = list(sess.get("_flashes", []))
    return response, flashes


REFUSED = ("warning", auth.LlmaoRequirements.E_NOT_SITE_ADMIN)


def test_a_caught_refusal_is_a_redirect_not_a_500(monkeypatch):
    _signed_in(monkeypatch)
    response, flashes = asyncio.run(_get("/admin/capacity"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert flashes == [REFUSED]


def test_the_admin_requirement_is_declared_at_the_route_so_a_post_never_reaches_its_handler(monkeypatch):
    _signed_in(monkeypatch)
    response, flashes = asyncio.run(_post("/do-add-deployment", {"name": "x"}, Referer="http://localhost/models"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/models"
    assert flashes == [REFUSED]


def test_the_tiers_page_is_an_admin_page_too(monkeypatch):
    _signed_in(monkeypatch)
    response, flashes = asyncio.run(_get("/admin/tiers"))
    assert response.status_code == 302
    assert flashes == [REFUSED]


def test_an_admin_operating_as_a_normal_user_is_refused_like_anyone(monkeypatch):
    _signed_in(monkeypatch, root=True)
    response, flashes = asyncio.run(_get("/admin/capacity", session={auth.AS_USER: "someone"}))
    assert response.status_code == 302
    assert flashes == [REFUSED]


def _service_keys_raising(monkeypatch, error):
    """A seam whose service-key listing fails with `error`, and whose LiteLLM is otherwise down.

    The page chrome asks the seam for the work count and the notices; with
    LiteLLM down those degrade too, which is the state being tested.
    """

    async def list_service_keys(*_a, **_kw):
        raise error

    async def down(*_a, **_kw):
        raise BackendUnavailableError("the LiteLLM backend is unreachable")

    seam = types.SimpleNamespace(list_service_keys=list_service_keys, work_count=down, notices=down)
    monkeypatch.setattr(_app().APP, "seam", seam, raising=False)


def test_litellm_being_unavailable_degrades_the_page(monkeypatch):
    """A page degrades on BackendUnavailableError: it renders, and says what it could not read."""
    _signed_in(monkeypatch, root=True)
    _service_keys_raising(monkeypatch, BackendUnavailableError("LiteLLM admin error 503: down"))
    response, _ = asyncio.run(_get("/keys/other"))
    assert response.status_code == 200
    body = asyncio.run(response.get_data(as_text=True))
    # The flash is rendered into the page, so it is in the body, not left in the session.
    assert "LiteLLM admin error 503: down" in body
    assert "No service keys yet" in body


def test_a_request_litellm_refused_is_not_caught_by_the_page(monkeypatch, caplog):
    """BackendRequestError is a bug of ours: no page swallows it as 'unavailable'.

    It reaches the 500 handler, which logs the traceback and says so, and
    never renders a page that looks right with made-up zeros in it.
    """
    _signed_in(monkeypatch, root=True)
    _service_keys_raising(monkeypatch, BackendRequestError("LiteLLM admin error 422: size"))
    with caplog.at_level(logging.ERROR):
        response, flashes = asyncio.run(_get("/keys/other"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert flashes == [("danger", "Something went wrong on that page. It has been logged.")]
    assert any(r.exc_info and isinstance(r.exc_info[1], BackendRequestError) for r in caplog.records)


def test_nobody_signed_in_is_sent_home_with_the_reason(monkeypatch):
    _nobody(monkeypatch)
    response, flashes = asyncio.run(_get("/admin"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert flashes == [("warning", asfquart.auth.Requirements.E_NOT_LOGGED_IN)]


def test_an_api_client_refused_gets_asfquart_s_plain_403_not_a_redirect():
    pages = _app()

    async def run():
        async with pages.APP.test_request_context("/v1/projects/tooling/usage"):
            response = await pages._refused(asfquart.auth.AuthenticationFailed("no"))
            return response.status_code, response.content_type, await response.get_data(as_text=True)

    status, content_type, body = asyncio.run(run())
    assert status == 403
    assert content_type.startswith("text/plain")
    assert body == "no"


def test_a_refusal_goes_back_to_the_page_the_person_came_from(monkeypatch):
    _signed_in(monkeypatch)
    response, _flashes = asyncio.run(_get("/admin/capacity", Referer="http://localhost/admin"))
    assert response.headers["Location"] == "/admin"


def test_a_refusal_straight_after_login_goes_home_not_back_to_the_callback(monkeypatch):
    # asfquart's callback forwards with a Refresh header, so the Referer is
    # the callback URL. /auth without its arguments answers the session as JSON.
    _signed_in(monkeypatch)
    response, _flashes = asyncio.run(_get("/admin/capacity", Referer="http://localhost/auth?code=abc&state=def"))
    assert response.headers["Location"] == "/"


def test_an_api_client_gets_a_json_500_not_a_web_page():
    pages = _app()

    async def run():
        async with pages.APP.test_request_context("/v1/projects/tooling/usage"):
            response, status = await pages._server_error(None)
            return status, await response.get_json()

    status, body = asyncio.run(run())
    assert status == 500
    assert body["error"] == {
        "message": "internal error in gateway; check the server log",
        "type": "llmao_error",
        "code": 500,
    }


def test_an_uncaught_exception_goes_home_with_a_flash(monkeypatch):
    pages = _app()
    _signed_in(monkeypatch)
    monkeypatch.setitem(pages.APP.config, "PROPAGATE_EXCEPTIONS", False)

    async def broken(_title):
        raise RuntimeError("an application bug")

    monkeypatch.setattr(pages, "basic_info", broken)
    # A page anyone signed in may see: an admin page would refuse before reaching the bug.
    response, flashes = asyncio.run(_get("/u/someone"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert flashes == [("danger", "Something went wrong on that page. It has been logged.")]


def test_my_keys_is_the_person_page_for_oneself(monkeypatch):
    _signed_in(monkeypatch)
    response, flashes = asyncio.run(_get("/keys"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/u/someone"
    assert flashes == []


def test_a_person_page_the_viewer_has_no_standing_for_sends_them_home_with_the_reason(monkeypatch):
    _signed_in(monkeypatch)

    async def person(identity, uid):
        raise AuthzError(f"{identity.uid} shares no project with {uid}")

    monkeypatch.setattr(_app().APP, "seam", types.SimpleNamespace(person=person), raising=False)
    response, flashes = asyncio.run(_get("/u/alice"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert flashes == [("warning", "someone shares no project with alice")]


def test_the_home_page_failing_does_not_bounce_to_itself(monkeypatch):
    pages = _app()
    monkeypatch.setitem(pages.APP.config, "PROPAGATE_EXCEPTIONS", False)

    async def broken(_title):
        raise RuntimeError("an application bug")

    monkeypatch.setattr(pages, "basic_info", broken)
    response, _flashes = asyncio.run(_get("/"))
    assert response.status_code == 500
