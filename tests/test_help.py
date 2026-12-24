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

"""Help markdown renders inside the page frame."""

import asyncio
import html
import io
import json
import pathlib
import re
import tomllib

import asfquart
import ezt
import pytest
from box import Box

from llmao.models import load_models
from tests.test_pages_models import _fleet as fleet_with
from tests.test_pages_models import _server as server

THIS_DIR = pathlib.Path(__file__).resolve().parent.parent


def _pages():
    if asfquart.APP is None:
        asfquart.construct(
            "llmao", app_dir=str(THIS_DIR), cfg_file="config.yaml.example", oauth=False, force_login=False
        )
    import pages

    return pages


def test_article_renders_markdown_and_raw_html(tmp_path):
    (tmp_path / "index.md").write_text("# Overview\n\nHello <em>there</em>\n", encoding="utf-8")
    (tmp_path / "faq.md").write_text("# FAQ\n\nQuestions\n", encoding="utf-8")
    doc = _pages().help_article("index", tmp_path)
    assert doc.title == "Overview"
    assert "<em>there</em>" in doc.html
    assert "<h1>" in doc.html
    titles = [item.title for item in _pages().help_articles(tmp_path)]
    assert titles == ["FAQ"]


def test_unknown_slug_is_missing(tmp_path):
    assert _pages().help_article("../secret", tmp_path) is None
    assert _pages().help_article("missing", tmp_path) is None


def test_help_template_uses_the_page_frame(tmp_path):
    (tmp_path / "index.md").write_text("# Overview\n\nBody text\n", encoding="utf-8")
    doc = _pages().help_article("index", tmp_path)
    data = Box(
        title=doc.title,
        body=doc.html,
        guides=[Box(slug="pi", title="Pi")],
        flashes=[],
        work=None,
        notices=[],
        uid=None,
        name=None,
        is_site_admin=ezt.boolean(False),
        admin_at_heart=ezt.boolean(False),
        as_user=ezt.boolean(False),
        nav="help",
        login_back="/help",
        restarted_at="",
        repo="https://example.test/llmao",
        commit="abc",
        can_create_service_key=ezt.boolean(False),
    )
    template = ezt.Template(str(THIS_DIR / "templates" / "help.ezt"), base_format=ezt.FORMAT_HTML)
    buf = io.StringIO()
    template.generate(buf, data)
    out = buf.getvalue()
    assert "<h1>Overview</h1>" in out
    assert "&lt;h1&gt;" not in out
    assert "Body text" in out
    assert 'href="/help"' in out
    # The bar marks the page you are on, and only that one.
    assert 'class="nav-link active" href="/help" aria-current="page"' in out
    assert out.count('aria-current="page"') == 1
    # Signing in from here comes back here.
    assert 'href="/auth?login=/help"' in out
    assert "Apache LLMAO" in out
    # Help is a utility: once in the bar, after the working pages.
    assert out.count(">Help</a>") == 1
    # The links the ASF asks project sites to carry in their navigation.
    for text, url in (
        ("License", "https://www.apache.org/licenses/"),
        ("Sponsorship", "https://www.apache.org/foundation/sponsorship.html"),
        ("Thanks", "https://www.apache.org/foundation/thanks.html"),
        ("Security", "https://www.apache.org/security/"),
        ("Privacy", "https://privacy.apache.org/policies/privacy-policy-public.html"),
    ):
        assert f'<a class="dropdown-item" href="{url}">{text}</a>' in out
    assert 'href="https://www.apache.org/"' in out
    footer = out[out.index("<footer") :]
    assert "registered trademarks or" in footer
    assert '<a href="https://www.apache.org/">The Apache Software Foundation</a>' in footer
    assert "™" not in out and "&trade;" not in out
    assert 'href="/help/faq"' in out
    # The terms are linked beside the privacy policy, not listed as a guide.
    assert 'href="/help/terms">Terms of Use</a>' in footer


def test_terms_page_names_the_running_commit(tmp_path):
    """An article may name the commit it is served from, and nothing else of basic_info."""
    (tmp_path / "terms.md").write_text("# Terms\n\nFrom [[]commit [commit]]([repo]/blob/[commit]/x.md)\n")
    pages = _pages()
    doc = pages.help_article("terms", tmp_path)
    assert f"commit {pages.COMMIT}" in doc.html
    assert f'href="{pages.REPO_URL}/blob/{pages.COMMIT}/x.md"' in doc.html


