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

"""bin/setup_litellm_db.py leaves a database it did not make alone."""

import importlib.util
import pathlib

import pytest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "bin" / "setup_litellm_db.py"
_spec = importlib.util.spec_from_file_location("setup_litellm_db", _PATH)
setup_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup_db)


def test_a_fresh_laptop_may_create_the_database():
    assert setup_db.refusal(None, production=False) is None


def test_its_own_database_may_be_reused():
    assert setup_db.refusal(setup_db.DB_USER, production=False) is None


def test_a_database_another_role_owns_is_left_alone():
    why = setup_db.refusal("litellm", production=False)
    assert why and "litellm" in why and "will not change its owner" in why


@pytest.mark.parametrize("owner", [None, "litellm", setup_db.DB_USER])
def test_a_deployed_host_is_left_alone_whoever_owns_the_database(owner):
    why = setup_db.refusal(owner, production=True)
    assert why and "Puppet" in why


def test_the_script_no_longer_changes_an_owner():
    assert "OWNER TO" not in _PATH.read_text()


def test_main_stops_before_touching_postgres_when_refused(monkeypatch):
    calls = []
    monkeypatch.setattr(setup_db, "_psql_as_postgres", lambda sql: calls.append(sql))
    monkeypatch.setattr(setup_db, "_database_owner", lambda: "litellm")
    with pytest.raises(SystemExit):
        setup_db.main()
    assert calls == ["SELECT 1;"]
