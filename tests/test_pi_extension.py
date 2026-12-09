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

"""The Pi extension's catalog logic, run under Node by the Python suite.

clients/pi/catalog.js is plain JavaScript precisely so that this can run
with whatever Node the CI runner has; node:test needs 18 or later. Without
Node the test is skipped and says so, rather than failing a Python-only
checkout.
"""

import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PI_DIR = ROOT / "clients" / "pi"


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "--version"], capture_output=True, text=True, check=True).stdout
    major = int(re.match(r"v(\d+)", out.strip()).group(1))
    if major < 18:
        pytest.skip(f"node {out.strip()} has no node:test")
    return node


def test_the_catalog_logic_passes_its_node_tests():
    result = subprocess.run(
        [_node(), "--test", str(PI_DIR / "catalog.test.mjs")],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_pi_loads_the_extension_from_the_repository_root():
    """`pi install git:github.com/apache/tooling-llmao` reads this manifest."""
    manifest = json.loads((ROOT / "package.json").read_text())
    extensions = manifest["pi"]["extensions"]
    assert extensions == ["./clients/pi/index.ts"]
    assert (ROOT / extensions[0]).is_file()
    # Pi supplies its own packages to extensions; a real dependency on them
    # would load a second copy. Nothing else is needed at runtime.
    assert "dependencies" not in manifest
    assert set(manifest["peerDependencies"]) == {"@earendil-works/pi-ai", "@earendil-works/pi-coding-agent"}