def test_terms_are_a_help_page_but_not_a_guide():
    pages = _pages()
    assert "terms" in pages.HELP_UNLISTED
    doc = pages.help_article("terms")
    assert "<h1>Terms of Use</h1>" in doc.html
    for text in ("Private", "Approximately 90 days", "rai.apache.org", f"commit {pages.COMMIT}"):
        assert text in doc.html
    assert "terms" not in [g.slug for g in pages.help_articles() if g.slug not in pages.HELP_UNLISTED]


def test_index_links_each_tool_page():
    help_dir = THIS_DIR / "docs" / "help"
    index = (help_dir / "index.md").read_text(encoding="utf-8")
    for slug in ("claude-code", "codex", "grok-build", "pi", "vscode"):
        assert f"/help/{slug}" in index
        assert (help_dir / f"{slug}.md").is_file()
    faq = (help_dir / "faq.md").read_text(encoding="utf-8")
    assert "/help/claude-code" in faq
    prose = "\n".join(path.read_text(encoding="utf-8") for path in help_dir.glob("*.md"))
    assert "LiteLLM" not in prose
    assert "Anthropic" not in prose
    assert "/keys" in prose
    assert "/models" in prose
    signed_out = _pages().help_article("index")
    signed_in = _pages().help_article("index", uid="alice")
    assert 'href="/auth?login=/"' in signed_out.html
    assert "/auth?login=/" not in signed_in.html
    assert 'href="/keys"' in signed_in.html


def test_nav_section_follows_the_first_path_segment():
    pages = _pages()
    assert pages._nav_section("/keys/new") == "keys"
    assert pages._nav_section("/help/faq") == "help"
    assert pages._nav_section("/") == ""
    assert pages._nav_section("/do-add-deployment") == ""


def test_home_page_does_not_list_api_paths():
    text = (THIS_DIR / "templates" / "home.ezt").read_text(encoding="utf-8")
    assert "/v1/projects" not in text
    assert "/healthz" not in text
    assert "LiteLLM" not in text
    assert "llm.apache.org" in text
    assert "PAT" not in text


def _frame(**extra):
    data = dict(
        title="t",
        flashes=[],
        work=None,
        notices=[],
        uid=None,
        name=None,
        projects=[],
        projects_label=None,
        is_site_admin=ezt.boolean(False),
        admin_at_heart=ezt.boolean(False),
        as_user=ezt.boolean(False),
        nav="",
        login_back="/",
        restarted_at="",
        repo="https://example.test/llmao",
        commit="abc",
        can_create_service_key=ezt.boolean(False),
    )
    data.update(extra)
    return Box(data)


def _generate(name: str, data) -> str:
    template = ezt.Template(str(THIS_DIR / "templates" / name), base_format=ezt.FORMAT_HTML)
    buf = io.StringIO()
    template.generate(buf, data)
    return buf.getvalue()


def _steps(key=False, tool=False):
    """The home page's step state, as home_page() hands it to the template."""
    return dict(key_step_done=ezt.boolean(key), tool_step_done=ezt.boolean(tool))


def test_home_page_is_the_steps_to_a_first_request():
    signed_out = _generate("home.ezt", _frame(**_steps()))
    assert signed_out.count('<li class="home-step') == 3
    assert "home-step-done" not in signed_out
    assert 'href="/auth?login=/"' in signed_out
    assert 'href="/help"' in signed_out
    assert "/keys/new" not in signed_out

    # Signed in, nothing else: the key is the step to take.
    alice = dict(uid="alice", name="Alice", projects_label="infra")
    fresh = _generate("home.ezt", _frame(**alice, **_steps()))
    assert fresh.count("home-step-done") == 1
    assert "Signed in as" in fresh
    assert 'btn btn-primary btn-sm" href="/keys/new"' in fresh

    # A key but no request yet.
    keyed = _generate("home.ezt", _frame(**alice, **_steps(key=True)))
    assert keyed.count("home-step-done") == 2
    assert "You have a key" in keyed
    assert 'btn btn-outline-primary btn-sm" href="/keys"' in keyed
    assert "/keys/new" not in keyed
    for href in ("/help", "/models"):
        assert f'btn-sm" href="{href}"' in keyed

    # Everything done: three checks, nothing left to press.
    done = _generate("home.ezt", _frame(**alice, **_steps(key=True, tool=True)))
    assert done.count("home-step-done") == 3
    assert "requests are flowing" in done
    assert "btn btn-primary " not in done


