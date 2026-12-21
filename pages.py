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

"""HTML pages and static file routes for llmao (STeVe-style)."""

from __future__ import annotations

import datetime as dt
import functools
import io
import json
import logging
import pathlib
import re
import shutil
from collections import Counter
from urllib.parse import quote, urlsplit

import asfquart
import asfquart.auth
import asfquart.generics
import asfquart.session
import asfquart.utils
import cmarkgfm
import ezt
import quart
from asfpy.stopwatch import Stopwatch
from box import Box
from cmarkgfm.cmark import Options
from dunamai import Version

from llmao import auth, fmt
from llmao.access_requests import APPROVAL_TTL_DAYS
from llmao.auth import LlmaoRequirements, current_identity, identity_from_session
from llmao.deployment import (
    AVAILABLE,
    AWAITING,
    CONFIGURED,
    DEGRADED,
    EXTERNAL,
    FOREIGN,
    HEALTHY,
    LOADING,
    MIXED,
    PRIVATE,
    REJECTED,
    SKEW_IN_LITELLM_NOT_IN_CONFIG,
    SKEW_PHRASE,
    STALLED,
    UNAVAILABLE,
    UNHEALTHY,
)
from llmao.fleet import (
    ORPHAN_PASSES,
    add_refusal,
    fetch_detail,
    orphan_refusal,
    remove_refusal,
)
from llmao.models import VllmRecipe, catalog, load_models, model_available_for, model_in_service, ux_models
from llmao.planning import Advisor, days_to_read, summarise_capacity, summarise_demand, summarise_spend
from llmao.prompt_log import log_dir
from llmao.proxy.client import (
    PRETEND_PROJECTS,
    TIER_FREE,
    TIERS,
    BackendUnavailableError,
    KeyInfo,
    pinned_litellm_version,
)
from llmao.seam import AuthzError

# Replica summary order: the calm states first, the ones needing attention last.
_REPLICA_ORDER = (HEALTHY, LOADING, AWAITING, "no deployment", "pending", UNHEALTHY, STALLED, REJECTED, FOREIGN)

APP = asfquart.APP

_LOGGER = logging.getLogger(__name__)

THIS_DIR = pathlib.Path(__file__).resolve().parent
TEMPLATES = THIS_DIR / "templates"
STATICDIR = THIS_DIR / "static"

REPO_URL = "https://github.com/apache/tooling-llmao"
# Import is process start: create_app loads this module once, and a restart is a new process.
RESTARTED_AT = dt.datetime.now(dt.UTC)
# Read once, for the same reason: the commit this process loaded is the one it is running,
# whatever is checked out since. Asking git per request also blocked the event loop.
COMMIT = Version.from_git().commit

# STeVe-style flash helpers (Bootstrap alert categories).
flash_success = functools.partial(quart.flash, category="success")
flash_danger = functools.partial(quart.flash, category="danger")
flash_warning = functools.partial(quart.flash, category="warning")


def _render(template_name: str, data) -> str:
    return asfquart.utils.render(APP.load_template(TEMPLATES / template_name), data)


@APP.errorhandler(404)
async def _not_found(error):
    if quart.request.path.startswith("/v1/"):
        return error
    doc = help_article("404")
    if doc is None:
        return error
    result = await basic_info(doc.title)
    return _render("help.ezt", _help_data(result, doc)), 404


@APP.errorhandler(500)
async def _server_error(_error):
    """An exception nothing caught: an application bug, by design.

    Quart has already logged it with the traceback by the time this runs
    (and in tests it propagates instead, so nothing is hidden there). The
    person gets a flash and the home page, not a bare "Internal Server
    Error". The home page itself failing cannot bounce to itself. An API
    client under /v1/ gets a JSON error, not a redirect to a web page.
    """
    if quart.request.path.startswith("/v1/"):
        message = "internal error in gateway; check the server log"
        return quart.jsonify(Box(error=Box(message=message, type="llmao_error", code=500))), 500
    if quart.request.path == "/":
        return "Something went wrong. It has been logged.", 500
    await flash_danger("Something went wrong on that page. It has been logged.")
    return quart.redirect("/")


@APP.errorhandler(asfquart.auth.AuthenticationFailed)
async def _refused(error):
    """``@asfquart.auth.require`` said no: not signed in, or not what the route requires.

    asfquart answers with the reason as a bare 403 in plain text. That is
    right for an API client under /v1/ and stays so. A person gets what
    @page gives a refusal it catches: the reason as a flash, and a redirect
    back to where they came from, or home.
    """
    if quart.request.path.startswith("/v1/"):
        return quart.Response(error.message, status=error.errorcode, content_type="text/plain; charset=utf-8")
    # A refused POST has not read its form; drain it so the connection is left clean.
    _ = await quart.request.get_data()
    await quart.flash(error.message, "warning")
    return quart.redirect(_safe_back())


def _flash_rows():
    """Drain Quart flashes for EZT. Call immediately before use_template render."""
    try:
        msgs = quart.get_flashed_messages(with_categories=True)
    except Exception:
        return []
    return [Box(category=c, message=m) for c, m in msgs]


async def _work_pointer(path: str):
    """One line for every page: there is work to do, and where to go to do it.

    The work itself is shown where there is room for it and its buttons --
    the Admin page for a site admin, My Keys for anyone else. Somebody
    reading Help is told it is waiting and is not made to look at it. On
    the page it points to there is nothing to point at, so this is None.
    """
    try:
        ident = await current_identity(APP.cfg)
        count = await APP.seam.work_count(ident)
    except (AuthzError, BackendUnavailableError):
        return None
    if ident.is_site_admin:
        # /admin's Work needed lists the fleet's items too; the pointer
        # counts what that list shows.
        count += len(attention_items(APP.fleet))
    href, label = ("/admin", "Admin") if ident.is_site_admin else ("/keys", "My Keys")
    if not count or path == href:
        return None
    return Box(what="1 thing needs doing." if count == 1 else f"{count} things need doing.", href=href, label=label)


async def _notice_rows() -> list:
    """What the signed-in person should see, as rows for flashes.ezt.

    The same partial shows both, so there is one place on every page where
    a person is told things, but they are kept apart there. A flash answers
    what was just done and is gone on the next page; one of these stays
    until it is acknowledged. Mixed together, a person would be left
    wondering why one went away and the other did not.

    Every page calls this, so it always returns a list. The list is empty
    when the visitor is signed out or the memory store cannot be reached.
    """
    try:
        entries = await APP.seam.notices(await current_identity(APP.cfg))
    except (AuthzError, BackendUnavailableError):
        return []
    rows = []
    for n in entries:
        count = int(n.get("count") or 1)
        rows.append(
            Box(
                what=n.get("what") or "",
                key=n.key,
                times=f"{count} times" if count > 1 else "",
                when=_stamp(n.get("last_seen")),
            )
        )
    return rows


def _safe_back(default: str = "/") -> str:
    """Where to send someone after a handler raised.

    Referer is client-supplied, so it is only followed when it is same-origin
    and is not the path that just failed:

    - off-site is refused, or llmao becomes an open redirect: an attacker
      sends a victim to a failing llmao URL and we bounce them onward with an
      apache.org address in their history
    - the failing path itself is refused, or refreshing it redirects to
      itself forever
    - no Referer at all means a bookmark, a pasted link or a typed URL, so
      there is nowhere to go back to
    - the login endpoint is refused: asfquart's OAuth callback sends the
      browser on to the page it wanted with a Refresh header, so when that
      page then refuses the person, the Referer is /auth?code=...&state=...
      Going "back" there, without those arguments, dumps the session as
      JSON
    """
    ref = quart.request.headers.get("Referer") or ""
    if not ref:
        return default
    parsed = urlsplit(ref)
    if parsed.netloc and parsed.netloc != quart.request.host:
        return default
    target = parsed.path or default
    if target in (quart.request.path, asfquart.generics.DEFAULT_OAUTH_URI):
        return default
    return target


def page(*extra_exc, title: str = "llmao", category: str = "warning"):
    """GET pages: basic_info(title), inject result=, catch, attach flashes.

    Innermost under ``@APP.use_template``. Views take ``result`` as a keyword
    (Quart path params stay named kwargs).
    """
    types = (AuthzError, BackendUnavailableError, *extra_exc)

    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            with Stopwatch(name=f"Page {fn.__name__}: basic_info"):
                result = await basic_info(title)
            try:
                # The handler alone: template rendering happens after this
                # returns, so time missing from here and from the LiteLLM
                # lines is the render or the session.
                with Stopwatch(name=f"Page {fn.__name__}: handler"):
                    data = await fn(*args, result=result, **kwargs)
            except types as e:
                # Redirect rather than falling through to the render.
                #
                # `data = result` handed the page template the same object
                # the aborted handler was midway through filling, so anything
                # assigned after the raise was simply absent. ezt then failed
                # on the missing name and Quart returned a 500 with the full
                # traceback -- session dict included. That is more disclosure
                # for a rejected request than a successful one gets.
                #
                # Worse when it does not crash: if the template happens to
                # read only names set before the raise, it renders a page
                # that looks right and is quietly missing data.
                #
                # Authz was how this surfaced, but BackendUnavailableError is the
                # one that will recur -- a handler that makes two LiteLLM
                # calls, where the second fails, hits it during any proxy
                # restart.
                await quart.flash(str(e), category)
                return quart.redirect(_safe_back())
            if data is None:
                data = result
            data.flashes = _flash_rows()
            # Three things a page can have to tell a person, kept apart
            # because each goes away differently: a flash on the next page,
            # work when it is done, a notice when it is acknowledged.
            data.work = await _work_pointer(quart.request.path)
            data.notices = await _notice_rows()
            return data

        return wrapper

    return deco


_NAV_SECTIONS = ("keys", "models", "projects", "admin", "help")


def _nav_section(path: str) -> str:
    """Which top-nav link a path belongs under, or "" for none (home)."""
    first = path.strip("/").split("/", 1)[0]
    return first if first in _NAV_SECTIONS else ""


async def basic_info(title: str = "llmao") -> Box:
    """Base-level EZT template data shared by HTML pages."""
    basic = Box()
    basic.title = title
    basic.flashes = []
    basic.work = None
    basic.notices = []
    path = quart.request.path if quart.has_request_context() else "/"
    basic.nav = _nav_section(path)
    # Signing in returns to the page it was started from.
    basic.login_back = quote(path, safe="/")

    # Form defaults for create pages
    basic.form_project = ""
    basic.form_purpose = ""
    basic.keys_back = "/keys"
    basic.keys_create_another = "/keys/new"

    client_session = await asfquart.session.read()
    if client_session is not None and getattr(client_session, "uid", None):
        basic.uid = client_session.uid
        basic.name = getattr(client_session, "fullname", None) or client_session.uid
        projects = sorted(
            dict.fromkeys(
                list(getattr(client_session, "committees", None) or [])
                + list(getattr(client_session, "projects", None) or [])
            )
        )
        basic.projects = [Box(name=p) for p in projects]
        basic.projects_label = ", ".join(projects) if projects else None
        committees = sorted(getattr(client_session, "committees", None) or [])
        basic.committees = committees
        # is_site_admin is what the pages go by, and it is off while the
        # admin operates as a normal user. admin_at_heart is who they are,
        # for the menu checkbox that turns that on and off.
        is_site_admin = identity_from_session(client_session, APP.cfg).is_site_admin
        basic.is_site_admin = ezt.boolean(is_site_admin)
        basic.admin_at_heart = ezt.boolean(auth.is_site_admin(client_session, APP.cfg))
        basic.as_user = ezt.boolean(auth.acting_as_user(client_session))
        # Service keys nav + creation (provisional: PMC or site admin).
        basic.can_create_service_key = ezt.boolean(is_site_admin or bool(committees))
        if is_site_admin:
            admin_names = projects
        else:
            admin_names = committees
        basic.admin_projects = [Box(name=p) for p in admin_names]
    else:
        basic.uid = None
        basic.name = None
        basic.projects = []
        basic.projects_label = None
        basic.committees = []
        basic.is_site_admin = ezt.boolean(False)
        basic.admin_at_heart = ezt.boolean(False)
        basic.as_user = ezt.boolean(False)
        basic.can_create_service_key = ezt.boolean(False)
        basic.admin_projects = []

    basic.commit = COMMIT
    basic.repo = REPO_URL
    # "5m ago" at a glance; the exact moment under the pointer.
    basic.restarted_ago = fmt.ago(RESTARTED_AT.isoformat())
    basic.restarted_at = fmt.moment(RESTARTED_AT.isoformat())

    return basic


