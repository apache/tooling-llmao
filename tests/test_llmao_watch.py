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

"""Exercise llmao-watch with two captured-style vLLM metric snapshots, without a rental."""

import csv
import io
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

WATCH = Path(__file__).resolve().parents[1] / "bin" / "llmao-watch"
TPOT = "request_time_per_output_token_seconds"
ITL = "inter_token_latency_seconds"
LEGACY = "time_per_output_token_seconds"


def _histogram(name, total, count, engine=0):
    return f'vllm:{name}_sum{{engine="{engine}"}} {total}\nvllm:{name}_count{{engine="{engine}"}} {count}\n'


def _watch(monkeypatch, capsys, tmp_path, first, second):
    log = tmp_path / "samples.csv"
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(
        sys,
        "argv",
        [str(WATCH), "--boxes", "test=203.0.113.4:8001", "--once", "--no-clear", "-n", "0", "--csv", str(log)],
    )
    samples = [io.BytesIO(text.encode()) for text in (first, second)]
    with patch("urllib.request.urlopen", side_effect=samples), pytest.raises(SystemExit) as exit_code:
        runpy.run_path(str(WATCH), run_name="__main__")
    assert exit_code.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    header, row = lines[2].split(), lines[3].split()
    assert row[-1] == "203.0.113.4:8001"
    with log.open() as stream:
        [sample] = csv.DictReader(stream)
    return dict(zip(header, row[:-1], strict=True)), sample


def test_watch_distinguishes_request_means_from_token_gaps(monkeypatch, capsys, tmp_path):
    first = _histogram(TPOT, 1, 10) + _histogram(TPOT, 2, 5, 1) + _histogram(ITL, 1, 40)
    second = _histogram(TPOT, 1.02, 11) + _histogram(TPOT, 2.06, 6, 1) + _histogram(ITL, 1.2, 50)
    row, sample = _watch(monkeypatch, capsys, tmp_path, first, second)
    assert row["tpot"] == "40"
    assert row["itl"] == "20"
    assert sample["tpot_s"] == "0.0400"


def test_watch_legacy_token_gaps_do_not_count_as_finished_requests(monkeypatch, capsys, tmp_path):
    row, sample = _watch(monkeypatch, capsys, tmp_path, _histogram(LEGACY, 0, 0), _histogram(LEGACY, 0.12, 4))
    assert row["itl"] == "30"
    assert row["tpot"] == "·"
    assert sample["tpot_s"] == ""


def test_watch_prefers_current_histogram_when_both_names_are_exported(monkeypatch, capsys, tmp_path):
    first = _histogram(ITL, 1, 40) + _histogram(LEGACY, 2, 10)
    second = _histogram(LEGACY, 3, 20) + _histogram(ITL, 1.2, 50)
    row, _ = _watch(monkeypatch, capsys, tmp_path, first, second)
    assert row["itl"] == "20"


def test_watch_skips_incomplete_and_reset_histograms(monkeypatch, capsys, tmp_path):
    first = f"vllm:{TPOT}_sum 1\n" + _histogram(ITL, 1, 30)
    second = _histogram(TPOT, 2, 10) + _histogram(ITL, 0.1, 3)
    row, sample = _watch(monkeypatch, capsys, tmp_path, first, second)
    assert row["tpot"] == row["itl"] == "·"
    assert sample["tpot_s"] == ""