def test_create_key_form_preselects_a_given_project():
    common = dict(uid="alice", name="Alice", form_purpose="", for_model="", has_for_model=ezt.boolean(False))
    one = _generate("key_create.ezt", _frame(projects=[Box(name="infra")], form_project="infra", **common))
    assert '<option value="infra" selected>infra</option>' in one
    two = _generate(
        "key_create.ezt",
        _frame(projects=[Box(name="infra"), Box(name="tooling")], form_project="", **common),
    )
    assert " selected>" not in two


# ---------------------------------------------------------------- config blocks
#
# Qwen Code, OpenCode and Grok Build list the gateway's models in their
# config. Those pages are generated from the catalog, so each block below is
# parsed the way the harness would parse it.

_MODELS = load_models(THIS_DIR / "models.yaml")


def _code_blocks(doc, lang):
    found = re.findall(rf'<pre lang="{lang}"><code>(.*?)</code></pre>', doc.html, flags=re.DOTALL)
    return [html.unescape(block) for block in found]


def _fleet(serving=(), down=()):
    """A fleet with one healthy deployment per name in serving, one failed per name in down."""
    deps = [server(n, port=8001 + i) for i, n in enumerate(serving)]
    deps += [server(n, host="203.0.113.102", port=9001 + i, ok=False) for i, n in enumerate(down)]
    return fleet_with(*deps)


def _all_models():
    return _pages().help_models(_MODELS, count=99)


def test_help_models_describe_each_model_with_its_limits():
    rows = {r.id: r for r in _all_models()}
    assert "trashpanda-110m-apache" not in rows  # 512 tokens: no use in a harness
    assert rows["gemma4-26b"].context == 131072 and rows["gemma4-26b"].output == 32768
    assert rows["qwen3-8b"].context == 40960 and rows["qwen3-8b"].output == 8192
    assert rows["gemma4-26b"].tools and not rows["qwen3.8-27b"].tools
    assert rows["qwen3.5-9b"].vision and not rows["qwen3-8b"].vision


def test_help_models_shows_two_serving_models_tool_user_first():
    fleet = _fleet(serving=["qwen3-8b", "qwen3.5-9b", "gemma4-26b"], down=["qwen3.8-27b"])
    assert [r.id for r in _pages().help_models(_MODELS, fleet)] == ["gemma4-26b", "qwen3-8b"]


def test_help_models_leaves_out_a_model_that_is_down():
    fleet = _fleet(serving=["qwen3-8b"], down=["gemma4-26b"])
    assert [r.id for r in _pages().help_models(_MODELS, fleet)] == ["qwen3-8b"]


def test_with_nothing_serving_the_shape_still_shows():
    rows = _pages().help_models(_MODELS, _fleet(down=["gemma4-26b"]))
    assert [r.id for r in rows] == ["gemma4-26b", "qwen3.8-27b"]


def test_opencode_block_is_json_and_defaults_to_the_first_model():
    pages = _pages()
    models = pages.help_models(_MODELS, _fleet(serving=["qwen3-8b", "gemma4-26b"]))
    config = json.loads(_code_blocks(pages.help_article("opencode", models=models), "json")[0])
    assert config["model"] == "llmao/gemma4-26b"
    assert config["providers"]["llmao"]["models"] == {
        "gemma4-26b": {
            "name": "Gemma 4 26B-A4B",
            "limit": {"context": 131072, "output": 32768},
            "capabilities": {"tools": True, "input": ["text", "image"]},
        },
        "qwen3-8b": {
            "name": "Qwen3 8B",
            "limit": {"context": 40960, "output": 8192},
            "capabilities": {"input": ["text"]},
        },
    }