def _key_rows(keys: list[KeyInfo], *, after_path: str = "/keys", used_by_token: dict[str, int] | None = None) -> list:
    """Template rows for a key table.

    `used_by_token` carries this week's draw per key. Absent, the column shows
    a dash rather than a zero -- "0" is a claim that the key is idle, and we
    do not know that.
    """
    used_by_token = used_by_token or {}
    rows = []
    for k in keys:
        budget = k.max_budget
        budget_s = f"${budget:.4f}" if budget is not None else "—"
        rows.append(
            Box(
                token_id=k.token_id,
                purpose=k.purpose or "—",
                # A pretend project is not one to the reader: the column
                # is left empty and the template says what it is instead.
                project="" if k.project in PRETEND_PROJECTS else k.project,
                no_project=PRETEND_PROJECTS.get(k.project, ""),
                kind_label="Service" if k.is_service else "Personal",
                is_service=ezt.boolean(k.is_service),
                # Who created it and saw the secret; the Service keys page
                # shows it as who to ask.
                created_by=k.user or "—",
                spend=f"${k.spend:.6f}",
                max_budget=budget_s,
                used_h=(fmt.tokens(used_by_token[k.token_id]) if k.token_id in used_by_token else "—"),
                # <event>_at is the moment, <event>_ago the glance; the
                # template shows a dash when there is no stamp.
                last_used_at=fmt.moment(k.last_used),
                last_used_ago=fmt.ago(k.last_used),
                created_at=fmt.moment(k.created_at),
                created_ago=fmt.ago(k.created_at),
                blocked=k.blocked,
                after_path=after_path,
            )
        )
    return rows


@APP.get("/")
@APP.use_template(TEMPLATES / "home.ezt")
@page(title="Home")
async def home_page(result):
    """The three steps to a first request, each marked done when the server can see it is.

    Signing in is the session; a key and a request are each one question to
    LiteLLM. A backend that cannot answer leaves the steps unmarked rather
    than failing the home page, which is how the page looked for everyone
    before it asked.
    """
    has_keys = has_requests = False
    if result.uid:
        ident = await current_identity(APP.cfg)
        try:
            has_keys = await APP.seam.has_keys(ident)
            # No key, no request: the second question is not asked.
            has_requests = has_keys and await APP.seam.has_requests(ident)
        except BackendUnavailableError:
            has_keys = has_requests = False
    result.key_step_done = ezt.boolean(has_keys)
    result.tool_step_done = ezt.boolean(has_requests)
    return result


_HELP_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_HELP_HEADING = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
HELP_DIR = THIS_DIR / "docs" / "help"


def _help_title(text: str, slug: str) -> str:
    match = _HELP_HEADING.search(text)
    if match:
        return match.group(1)
    return slug


# A help file that uses any of these is run through EZT first, with uid,
# repo, commit, models and model (the first of models) as its data. basic_info() is not handed to an
# article: this small context is all a page gets.
_HELP_EZT_MARKS = ("[if-any ", "[repo]", "[commit]", "[for models]", "[model.")

# A harness's own system prompt and tool list run to several thousand
# tokens, so a model with less context than this is no use in one, and the
# config blocks leave it out (trashpanda, at 512, is a completion model).
HELP_MIN_CONTEXT = 32768

# Output ceiling for a config block: what a 131k model can give and still
# leave room for the prompt, or a fifth of a smaller window. The same rule
# as the Pi extension's (clients/pi/catalog.js, outputCeiling).
_LARGE_WINDOW = 65536
_LARGE_OUTPUT = 32768

# Enough models in a config block to show its shape; the Models page lists
# the rest.
HELP_MODEL_COUNT = 2

# Claude Code's limits for a model: a modest output, and a context setting
# that leaves the output and a margin inside the window (120000 and 8192
# against 131072). It assumes a 200k window for any model it does not know.
_CLAUDE_OUTPUT = 8192
_CLAUDE_MARGIN = 2000


def claude_effort(levels) -> str | None:
    """The effort Claude Code must send a model that refuses its default, high; None when high is fine."""
    levels = [str(v) for v in levels or ()]
    if not levels or "high" in levels:
        return None
    return "medium" if "medium" in levels else levels[0]


