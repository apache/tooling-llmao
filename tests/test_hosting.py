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

"""GPU-free tests for hosting/install_set.py (no vLLM, no supervisord)."""

import asyncio
import http.server
import json
import sys
import threading
from pathlib import Path

import pytest

HOSTING = Path(__file__).resolve().parents[1] / "hosting"
sys.path.insert(0, str(HOSTING))

import install_set as inst  # noqa: E402

SAMPLE = {
    "host": "127.0.0.1",
    "servers": [
        {
            "name": "model-a",
            "model": "org/model-a",
            "port": 8000,
            "api_key": "sk-aaa",
            "gpu_memory_utilization": 0.42,
            "max_model_len": 16384,
            "args": ["--dtype", "auto"],
        },
        {
            "name": "model-b",
            "model": "org/model-b",
            "port": 8001,
            "api_key": "sk-bbb",
            "args": "--enable-prefix-caching",
        },
    ],
}


def test_vllm_answers_to_the_name_litellm_asks_for(monkeypatch):
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    spec = inst.parse_server({**SAMPLE["servers"][1], "served_model_name": "qwen3-8b-bf16"})
    argv = inst.build_argv(spec)
    assert argv[argv.index("--served-model-name") + 1] == "qwen3-8b-bf16"
    # From a control plane older than the field: vLLM's default, as before.
    assert "--served-model-name" not in inst.build_argv(inst.parse_server(SAMPLE["servers"][1]))


def test_build_argv(monkeypatch):
    monkeypatch.setenv("VLLM_BIN", "vllm")
    # re-import uses module-level VLLM_BIN captured at load; call with patched attr
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    spec = inst.parse_server(SAMPLE["servers"][0])
    assert inst.build_argv(spec) == [
        "vllm",
        "serve",
        "org/model-a",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--middleware",
        "install_set.RequireKey",
        "--gpu-memory-utilization",
        "0.42",
        "--max-model-len",
        "16384",
        "--dtype",
        "auto",
    ]
    b = inst.parse_server(SAMPLE["servers"][1])
    argv = inst.build_argv(b)
    assert "--enable-prefix-caching" in argv
    assert "--gpu-memory-utilization" not in argv


def test_missing_required_field():
    with pytest.raises(SystemExit, match="api_key"):
        inst.parse_server({"name": "x", "model": "m", "port": 1})


def test_empty_servers():
    with pytest.raises(SystemExit, match="no servers"):
        inst.servers_from_config({"servers": []})


# ---- RequireKey: the bearer on every path but /health ----------------------


