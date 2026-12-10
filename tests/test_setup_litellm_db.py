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

"""bin/setup_litellm_db.py: a re-run keeps the password litellm.yaml already holds.

No Postgres here. ``FakePostgres`` stands in for ``sudo -u postgres psql`` and
for prisma, keeping only what the script can change: the role's password and
whether the database exists.
"""

import importlib.util
import pathlib
import re
import subprocess
import types
import urllib.parse

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "bin" / "setup_litellm_db.py"

# The password as the script hands it to Postgres: dollar-quoted under a random tag.
PASSWORD_SQL = re.compile(r"PASSWORD \$(pw[0-9a-f]{8})\$(.*?)\$\1\$;", re.DOTALL)


def _load():
    spec = importlib.util.spec_from_file_location("setup_litellm_db", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakePostgres:
    """The role and the database, changed by the same commands the script runs."""

    def __init__(self, role_password=None, database=False):
        self.role_password = role_password
        self.database = database
        self.tags = []
        self.prisma_urls = []

    def run(self, cmd, *, env=None, check=True, capture_output=False, text=False):
        if cmd[:4] == ["sudo", "-u", "postgres", "psql"]:
            sql = cmd[-1]
            if "-tAc" in cmd:
                if "pg_roles" in sql:
                    found = self.role_password is not None
                elif "pg_database" in sql:
                    found = self.database
                else:
                    raise AssertionError(f"unexpected query: {sql}")
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n" if found else "", stderr="")
            set_password = PASSWORD_SQL.search(sql)
            if set_password:
                self.tags.append(set_password.group(1))
                self.role_password = set_password.group(2)
            if sql.startswith("CREATE DATABASE"):
                self.database = True
            return subprocess.CompletedProcess(cmd, 0)
        if cmd[0].endswith("prisma"):
            self.prisma_urls.append(env["DATABASE_URL"])
            return subprocess.CompletedProcess(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    def accepts(self, database_url):
        """Would Postgres let this URL in, as the proxy presents it at startup?"""
        password = urllib.parse.unquote(urllib.parse.urlsplit(database_url).password or "")
        return self.role_password is not None and password == self.role_password


@pytest.fixture
def setup(monkeypatch, tmp_path):
    """The script, its litellm.yaml path, and a run() that drives main() against a FakePostgres."""
    db = _load()
    litellm_yaml = tmp_path / "litellm.yaml"
    monkeypatch.setattr(db, "LITELLM_YAML", litellm_yaml, raising=False)
    monkeypatch.setattr(db, "shutil", types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}"))
    monkeypatch.setattr(db, "_litellm_schema_path", lambda: tmp_path / "schema.prisma")

    def run(pg):
        fake = types.SimpleNamespace(run=pg.run, CalledProcessError=subprocess.CalledProcessError)
        monkeypatch.setattr(db, "subprocess", fake)
        db.main()

    return types.SimpleNamespace(db=db, litellm_yaml=litellm_yaml, run=run)


def _write(path, database_url):
    path.write_text(f"general_settings:\n  master_key: sk-test\n  database_url: {database_url}\n", encoding="utf-8")


def _printed_url(out):
    return re.search(r"database_url: (\S+)", out).group(1)


def test_a_second_run_leaves_a_working_proxy_working(setup, capsys):
    """Issue #20: `make db` twice changed the role's password under a litellm.yaml that still held the first one."""
    pg = FakePostgres()
    setup.run(pg)
    url = _printed_url(capsys.readouterr().out)
    _write(setup.litellm_yaml, url)
    assert pg.accepts(url)

    setup.run(pg)

    assert pg.accepts(url), "the second run changed the password litellm.yaml is using"
    assert pg.prisma_urls[-1] == url
    out = capsys.readouterr().out
    assert "nothing to paste" in out
    assert "database_url:" not in out and pg.role_password not in out


def test_a_first_run_generates_a_password_and_prints_the_url(setup, capsys):
    pg = FakePostgres()
    setup.run(pg)
    out = capsys.readouterr().out
    url = _printed_url(out)
    assert url.startswith("postgresql://llmao:") and url.endswith("@127.0.0.1:5432/litellm")
    assert pg.accepts(url) and pg.database
    assert pg.prisma_urls == [url, url]  # generate, then db push


def test_the_example_placeholder_is_not_a_password_to_keep(setup, capsys):
    """litellm.yaml copied from the example carries CHANGE_ME; the role must not be given that."""
    _write(setup.litellm_yaml, "postgresql://llmao:CHANGE_ME@127.0.0.1:5432/litellm")
    pg = FakePostgres()
    setup.run(pg)
    assert pg.role_password != "CHANGE_ME"
    assert pg.accepts(_printed_url(capsys.readouterr().out))


def test_a_role_that_drifted_from_the_file_is_set_back_to_it(setup, capsys):
    """The workaround in the issue, done by the script: the file's password wins."""
    url = "postgresql://llmao:from-the-file@127.0.0.1:5432/litellm"
    _write(setup.litellm_yaml, url)
    pg = FakePostgres("set-by-an-earlier-run", database=True)
    setup.run(pg)
    assert pg.accepts(url)


def test_an_existing_role_with_no_password_on_file_says_it_is_replaced(setup, capsys):
    """Postgres keeps a hash, so there is nothing to read back; the run says what it does."""
    pg = FakePostgres("unknown-to-us", database=True)
    setup.run(pg)
    captured = capsys.readouterr()
    assert "setting a new one" in captured.err
    assert pg.role_password != "unknown-to-us"
    assert pg.accepts(_printed_url(captured.out))


def test_a_new_role_is_not_told_its_password_was_replaced(setup, capsys):
    setup.run(FakePostgres())
    assert "setting a new one" not in capsys.readouterr().err


def test_a_password_is_kept_as_written_through_the_url_encoding(setup, capsys):
    """The file holds the password percent-encoded; the role gets the password itself."""
    url = "postgresql://llmao:p%40ss%2Fw%24rd@127.0.0.1:5432/litellm"
    _write(setup.litellm_yaml, url)
    pg = FakePostgres()
    setup.run(pg)
    assert pg.role_password == "p@ss/w$rd"
    assert pg.prisma_urls[-1] == url


def test_the_quote_tag_is_one_the_password_does_not_contain(setup, monkeypatch):
    """A password from a file could hold the tag and close the dollar quote early."""
    tags = iter(["aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(setup.db.secrets, "token_hex", lambda n: next(tags))
    password = "x$pwaaaaaaaa$; DROP ROLE llmao; --"
    _write(setup.litellm_yaml, f"postgresql://llmao:{urllib.parse.quote(password, safe='')}@127.0.0.1:5432/litellm")
    pg = FakePostgres()
    setup.run(pg)
    assert pg.tags == ["pwbbbbbbbb"]
    assert pg.role_password == password


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("general_settings:\n  master_key: sk-test\n", "no database_url"),
        ("model_list: []\n", "no general_settings"),
        ("- a list\n", "not a mapping"),
        ("general_settings:\n  database_url: 42\n", "not a string"),
        ("general_settings:\n  database_url: postgresql://llmao@127.0.0.1:5432/litellm\n", "no password"),
        ("general_settings:\n  database_url: postgresql://llmao:CHANGE_ME@127.0.0.1:5432/litellm\n", "the placeholder"),
        ("general_settings:\n  database_url: postgresql://someone:secret@db.example:5432/litellm\n", "another role"),
        ("general_settings:\n  database_url: mysql://llmao:secret@127.0.0.1/litellm\n", "not Postgres"),
        ("general_settings:\n  database_url: postgresql://llmao:secret@[::1/litellm\n", "not a URL"),
        ("general_settings:\n  database_url: os.environ/LLMAO_TEST_UNSET_DATABASE_URL\n", "an unset variable"),
    ],
)
def test_a_file_without_a_usable_password_gives_none(setup, body, why):
    setup.litellm_yaml.write_text(body, encoding="utf-8")
    assert setup.db._configured_password(setup.litellm_yaml) is None, why


def test_a_missing_file_gives_none(setup):
    assert setup.db._configured_password(setup.litellm_yaml) is None


def test_both_postgres_schemes_and_the_environment_form_are_read(setup, monkeypatch):
    for scheme in ("postgresql", "postgres"):
        _write(setup.litellm_yaml, f"{scheme}://llmao:secret-1@127.0.0.1:5432/litellm")
        assert setup.db._configured_password(setup.litellm_yaml) == "secret-1"
    monkeypatch.setenv("LLMAO_TEST_DATABASE_URL", "postgresql://llmao:secret-2@127.0.0.1:5432/litellm")
    _write(setup.litellm_yaml, "os.environ/LLMAO_TEST_DATABASE_URL")
    assert setup.db._configured_password(setup.litellm_yaml) == "secret-2"


def test_a_file_that_does_not_parse_stops_the_run_and_changes_nothing(setup, capsys):
    """Reading it as "no password" would set a new one and break the proxy the file belongs to."""
    setup.litellm_yaml.write_text("general_settings:\n  database_url: [unclosed\n", encoding="utf-8")
    pg = FakePostgres("in-use", database=True)
    with pytest.raises(SystemExit):
        setup.run(pg)
    assert pg.role_password == "in-use"
    assert pg.prisma_urls == []
    assert "not valid YAML" in capsys.readouterr().err