def help_models(models: list, fleet=None, count: int = HELP_MODEL_COUNT) -> list:
    """The models a help page's config blocks show: a few, to give the shape.

    From the same catalog GET /models.json serves, so a page and the Pi
    extension describe a model alike. With ``fleet``, only models serving
    right now, as the Models page reckons it, so a copied block works as
    pasted; the Models page has the rest. A model checked with tool calls
    comes first, as every harness here is an agent and the first is the
    default. When nothing is serving, the catalog's own first models still
    show the shape.
    """
    candidates = []
    for m in catalog(models):
        window = m.get("context_window")
        if not isinstance(window, int) or window < HELP_MIN_CONTEXT:
            continue
        candidates.append(m)
    # Tool-checked first, then one that answers without thinking first (a
    # silent stream is what makes an agent give up and retry); models.yaml
    # order otherwise, as the sort is stable.
    candidates.sort(key=lambda m: (not m.get("tool_use"), bool(m.get("thinks_by_default"))))
    if fleet is not None:
        serving = [m for m in candidates if model_serving(fleet, m)]
        candidates = serving or candidates
    rows = []
    for m in candidates[:count]:
        window = m["context_window"]
        claude_output = min(_CLAUDE_OUTPUT, window // 5)
        rows.append(
            Box(
                id=m["model_name"],
                name=m.get("display_name") or m["model_name"],
                context=window,
                output=_LARGE_OUTPUT if window >= _LARGE_WINDOW else window // 5,
                vision=ezt.boolean("vision" in str(m.get("modality") or "")),
                tools=ezt.boolean(bool(m.get("tool_use"))),
                thinks=ezt.boolean(bool(m.get("thinks_by_default"))),
                # Uncatalogued means unknown; Pi's switch is harmless on a model that ignores it.
                reasoning=ezt.boolean(m.get("supports_thinking") is not False),
                levels=", ".join(f"`{v}`" for v in m.get("reasoning_effort_levels") or ()),
                effort=claude_effort(m.get("reasoning_effort_levels")),
                claude_context=(window - claude_output) // 1000 * 1000 - _CLAUDE_MARGIN,
                claude_output=claude_output,
            )
        )
    return rows


# Help pages that are not guides: linked from elsewhere, not listed in the nav.
HELP_UNLISTED = ("404", "faq", "terms")


def help_article(slug: str, directory: pathlib.Path | None = None, uid=None, models=()):
    """One help article, or None when the slug is not a file in the directory.

    Raw HTML in the markdown is left intact. The files are committed here.
    A file that contains one of ``_HELP_EZT_MARKS`` is EZT first, with
    ``uid`` (from ``basic_info``, None when nobody is signed in), ``repo``,
    ``commit``, ``models`` (``help_models``; the catalog's own when not
    given) and ``model``, the first of them. A literal ``[`` in that
    file is written ``[[]``.
    """
    if not _HELP_SLUG.fullmatch(slug):
        return None
    root = directory or HELP_DIR
    path = root / f"{slug}.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    title = _help_title(text, slug)
    if any(mark in text for mark in _HELP_EZT_MARKS):
        template = ezt.Template(compress_whitespace=0)
        template.parse(text, base_format=ezt.FORMAT_RAW)
        buf = io.StringIO()
        # Without a fleet's say, the catalog's own first models show the shape.
        models = list(models) or help_models(load_models(THIS_DIR / "models.yaml"))
        template.generate(buf, Box(uid=uid, repo=REPO_URL, commit=COMMIT, models=models, model=models[0]))
        text = buf.getvalue()
    return Box(
        slug=slug,
        title=title,
        html=cmarkgfm.github_flavored_markdown_to_html(text, options=Options.CMARK_OPT_UNSAFE),
    )


def help_articles(directory: pathlib.Path | None = None) -> list:
    """Every article except the index, by title."""
    root = directory or HELP_DIR
    found = []
    for path in root.glob("*.md"):
        if path.name == "index.md":
            continue
        text = path.read_text(encoding="utf-8")
        found.append(Box(slug=path.stem, title=_help_title(text, path.stem)))
    found.sort(key=lambda item: item.title.lower())
    return found


def _help_data(result, doc):
    result.title = doc.title
    result.body = doc.html
    result.guides = [item for item in help_articles() if item.slug not in HELP_UNLISTED]
    return result


# Several variant URLs to reach the help pages.
@APP.get("/help")
@APP.get("/help/")
@APP.get("/help/<slug>")
@APP.use_template(TEMPLATES / "help.ezt")
@page(title="Help")
async def help_page(result, slug: str = "index"):
    if slug == "404":
        quart.abort(404)
    models = help_models(getattr(APP, "models", ()), getattr(APP, "fleet", None))
    doc = help_article(slug, uid=result.uid, models=models)
    if doc is None:
        quart.abort(404)
    return _help_data(result, doc)


_ROLLUP_LABEL = {
    AVAILABLE: "Available",
    DEGRADED: "Degraded",
    UNAVAILABLE: "Unavailable",
}

_PRIVACY_TEXT = {
    PRIVATE: (
        "Private",
        "We run every deployment on infrastructure the ASF controls. Prompts stay inside that infrastructure.",
    ),
    EXTERNAL: (
        "External",
        "Every request is sent to a third-party provider.",
    ),
    MIXED: (
        "Mixed",
        "Requests may be handled on our infrastructure or sent to a third party, and you can't choose which.",
    ),
}


# Icon beside the privacy statement. The sentence carries the meaning.
_PRIVACY_ICON = {
    PRIVATE: "bi-shield-lock",
    EXTERNAL: "bi-box-arrow-up-right",
    MIXED: "bi-shuffle",
}

# Badge per displayed state. "healthy" is split on whether LiteLLM routes to it.
_BADGE_CLASS = {
    HEALTHY: "text-bg-success",
    LOADING: "text-bg-secondary",
    AWAITING: "text-bg-info",
    UNHEALTHY: "text-bg-danger",
    STALLED: "text-bg-danger",
    REJECTED: "text-bg-danger",
    FOREIGN: "text-bg-danger",
    CONFIGURED: "text-bg-light border",
    "pending": "text-bg-light border",
    "no deployment": "text-bg-warning",
}
_BADGE_DEFAULT = "text-bg-light border"


def _badge_class(state: str, *, routed: bool = True) -> str:
    """Bootstrap badge classes for one deployment state. Never empty."""
    if state == HEALTHY and not routed:
        return "text-bg-warning"
    return _BADGE_CLASS.get(state, _BADGE_DEFAULT)


def _dep_where(dep, stale: list | None = None) -> Box:
    """The line under a deployment's label: what the rental is, beyond its name.

    The label already says the provider and id. This adds the Rental's own
    label (Vast's GPUs, RunPod's pod name), the provider's status when that
    is not running ("RTX 3060 x2, exited": listed, not running), and the
    console link. A host no provider lists says so, which is how a machine
    whose rental has gone shows up; unless a listing is stale (``stale``,
    the fleet's listings that are), in which case the host may well be
    listed and we have not heard, and the line says that instead. A model
    provider's deployment needs no line: "grok-4 at xAI" is the whole of it.
    """
    if not dep.self_hosted:
        return Box(label="", url="", unknown=ezt.boolean(False))
    rental = dep.rental
    if rental is None:
        if stale:
            aged = ", ".join(f"{s.provider} last read {s.ago}" for s in stale)
            return Box(label=f"location unknown: a listing is stale ({aged})", url="", unknown=ezt.boolean(True))
        return Box(label="location unknown: no provider lists this host", url="", unknown=ezt.boolean(True))
    label = rental.label
    if rental.status and not rental.running:
        label += f", {rental.status}"
    return Box(label=label, url=rental.url or "", unknown=ezt.boolean(False))


def _rental_description(rental) -> str:
    """What the machine is, in one phrase: its label and its hardware as the provider lists it.

    "RTX 3090 x4, 24 GB each, 40 GB disk, 30 used" for a Vast instance,
    whose label is the card and count the hardware line opens with, so it
    is not said twice; "gemma4, RTX PRO 6000 x1, 96 GB, 5 GB disk + 60 GB
    volume" for a RunPod pod, whose label is its name. The label alone
    when the provider lists no hardware. For a sentence (Work needed); the
    deployment row keeps the hardware as its own fact.
    """
    hardware = rental.hardware
    if not hardware:
        return rental.label
    if hardware.startswith(rental.label):
        return hardware
    return f"{rental.label}, {hardware}" if rental.label else hardware


def _dep_anchor(dep) -> str:
    """DOM id of the deployment's row, from its key, e.g. dep-203-0-113-101-8001."""
    return "dep-" + re.sub(r"[^A-Za-z0-9]+", "-", dep.key.display).strip("-")


def _needs_attention(lifecycle: str, skew, *, unlisted: bool = False) -> bool:
    """Work needed on /admin and the row accent on /models ask the same question."""
    return lifecycle in (STALLED, UNHEALTHY, REJECTED, FOREIGN) or bool(skew) or unlisted


def _match_deployments(fleet, name: str, host: str, port: str = "") -> list:
    """Self-hosted deployments named ``name`` on ``host``; ``port`` narrows to one listen port."""
    matches = [d for d in fleet.deployments if d.name == name and d.self_hosted and d.host == host]
    if port:
        matches = [d for d in matches if str(d.listen_port) == port]
    return matches


def _match_orphan(fleet, name: str, host: str, port: str = ""):
    """The orphan (in LiteLLM, not in config) serving ``name`` at ``host``:``port``, or None."""
    return next(
        (
            o
            for o in fleet.orphans
            if (o.deployment.model_name, o.deployment.host, str(o.deployment.port)) == (name, host, port)
        ),
        None,
    )


def _modality_chips(modality: str) -> list[Box]:
    """Labeled capability chips. models.yaml stores 'text' or 'text+vision'."""
    chips = []
    parts = {p.strip().lower() for p in (modality or "").replace("+", " ").split() if p.strip()}
    if "text" in parts:
        chips.append(Box(label="Text", title="Accepts text"))
    if "vision" in parts:
        chips.append(Box(label="Vision", title="Accepts images"))
    return chips


def _replica_summary(model_name: str, fleet) -> str:
    """'1 healthy / 3 loading / 1 unhealthy' over the model's deployments."""
    by_state = Counter(dep.lifecycle() for dep in fleet.deployments if dep.model_name == model_name)
    order = {state: i for i, state in enumerate(_REPLICA_ORDER)}
    parts = [f"{n} {state}" for state, n in sorted(by_state.items(), key=lambda kv: order.get(kv[0], len(order)))]
    return " / ".join(parts)


def _deployment_reason(dep) -> str:
    """Plain reason for one deployment. The probe result wins over 'never asked'."""
    if not dep.self_hosted:
        return ""
    if dep.unlisted:
        # Said first: whatever else is true, this is why. While the rental still
        # answers, the listing is what is in doubt, not the rental.
        if dep.state == HEALTHY:
            return "No Vast or RunPod instance has this address, but it is serving; the listing may be behind."
        if dep.state == FOREIGN:
            return (
                "No Vast or RunPod instance has this address, and the vLLM there rejects our key; "
                "it may be someone else's now."
            )
        return "No Vast or RunPod instance has this address; the rental may have ended."
    if dep.state == REJECTED:
        return "vLLM is up but rejects our key, so it was dropped from LiteLLM. Check the api key on the rental."
    if dep.state == STALLED and dep.wedged():
        return (
            f"vLLM answers, but its {dep.in_flight} requests have processed no token since "
            f"{dep.wedged_display} ago, so it was dropped from LiteLLM until they move. "
            "Restarting its vLLM clears a hung engine."
        )
    if dep.state == AWAITING:
        if dep.probe_display:
            return dep.probe_display
        return "has not requested its config"
    if dep.state == LOADING and dep.reached is not None:
        if dep.reached:
            return "vLLM up, model loading"
        return "vLLM not listening yet"
    if dep.state == HEALTHY and not dep.in_litellm:
        # The yellow badge: serving, but LiteLLM sends it nothing.
        if dep.litellm_error:
            failed = f"Adding it failed {dep.litellm_error_display} ago: {dep.litellm_error}"
            return f"Not in LiteLLM, so no traffic. {failed}"
        if not dep.api_base:
            return "Not in LiteLLM, so no traffic. Added once its public address is known."
        return "Not in LiteLLM yet, so no traffic. llmao adds it on its next pass; Add does it now."
    return ""


def _action(**kwargs):
    kind = kwargs.get("kind", "")
    kwargs["is_approve"] = ezt.boolean(kind == "approve")
    kwargs["is_add"] = ezt.boolean(kind == "add")
    kwargs["is_remove"] = ezt.boolean(kind == "remove")
    kwargs.setdefault("port", "")
    kwargs.setdefault("model_id", "")
    kwargs.setdefault("confirm", "")
    kwargs.setdefault("title", "")
    kwargs.setdefault("aria", f"{kwargs.get('label', '')} {kwargs.get('host', '')}".strip())
    return Box(**kwargs)


def admin_actions(fleet, dep=None, *, host: str = "", approve: bool = False) -> list:
    """Buttons shared by Work needed on /admin and the deployment rows on /models.

    Add and Remove from LiteLLM use the existing refusal gates. A disabled
    action carries the reason as visible text. Approve is only for an
    unknown host. Add and Remove from LiteLLM act on one host:port.
    """
    actions = []
    if approve and host:
        actions.append(
            _action(
                kind="approve",
                label="Approve",
                host=host,
                name="",
                post="",
                enabled=ezt.boolean(True),
                reason="",
            )
        )
    if dep is None:
        return actions
    target = dep.host if dep.self_hosted else host
    ident = dep.label
    port = str(dep.listen_port) if dep.self_hosted else ""
    if dep.self_hosted and not dep.in_litellm:
        reason = add_refusal(dep) or ""
        actions.append(
            _action(
                kind="add",
                label="Add",
                host=target,
                name=dep.name,
                port=port,
                aria=f"Add {ident}",
                title="Register this server in LiteLLM now, so it gets traffic",
                post="/do-add-deployment",
                enabled=ezt.boolean(reason == ""),
                reason=reason,
            )
        )
    if dep.self_hosted and dep.in_litellm:
        reason = remove_refusal(dep) or ""
        actions.append(
            _action(
                kind="remove",
                label="Remove from LiteLLM",
                host=target,
                name=dep.name,
                port=port,
                aria=f"Remove {ident} from LiteLLM",
                confirm=f"Remove {ident} from LiteLLM? It gets no more traffic. The rental keeps running.",
                post="/do-remove-deployment",
                enabled=ezt.boolean(reason == ""),
                reason=reason,
            )
        )
    if dep.unlisted:
        # The rental is gone: there is nothing to reboot, add or remove from LiteLLM.
        # sync_selfhost drops its LiteLLM deployment by itself; the one thing
        # left is taking it out of fleet.hosts, which is config.
        return []
    return actions


def attention_items(fleet) -> list:
    """The fleet's part of Work needed on /admin: only actionable items, in the
    order they were listed in the design (machines nobody intends, Stalled,
    Unhealthy, true skew)."""
    items: list[Box] = []
    for machine in fleet.unintended():
        items.append(
            Box(
                kind="unintended",
                what=_unintended_what(machine),
                ident="",
                anchor="",
                rest="",
                detail=_unintended_detail(fleet, machine),
                flag="",
                actions=admin_actions(fleet, host=machine.name, approve=True),
            )
        )
    for dep in fleet.deployments:
        lifecycle = dep.lifecycle()
        phrases = [SKEW_PHRASE.get(n, n) for n in dep.skew]
        unlisted = dep.unlisted
        if not _needs_attention(lifecycle, dep.skew, unlisted=unlisted):
            continue
        host = dep.host or ""
        ident = dep.label
        rest = lifecycle.replace("_", " ")
        reason = _deployment_reason(dep)
        if unlisted and lifecycle in (STALLED, UNHEALTHY, FOREIGN):
            # What to do about it: nothing in llmao clears a host that is gone.
            # Only once the rental is also down, or answering as someone else's.
            # A listing gap with the rental still serving, loading, not yet
            # tried, or refusing our key for a few passes is not that.
            reason += " If so, remove it from fleet.hosts."
        if phrases:
            reason = "; ".join(p for p in (reason, "; ".join(phrases)) if p)
        if unlisted:
            kind = "unlisted"
        elif lifecycle in (STALLED, UNHEALTHY, REJECTED):
            kind = lifecycle
        else:
            kind = "skew"
        items.append(
            Box(
                kind=kind,
                what=f"{ident} is {rest}",
                ident=ident,
                anchor=_dep_anchor(dep),
                rest=rest,
                detail=reason,
                flag=(host and fleet.approval_display(host)) or "",
                actions=admin_actions(fleet, dep),
            )
        )
    for orphan in fleet.orphans:
        if orphan.passes < ORPHAN_PASSES:
            # A debounce: absence has innocent causes, and one read is not an item.
            continue
        row = orphan.deployment
        items.append(
            Box(
                kind="skew",
                what=f"{row.model_name} on {row.display} is {SKEW_PHRASE[SKEW_IN_LITELLM_NOT_IN_CONFIG]}",
                ident="",
                anchor="",
                rest="",
                detail=_orphan_detail(orphan),
                flag="",
                actions=_orphan_actions(orphan),
            )
        )
    return items


def _unintended_what(machine) -> str:
    """One machine nobody intends: a rental when a provider reports it, else the stranger that asked."""
    rental = machine.rental
    if rental is not None:
        return f"{rental.ident} ({_rental_description(rental)}) is rented, nobody intends it"
    return f"Fleet key presented from {machine.name} (not in fleet.hosts)"


def _unintended_detail(fleet, machine) -> str:
    """What each source says: the probe's finding on the rental; the asks, when it asked."""
    parts = []
    rental = machine.rental
    if rental is not None:
        parts.append(machine.finding)
    if machine.fetch is not None:
        asked = fetch_detail(machine.fetch)
        parts.append(f"fleet key presented, {asked}" if rental is not None else asked)
    return "; ".join(parts)


def _orphan_detail(orphan) -> str:
    """Who meant an orphan: the stamp is llmao's own add, no stamp is a hand add in LiteLLM."""
    if orphan.deployment.key:
        return "llmao added it; its approval or fleet.hosts row has gone since (a restart loses approvals)"
    return "not added by llmao; someone added it in LiteLLM"


def _orphan_actions(orphan) -> list:
    """Remove from LiteLLM deletes an orphan: the one action on a route nothing intends.

    No Approve here. An approval is by the machine's name, and all an
    orphan carries is the address its route dials; approving that would
    key the machine by address, which places it on whichever rental
    answers there (two pods can share one). The machine itself, when a
    provider lists it and nothing intends it, has its own Work needed
    item with the Approve by name.
    """
    row = orphan.deployment
    reason = orphan_refusal(orphan) or ""
    ident = row.display
    return [
        _action(
            kind="remove",
            label="Remove from LiteLLM",
            host=row.host,
            name=row.model_name,
            port=str(row.port),
            aria=f"Remove {ident} from LiteLLM",
            confirm=f"Remove {ident} from LiteLLM? It gets no more traffic. The rental keeps running.",
            post="/do-remove-deployment",
            enabled=ezt.boolean(reason == ""),
            reason=reason,
        )
    ]


def _hosting_label(ours: int, bought: int) -> str:
    """Where a model runs, from where its deployments run."""
    if ours and bought:
        return "Self-hosted and external"
    if ours:
        return "Self-hosted"
    return "External" if bought else "—"


def model_serving(fleet, model: dict) -> bool:
    """Whether a catalog model can take a request now: the Models page's Available or Degraded."""
    name = model.get("model_name")
    serving = model_available_for(None, model) and model_in_service(fleet.model_rollup(name).rollup)
    if any(d.self_hosted for d in fleet.deployments if d.model_name == name):
        serving = serving and fleet.model_in_litellm(name)
    return serving


def model_catalog_rows(fleet, catalog: list, *, admin: bool = False) -> list:
    """One Models-page row per catalog entry, with the user-facing roll-up.

    Context and concurrency come from the roll-up (minimum context across
    healthy deployments; concurrency summed over healthy self-hosted ones),
    so a catalog figure cannot overstate a degraded replica. For admins the
    row also carries the model's deployment rows and a replica summary.
    Kept out of models_page so a test can render models.ezt without a request.
    """
    rows = []
    for m in catalog:
        row = Box(m)
        status = fleet.model_rollup(row.model_name)
        rollup = status.rollup
        own = [d for d in fleet.deployments if d.model_name == row.model_name]
        row.self_count = sum(1 for d in own if d.self_hosted)
        row.external_count = sum(1 for d in own if not d.self_hosted)
        row.hosting_label = _hosting_label(row.self_count, row.external_count)
        in_service = model_serving(fleet, m)
        row.rollup = rollup
        row.rollup_label = _ROLLUP_LABEL.get(rollup, rollup)
        row.available = ezt.boolean(in_service)
        row.degraded = ezt.boolean(rollup == DEGRADED and in_service)
        row.unavailable = ezt.boolean(not in_service)
        row.context_window = f"{status.context_window:,}" if status.context_window else "—"
        if status.concurrency:
            n = status.concurrency
            row.concurrency = "1 long request at a time" if n == 1 else f"{n} long requests at once"
        else:
            row.concurrency = ""
        privacy = status.privacy
        row.private = ezt.boolean(privacy == PRIVATE)
        lead, rest = _PRIVACY_TEXT.get(privacy, ("", ""))
        row.privacy_lead = lead
        row.privacy_rest = rest
        row.privacy_key = privacy
        row.privacy_icon = _PRIVACY_ICON.get(privacy, "")
        row.privacy = f"{lead}. {rest}" if lead else ""
        row.chips = _modality_chips(m.get("modality") or "")
        if admin:
            row.deployments = [r for r in deployment_rows(fleet, admin=True) if r.model_name == row.model_name]
            row.replica_summary = _replica_summary(row.model_name, fleet)
        rows.append(row)
    # Usable first: available, then degraded, then the ones nobody can call.
    rows.sort(key=lambda r: (bool(r.unavailable), bool(r.degraded), (r.display_name or "").lower()))
    for i, row in enumerate(rows):
        row.index = i
    return rows


@APP.get("/models")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "models.ezt")
@page(FileNotFoundError, ValueError, OSError, title="Models")
async def models_page(result):
    """Gateway model inventory (public fields; supply path for site admins)."""
    admin = bool(result.is_site_admin)
    result.reveal_supply = admin
    catalog = ux_models(APP.models, reveal_supply=admin)
    result.models = model_catalog_rows(APP.fleet, catalog, admin=admin)
    return result