def _ask(path, *, bearer=None, method="GET", scope_type="http", key="sk-aaa"):
    """One request through RequireKey: (reached the app, status sent by the middleware)."""
    reached = []
    sent = []

    async def app(scope, receive, send):
        reached.append(scope["path"])

    async def send(message):
        sent.append(message)

    scope = {"type": scope_type, "method": method, "path": path, "headers": []}
    if bearer is not None:
        scope["headers"].append((b"authorization", bearer.encode()))
    asyncio.run(inst.RequireKey(app, key=key)(scope, None, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return bool(reached), status


def test_require_key_refuses_a_non_ascii_bearer():
    """A bearer byte above 0x7f is a wrong key, not a TypeError from compare_digest."""
    reached = []
    sent = []

    async def app(scope, receive, send):
        reached.append(scope["path"])

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/metrics", "headers": [(b"authorization", b"Bearer \x80")]}
    asyncio.run(inst.RequireKey(app, key="sk-aaa")(scope, None, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    assert reached == []
    assert status == 401
    assert _ask("/metrics", bearer="Bearer sk-aaa") == (True, None)


def test_metrics_needs_the_key():
    assert _ask("/metrics") == (False, 401)
    assert _ask("/metrics", bearer="Bearer wrong") == (False, 401)
    assert _ask("/metrics", bearer="Basic sk-aaa") == (False, 401)
    assert _ask("/metrics", bearer="Bearer sk-aaa") == (True, None)
    # Everything vLLM's own check leaves open, and /v1 again (harmlessly twice).
    assert _ask("/tokenize") == (False, 401)
    assert _ask("/version") == (False, 401)
    assert _ask("/v1/models") == (False, 401)


def test_health_stays_open():
    # llmao's probe and LiteLLM read it bare; /healthz is not it.
    assert _ask("/health") == (True, None)
    assert _ask("/healthz") == (False, 401)


def test_preflight_and_lifespan_pass():
    assert _ask("/metrics", method="OPTIONS") == (True, None)
    assert _ask("/metrics", scope_type="lifespan") == (True, None)


def test_the_key_comes_from_the_environment_vllm_reads(monkeypatch):
    async def app(scope, receive, send):
        pass

    monkeypatch.setenv("VLLM_API_KEY", " sk-env ")
    assert inst.RequireKey(app).key == "sk-env"
    # No key is a configuration error, never an open server.
    monkeypatch.delenv("VLLM_API_KEY")
    with pytest.raises(ValueError, match="VLLM_API_KEY"):
        inst.RequireKey(app)


def test_program_ini_and_write(tmp_path, monkeypatch):
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    written = inst.write_units(inst.servers_from_config(SAMPLE), tmp_path / "conf.d")
    assert len(written) == 2
    text = written[0].read_text()
    assert "[program:vllm-model-a]" in text
    assert "vllm serve org/model-a" in text
    assert "--api-key" not in text
    assert "sk-aaa" not in text.split("environment=", 1)[0]
    assert 'VLLM_API_KEY="sk-aaa"' in text
    # vLLM imports RequireKey from the installer itself, wherever it was saved.
    assert f'PYTHONPATH="{HOSTING}"' in text
    assert "autorestart=true" in text
    assert f'HF_HOME="{tmp_path / "hf-cache"}"' in text
    assert f'VLLM_CACHE_ROOT="{tmp_path / ".vllm_cache"}"' in text
    assert 'VLLM_ENABLE_STARTUP_PLAN="1"' in text
    assert 'PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True"' in text
    assert (tmp_path / ".vllm_cache").is_dir()
    assert f"directory={tmp_path}" in text
    assert written[0].stat().st_mode & 0o777 == 0o600
    # No token from the control plane: none in the unit, so the pull runs as before.
    assert "HF_TOKEN" not in text


def test_a_unified_memory_machine_runs_without_the_startup_plan(tmp_path, monkeypatch):
    """vLLM 0.32's plan fingerprint asks NVML for a total a GB10 cannot give, and dies."""
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    written = inst.write_units(inst.servers_from_config(SAMPLE), tmp_path / "conf.d", startup_plan=False)
    for path in written:
        text = path.read_text()
        assert "VLLM_ENABLE_STARTUP_PLAN" not in text
        # The rest of the environment is as before.
        assert f'VLLM_CACHE_ROOT="{tmp_path / ".vllm_cache"}"' in text
        assert 'PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True"' in text


def test_the_hf_token_reaches_every_program(tmp_path, monkeypatch):
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    specs = inst.servers_from_config({**SAMPLE, "hf_token": "hf_read"})
    written = inst.write_units(specs, tmp_path / "conf.d", hf_token="hf_read")  # noqa: S106 -- a test value
    for path in written:
        text = path.read_text()
        assert 'HF_TOKEN="hf_read"' in text.split("environment=", 1)[1]
        assert "hf_read" not in text.split("environment=", 1)[0]


def test_fetch_json():
    body = json.dumps(SAMPLE).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer fleet-secret":
                self.send_error(403)
                return
            if self.path != "/vllm/config":
                self.send_error(404)
                return
            if self.headers.get("X-LLMAO-Host"):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    httpd = _serve(Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/vllm/config"
    data = inst.fetch_config(url, "fleet-secret")
    httpd.shutdown()
    assert data["servers"][0]["name"] == "model-a"


def test_fetch_sends_host_header():
    body = json.dumps(SAMPLE).encode()
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"] = self.headers.get("X-LLMAO-Host")
            if self.headers.get("Authorization") != "Bearer fleet-secret":
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    httpd = _serve(Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/vllm/config"
    data = inst.fetch_config(url, "fleet-secret", host="203.0.113.142")
    httpd.shutdown()
    assert seen["host"] == "203.0.113.142"
    assert data["servers"][0]["name"] == "model-a"


def test_fetch_config_does_not_follow_a_redirect():
    """A 3xx must not be followed: urllib would resend the fleet key there."""
    seen = {"stolen": False, "auth": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/vllm/config":
                self.send_response(302)
                self.send_header("Location", "/stolen")
                self.end_headers()
                return
            seen["stolen"] = True
            seen["auth"] = self.headers.get("Authorization")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"servers":[]}')

        def log_message(self, *_args):
            pass

    httpd = _serve(Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/vllm/config"
    with pytest.raises(SystemExit, match="config fetch HTTP 302"):
        inst.fetch_config(url, "fleet-secret")
    httpd.shutdown()
    assert seen["stolen"] is False
    assert seen["auth"] is None


def test_config_url_strips_slash():
    assert inst.config_url("https://x.example/") == "https://x.example/vllm/config"


def _spec(name="gemma4-26b", vram=None, disk=None):
    raw = {"name": name, "model": "org/model", "port": 8001, "api_key": "sk-x"}
    if vram is not None:
        raw["vram_gb"] = vram
    if disk is not None:
        raw["disk_gb"] = disk
    return inst.parse_server(raw)


def test_parse_server_reads_requirements():
    spec = _spec(vram=49, disk=55)
    assert spec["vram_gb"] == 49.0
    assert spec["disk_gb"] == 55.0


def test_parse_server_requirements_optional():
    spec = _spec()
    assert spec["vram_gb"] is None
    assert spec["disk_gb"] is None


def test_check_fit_passes_when_it_fits(monkeypatch):
    monkeypatch.setattr(inst, "free_vram_gb", lambda: 80.0)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 100.0)
    assert inst.check_fit([_spec(vram=49, disk=55)], data_dir="/workspace") == []


def test_check_fit_reports_vram_shortfall(monkeypatch):
    """The case this exists for: a 49GB model on a 24GB card.

    Without the check, the rental pulls ~50GB of weights and then fails at engine
    init with a message that does not mention memory.
    """
    monkeypatch.setattr(inst, "free_vram_gb", lambda: 24.0)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 500.0)
    problems = inst.check_fit([_spec(vram=49)], data_dir="/workspace")
    assert len(problems) == 1
    assert "VRAM" in problems[0]
    assert "49.0" in problems[0] and "24.0" in problems[0]


def test_check_fit_sums_across_co_resident_servers(monkeypatch):
    """Two models on one card compete for the same VRAM.

    Gemma and Qwen were briefly co-resident on an L40S; together they left too
    little for KV cache, forcing Qwen to 8k context and costing Gemma its CUDA
    graphs. Neither fails on its own.
    """
    monkeypatch.setattr(inst, "free_vram_gb", lambda: 48.0)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 500.0)
    specs = [_spec("gemma4-26b", vram=49), _spec("qwen3-8b", vram=8)]
    problems = inst.check_fit(specs, data_dir="/workspace")
    assert len(problems) == 1
    assert "57.0" in problems[0]


def test_check_fit_silent_without_nvidia_smi(monkeypatch):
    """An unknown is not a failure.

    Refusing to start because nvidia-smi is missing would be worse than the
    problem the check exists to catch.
    """
    monkeypatch.setattr(inst, "free_vram_gb", lambda: None)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: None)
    assert inst.check_fit([_spec(vram=49, disk=55)], data_dir="/workspace") == []


def test_check_fit_silent_when_model_declares_nothing(monkeypatch):
    monkeypatch.setattr(inst, "free_vram_gb", lambda: 4.0)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 4.0)
    assert inst.check_fit([_spec()], data_dir="/workspace") == []


def test_check_fit_counts_disk_once_per_model(monkeypatch):
    """Two servers of one model share a single copy of the weights."""
    monkeypatch.setattr(inst, "free_vram_gb", lambda: None)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 60.0)
    same = [_spec(name="a", disk=55), _spec(name="b", disk=55)]
    assert inst.check_fit(same, data_dir="/workspace") == []

    other = _spec(name="c", disk=55)
    other["model"] = "another/model"
    problems = inst.check_fit([same[0], other], data_dir="/workspace")
    assert len(problems) == 1
    assert "need 110.0GB" in problems[0]


def test_check_fit_reports_disk_shortfall(monkeypatch):
    monkeypatch.setattr(inst, "free_vram_gb", lambda: 80.0)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 20.0)
    problems = inst.check_fit([_spec(disk=55)], data_dir="/workspace")
    assert len(problems) == 1
    assert "disk" in problems[0]