def test_vscode_models_fit_the_serving_models_windows():
    pages = _pages()
    fleet = _fleet(serving=["qwen3-8b", "gemma4-26b"], down=["qwen3.5-9b"])
    models = pages.help_models(_MODELS, fleet)
    doc = pages.help_article("vscode", models=models)
    entries = json.loads(_code_blocks(doc, "json")[0])
    assert [entry["id"] for entry in entries] == ["gemma4-26b", "qwen3-8b"]
    for entry, model in zip(entries, models, strict=True):
        assert entry["url"] == "https://llm.apache.org/v1/messages"
        assert entry["maxOutputTokens"] == model.output
        assert entry["maxInputTokens"] + entry["maxOutputTokens"] == model.context
        assert entry["vision"] is bool(model.vision)
        assert entry["toolCalling"] is bool(model.tools)
        assert "apiKey" not in entry


def test_vscode_serializes_a_single_model_without_assuming_tool_support():
    model = _models_named("qwen3.8-27b")[0]
    model.name = 'Qwen "test" & preview'
    doc = _pages().help_article("vscode", models=[model])
    (entry,) = json.loads(_code_blocks(doc, "json")[0])
    assert entry["name"] == model.name
    assert entry["toolCalling"] is False


def test_qwen_code_block_is_json_and_defaults_to_the_first_model():
    pages = _pages()
    models = pages.help_models(_MODELS, _fleet(serving=["qwen3-8b", "qwen3.5-9b"]))
    config = json.loads(_code_blocks(pages.help_article("qwen-code", models=models), "json")[0])
    entries = config["modelProviders"]["openai"]
    assert [e["id"] for e in entries] == ["qwen3-8b", "qwen3.5-9b"]
    assert all(e["baseUrl"] == "https://llm.apache.org/v1" and e["envKey"] == "LLMAO_KEY" for e in entries)
    assert config["model"]["name"] == "qwen3-8b"


def test_grok_build_block_is_toml_and_runs_the_first_model():
    pages = _pages()
    models = pages.help_models(_MODELS, _fleet(serving=["qwen3-8b", "gemma4-26b"]))
    doc = pages.help_article("grok-build", models=models)
    config = tomllib.loads(_code_blocks(doc, "toml")[0])
    assert list(config["model"]) == ["gemma4-26b", "qwen3-8b"]
    assert config["model"]["qwen3-8b"]["context_window"] == 40960
    assert "grok --model gemma4-26b" in html.unescape(doc.html)


@pytest.mark.parametrize("slug", ["opencode", "qwen-code", "grok-build", "claude-code", "codex", "pi", "vscode"])
def test_generated_pages_render_without_ezt_marks(slug):
    pages = _pages()
    doc = pages.help_article(slug, models=_all_models())
    for mark in ("[[]", "[for ", "[if-any ", "[end]"):
        assert mark not in doc.html, mark
    # [model.<id>] is Grok Build's own TOML; an unrendered field has a name.
    assert not re.search(r"\[models?\.\w+\]", doc.html)


class _Seam:
    """Enough seam for the page frame: nothing to do, nothing to tell."""

    async def work_count(self, _ident):
        return 0

    async def notices(self, _ident):
        return []


async def _get(path):
    response = await _pages().APP.test_client().get(path)
    return response.status_code, await response.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/missing", "/help/missing", "/help/404"])
def test_missing_page_keeps_the_navigation_and_404_status(path):
    status, body = asyncio.run(_get(path))
    assert status == 404
    assert "<h1>Page not found</h1>" in body
    assert 'href="/help"' in body
    assert 'href="/help/404"' not in body
    assert "llmao-navbar" in body
    assert "<footer" in body


def test_missing_api_route_does_not_render_the_page_frame():
    status, body = asyncio.run(_get("/v1/missing"))
    assert status == 404
    assert "llmao-navbar" not in body


def test_missing_error_article_falls_back_to_the_default_404(monkeypatch, tmp_path):
    monkeypatch.setattr(_pages(), "HELP_DIR", tmp_path)
    status, body = asyncio.run(_get("/missing"))
    assert status == 404
    assert "llmao-navbar" not in body