def _approve_choices(models: list) -> list:
    """Self-hosted models an unknown rental can be told to load, from the models loaded at startup."""
    choices = []
    for model in models:
        info = model.model_info
        if VllmRecipe.from_model(model) is None:
            continue
        choices.append(
            Box(model_name=str(model.model_name), display_name=str(info.get("display_name") or model.model_name))
        )
    return choices


def deployment_rows(fleet, *, admin: bool) -> list:
    """One row per intended deployment, admin fields gated on ``admin``.

    ``primary`` and ``menu`` are the actions the Deployments list shows: at
    most one button, the rest behind the "⋯" menu, and nothing that does not
    apply. ``diags`` is the second line, with empty fields left out.
    """
    rows = []
    # The listings not read lately: a host they lack may be listed after all.
    stale = [listing for listing in fleet.listing_reader.freshness() if listing.stale] if admin else []
    for dep in fleet.deployments:
        if dep.self_hosted:
            last_ok = dep.last_ok_display
            no_deployment = dep.state == HEALTHY and not dep.in_litellm
            serving = dep.state == HEALTHY and dep.in_litellm
            loading = dep.state == LOADING
            unhealthy = dep.state in (UNHEALTHY, STALLED, REJECTED, FOREIGN)
            awaiting = dep.state == AWAITING
            pending = False
            state = dep.state
            # Awaiting contact: the rental has not fetched its config yet, so
            # there is nothing to load. Loading has a detail: vLLM is either
            # up with a 503 while the model loads, or not listening at all.
            detail = _deployment_reason(dep)
            listen = f"{dep.host}:{dep.listen_port}" if admin else ""
            public = (
                f"{dep.address}:{dep.public_port}" if admin and dep.public_port is not None else ("—" if admin else "")
            )
            host = dep.host if admin else ""
            config_ago = fleet.config_fetch_display(dep.host) if admin else ""
            # Measured KV cache against the served context window. A
            # max_model_len above the cache makes vLLM hang on a request that
            # needs the space rather than refuse at startup, so it reads as a
            # slow model rather than a misconfiguration.
            kv_cache = f"{dep.kv_cache_tokens:,}" if dep.kv_cache_tokens is not None else "—"
            served_len = dep.observed_max_model_len or dep.max_model_len
            context = f"{served_len:,}" if served_len else "—"
            oversized = dep.oversized
        else:
            last_ok = dep.litellm_health_display
            no_deployment = not dep.in_litellm
            serving = dep.in_litellm and dep.litellm_healthy is True
            loading = False
            unhealthy = dep.in_litellm and dep.litellm_healthy is False
            pending = dep.in_litellm and dep.litellm_healthy is None
            if serving:
                state = "healthy"
            elif unhealthy:
                state = "unhealthy"
            elif pending:
                state = "pending"
            else:
                state = "no deployment"
            detail = ""
            listen = "—" if admin else ""
            public = dep.api_base if admin else ""
            host = ""
            config_ago = "—" if admin else ""
            # Commercial endpoints have no KV cache to measure.
            kv_cache = "—"
            context = "—"
            oversized = False
        actions = admin_actions(fleet, dep) if admin else []
        usable = [a for a in actions if a.enabled]
        primary = [a for a in usable if a.is_add][:1]
        menu = [a for a in usable if not a.is_add]
        if admin and dep.health_check_id:
            menu.append(
                _action(
                    label="Check LiteLLM now",
                    aria=f"Check LiteLLM for {dep.label}",
                    model_id=dep.health_check_id,
                    post="/do-check-litellm",
                    confirm=f"Check {dep.label}? This uses billable tokens." if dep.provider else "",
                )
            )
        litellm_health = (
            "healthy" if dep.litellm_healthy is True else ("unhealthy" if dep.litellm_healthy is False else "—")
        )
        litellm_health_ago = dep.litellm_health_display if admin else ""
        skew_pills = [SKEW_PHRASE.get(n, n) for n in dep.skew] if admin else []
        diags = []
        if admin and state in (HEALTHY, UNHEALTHY):

            def ago(age: str) -> str:
                return f"{age} ago" if age and age not in ("—", "never") else ""

            # Each fact names its subject, then says one thing about it.
            vllm_fact = ""
            if dep.self_hosted:
                vllm_fact = f"last healthy {ago(last_ok)}" if ago(last_ok) else "never healthy"
                # The build first, as read from /version on the edge into
                # Healthy; or why it was not read, since a vLLM that keeps
                # its version to itself is still serving and the admin
                # should know which it is.
                if dep.observed_version:
                    vllm_fact = f"{dep.observed_version}, {vllm_fact}"
                elif dep.version_error:
                    vllm_fact = f"version not read ({dep.version_error}), {vllm_fact}"
            litellm_fact = ""
            if litellm_health != "—":
                verdict = "check passed" if dep.litellm_healthy else "check failed"
                litellm_fact = f"{verdict} {ago(litellm_health_ago)}".strip()
            # The machine as its provider lists it, for sizing the next one.
            machine = (dep.rental and dep.rental.hardware) or ""
            fields = [
                # The public address only when Vast maps it to another port.
                ("Public", public if dep.self_hosted and public != listen else "", False),
                ("Machine", machine, False),
                ("Context", context, False),
                ("KV cache", kv_cache, False),
                ("vLLM", vllm_fact, dep.self_hosted and state == UNHEALTHY),
                ("LiteLLM", litellm_fact, dep.litellm_healthy is False),
                ("Config", f"served {ago(config_ago)}" if ago(config_ago) else "", False),
            ]
            diags = [Box(label=k, value=v, bad=ezt.boolean(bad)) for k, v, bad in fields if v and v != "—"]
        lifecycle = dep.lifecycle()
        rows.append(
            Box(
                host=host,
                name=dep.name,
                model_name=dep.model_name,
                self_hosted=ezt.boolean(dep.self_hosted),
                listen=listen,
                public=public,
                state=state,
                detail=detail,
                last_ok=last_ok,
                config_ago=config_ago,
                skew="; ".join(SKEW_PHRASE.get(n, n) for n in dep.skew) if admin and dep.skew else "",
                kv_cache=kv_cache,
                context=context,
                oversized=ezt.boolean(oversized),
                in_litellm=ezt.boolean(dep.in_litellm),
                litellm_health=litellm_health,
                litellm_health_ago=litellm_health_ago,
                no_deployment=ezt.boolean(no_deployment),
                serving=ezt.boolean(serving),
                loading=ezt.boolean(loading),
                awaiting=ezt.boolean(awaiting),
                unhealthy=ezt.boolean(unhealthy),
                pending=ezt.boolean(pending),
                unknown=ezt.boolean(False),
                row_class="",
                show_add=ezt.boolean(admin and dep.self_hosted and not dep.in_litellm),
                add_enabled=ezt.boolean(admin and add_refusal(dep) is None),
                show_remove=ezt.boolean(admin and dep.self_hosted and dep.in_litellm),
                remove_enabled=ezt.boolean(admin and remove_refusal(dep) is None),
                # Why an approved host's rows are here: not fleet.hosts, a vouch.
                flag=(admin and dep.self_hosted and fleet.approval_display(dep.host)) or "",
                actions=actions,
                primary=primary,
                menu=menu,
                ident=dep.label if admin else "",
                where=_dep_where(dep, stale) if admin else Box(label="", url="", unknown=ezt.boolean(False)),
                anchor=_dep_anchor(dep) if admin else "",
                external=ezt.boolean(not dep.self_hosted),
                attention=ezt.boolean(admin and _needs_attention(lifecycle, dep.skew, unlisted=dep.unlisted)),
                badge_class=_badge_class(state, routed=dep.in_litellm or not dep.self_hosted),
                diags=diags,
                skew_pills=skew_pills,
            )
        )
    return rows


async def _done(ident, what: str, subject: str, sentence: str) -> None:
    """Tell the admin what they just did, and keep it for /admin's Recent work.

    The sentence is the record: what the admin is told is what other admins
    later read. Failing to keep it does not undo the action, so it is
    logged, not shown as an error.
    """
    await flash_success(sentence)
    try:
        await APP.actions.record(by=ident.uid, what=what, subject=subject, sentence=sentence)
    except BackendUnavailableError as e:
        _LOGGER.warning("could not keep the action %r: %s", sentence, e)


@APP.post("/do-check-litellm")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_check_litellm():
    """Ask LiteLLM about one deployment from its Models row."""
    ident = await current_identity(APP.cfg)
    form = await quart.request.form
    try:
        dep = await APP.backend.deployments.check_deployment_health((form.get("model_id") or "").strip())
    except BackendUnavailableError as e:
        await flash_danger(str(e))
        return _see_other("/models")
    verdict = "healthy" if dep.litellm_healthy else "unhealthy"
    await _done(ident, "check_litellm", dep.label, f"LiteLLM reports {dep.label} as {verdict}.")
    return _see_other("/models")


@APP.post("/do-add-deployment")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_add_deployment():
    """Site admin posts one self-hosted row. add_refusal is the gate."""
    ident = await current_identity(APP.cfg)
    form = await quart.request.form
    name = (form.get("name") or "").strip()
    host = (form.get("host") or "").strip()
    # Optional: one host can run the same model on two ports.
    port = (form.get("port") or "").strip()
    matches = _match_deployments(APP.fleet, name, host, port)
    if len(matches) != 1:
        await flash_danger(f"No deployment {name} on {host}:{port}." if port else f"No deployment {name} on {host}.")
        return _see_other("/models")
    reason = add_refusal(matches[0])
    if reason:
        await flash_danger(reason)
        return _see_other("/models")
    try:
        await APP.backend.deployments.add_deployment(matches[0].key)
    except BackendUnavailableError as e:
        await flash_danger(str(e))
        return _see_other("/models")
    label = matches[0].label
    await _done(ident, "add_deployment", label, f"Added {label} to LiteLLM.")
    return _see_other("/models")


@APP.post("/do-remove-deployment")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_remove_deployment():
    """Site admin drops one LiteLLM deployment: a self-hosted one (remove_refusal is the
    gate) or an orphan the skew pass reported (orphan_refusal is)."""
    ident = await current_identity(APP.cfg)
    form = await quart.request.form
    name = (form.get("name") or "").strip()
    host = (form.get("host") or "").strip()
    # Optional: one host can run the same model on two ports.
    port = (form.get("port") or "").strip()
    matches = _match_deployments(APP.fleet, name, host, port)
    orphan = not matches and _match_orphan(APP.fleet, name, host, port)
    if orphan:
        return await _remove_orphan(ident, orphan)
    if len(matches) != 1:
        await flash_danger(f"No deployment {name} on {host}:{port}." if port else f"No deployment {name} on {host}.")
        return _see_other("/models")
    reason = remove_refusal(matches[0])
    if reason:
        await flash_danger(reason)
        return _see_other("/models")
    try:
        await APP.backend.deployments.delete_deployment(matches[0].key)
    except BackendUnavailableError as e:
        await flash_danger(str(e))
        return _see_other("/models")
    label = matches[0].label
    await _done(ident, "remove_deployment", label, f"Removed {label} from LiteLLM.")
    return _see_other("/models")