def test_check_fit_credits_the_weights_already_cached(monkeypatch, tmp_path):
    """A re-provision of a full rental is not refused for the room to pull what it holds.

    The rental that found this needed 48GB by the recipes with 37GB of those
    very weights on disk and 44GB free, and kept its old units.
    """
    monkeypatch.setattr(inst, "free_vram_gb", lambda: None)
    monkeypatch.setattr(inst, "free_disk_gb", lambda p: 20.0)
    hub = tmp_path / "hf-cache" / "hub"
    # The current layout: shards content-addressed under hub/blobs/<xx>/,
    # shared by every model; the model's own blobs hold only small files.
    shared = hub / "blobs" / "99"
    shared.mkdir(parents=True)
    with open(shared / "99abc", "wb") as f:
        f.truncate(39 * 1024**3)
    own = hub / "models--org--model-a" / "blobs"
    own.mkdir(parents=True)
    with open(own / "config", "wb") as f:
        f.truncate(1 * 1024**3)
    # Two snapshots naming the same bytes count them once.
    for rev in ("abc", "def"):
        snap = hub / "models--org--model-a" / "snapshots" / rev
        snap.mkdir(parents=True)
        (snap / "model.safetensors").symlink_to(shared / "99abc")
        (snap / "config.json").symlink_to(own / "config")
    spec = _spec(disk=55)
    spec["model"] = "org/model-a"
    assert inst.check_fit([spec], data_dir=str(tmp_path)) == []

    # A model with nothing cached still needs the whole figure.
    other = _spec(name="c", disk=30)
    other["model"] = "org/model-c"
    problems = inst.check_fit([spec, other], data_dir=str(tmp_path))
    assert len(problems) == 1
    assert "need 45.0GB" in problems[0] and "40.0GB already cached" in problems[0]