def test_help_route_shows_what_the_fleet_is_serving(monkeypatch):
    pages = _pages()
    monkeypatch.setattr(pages.APP, "models", _MODELS, raising=False)
    monkeypatch.setattr(pages.APP, "fleet", _fleet(serving=["qwen3-8b"], down=["gemma4-26b"]), raising=False)
    monkeypatch.setattr(pages.APP, "seam", _Seam(), raising=False)

    status, body = asyncio.run(_get("/help/opencode"))
    assert status == 200, body[:500]
    # One model in the generated map: the one the fleet is serving.
    assert body.count("&quot;context&quot;:") == 1
    assert "&quot;qwen3-8b&quot;: {" in body


@pytest.mark.parametrize(
    ("levels", "effort"),
    [
        (None, None),
        ([], None),
        (["low", "high"], None),
        (["xhigh", "medium", "low"], "medium"),
        (["xhigh", "low"], "xhigh"),
    ],
)
def test_claude_effort_only_when_high_is_refused(levels, effort):
    assert _pages().claude_effort(levels) == effort


def _models_named(*names):
    return [r for r in _all_models() if r.id in names]


def _claude_code(models):
    doc = _pages().help_article("claude-code", models=models)
    return doc, json.loads(_code_blocks(doc, "json")[0])["env"]


def test_claude_code_follows_a_model_that_takes_the_default_effort():
    doc, env = _claude_code(_models_named("gemma4-26b"))
    assert {env[k] for k in env if k.endswith("_MODEL")} == {"gemma4-26b"}
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in env
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "120000"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "8192"
    assert "export MODEL=gemma4-26b" in html.unescape(doc.html)
    assert "EFFORT_LEVEL=" not in html.unescape(doc.html)


def test_claude_code_follows_a_thinking_model_that_refuses_high():
    doc, env = _claude_code(_models_named("qwen3.8-27b"))
    assert env["ANTHROPIC_MODEL"] == "qwen3.8-27b"
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "medium"
    text = html.unescape(doc.html)
    assert "export CLAUDE_CODE_EFFORT_LEVEL=medium" in text
    assert "expect the odd retry" in text


def test_claude_code_limits_fit_a_small_window():
    _, env = _claude_code(_models_named("qwen3-8b"))
    context, output = int(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"]), int(env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"])
    assert (context, output) == (30000, 8192)
    assert context + output < 40960


def test_codex_block_is_toml_on_the_first_model():
    pages = _pages()
    doc = pages.help_article("codex", models=_models_named("qwen3-8b"))
    config = tomllib.loads(_code_blocks(doc, "toml")[0])
    assert config["model"] == "qwen3-8b" and config["model_provider"] == "llmao"
    assert "codex -m qwen3-8b" in html.unescape(doc.html)


def test_without_models_a_page_uses_the_catalog():
    doc = _pages().help_article("codex")
    assert tomllib.loads(_code_blocks(doc, "toml")[0])["model"] == _all_models()[0].id


def test_pi_models_json_is_json_with_the_serving_models():
    pages = _pages()
    doc = pages.help_article("pi", models=_models_named("gemma4-26b", "qwen3-8b"))
    (block,) = [b for b in _code_blocks(doc, "json") if '"providers"' in b]
    declared = json.loads(block)["providers"]["llmao"]["models"]
    assert declared == [
        {
            "id": "gemma4-26b",
            "name": "Gemma 4 26B-A4B",
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 131072,
            "maxTokens": 32768,
        },
        {
            "id": "qwen3-8b",
            "name": "Qwen3 8B",
            "reasoning": True,
            "input": ["text"],
            "contextWindow": 40960,
            "maxTokens": 8192,
        },
    ]


def test_pi_marks_a_model_that_cannot_think():
    row = Box(_models_named("qwen3-8b")[0])
    row.reasoning = None
    doc = _pages().help_article("pi", models=[row])
    (block,) = [b for b in _code_blocks(doc, "json") if '"providers"' in b]
    assert json.loads(block)["providers"]["llmao"]["models"][0]["reasoning"] is False


def test_every_help_page_renders_its_marks():
    pages = _pages()
    for path in sorted(pages.HELP_DIR.glob("*.md")):
        doc = pages.help_article(path.stem)
        for mark in ("[[]", "[for ", "[if-any ", "[if-index ", "[end]"):
            assert mark not in doc.html, (path.name, mark)
        assert not re.search(r"\[models?\.\w+\]", doc.html), path.name