async def _remove_orphan(ident, orphan):
    """Remove an orphan from LiteLLM: delete the deployment nothing intends."""
    reason = orphan_refusal(orphan)
    if reason:
        await flash_danger(reason)
        return _see_other("/models")
    try:
        await APP.backend.deployments.delete_orphan(orphan)
    except BackendUnavailableError as e:
        await flash_danger(str(e))
        return _see_other("/models")
    row = orphan.deployment
    await _done(
        ident,
        "remove_deployment",
        row.display,
        f"Removed {row.model_name} on {row.display} from LiteLLM; nothing in config intended it.",
    )
    return _see_other("/models")


def apply_rental_approval(fleet, host: str, names: list[str]) -> tuple[bool, str]:
    """Remember the models for an unknown rental. The testable core of /do-approve-rental."""
    host = (host or "").strip()
    if not host:
        return False, "No host to approve."
    try:
        approval = fleet.approve_models(host, names)
    except ValueError as e:
        return False, str(e)
    return True, f"Approved {host} to load {', '.join(approval.models)}."


@APP.post("/do-approve-rental")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_approve_rental():
    """Site admin picks the models an unknown rental loads on its next config fetch."""
    ident = await current_identity(APP.cfg)
    form = await quart.request.form
    ok, message = apply_rental_approval(APP.fleet, form.get("host"), form.getlist("model"))
    if ok:
        await _done(ident, "approve_rental", (form.get("host") or "").strip(), message)
    else:
        await flash_danger(message)
    return _see_other("/models")


def _project_list_rows(rows) -> list:
    out = []
    for r in rows:
        if r.pct_used is None:
            pct_label = "—"
        else:
            pct_label = f"{r.pct_used:.0f}%"
        out.append(
            Box(
                name=r.project,
                href=f"/projects/{r.project}",
                is_steward=ezt.boolean(r.is_steward),
                spend=fmt.money(r.spend),
                max_budget=fmt.money(r.max_budget),
                remaining=fmt.money(r.remaining),
                pct_label=pct_label,
                budget_duration=r.budget_duration,
                grantor=r.grantor,
            )
        )
    return out


@APP.get("/projects")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "projects.ezt")
@page(title="Projects")
async def projects_list(result):
    """Projects you belong to, with project-budget summary."""
    ident = await current_identity(APP.cfg)
    result.project_rows = _project_list_rows(await APP.seam.list_projects_for(ident))
    return result


@APP.get("/projects/<project>")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "project.ezt")
@page()
async def project_overview(result, project: str):
    """What a project is drawing, and who is drawing it.

    Two meters because they are two different things. The commercial bar
    fills toward a limit that blocks; the capacity bar toward one that slows.
    Giving them the same visual language would imply the same consequence.

    Service keys get their own row rather than being folded into whoever
    created them. Otherwise the member figures sum to less than the project
    total and the page looks broken -- and the pipeline is often the largest
    consumer, which is exactly what a PMC wants to see.
    """
    ident = await current_identity(APP.cfg)
    status = await APP.seam.team_status(ident, project)
    result.title = project
    result.project = project
    result.is_pmc = ezt.boolean(project in (ident.committees or []))

    cap = getattr(status, "token_cap", 0) or 0
    budget = status.max_budget or 0

    # LiteLLM down is "unavailable", never a project with zero usage: a zero
    # is a claim about the project, and all we know is that we could not ask.
    try:
        rows = await APP.seam.project_usage(ident, project)
        usage_known = True
    except BackendUnavailableError:
        rows = []
        usage_known = False
    result.usage_unavailable = ezt.boolean(not usage_known)

    tokens = sum(r.tokens for r in rows)
    spend = sum(r.spend for r in rows)

    result.tokens_h = fmt.tokens(tokens) if usage_known else "—"
    result.cap_h = fmt.tokens(cap) if cap else None
    result.tokens_pct = min(100, int(tokens / cap * 100)) if cap and usage_known else 0
    # A capacity estimate at the fleet rate. Shown beside the token count
    # rather than instead of it: the tokens are what constrains the project,
    # the dollars are what makes it comparable with commercial work.
    result.capacity_h = f"${tokens / 1_000_000 * CAPACITY_USD_PER_MTOK:,.2f}" if usage_known else "—"

    result.spend_h = f"${spend:,.2f}" if usage_known else "—"
    result.budget_h = f"${budget:,.0f}" if budget else None
    result.spend_pct = min(100, int(spend / budget * 100)) if budget and usage_known else 0

    # An outstanding ask replaces the form: a second request while the first
    # is unanswered is noise for the admin and confusion for the PMC.
    try:
        mine = await APP.seam.project_requests(ident, project)
    except (AuthzError, BackendUnavailableError):
        mine = []
    pending = [r for r in mine if r.state == "pending" and r.kind == "capacity"]
    result.pending_request = _request_rows(pending)[0] if pending else None

    result.members = [
        Box(
            name=r.name,
            is_service=ezt.boolean(r.is_service),
            tokens_h=fmt.tokens(r.tokens),
            spend_h=f"${r.spend:,.2f}",
            keys=r.key_count,
        )
        for r in rows
    ]
    return result


# An ASF committee name as LDAP gives it. Used where a project name from a
# form would otherwise be interpolated into a redirect target.
_PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def _safe_after_path(raw: str | None, default: str = "/keys") -> str:
    """Only allow in-app keys paths as post-revoke/create redirects."""
    if raw in ("/keys", "/keys/other"):
        return raw
    return default


def _see_other(path: str):
    """303 See Other — next request is GET (STeVe mutation pattern)."""
    return quart.redirect(path, code=303)


async def _flash_key_created(created, *, kind_label: str, keys_back: str, keys_create_another: str) -> None:
    """Render the created-key fragment and stash it as a raw HTML flash."""
    data = Box(
        secret=created.secret,
        purpose=created.info.purpose or "—",
        project=created.info.project,
        kind_label=kind_label,
        is_service=ezt.boolean(created.info.is_service),
        created_by=created.info.user or "",
        keys_back=keys_back,
        keys_create_another=keys_create_another,
    )
    html = _render("flash_key_created.ezt", data)
    await quart.flash(html, "raw")


@APP.get("/keys")
@asfquart.auth.require
async def keys_list():
    """My Keys is the person page for oneself; the address everyone knows still works."""
    ident = await current_identity(APP.cfg)
    return quart.redirect(f"/u/{ident.uid}")


@APP.get("/u/<uid>")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "keys.ezt")
@page()
async def person_page(result, uid: str):
    """One person: the allowance, the keys drawing on it, their requests and project draw.

    One page rather than two. The allowance is per PERSON: several free-tier
    keys share one million tokens, so a per-key "remaining" column would print
    the same figure on every row and imply each had its own budget. Per-key
    USED is the useful number anyway — it is how you find the key left running
    in a cron job.

    The same page for everyone who may look: the seam's Person has already
    cut every read to the viewer's standing, so the template only hides what
    is not the viewer's to do -- creating a key, requesting one, exercising
    an approval. A viewer with no standing never gets here: the seam refuses
    and the page decorator sends them home with the reason.
    """
    ident = await current_identity(APP.cfg)
    person = await APP.seam.person(ident, uid)
    after_path = f"/u/{uid}"
    result.subject = uid
    result.after_path = after_path
    result.is_self = ezt.boolean(person.is_self)
    result.in_full = ezt.boolean(person.in_full)
    result.scope_h = person.scope and ", ".join(sorted(person.scope))
    if person.is_self:
        result.title = "My Keys"
        result.nav = "keys"
    else:
        result.title = f"Keys for {uid}"
    result["keys"] = _key_rows(
        person.keys,
        after_path=after_path,
        used_by_token=await person.key_usage(),
    )
    result.has_project_keys = ezt.boolean(any(k.project not in PRETEND_PROJECTS for k in person.keys))

    # A page that fails because the allowance could not be read is worse than
    # one that renders without it: the keys are what the person came for.
    try:
        allowance = await person.allowance()
        result.allowance = allowance and _allowance_row(allowance)
    except BackendUnavailableError:
        result.allowance = None

    try:
        result.projects = await person.project_usage()
    except BackendUnavailableError:
        result.projects = []

    # One read, two views: the approvals are a filter of the same list.
    try:
        mine = await person.requests()
    except BackendUnavailableError:
        mine = []

    try:
        result.approvals = [
            Box(
                id=a.id,
                purpose=a.purpose,
                tier=a.tier,
                project=a.project,
                # What this key will be allowed to do, said plainly. The
                # person about to create it has one question -- is this
                # what I asked for -- and the parameters are the answer.
                limits_h=(f"{fmt.tokens(a.token_cap)} tokens/week" if a.token_cap else "tier defaults"),
                expires_h=(fmt.when(a.expires_at.date()) if a.expires_at else ""),
            )
            for a in person.key_approvals(mine)
        ]
    except (BackendUnavailableError, AttributeError):
        result.approvals = []

    # Answers appear where the asking happened, so nobody has to find an
    # email to learn they were turned down.
    result.requests = _request_rows(mine)
    return result


def _allowance_row(a):
    """Template fields for the free-tier bar.

    Computed here rather than in the template because ezt has no arithmetic,
    and because the percentage, the warning threshold and the return date are
    all judgements rather than data.
    """
    pct = min(100, int(a.used() / a.cap * 100)) if a.cap else 0
    returns = a.returns()
    row = Box(
        cap_h=fmt.tokens(a.cap),
        used_h=fmt.tokens(a.used()),
        remaining_h=fmt.tokens(a.remaining()),
        window_days=a.window_days,
        pct=pct,
        exhausted=ezt.boolean(a.exhausted()),
        # Warn before the wall rather than at it. Discovering a limit by
        # hitting it mid-job is the experience worth designing away.
        nearly=ezt.boolean(pct >= 80),
        # A capacity estimate at the fleet rate, so self-hosted work can be
        # compared with commercial spend. Not a bill.
        capacity_h=f"${a.used() / 1_000_000 * CAPACITY_USD_PER_MTOK:,.2f}",
        next_return=None,
        next_return_amount_h=None,
    )
    if returns:
        day, amount = returns[0]
        row.next_return = fmt.when(day)
        row.next_return_amount_h = fmt.tokens(amount)
    return row


# Fleet capacity estimate, dollars per million tokens. Derived from measured
# throughput at a 50% planning utilisation -- it exists so self-hosted and
# commercial work can appear in the same units, and is not an amount payable.
CAPACITY_USD_PER_MTOK = 0.32


@APP.get("/usage")
@asfquart.auth.require
async def usage_moved():
    """Folded into My Keys. Redirect rather than 404 a bookmark."""
    return quart.redirect("/keys")