def _sized(name, vram=None, mml=None, gmu=None):
    raw = {"name": name, "model": f"org/{name}", "port": 8000, "api_key": "sk-x"}
    if vram is not None:
        raw["vram_gb"] = vram
    if mml is not None:
        raw["max_model_len"] = mml
    if gmu is not None:
        raw["gpu_memory_utilization"] = gmu
    return inst.parse_server(raw)


def test_apportion_two_identical_servers_share_the_card():
    """The case that prompted this: two qwen3 on one card."""
    specs = inst.apportion([_sized("a", vram=9, mml=40960), _sized("b", vram=9, mml=40960)], 48.0)
    assert [s["gpu_memory_utilization"] for s in specs] == [0.45, 0.45]


def test_apportion_splits_the_leftover_by_context_window():
    big = _sized("gemma", vram=49, mml=131072)
    small = _sized("qwen", vram=9, mml=40960)
    inst.apportion([big, small], 80.0)
    kv_big = big["gpu_memory_utilization"] * 80 - 49
    kv_small = small["gpu_memory_utilization"] * 80 - 9
    assert kv_big / kv_small == pytest.approx(131072 / 40960, rel=0.05)
    assert big["gpu_memory_utilization"] + small["gpu_memory_utilization"] <= inst.GPU_USABLE_FRACTION


def test_apportion_splits_equally_without_a_context_window():
    a = _sized("a", vram=10, mml=131072)
    b = _sized("b", vram=10)
    inst.apportion([a, b], 100.0)
    assert a["gpu_memory_utilization"] == b["gpu_memory_utilization"] == 0.45


def test_apportion_lone_server_gets_the_vllm_default():
    spec = _sized("a", vram=9, mml=40960)
    inst.apportion([spec], 48.0)
    assert spec["gpu_memory_utilization"] == pytest.approx(0.9, abs=0.001)


def test_apportion_keeps_and_deducts_an_explicit_fraction():
    pinned = _sized("a", vram=9, gmu=0.5)
    other = _sized("b", vram=9, mml=40960)
    inst.apportion([pinned, other], 48.0)
    assert pinned["gpu_memory_utilization"] == 0.5
    assert other["gpu_memory_utilization"] == pytest.approx(0.4, abs=0.001)


def test_apportion_leaves_unknowns_alone():
    # No nvidia-smi.
    spec = _sized("a", vram=9, mml=40960)
    assert inst.apportion([spec], None)[0]["gpu_memory_utilization"] is None
    # A server that declares no weights: nothing to reserve for it.
    specs = inst.apportion([_sized("a", vram=9), _sized("b")], 48.0)
    assert [s["gpu_memory_utilization"] for s in specs] == [None, None]
    # The weights alone do not fit. check_fit reports that.
    specs = inst.apportion([_sized("a", vram=30), _sized("b", vram=30)], 48.0)
    assert [s["gpu_memory_utilization"] for s in specs] == [None, None]


def test_units_for_two_servers_each_carry_their_share(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    a = _sized("qwen-a", vram=9, mml=40960)
    b = _sized("qwen-b", vram=9, mml=40960)
    b["port"] = 8001
    written = inst.write_units(inst.apportion([a, b], 48.0), tmp_path / "conf.d")
    assert len(written) == 2
    for path in written:
        assert "--gpu-memory-utilization 0.45" in path.read_text()


def _smi(monkeypatch, stdout=None, *, missing=False):
    def run(*_args, **_kwargs):
        if missing:
            raise FileNotFoundError("nvidia-smi")
        return inst.subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    monkeypatch.setattr(inst.subprocess, "run", run)


def test_vram_comes_from_nvidia_smi_on_a_discrete_card(monkeypatch):
    _smi(monkeypatch, "49140\n")
    assert inst.total_vram_gb() == pytest.approx(49140 / 1024)


def test_unified_memory_falls_back_to_meminfo(monkeypatch, tmp_path):
    """GB10: nvidia-smi answers, but with "[N/A]" for memory."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       125444852 kB\nMemFree:         1000 kB\nMemAvailable:   104857600 kB\n")
    monkeypatch.setattr(inst, "MEMINFO", meminfo)
    _smi(monkeypatch, "[N/A]\n")
    assert inst.total_vram_gb() == pytest.approx(125444852 / 1024**2)
    assert inst.free_vram_gb() == pytest.approx(100.0)


def test_unified_memory_is_nvidia_smi_answering_without_a_number(monkeypatch):
    _smi(monkeypatch, "[N/A]\n")
    assert inst.unified_memory() is True
    _smi(monkeypatch, "49140\n")
    assert inst.unified_memory() is False
    # Two discrete cards.
    _smi(monkeypatch, "24576\n24576\n")
    assert inst.unified_memory() is False
    # No nvidia-smi is an unknown, not a unified-memory machine.
    _smi(monkeypatch, missing=True)
    assert inst.unified_memory() is False


def test_no_nvidia_smi_is_still_unknown(monkeypatch, tmp_path):
    """System RAM is not GPU memory on a rental with no GPU tooling at all."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       125444852 kB\n")
    monkeypatch.setattr(inst, "MEMINFO", meminfo)
    _smi(monkeypatch, missing=True)
    assert inst.total_vram_gb() is None
    # And an unreadable meminfo after "[N/A]" is an unknown, not a crash.
    monkeypatch.setattr(inst, "MEMINFO", tmp_path / "absent")
    _smi(monkeypatch, "[N/A]\n")
    assert inst.total_vram_gb() is None