@APP.get("/admin")
@asfquart.auth.require(LlmaoRequirements.site_admin)
@APP.use_template(TEMPLATES / "admin.ezt")
@page(title="Admin")
async def admin_index(result):
    """Everything that needs a site admin, on one page.

    What is waiting comes first and says how much is waiting: requests to
    decide, approvals nobody has used yet, and Work needed. Then what admins
    have done lately, then the settings pages. Each section is read on its
    own, so one source being down leaves the rest of the page.
    """
    result.admin_nav = "admin"
    ident = await current_identity(APP.cfg)
    mine = quart.request.args.get("who") == "me"

    # A read that fails is said to have failed: a tile shows a dash and its
    # section says so, since "0" and "Nothing waiting" would be a claim
    # about LiteLLM that nothing checked.
    try:
        stored = await APP.backend.requests.find_all()
        requests_down = False
    except BackendUnavailableError:
        stored, requests_down = [], True
    result.requests_down = ezt.boolean(requests_down)
    pending = sorted((r for r in stored if r.state == "pending"), key=lambda r: r.created_at or "")
    result.requests = _request_rows(pending)
    result.pending_count = len(pending) or None
    result.approvals = _open_approval_rows(stored)
    result.approval_count = len(result.approvals) or None
    # An unused approval is normal; one about to lapse is the thing to notice.
    result.approvals_soon = ezt.boolean(any(row.soon for row in result.approvals))

    try:
        skew = await APP.seam.work_needed(ident)
        skew_down = False
    except (AuthzError, BackendUnavailableError):
        skew, skew_down = [], True
    result.skew_down = ezt.boolean(skew_down)
    result.skew = _skew_rows(skew)
    # The fleet's items, with their buttons, so this page is the one list of
    # what needs an admin; the deployment rows on /models keep theirs too.
    result.attention = attention_items(APP.fleet)
    result.approve_choices = _approve_choices(APP.models)
    result.skew_count = (len(result.skew) + len(result.attention)) or None

    result.recent = await _recent_work(stored, only=ident.uid if mine else None)
    result.recent_days = RECENT_DAYS
    result.recent_mine = ezt.boolean(mine)

    try:
        result.litellm_running = await APP.seam.proxy_version()
    except BackendUnavailableError:
        result.litellm_running = None
    result.litellm_expected = pinned_litellm_version()
    matches = bool(result.litellm_running) and result.litellm_running == result.litellm_expected
    result.litellm_matches = ezt.boolean(matches)
    # The disk the prompt log grows on: the host has one, and it fills.
    result.disk = disk_room(log_dir(APP.cfg))
    # Each provider's listing and its age; stale when not read lately,
    # which is how a provider outage shows the same day (RunPod's v1 API
    # was retired and the last report stood for a day before anyone saw).
    listings = APP.fleet.listing_reader.freshness()
    result.listings = [
        Box(provider=li.provider, ago=li.ago, error=li.error, stale=ezt.boolean(li.stale)) for li in listings
    ]
    stale = any(listing.stale for listing in listings)
    result.gateway_ok = ezt.boolean(matches and not (result.disk and result.disk.is_low) and not stale)
    return result


# Below this share of the disk free, the Gateway tile goes warm.
DISK_LOW_FRACTION = 0.15


def disk_room(path: pathlib.Path):
    """Free and total space of the disk holding `path`, for the Gateway tile.

    None when the path is not there, which is a developer's checkout
    without a prompt log, not a disk to report on.
    """
    try:
        usage = shutil.disk_usage(path)
    except FileNotFoundError:
        return None
    low = usage.free < usage.total * DISK_LOW_FRACTION
    return Box(
        free_h=fmt.gigabytes(usage.free),
        total_h=fmt.gigabytes(usage.total),
        # The free share is the glance: "is this low?" is a percentage question.
        free_pct=fmt.pct(usage.free / usage.total),
        is_low=low,
        low=ezt.boolean(low),
    )


# How far back Recent work reaches.
RECENT_DAYS = 14

# Bootstrap icon for each kind of recent work.
_WORK_ICONS = {
    "approved": "bi-check-circle",
    "denied": "bi-x-circle",
    "used": "bi-key",
    "service_key": "bi-robot",
    "tier": "bi-sliders",
    "add_deployment": "bi-plus-circle",
    "remove_deployment": "bi-dash-circle",
    "approve_rental": "bi-hdd-network",
    "approve_box": "bi-hdd-network",  # rows written before the rename, until retention prunes them
    "admin_label": "bi-flag",  # logged before admin labels were removed; old rows still render
    "restrict_project": "bi-shield-lock",
    "revoke_key": "bi-slash-circle",
}


def _key_ask(r) -> str:
    """What a key request asks for, in words: 'one service key for tooling, "hadoop CI"'."""
    want = {**r.wanted, **(r.granted or {})}
    tier = want.get("tier") or "service"
    kind = "personal free-tier key" if tier == TIER_FREE else f"{tier.replace('_', ' ')} key"
    where = f" for {r.project}" if r.project else ""
    purpose = f', "{want["purpose"]}"' if want.get("purpose") else ""
    return f"one {kind}{where}{purpose}"


def _approval_means(r) -> str:
    """What saying yes to a pending request does, in words."""
    if r.kind == "capacity":
        return f"Sets {r.project}'s weekly allocation to {fmt.tokens(r.wanted.get('token_cap') or 0)} tokens, at once."
    return (
        f"Lets {r.requester} create {_key_ask(r)}. Nothing is created until they do; "
        f"they have {APPROVAL_TTL_DAYS} days."
    )


def _open_approval_rows(stored) -> list:
    """Key approvals granted and not yet used: the rights still outstanding."""
    rows = []
    for r in stored:
        if r.kind != "key" or not r.is_actionable():
            continue
        exp = r.expires_at()
        days_left = (exp.date() - dt.datetime.now(dt.UTC).date()).days if exp else None
        rows.append(
            Box(
                requester=r.requester,
                ask=_key_ask(r),
                decided_by=r.decided_by,
                decided_on=(r.decided_at or "")[:10],
                expires_h=fmt.when(exp.date()) if exp else "",
                soon=ezt.boolean(days_left is not None and days_left <= 3),
            )
        )
    return sorted(rows, key=lambda row: row.expires_h)


def _work(at: str, by: str, kind: str, sentence: str) -> Box:
    return Box(at=fmt.moment(at), by=by or "", sentence=sentence, icon=_WORK_ICONS.get(kind, "bi-dot"), ago=fmt.ago(at))


async def _recent_work(stored, *, only: str | None = None) -> list:
    """What admins did lately, newest first, from every record that keeps it.

    Request decisions and approvals used come from the requests; service
    keys from their creator on the key; tier changes from the tier; the
    rest from the action log. Each source is read on its own, so one being
    down thins the list rather than emptying the page.
    """
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=RECENT_DAYS)).isoformat(timespec="seconds")
    work = []
    for r in stored:
        what = "capacity" if r.kind == "capacity" else _key_ask(r)
        subject = r.project if r.kind == "capacity" else r.requester
        if r.decided_at:
            if r.state == "denied":
                work.append(_work(r.decided_at, r.decided_by, "denied", f"Denied {subject}'s request for {what}."))
            elif r.kind == "capacity":
                cap = fmt.tokens((r.granted or r.wanted).get("token_cap") or 0)
                work.append(
                    _work(r.decided_at, r.decided_by, "approved", f"Raised {r.project}'s weekly allocation to {cap}.")
                )
            else:
                work.append(_work(r.decided_at, r.decided_by, "approved", f"Approved {r.requester} to create {what}."))
        if r.consumed_at:
            work.append(
                _work(r.consumed_at, r.requester, "used", f"{r.requester} used their approval and created {what}.")
            )
    # A service key made by exercising an approval is already in the list
    # above, as the approval's use; only one made directly by a PMC member
    # is news here. The two are told apart by who made it and what for.
    by_approval = {
        (r.requester, (r.granted or r.wanted).get("purpose") or "") for r in stored if r.kind == "key" and r.consumed_at
    }
    try:
        for k in await APP.backend.keys.find():
            if k.is_service and k.user and k.created_at and (k.user, k.purpose) not in by_approval:
                named = f' "{k.purpose}"' if k.purpose else ""
                work.append(_work(k.created_at, k.user, "service_key", f"Created {k.project}'s service key{named}."))
    except BackendUnavailableError:
        pass
    for tier in TIERS:
        try:
            change = await APP.backend.tiers.last_change(tier)
        except BackendUnavailableError:
            change = None
        if change:
            label = "free tier" if tier == TIER_FREE else f"{tier} tier"
            work.append(_work(change.at, change.by, "tier", f"Changed the {label}'s limits."))
    try:
        for a in await APP.actions.recent(RECENT_DAYS):
            work.append(_work(a.at, a.by, a.what, a.sentence))
    except BackendUnavailableError:
        pass
    work = [w for w in work if w.at >= since and (only is None or w.by == only)]
    return sorted(work, key=lambda w: w.at, reverse=True)


def _stamp(at) -> str:
    """LiteLLM's own stamp on a memory row, to the minute."""
    at = str(at or "")
    return f"{at[:16].replace('T', ' ')} UTC" if at else ""


# What a site admin can press to deal with each kind of skew: (where the
# form posts, what the button says). A kind with no entry has no button yet
# and is put right some other way.
_SKEW_ACTIONS = {
    "project": ("/do-restrict-project", "Restrict"),
}


def _skew_rows(entries) -> list:
    """Template rows for the Admin page's "Work needed"."""
    return [
        Box(
            what=n.get("what") or "",
            subject=n.get("subject") or "",
            action=_SKEW_ACTIONS.get(n.get("kind"), ("", ""))[0],
            action_label=_SKEW_ACTIONS.get(n.get("kind"), ("", ""))[1],
            # How long it has been wrong, the glance and the exact time under
            # the pointer like every other time on the page. An unchanged row
            # is not rewritten, so its last write says nothing about when it
            # was last checked.
            since_ago=fmt.ago(n.get("first_seen") or ""),
            since_at=fmt.moment(n.get("first_seen") or ""),
        )
        for n in entries
    ]


def _request_rows(reqs) -> list:
    """Template rows for a request list.

    `wanted_h` and `granted_h` are rendered here because what a request is
    asking for depends on its kind, and ezt has no way to branch on that.
    """
    out = []
    for r in reqs:
        if r.kind == "capacity":
            wanted = fmt.tokens(r.wanted.get("token_cap") or 0)
            granted = fmt.tokens(r.granted.get("token_cap") or 0) if r.granted else ""
            what = "capacity"
        else:
            wanted = r.wanted.get("purpose") or "?"
            granted = r.granted.get("purpose") or "" if r.granted else ""
            what = "key"
        exp = r.expires_at()
        out.append(
            Box(
                id=r.id,
                kind=r.kind,
                what=what,
                requester=r.requester,
                project=r.project or "",
                reason=r.reason,
                wanted_h=wanted,
                granted_h=granted,
                tier=r.wanted.get("tier") or "",
                state=r.state,
                is_pending=ezt.boolean(r.state == "pending"),
                is_approved=ezt.boolean(r.state == "approved"),
                is_denied=ezt.boolean(r.state == "denied"),
                is_capacity=ezt.boolean(r.kind == "capacity"),
                actionable=ezt.boolean(r.is_actionable()),
                # Only worth showing the ask when it differs. "30M, asked
                # 30M" is noise on every approved-as-requested row.
                was_adjusted=ezt.boolean(bool(r.granted) and r.granted != r.wanted),
                decision_reason=r.decision_reason,
                decided_by=r.decided_by,
                means=_approval_means(r) if r.state == "pending" else "",
                # The question a requester actually has: how long have I
                # got to act on this.
                expires_h=fmt.when(exp.date()) if exp else "",
                created_at=fmt.moment(r.created_at),
                created_ago=fmt.ago(r.created_at),
            )
        )
    return out


# The periods /admin/capacity offers, in days.
CAPACITY_PERIODS = (7, 30, 90)


def door_rows(markers: dict[str, Box], *, today: dt.date, days: int) -> list[Box]:
    """Closed days with failures before any model was resolved, newest first."""
    rows = []
    for offset in range(days):
        day = (today - dt.timedelta(days=offset)).isoformat()
        counts = markers.get(day, {}).get("door")
        if not counts:
            continue
        rows.append(
            Box(
                day=day,
                total=counts.total,
                addresses=counts.addresses,
                tokens=counts.tokens,
                largest=counts.largest,
                majority=ezt.boolean(counts.largest > 1 and counts.largest * 2 > counts.total),
                errors=", ".join(f"{name} ({n})" for name, n in sorted(counts.errors.items())),
            )
        )
    return rows