def test_apportion_budgets_from_free_memory_as_a_fraction_of_total():
    """Unified memory: 128GB in the machine, 100GB of it available."""
    a = _sized("a", vram=9, mml=40960)
    b = _sized("b", vram=9, mml=40960)
    inst.apportion([a, b], 128.0, 100.0)
    # 0.9 of the 100GB available is 90GB, 45GB each, which is 0.351 of 128GB.
    assert a["gpu_memory_utilization"] == b["gpu_memory_utilization"] == 0.351
    # A pinned fraction is a fraction of the total, and comes out of the budget.
    pinned = _sized("p", vram=9, gmu=0.25)
    other = _sized("o", vram=9, mml=40960)
    inst.apportion([pinned, other], 128.0, 100.0)
    assert other["gpu_memory_utilization"] == pytest.approx((90 - 32) / 128, abs=0.001)


def _config_server(seen: dict, payload: dict | None = None):
    """A /vllm/config that records the host the rental claimed to be."""
    body = json.dumps(payload or SAMPLE).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"] = self.headers.get("X-LLMAO-Host")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return _serve(Handler)


def _serve(handler) -> http.server.HTTPServer:
    """A loopback HTTP server on a free port, serving on a daemon thread.

    serve_forever polls its shutdown flag every 0.5 s by default, and
    shutdown() blocks until that poll sees it, so every test that stopped a
    server paid up to half a second for nothing. Ten tests here did.
    """
    httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return httpd