@APP.get("/admin/capacity")
@asfquart.auth.require(LlmaoRequirements.site_admin)
@APP.use_template(TEMPLATES / "capacity.ezt")
@page(title="Capacity")
async def admin_capacity(result):
    """What the fleet did and cost, and what the providers we pay were paid.

    For deciding whether to rent another machine or return one, and for budgeting.
    Built from the hourly capacity rows and LiteLLM's daily activity; each
    half is read on its own, so one being down leaves the other.
    """
    result.admin_nav = "capacity"
    try:
        days = int(quart.request.args.get("days") or 30)
    except ValueError:
        days = 30
    if days not in CAPACITY_PERIODS:
        days = 30
    today = dt.datetime.now(dt.UTC).date()
    result.period_days = days
    result.periods = [Box(days=d, active=ezt.boolean(d == days)) for d in CAPACITY_PERIODS]

    try:
        rows = await APP.capacity.read(days)
        result.capacity_down = ezt.boolean(False)
    except BackendUnavailableError:
        rows = []
        result.capacity_down = ezt.boolean(True)
    fleet = summarise_capacity(rows, today=today, period_days=days)
    result.fleet_cost_per_day = fmt.money(fleet.cost_per_day)
    result.fleet_tokens_per_day = fmt.tokens(int(fleet.tokens_per_day))
    result.unpriced_hours = fleet.unpriced_hours or None

    # Demand: the same hours from the other side, what was asked of each
    # model. Read on its own as well, so an empty answer is its own notice.
    try:
        demand_rows = await APP.capacity.read_demand(days)
        result.demand_down = ezt.boolean(False)
    except BackendUnavailableError:
        demand_rows = []
        result.demand_down = ezt.boolean(True)
    demand = summarise_demand(demand_rows, today=today, period_days=days)

    try:
        result.door_rows = door_rows(await APP.capacity.demand_days_done(), today=today, days=days)
        result.door_down = ezt.boolean(False)
    except BackendUnavailableError:
        result.door_rows = []
        result.door_down = ezt.boolean(True)

    # What the providers report now, to say which rentals have ended; None
    # until a provider has been read, which says nothing either way.
    reader = APP.fleet.listing_reader
    listed = {r.ident: r.status for r in reader} if reader.sets else None
    live_servers = {f"{s.host}:{s.listen_port}" for s in APP.fleet.servers}
    catalog = {str(m.model_name): str(m.model_info.get("display_name") or m.model_name) for m in APP.models}
    result.cards, result.dormant = capacity_cards(
        fleet.models,
        demand,
        catalog=catalog,
        live={d.model_name for d in APP.fleet.deployments},
        today=today,
        period_days=days,
        listed=listed,
        live_servers=live_servers,
    )

    # What to do about it, over the same period: the rules in planning.py,
    # given each model's recipe and which rentals serve now.
    advisor = Advisor(
        supply=fleet,
        demand=demand,
        recipes={str(m.model_name): VllmRecipe.from_model(m) for m in APP.models},
        current={s.rental.ident for s in APP.fleet.servers if s.rental is not None},
        period_days=days,
    )
    result.recommendations = [_recommendation_row(r) for r in advisor.advise()]

    try:
        spent = await APP.backend.metering.provider_spend(days_to_read(days, today))
        result.spend_down = ezt.boolean(False)
    except BackendUnavailableError:
        spent = []
        result.spend_down = ezt.boolean(True)
    providers = summarise_spend(spent, today=today, period_days=days)
    result.providers = [_spend_provider_row(p, days=_period(today, days)) for p in providers]
    result.spend_month_to_date = fmt.money(sum(p.month_to_date_usd for p in providers))
    result.spend_projected = fmt.money(sum(p.projected_month_usd for p in providers))
    return result


def _recommendation_row(rec) -> Box:
    """One recommendation for the template: the verb, the sentences, and the card it points at."""
    return Box(
        verb=rec.verb,
        headline=rec.headline,
        evidence=list(rec.evidence),
        action=list(rec.action),
        model=rec.model,
        saving=fmt.money(rec.saving_usd_per_day) if rec.saving_usd_per_day else "",
    )


# A model with nothing serving it now and nothing seen for this long is a footnote.
DORMANT_DAYS = 7


def capacity_cards(
    supply: list,
    demand: list,
    *,
    catalog: dict[str, str],
    live: set[str],
    today: dt.date,
    period_days: int,
    listed: dict[str, str] | None = None,
    live_servers: set[str] = frozenset(),
) -> tuple[list, list]:
    """One card per model: what it served and what was asked of it, joined by name.

    The two come from different stores and either may be missing: sampling
    started later than the spend log reaches back, and a day's demand is
    rolled up the morning after. A card shows whichever it has. Models
    with a deployment now come first, then by rental cost. A model with
    nothing serving it and nothing seen for DORMANT_DAYS is returned in
    the second list, for a footnote, so a retired model does not sit
    among the live ones by the cost it once had.
    """
    pairs: dict[str, Box] = {}
    for m in supply:
        pairs.setdefault(m.model_name, Box(supply=None, demand=None)).supply = m
    for d in demand:
        pairs.setdefault(d.model, Box(supply=None, demand=None)).demand = d
    recent = (today - dt.timedelta(days=DORMANT_DAYS)).isoformat()
    days = _period(today, period_days)
    cards, dormant, cost = [], [], {}
    for name, pair in pairs.items():
        last = max(h for h in ((pair.supply and pair.supply.last_hour), (pair.demand and pair.demand.last_hour)) if h)
        card = Box(
            model_name=name,
            display_name=catalog.get(name, name),
            live=ezt.boolean(name in live),
            supply=pair.supply
            and _capacity_model_row(pair.supply, days=days, listed=listed, live_servers=live_servers),
            demand=pair.demand and _demand_model_row(pair.demand, days=days),
            last_seen=fmt.day(last),
            cost=fmt.money(pair.supply.cost_usd) if pair.supply else "",
            hours=pair.supply.hours if pair.supply else 0,
        )
        cost[name] = pair.supply.cost_usd if pair.supply else 0.0
        (dormant if name not in live and last[:10] < recent else cards).append(card)
    cards.sort(key=lambda c: (not c.live, -cost[c.model_name], c.model_name))
    dormant.sort(key=lambda c: c.model_name)
    return cards, dormant


def _period(today: dt.date, period_days: int) -> list[str]:
    """Every day of the period as ISO dates, oldest first, today last."""
    first = today - dt.timedelta(days=period_days - 1)
    return [(first + dt.timedelta(days=i)).isoformat() for i in range(period_days)]


def _chart(series: list, days: list[str], unit: str) -> str:
    """A day-by-day series as the JSON a chart is drawn from, or "" with nothing to draw.

    The chart's axis is the calendar, every day of the period, so a day
    with no row is drawn as zero and a series that stopped reads as having
    stopped. The unit names how the page formats the values.
    """
    if not series:
        return ""
    have = {p.day: p.value for p in series}
    # A plain dict: it is only serialised, and "values" is a dict method name.
    return json.dumps({"days": days, "values": [have.get(d, 0) for d in days], "unit": unit})


def _demand_model_row(m, *, days: list[str] = ()) -> Box:
    """One model's demand over the period, for the template."""

    def shares(items, top=6):
        return [
            Box(name=i.name, requests=f"{i.requests:,}", prompt_tokens=fmt.tokens(i.prompt_tokens)) for i in items[:top]
        ]

    return Box(
        model=m.model,
        days=m.days,
        requests=f"{m.requests:,}",
        requests_per_day=f"{m.requests_per_day:,.0f}",
        prompt_tokens=fmt.tokens(m.prompt_tokens),
        completion_tokens=fmt.tokens(m.completion_tokens),
        refused_total=f"{m.refused_total:,}",
        refused_any=ezt.boolean(m.refused_total > 0),
        refused_pct=fmt.pct(m.refused_total / m.requests) if m.requests else 0,
        refused_hot=ezt.boolean(m.requests > 0 and m.refused_total / m.requests >= 0.05),
        refused=[Box(name=r.name, count=f"{r.count:,}") for r in m.refused[:6]],
        by_project=shares(m.by_project),
        by_tool=shares(m.by_tool),
        prompt_len=[Box(name=b.name, count=f"{b.count:,}") for b in m.prompt_len],
        duration_p50=fmt.seconds(m.duration_p50_s),
        duration_p95_worst=fmt.seconds(m.duration_p95_worst_s),
        request_chart=_chart(m.daily_requests, days, "requests"),
        # What only the prompt log says, present once a day has been rolled
        # up with its log side; nothing is shown for a period without one.
        log_any=ezt.boolean(m.log_requests > 0),
        log_requests=f"{m.log_requests:,}",
        streamed=f"{m.streamed:,}",
        with_tools=f"{m.with_tools:,}",
        finish_length=f"{m.finish_length:,}",
        ttft_p50=fmt.seconds(m.ttft_p50_s) if m.ttft_p50_s is not None else "",
        ttft_p95_worst=fmt.seconds(m.ttft_p95_worst_s) if m.ttft_p95_worst_s is not None else "",
        # The reconciliation: the two pipelines should have seen the same
        # requests. A gap one way is logging loss, the other way spend-log
        # loss; either is worth a look.
        log_gap_any=ezt.boolean(m.log_requests > 0 and m.log_requests != m.requests),
    )


def _line_status(line, listed: dict[str, str] | None, live_servers: set[str]) -> str:
    """What has become of a line's rental: nothing to say while it is running.

    A stamped line is checked against what the providers report now:
    "ended" when no provider lists the rental, else the provider's own
    word when it is not running ("exited"). While no provider has been
    read, nothing can be said. A line from before the stamp, named by its
    address, is "gone" when no server of ours has that address now.
    """
    if line.rental:
        if listed is None:
            return ""
        status = listed.get(line.rental)
        if status is None:
            return "ended"
        return "" if status == "running" else status
    return "" if any(a in live_servers for a in line.addresses) else "gone"


def _capacity_model_row(
    m, *, days: list[str] = (), listed: dict[str, str] | None = None, live_servers: set[str] = frozenset()
) -> Box:
    # How long requests sat in vLLM's queue before it started on them. Each
    # hourly row keeps the 95th percentile of that hour (95% of requests
    # waited no longer); this is the worst such hour in the period, the one
    # that says whether the model ever ran short of room.
    #
    # vLLM records queue time in a histogram whose smallest bucket is 0.3s,
    # so it cannot tell 0.01s from 0.29s. A value of 0.3 therefore means
    # "under 0.3s", which for a person reading the page is "no real wait".
    # None means no request queued at all in the period.
    #
    # Shown only when it says something: a figure of "<0.3s" is the same
    # news as no figure, and the template leaves an empty one out.
    worst = m.queue_p95_worst_s
    queue_p95 = f"{worst:g}s" if worst is not None and worst > 0.3 else ""

    return Box(
        model_name=m.model_name,
        cost_per_day=fmt.money(m.cost_per_day),
        tokens_per_day=fmt.tokens(int(m.tokens_per_day)),
        # Empty, not a dash, when nothing priced served anything: the template
        # leaves it out. The long form because $0.00 is a real figure (a free
        # machine), distinct from unknown.
        usd_per_mtok=fmt.money(m.usd_per_mtok) if m.usd_per_mtok is not None else "",
        busy=fmt.pct(m.busy),
        busy_hot=ezt.boolean(m.busy >= 0.8),
        # The waiting meter, the peak and the worst queue are one story,
        # told only when a request queued at all in the period. A meter at
        # 0% on every card said nothing.
        queued=ezt.boolean(m.waiting > 0 or m.waiting_peak > 0),
        waiting=fmt.pct(m.waiting),
        waiting_hot=ezt.boolean(m.waiting >= 0.05),
        kv_peak=fmt.pct(m.kv_peak),
        kv_hot=ezt.boolean(m.kv_peak >= 0.9),
        waiting_peak=m.waiting_peak,
        preemptions=m.preemptions or None,
        queue_p95=queue_p95,
        servers_queued=ezt.boolean(any(srv.waiting > 0 for srv in m.servers)),
        # Which rental ran out of cache is the column's point: the model
        # total above says it happened, this says where.
        servers_preempted=ezt.boolean(any(srv.preemptions for srv in m.servers)),
        prompt_tokens=fmt.tokens(m.prompt_tokens),
        generation_tokens=fmt.tokens(m.generation_tokens),
        requests=f"{m.requests:,}",
        hours=m.hours,
        unpriced_hours=m.unpriced_hours or None,
        token_chart=_chart(m.daily_tokens, days, "tokens"),
        servers=[
            Box(
                server=srv.server,
                label=srv.label,
                seen=fmt.span(srv.first_hour, srv.last_hour),
                status=_line_status(srv, listed, live_servers),
                usd_per_hour=f"${srv.usd_per_hour:.3f}/hr" if srv.usd_per_hour is not None else "unpriced",
                busy=fmt.pct(srv.busy),
                waiting=fmt.pct(srv.waiting),
                kv_peak=fmt.pct(srv.kv_peak),
                preempted=srv.preemptions or "",
                tokens=fmt.tokens(srv.tokens),
            )
            for srv in m.servers
        ],
    )


def _spend_provider_row(p, *, days: list[str] = ()) -> Box:
    projected = p.projected_month_usd
    return Box(
        provider=p.provider,
        period=fmt.money(p.period_usd),
        today=fmt.money(p.today_usd),
        month_to_date=fmt.money(p.month_to_date_usd),
        projected=fmt.money(projected),
        models=[Box(name=x.name, usd=fmt.money(x.usd)) for x in p.models],
        projects=[Box(name=x.name, usd=fmt.money(x.usd)) for x in p.projects],
        spend_chart=_chart([Box(day=d.day, value=d.usd) for d in p.daily], days, "usd"),
    )


@APP.get("/admin/tiers")
@asfquart.auth.require(LlmaoRequirements.site_admin)
@APP.use_template(TEMPLATES / "tiers.ezt")
@page(title="Tiers")
async def admin_tiers(result):
    """Allowances and rate limits per tier."""
    result.admin_nav = "tiers"
    ident = await current_identity(APP.cfg)
    result.tiers = [
        Box(
            tier=t["tier"],
            label=t["tier"].replace("_", " "),
            rpm_limit=t.get("rpm_limit") or "",
            tpm_limit=t.get("tpm_limit") or "",
            max_parallel_requests=t.get("max_parallel_requests") or "",
            # Only the free tier meters tokens. A project key draws on the
            # project's allocation and a service key on its own, so a cap
            # here would be a third ceiling nobody asked for.
            has_cap=ezt.boolean(t.get("token_cap") is not None),
            token_cap=t.get("token_cap") or "",
            token_window_days=t.get("token_window_days") or "",
        )
        for t in await APP.seam.tiers(ident)
    ]
    return result


@APP.post("/do-set-tier")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_set_tier():
    """Change one tier.

    Empty fields are left alone rather than cleared: a form that blanked
    everything it did not mention would uncap a tier by omission, which is
    the opposite of what this page is for.
    """
    form = await quart.request.form

    def _int(name):
        raw = (form.get(name) or "").replace(",", "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    try:
        ident = await current_identity(APP.cfg)
        await APP.seam.set_tier(
            ident,
            (form.get("tier") or "").strip(),
            rpm_limit=_int("rpm_limit"),
            tpm_limit=_int("tpm_limit"),
            max_parallel_requests=_int("max_parallel_requests"),
            token_cap=_int("token_cap"),
            token_window_days=_int("token_window_days"),
        )
        await flash_success(
            "Tier updated. The token cap applies immediately; rate limits apply to keys issued from now on."
        )
    except (AuthzError, BackendUnavailableError, ValueError) as e:
        await flash_danger(str(e))
    return _see_other("/admin/tiers")


@APP.post("/do-request-capacity")
@asfquart.auth.require
async def do_request_capacity():
    form = await quart.request.form
    project = (form.get("project") or "").strip()
    # The fallback redirect below is built from this, and it is built whether
    # or not the seam accepted the project -- so it is the one value on this
    # handler that reaches a Location header without having been checked.
    # A committee name is lowercase alphanumeric with hyphens; anything else
    # is not a project, so there is nowhere to send the caller.
    if project and not _PROJECT_NAME.fullmatch(project):
        await flash_danger("That is not a project name.")
        return _see_other("/projects")
    try:
        cap = int((form.get("token_cap") or "0").replace(",", "").strip() or 0)
    except ValueError:
        cap = 0
    try:
        ident = await current_identity(APP.cfg)
        await APP.seam.request_capacity(ident, project, token_cap=cap, reason=form.get("reason") or "")
        await flash_success("Request sent. You will see the answer on this page.")
    except (AuthzError, BackendUnavailableError, ValueError) as e:
        await flash_danger(str(e))
    return _see_other(_safe_after_path(form.get("after_path"), f"/projects/{project}"))


@APP.post("/do-request-key")
@asfquart.auth.require
async def do_request_key():
    form = await quart.request.form
    try:
        ident = await current_identity(APP.cfg)
        await APP.seam.request_key(
            ident,
            purpose=form.get("purpose") or "",
            tier=form.get("tier") or "",
            reason=form.get("reason") or "",
            project=(form.get("project") or "").strip() or None,
        )
        await flash_success("Request sent. If approved you will create the key here.")
    except (AuthzError, BackendUnavailableError, ValueError) as e:
        await flash_danger(str(e))
    return _see_other(_safe_after_path(form.get("after_path"), "/keys"))


@APP.post("/do-decide-request")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_decide_request():
    """Approve, adjust or deny.

    An adjusted capacity figure arrives in the same form as the decision, so
    approving as-asked and approving-but-smaller are one action rather than
    two screens.
    """
    form = await quart.request.form
    granted = None
    raw = (form.get("granted_token_cap") or "").replace(",", "").strip()
    if raw:
        try:
            granted = {"token_cap": int(raw)}
        except ValueError:
            granted = None
    try:
        ident = await current_identity(APP.cfg)
        req = await APP.seam.decide_request(
            ident,
            (form.get("request_id") or "").strip(),
            approve=(form.get("decision") == "approve"),
            reason=form.get("reason") or "",
            granted=granted,
        )
        await flash_success(_decided_h(req))
    except (AuthzError, BackendUnavailableError, ValueError) as e:
        await flash_danger(str(e))
    return _see_other("/admin#requests")


def _decided_h(r) -> str:
    """What the admin just did, in words, so a yes to the wrong thing is caught at once."""
    if r.state == "denied":
        subject = r.project if r.kind == "capacity" else r.requester
        return f"Denied {subject}'s request. They will see your reason."
    if r.kind == "capacity":
        cap = fmt.tokens(r.granted.get("token_cap") or 0)
        return f"Raised {r.project}'s weekly allocation to {cap}. It applies now."
    exp = r.expires_at()
    until = f" until {exp.date().isoformat()}" if exp else ""
    return f"Approved: {r.requester} may create {_key_ask(r)}{until}."


@APP.get("/keys/other")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "keys_other.ezt")
@page(title="Service keys")
async def keys_other_list(result):
    """Service keys — every key with no human at the keyboard.

    Reached from Admin rather than the committer nav: a committer seeing
    other people's service keys learned nothing and could act on none of
    it. The URL is unchanged so existing links keep working.
    """
    if not result.can_create_service_key:
        raise AuthzError("Service keys are limited to PMC members and site admins.")
    result.admin_nav = "keys"  # the pills show only to a site admin; a PMC member sees the list alone
    ident = await current_identity(APP.cfg)
    seam = APP.seam
    # A site admin sees every service key there is, from one listing: the
    # projects they happen to belong to have no say. A PMC member sees
    # their projects'. A key is listed once however many projects share it.
    by_id: dict[str, KeyInfo] = {}
    try:
        if ident.is_site_admin:
            keys = await seam.list_service_keys(ident)
        else:
            keys = [k for p in ident.committees for k in await seam.list_service_keys(ident, p)]
        for k in keys:
            by_id.setdefault(k.token_id, k)
    except BackendUnavailableError as e:
        await flash_danger(str(e))
    result["keys"] = _key_rows(list(by_id.values()), after_path="/keys/other")
    return result


@APP.get("/keys/new")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "key_create.ezt")
@page(title="Create personal key")
async def keys_new_form(result):
    model = (quart.request.args.get("model") or "").strip()
    result.for_model = model
    result.has_for_model = ezt.boolean(bool(model))
    # Nothing to choose between, so do not make them choose.
    if not result.form_project and len(result.projects) == 1:
        result.form_project = result.projects[0].name
    return result


@APP.post("/do-create-key")
@asfquart.auth.require
async def do_create_key():
    form = await quart.request.form
    project = (form.get("project") or "").strip()
    purpose = (form.get("purpose") or "").strip()
    try:
        ident = await current_identity(APP.cfg)
        seam = APP.seam
        created = await seam.create_personal_key(ident, project, purpose)
    except (AuthzError, BackendUnavailableError) as e:
        await flash_danger(str(e))
        return _see_other("/keys/new")
    await _flash_key_created(
        created,
        kind_label="Personal",
        keys_back="/keys",
        keys_create_another="/keys/new",
    )
    return _see_other("/keys")


@APP.post("/do-create-approved-key")
@asfquart.auth.require
async def do_create_approved_key():
    """Exercise an approval.

    The admin approved the RIGHT to create this key, not the key itself. It
    is created here, by the person who asked, and the secret is revealed to
    them once -- so it never sits in a message anywhere.

    The form carries only the approval id. Every parameter comes from the
    approval, because a form that could name its own tier would make the
    approval decorative.
    """
    form = await quart.request.form
    try:
        ident = await current_identity(APP.cfg)
        created = await APP.seam.create_approved_key(ident, (form.get("approval_id") or "").strip())
    except (AuthzError, BackendUnavailableError, ValueError) as e:
        await flash_danger(str(e))
        return _see_other("/keys")
    await _flash_key_created(
        created,
        kind_label="Approved",
        keys_back="/keys",
        keys_create_another="/keys",
    )
    return _see_other("/keys")


@APP.get("/keys/other/new")
@asfquart.auth.require
@APP.use_template(TEMPLATES / "key_create_other.ezt")
@page(title="Create service key")
async def keys_other_new_form(result):
    if not result.can_create_service_key:
        raise AuthzError("Only PMC members and site admins may create service keys.")
    return result


@APP.post("/do-create-other-key")
@asfquart.auth.require
async def do_create_other_key():
    form = await quart.request.form
    project = (form.get("project") or "").strip()
    purpose = (form.get("purpose") or "").strip()
    ident = await current_identity(APP.cfg)
    if not (ident.is_site_admin or ident.committees):
        await flash_danger("Only PMC members and site admins may create service keys.")
        return _see_other("/keys/other/new")
    try:
        seam = APP.seam
        created = await seam.create_service_key(ident, project, purpose)
    except (AuthzError, BackendUnavailableError) as e:
        await flash_danger(str(e))
        return _see_other("/keys/other/new")
    await _flash_key_created(
        created,
        kind_label="Service",
        keys_back="/keys/other",
        keys_create_another="/keys/other/new",
    )
    return _see_other("/keys/other")


@APP.post("/do-restrict-project")
@asfquart.auth.require(LlmaoRequirements.site_admin)
async def do_restrict_project():
    """A site admin puts a pretend project back to our own rentals only."""
    form = await quart.request.form
    project = (form.get("subject") or "").strip()
    try:
        ident = await current_identity(APP.cfg)
        await APP.seam.restrict_pretend_project(ident, project)
        await _done(ident, "restrict_project", project, f"Restricted {project} to our own rentals.")
    except (AuthzError, BackendUnavailableError) as e:
        await flash_danger(str(e))
    return _see_other("/admin")


@APP.post("/do-acknowledge")
@asfquart.auth.require
async def do_acknowledge():
    """Mark one log entry seen. Whose it is to clear is the seam's to decide.

    The button is on every page, so this goes back to whichever one it was
    pressed on.
    """
    form = await quart.request.form
    try:
        await APP.seam.acknowledge(await current_identity(APP.cfg), form.get("key") or "")
    except (AuthzError, BackendUnavailableError) as e:
        await flash_danger(str(e))
    return _see_other(_safe_back())


@APP.post("/do-act-as-user")
@asfquart.auth.require
async def do_act_as_user():
    """A site admin turns operating as a normal user on or off.

    The checkbox is in the name menu on every page, so this goes back to
    the page it was ticked on. An admin page that refuses an admin who just
    became a normal user bounces them from there, as it would anyone.
    """
    form = await quart.request.form
    client_session = await asfquart.session.read()
    if client_session is None or not auth.is_site_admin(client_session, APP.cfg):
        await flash_danger("That is limited to site admins.")
        return _see_other(_safe_back())
    auth.act_as_user(client_session, bool(form.get("on")))
    return _see_other(_safe_back())


@APP.post("/do-revoke-key")
@asfquart.auth.require
async def do_revoke_key():
    form = await quart.request.form
    token_id = (form.get("token_id") or form.get("token") or "").strip()
    after_path = _safe_after_path(form.get("after_path"))
    try:
        ident = await current_identity(APP.cfg)
        seam = APP.seam
        key = await seam.revoke_key(ident, token_id)
        if key.user == ident.uid:
            # Someone tidying their own keys is not admin work.
            await flash_success("Key revoked.")
        else:
            whose = f"{key.project}'s service key" if key.is_service else f"{key.user}'s key"
            named = f" '{key.purpose}'" if key.purpose else ""
            await _done(ident, "revoke_key", key.project or key.user or "", f"Revoked {whose}{named}.")
    except (AuthzError, BackendUnavailableError) as e:
        await flash_danger(str(e))
    return _see_other(after_path)


@APP.get("/static/<path:filename>")
async def serve_static(filename: str):
    return await quart.send_from_directory(STATICDIR, filename)


@APP.get("/favicon.ico")
async def serve_favicon():
    return await quart.send_from_directory(STATICDIR, "favicon.ico")