def _rental_env(monkeypatch, tmp_path, httpd):
    monkeypatch.setenv("FLEET_KEY", "fleet-secret")
    monkeypatch.setenv("ASFQUART_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setenv("LLMAO_HOST", "198.51.100.8")
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(inst, "CONF_DIR", tmp_path / "conf.d")
    _smi(monkeypatch, missing=True)
    reloads = []
    monkeypatch.setattr(inst, "supervisorctl_update", lambda: reloads.append(True))
    return reloads


def test_main_claims_llmao_host_and_reloads_supervisord(monkeypatch, tmp_path):
    seen = {}
    httpd = _config_server(seen)
    reloads = _rental_env(monkeypatch, tmp_path, httpd)
    try:
        assert inst.main([]) == 0
    finally:
        httpd.shutdown()
    assert seen["host"] == "198.51.100.8"
    assert sorted(p.name for p in (tmp_path / "conf.d").iterdir()) == ["vllm-model-a.conf", "vllm-model-b.conf"]
    assert reloads == [True]
    text = (tmp_path / "conf.d" / "vllm-model-a.conf").read_text()
    assert "HF_TOKEN" not in text
    # Memory unknown (no nvidia-smi): the discrete-card default, plan on.
    assert 'VLLM_ENABLE_STARTUP_PLAN="1"' in text


def test_main_leaves_the_startup_plan_off_on_unified_memory(monkeypatch, tmp_path):
    httpd = _config_server({})
    _rental_env(monkeypatch, tmp_path, httpd)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       125444852 kB\nMemAvailable:   104857600 kB\n")
    monkeypatch.setattr(inst, "MEMINFO", meminfo)
    _smi(monkeypatch, "[N/A]\n")
    try:
        assert inst.main([]) == 0
    finally:
        httpd.shutdown()
    for path in (tmp_path / "conf.d").iterdir():
        assert "VLLM_ENABLE_STARTUP_PLAN" not in path.read_text()


def test_main_carries_the_payloads_hf_token_into_the_units(monkeypatch, tmp_path):
    httpd = _config_server({}, payload={**SAMPLE, "hf_token": "hf_read"})
    _rental_env(monkeypatch, tmp_path, httpd)
    try:
        assert inst.main([]) == 0
    finally:
        httpd.shutdown()
    for path in (tmp_path / "conf.d").iterdir():
        assert 'HF_TOKEN="hf_read"' in path.read_text()


def test_main_no_reload_writes_units_and_leaves_supervisord_alone(monkeypatch, tmp_path):
    """Where supervisord is not running yet, it reads the units when it starts."""
    httpd = _config_server({})
    reloads = _rental_env(monkeypatch, tmp_path, httpd)
    try:
        assert inst.main(["--no-reload"]) == 0
    finally:
        httpd.shutdown()
    assert len(list((tmp_path / "conf.d").iterdir())) == 2
    assert reloads == []


def test_main_requires_llmao_host(monkeypatch, tmp_path):
    httpd = _config_server({})
    _rental_env(monkeypatch, tmp_path, httpd)
    monkeypatch.delenv("LLMAO_HOST")
    try:
        with pytest.raises(SystemExit, match="LLMAO_HOST"):
            inst.main([])
    finally:
        httpd.shutdown()


def _reprovision(monkeypatch, tmp_path, *, fits=True):
    """A rental whose last install left two units, one of them no longer in the set."""
    httpd = _config_server({})
    reloads = _rental_env(monkeypatch, tmp_path, httpd)
    conf = tmp_path / "conf.d"
    conf.mkdir()
    for name in ("vllm-model-a", "vllm-dropped"):
        (conf / f"{name}.conf").write_text(f"[program:{name}]\n")
    (conf / "jupyter.conf").write_text("[program:jupyter]\n")
    events = []
    monkeypatch.setattr(inst, "supervisorctl", lambda *args: events.append(args))

    def check_fit(specs, *, data_dir):
        events.append(("check_fit",))
        return [] if fits else ["needs 34GB of VRAM, 12GB free"]

    monkeypatch.setattr(inst, "check_fit", check_fit)
    return httpd, reloads, events, conf


def test_reprovision_stops_our_servers_before_measuring_the_card(monkeypatch, tmp_path):
    httpd, reloads, events, conf = _reprovision(monkeypatch, tmp_path)
    try:
        assert inst.main([]) == 0
    finally:
        httpd.shutdown()
    # Ours only, by name, and before the fit check reads free memory. Then,
    # after the reload, every server of the set is started: `update` alone
    # restarts only those whose unit changed, and model-a's may not have.
    assert events == [
        ("stop", "vllm-dropped", "vllm-model-a"),
        ("check_fit",),
        ("start", "vllm-model-a"),
        ("start", "vllm-model-b"),
    ]
    assert sorted(p.name for p in conf.iterdir()) == ["jupyter.conf", "vllm-model-a.conf", "vllm-model-b.conf"]
    assert reloads == [True]


def test_a_refused_reprovision_leaves_the_rental_serving(monkeypatch, tmp_path):
    httpd, reloads, events, conf = _reprovision(monkeypatch, tmp_path, fits=False)
    try:
        assert inst.main([]) == 1
    finally:
        httpd.shutdown()
    assert events == [
        ("stop", "vllm-dropped", "vllm-model-a"),
        ("check_fit",),
        ("start", "vllm-dropped", "vllm-model-a"),
    ]
    assert sorted(p.name for p in conf.iterdir()) == ["jupyter.conf", "vllm-dropped.conf", "vllm-model-a.conf"]
    assert reloads == []


def test_no_reload_touches_no_supervisord(monkeypatch, tmp_path):
    """RunPod: supervisord is not running yet. Stale units still go."""
    httpd, reloads, events, conf = _reprovision(monkeypatch, tmp_path)
    try:
        assert inst.main(["--no-reload"]) == 0
    finally:
        httpd.shutdown()
    assert events == [("check_fit",)]
    assert "vllm-dropped.conf" not in {p.name for p in conf.iterdir()}
    assert reloads == []


QWEN_8B = {
    "name": "qwen3-8b",
    "model": "Qwen/Qwen3-8B-FP8",
    "port": 8001,
    "api_key": "sk-x",
    "vram_gb": 9,
    "max_model_len": 40960,
    "kv_bytes_per_token": 73728,
}


def test_kv_cache_at_max_model_len():
    # What vLLM said it needed for qwen3-8b at 40960 tokens.
    assert inst.kv_gb(inst.parse_server(QWEN_8B)) == pytest.approx(2.8125)
    assert inst.kv_gb(inst.parse_server({**QWEN_8B, "kv_bytes_per_token": None})) == 0.0


def test_one_12gb_card_refuses_qwen3_8b_and_says_it_is_the_context(monkeypatch, tmp_path):
    """The weights fit; the KV cache for the context did not, and vLLM would not start."""
    _smi(monkeypatch, "11900\n")
    (problem,) = inst.check_fit([inst.parse_server(QWEN_8B)], data_dir=str(tmp_path))
    assert "11.8GB per card" in problem
    assert "2.8GB KV cache" in problem


def test_two_12gb_cards_hold_it_split_between_them(monkeypatch, tmp_path):
    _smi(monkeypatch, "11900\n11900\n")
    assert inst.gpu_count() == 2
    assert inst.check_fit([inst.parse_server(QWEN_8B)], data_dir=str(tmp_path)) == []


def test_the_smallest_card_decides(monkeypatch):
    _smi(monkeypatch, "11900\n4000\n")
    assert inst.free_vram_gb() == pytest.approx(4000 / 1024)


def test_a_server_spans_every_gpu(monkeypatch):
    monkeypatch.setattr(inst, "VLLM_BIN", "vllm")
    spec = inst.parse_server(QWEN_8B)
    assert "--tensor-parallel-size" not in inst.build_argv(spec)
    spec["tensor_parallel_size"] = 2
    argv = inst.build_argv(spec)
    assert argv[argv.index("--tensor-parallel-size") + 1] == "2"


def test_apportion_is_per_card():
    """Each card holds 1/cards of every server's weights; the rest is shared out."""
    big = {**inst.parse_server(QWEN_8B), "vram_gb": 6.0}
    small = {**inst.parse_server(QWEN_8B), "name": "small", "vram_gb": 1.0}
    # One 12GB card: 10GB usable after the 2GB reserve, 7GB of it weights.
    one = inst.apportion([dict(big), dict(small)], 12.0, cards=1)
    assert [s["gpu_memory_utilization"] for s in one] == [0.625, 0.208]
    # Two: 3.5GB of weights per card, so 6.5GB to share instead of 3.
    two = inst.apportion([dict(big), dict(small)], 12.0, cards=2)
    assert [s["gpu_memory_utilization"] for s in two] == [0.52, 0.312]


def test_a_small_card_keeps_its_reserve():
    """Two 11.63GiB RTX 3060s, one qwen3-8b: at 0.9 each card had 1.2GB left
    for CUDA, NCCL and graph capture, and vLLM ran out at startup."""
    total = 11910 / 1024
    (spec,) = inst.apportion([inst.parse_server(QWEN_8B)], total, total, cards=2)
    gmu = spec["gpu_memory_utilization"]
    assert (1 - gmu) * total >= inst.GPU_RESERVE_GB - 0.01
    # And what it claims still holds its half of the weights and of the KV cache.
    assert gmu * total - 9 / 2 >= inst.kv_gb(spec) / 2


def test_a_large_card_keeps_ten_percent():
    """The reserve is a floor: on an 80GB card 10% is already more than 2GB."""
    assert inst.usable_gb(80.0) == pytest.approx(72.0)
    assert inst.usable_gb(12.0) == pytest.approx(10.0)


def test_a_plain_http_config_url_is_refused_for_a_real_host():
    """The fleet key rides in this request's Authorization header.

    docs/rental-protocol.md says the endpoint is HTTPS only; http stays allowed
    for the loopback server the tests and a developer run, which never
    carries a real key off the machine.
    """
    with pytest.raises(SystemExit, match="must be https"):
        inst.fetch_config("http://llm.example.org/vllm/config", "fleet-secret")


def test_loopback_http_is_still_allowed():
    """Not a happy-path fetch -- just that the scheme check lets it through."""
    with pytest.raises(SystemExit) as e:
        inst.fetch_config("http://127.0.0.1:1/vllm/config", "fleet-secret", timeout_s=0.2)
    assert "must be https" not in str(e.value)
