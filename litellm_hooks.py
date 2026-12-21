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

"""The hooks LiteLLM loads: the empty-completion guard, the Gemini tool-turn
fix and the prompt log.

Runs INSIDE the LiteLLM proxy process, which is what separates this from
llmao/proxy/: that package is our client for LiteLLM's admin API, this is
code LiteLLM loads and calls. Wired up in litellm.yaml:

    litellm_settings:
      callbacks: ["litellm_hooks.empty_completion_guard", "litellm_hooks.gemini_tool_turns",
                  "litellm_hooks.prompt_log"]

LiteLLM looks for this file in the directory that holds litellm.yaml, and
imports it by name if it is not there. It sits beside main.py because, like
main.py, it is what a process loads; llmao/ is the library.

The file-path load (litellm/proxy/types_utils/utils.py, get_instance_fn)
executes this file once PER NAME in the callbacks list and registers none
of them in sys.modules, so two entries mean two module objects. Nothing
here may rely on module state being shared between the hooks.

The guard is first in this file, the Gemini fix next, the prompt log last.

THE FAILURE

A reasoning model emits its thinking FIRST, into the SAME budget as the
answer. When max_tokens runs out during the thinking phase the request
succeeds -- HTTP 200, finish_reason "length" -- and the content is empty.
Nothing in the response says the budget was the problem, so the client
shows a blank reply or "Response was truncated before completion", and a
user cannot tell this apart from the model being broken.

Measured on qwen3.8-27b through the proxy, one moderately hard question:

    max_tokens  reasoning   result
    500         on          finish=length, 500 tokens, NO content
    1000        on          finish=length, 1000 tokens, NO content
    2000        on          finish=length, 2000 tokens, NO content
    4000        on          finish=stop,  3455 tokens, answered
    500         off         finish=length, 500 tokens, answered then cut

reasoning_effort does not rescue it: low, medium and xhigh all returned
nothing at 2000, because the floor is the thinking phase itself -- roughly
3000 tokens for that question, growing with the difficulty of the task and
the length of the input.

The last row is why this guard is narrow. With reasoning off, too small a
budget truncates the ANSWER, which is a failure every user already
understands and should not be turned into an error. Only the empty case is
incomprehensible, so only the empty case is rejected.

WHY IT IS WORTH THE CODE

In one day this single behaviour was reported as a rate limit, a
context-window overflow, a routing bug and a dead model, by ten different
clients including a bare curl. Because it is indistinguishable from success
at the HTTP layer, every diagnosis started from nothing.

WHAT IT DOES NOT COVER

Streaming. LiteLLM dispatches streamed responses through
async_post_call_streaming_iterator_hook, and by then the client already has
a 200 and an open stream; raising would break the stream rather than
explain it. Streaming callers still get silence, and the Models page
documents the budget floor for them.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

import litellm
from box import Box
from litellm.integrations.custom_logger import CustomLogger
from loguru import logger as _loguru

from llmao import prompt_log as _record

# One logger per hook, named for the callback path litellm.yaml uses, so a
# log line says which hook spoke. Not __name__: the file-path load (see the
# module docstring) gives every copy the same __name__, "litellm_hooks".
_GUARD_LOGGER = logging.getLogger("litellm_hooks.empty_completion_guard")
_PROMPT_LOGGER = logging.getLogger("litellm_hooks.prompt_log")

# Roughly what the 27B needs before it says anything, measured. Quoted so a
# caller has a number to act on rather than "raise max_tokens".
_HEADROOM_TOKENS = 4000


def _first_choice(response: Any) -> Any:
    try:
        return response.choices[0]
    except (AttributeError, IndexError, TypeError):
        return None


def _finish_reason(response: Any) -> str | None:
    choice = _first_choice(response)
    return getattr(choice, "finish_reason", None) if choice is not None else None


def _message(response: Any) -> Any:
    """The assistant message, or None if this is not a chat completion.

    None is the signal to stay out of the way entirely. Embeddings, batch
    results and any response shape a future LiteLLM introduces all land
    here, and a guard that raises on a shape it does not recognise is worse
    than the silence it was written to fix.
    """
    choice = _first_choice(response)
    return getattr(choice, "message", None) if choice is not None else None


def _answer(message: Any) -> str:
    """The answer text, ignoring reasoning. Empty string when there is none."""
    return (getattr(message, "content", None) or "").strip()


def _has_tool_calls(message: Any) -> bool:
    """A tool call IS an answer, even with no content beside it."""
    return bool(getattr(message, "tool_calls", None))


def _reasoning_chars(message: Any) -> int:
    # LiteLLM returns reasoning_content and duplicates it under
    # provider_specific_fields.reasoning; see tests/test_chat_template_kwargs.py,
    # where reading the wrong one made a working parameter look dropped.
    for field in ("reasoning_content", "reasoning"):
        value = getattr(message, field, None)
        if value:
            return len(str(value))
    return 0


def explain(model: str, requested: int | None, reasoning_chars: int) -> str:
    """The message a caller gets. Separate so it can be read in a test."""
    budget = f"max_tokens={requested:,}" if requested else "its entire output budget"
    spent = f" It produced {reasoning_chars:,} characters of reasoning and no answer." if reasoning_chars else ""
    return (
        f"{model} used {budget} before producing any answer.{spent}"
        f" This model reasons before it answers, and the reasoning comes out of"
        f" the same budget as the reply. Either raise max_tokens (around"
        f" {_HEADROOM_TOKENS:,} is enough for most questions), or send"
        f' "chat_template_kwargs": {{"enable_thinking": false}} to skip'
        f" reasoning and get an answer immediately."
    )


class EmptyCompletionGuard(CustomLogger):
    """Reject a 200 that carries no answer, with a message explaining why.

    Returns the response untouched for everything else. A guard that alters
    successful completions would be worse than the problem it solves.
    """

    async def async_post_call_success_hook(
        self,
        data: dict,
        user_api_key_dict: Any,
        response: Any,
    ) -> Any:
        if _finish_reason(response) != "length":
            return response
        message = _message(response)
        if message is None:
            return response
        if _answer(message) or _has_tool_calls(message):
            return response

        model = data.get("model") or getattr(response, "model", None) or "This model"
        requested = data.get("max_tokens") or data.get("max_completion_tokens")
        chars = _reasoning_chars(message)

        _GUARD_LOGGER.warning(
            "empty completion: model=%s max_tokens=%s reasoning_chars=%d",
            model,
            requested,
            chars,
        )
        # litellm/proxy/utils.py re-raises whatever this hook raises, so the
        # caller gets an error instead of an empty 200.
        raise ValueError(explain(str(model), requested, chars))


# The instance litellm.yaml refers to by dotted path.
empty_completion_guard = EmptyCompletionGuard()


# ======================================================= gemini tool turns
#
# Gemini CLI and Antigravity send a tool's result as a functionResponse part
# in a "model" turn. Gemini itself accepts that; LiteLLM's translation to
# chat messages does not: it turns the part into an EMPTY assistant message,
# the result never reaches the model, and the next reply is the model
# guessing at output it was never shown. A functionResponse in a "user" turn
# becomes the tool message the model needs, so the hook moves it there.
#
# This was one of the request rewrites the gateway launcher's egress did on
# the client's machine. Doing it here fixes it for every client, launcher or
# not. Another of those rewrites, folding a system-role message out of an
# Anthropic messages list, is not needed here: LiteLLM 1.105 turns such a
# message into a user message itself, which every chat template accepts
# (tests/test_request_shapes.py pins both).

_GEMINI_CALL_TYPES = frozenset({"agenerate_content", "agenerate_content_stream"})


def move_function_responses(contents: list) -> list:
    """`contents` with every functionResponse in a model turn moved to a user turn after it.

    The rest of the model turn stays where it was, and goes if nothing is
    left of it. Contents with nothing to move come back as the same object.
    """
    if not any(_misplaced(turn) for turn in contents):
        return contents
    moved: list = []
    for turn in contents:
        if not _misplaced(turn):
            moved.append(turn)
            continue
        kept = [part for part in turn["parts"] if not _is_function_response(part)]
        responses = [part for part in turn["parts"] if _is_function_response(part)]
        if kept:
            moved.append({**turn, "parts": kept})
        moved.append({"role": "user", "parts": responses})
    return moved


def _is_function_response(part: Any) -> bool:
    return isinstance(part, dict) and "functionResponse" in part


def _misplaced(turn: Any) -> bool:
    return (
        isinstance(turn, dict)
        and turn.get("role") == "model"
        and isinstance(turn.get("parts"), list)
        and any(_is_function_response(part) for part in turn["parts"])
    )


class GeminiToolTurns(CustomLogger):
    """Put Gemini tool results in the turn LiteLLM's translation reads them from."""

    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: str) -> dict:
        if call_type not in _GEMINI_CALL_TYPES:
            return data
        contents = data.get("contents")
        if not isinstance(contents, list):
            return data
        moved = move_function_responses(contents)
        if moved is not contents:
            data["contents"] = moved
        return data


# The instance litellm.yaml refers to by dotted path.
gemini_tool_turns = GeminiToolTurns()


# ============================================================ the prompt log
#
# Design: docs/prompt-logging-design.md. Every request that flows through
# the proxy is written as one JSON record (llmao/prompt_log.py says what
# it holds) to one file per UTC day. loguru owns the file: the rotation at
# UTC midnight, the gzip of the finished day and the deletion past
# retention happen in its writer thread; the hook hands it a line and
# nothing more. The success and failure events run on LiteLLM's logging
# worker, off the request path, after the reply has gone to the client.
#
# Settings come from litellm.yaml, which LiteLLM stores on its module
# before it loads any callback (proxy_server.py, "callback_settings"):
#
#     callback_settings:
#       prompt_log:
#         dir: /x1/llmao/prompt-log
#         retention_days: 90
#         instance: "4000"    # optional: this proxy's own file
#
# The instance is built the first time LiteLLM asks this module for
# "prompt_log" (the module-level __getattr__ at the bottom), so a plain
# import of this file, as the tests do, builds nothing, and a proxy whose
# config cannot do what the terms promise does not start.

_PROMPT_LOG_SETTING = "callback_settings.prompt_log"


def _prompt_log_settings() -> Box:
    """The prompt_log section of litellm.yaml, or the error that names it."""
    section = (getattr(litellm, "callback_settings", None) or {}).get("prompt_log")
    if not isinstance(section, dict):
        raise RuntimeError(f"litellm.yaml: {_PROMPT_LOG_SETTING} is missing; the prompt log cannot start without it")
    return Box(section)


def _prompt_log_dir(settings: Box) -> Path:
    """The log directory, which must already exist and be writable.

    The hook does not create it. In production a missing directory means
    the data volume is not mounted, and a hook that created one would log
    to the root disk without anyone noticing. Puppet creates it.
    """
    raw = settings.get("dir")
    if not raw:
        raise RuntimeError(f"litellm.yaml: {_PROMPT_LOG_SETTING}.dir is missing")
    path = Path(raw)
    if not path.is_dir() or not os.access(path, os.W_OK):
        raise RuntimeError(
            f"litellm.yaml: {_PROMPT_LOG_SETTING}.dir is {path}, which is not a writable directory."
            " The hook does not create it; see docs/prompt-logging-design.md, Files."
        )
    return path


def _prompt_log_retention(settings: Box) -> int:
    """Days a finished day's file is kept, which the terms promise; required, like the directory."""
    raw = settings.get("retention_days")
    try:
        days = int(raw)
    except (TypeError, ValueError) as e:
        raise RuntimeError(f"litellm.yaml: {_PROMPT_LOG_SETTING}.retention_days must be a whole number of days") from e
    if days <= 0:
        raise RuntimeError(f"litellm.yaml: {_PROMPT_LOG_SETTING}.retention_days must be > 0")
    return days


def _prompt_log_instance(settings: Box) -> str | None:
    """This proxy's tag for its own day files, when the host runs more than one; None for the single file.

    Production renders one litellm.yaml per proxy, named and tagged by its
    port (litellm-4000.yaml, instance "4000"), so the file a process reads
    says which log it writes. A malformed tag stops the proxy here rather
    than naming a file.
    """
    try:
        return _record.instance_tag(settings.get("instance"))
    except ValueError as e:
        raise RuntimeError(f"litellm.yaml: {_PROMPT_LOG_SETTING}.instance: {e}") from e


# What a client can send to switch logging off, measured on 1.105.0 with
# bin/check-no-log.py (docs/prompt-logging-design.md, "No opt-out"):
#
#   "no-log": true in the body
#       Skips every logging callback, ours included. The event never fires.
#   The header litellm-enable-message-redaction: true, or its newer
#   spelling x-litellm-enable-message-redaction: true
#       The event fires, but every message in the payload has been
#       replaced by "redacted-by-litellm".
#   turn_off_message_logging, in the body or in metadata
#       Rejected by the proxy with a 401 before any hook runs. Nothing to do.
#   The header x-litellm-disable-callbacks
#       Ignored on a non-premium proxy. Nothing to do.
#
# The pre-call hook removes the "no-log" field and both redaction headers
# before LiteLLM reads them, so the request is logged like any other.
# Nothing is rejected and the client is not told; the proxy's log gets a
# WARNING naming the user, the key and what they sent. litellm.yaml also
# sets global_disable_no_log_param, LiteLLM's own switch for "no-log"; the
# strip here is the one we control.
_REDACTION_HEADERS = ("litellm-enable-message-redaction", "x-litellm-enable-message-redaction")


def _strip_opt_outs(data: dict) -> list[str]:
    """Remove the opt-out switches from a request; the names of what was removed."""
    removed = []
    if data.pop("no-log", None) is not None:
        removed.append("no-log")
    for holder in (data, data.get("metadata"), data.get("litellm_metadata")):
        headers = isinstance(holder, dict) and holder.get("headers")
        if isinstance(headers, dict):
            removed.extend(f"header {name}" for name in _REDACTION_HEADERS if headers.pop(name, None) is not None)
    return removed


def _opener(path: str, flags: int) -> int:
    """Every file 0600: the records hold prompts, and the directory is already root's alone."""
    return os.open(path, flags, 0o600)


def _gzip_private(path: str) -> None:
    """gzip one rotated day file and leave the archive readable by its owner alone.

    loguru calls this with the renamed file. Its built-in ``gz`` compression
    creates ``prompts-<day>.jsonl.gz`` with the process umask, so a loose
    umask leaves the prompts at 0644. The archive is written here and then
    set to 0600. The uncompressed file is removed, as loguru's own gzip does.
    """
    archive = f"{path}.gz"
    with open(path, "rb") as source, gzip.open(archive, "wb") as compressed:
        shutil.copyfileobj(source, compressed)
    os.chmod(archive, 0o600)
    os.remove(path)


class PromptLog(CustomLogger):
    """Records every request that flows through the proxy, one JSON line each, to the day's file."""

    def __init__(self, directory: Path, retention_days: int, instance: str | None = None):
        super().__init__()
        # The records hold prompts. The live day file is opened 0600 by
        # _opener. Rotation goes through _gzip_private, which sets the
        # archive to 0600 after writing it, instead of changing the process
        # umask for everything created afterwards.
        self.dir = directory
        self.retention_days = retention_days
        # This writer's own file when the host runs more than one proxy
        # (llmao/prompt_log.py says why); the untagged one otherwise.
        self.pattern = _record.sink_pattern(instance)
        # loguru's default handler prints to stderr; a record there would
        # put every prompt in the journal. Gone before the sink is added.
        try:
            _loguru.remove(0)
        except ValueError:
            pass
        self._sink = _loguru.add(
            str(directory / self.pattern),
            format="{message}",
            level="INFO",
            filter=lambda r: bool(r["extra"].get("prompt_log")),
            rotation=dt.time(0, 0, tzinfo=dt.UTC),
            retention=f"{retention_days} days",
            compression=_gzip_private,
            enqueue=True,
            encoding="utf-8",
            opener=_opener,
        )
        self._log = _loguru.bind(prompt_log=True)

    @classmethod
    def from_settings(cls) -> PromptLog:
        settings = _prompt_log_settings()
        return cls(_prompt_log_dir(settings), _prompt_log_retention(settings), _prompt_log_instance(settings))

    def close(self) -> None:
        """Flush and drop the sink; for tests that build more than one."""
        _loguru.remove(self._sink)

    def complete(self) -> None:
        """Wait for every queued record to reach the file; for tests and shutdown."""
        _loguru.complete()

    def _write(self, kwargs: dict) -> None:
        payload = kwargs.get("standard_logging_object")
        if not payload:
            # LiteLLM builds the payload for every event it fires; its
            # absence is a LiteLLM change, worth a line in the journal and
            # nothing in the log.
            _PROMPT_LOGGER.warning(
                "prompt log: event without a standard_logging_object, call=%s", kwargs.get("litellm_call_id")
            )
            return
        record = _record.record(payload, _record.key_purpose(kwargs))
        self._log.info(json.dumps(record, default=str, ensure_ascii=False))

    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: str) -> dict:
        removed = _strip_opt_outs(data)
        if removed:
            _PROMPT_LOGGER.warning(
                "logging opt-out ignored: user=%s key=%s team=%s call=%s sent %s",
                user_api_key_dict.user_id,
                user_api_key_dict.key_alias,
                user_api_key_dict.team_alias,
                call_type,
                ", ".join(removed),
            )
        return data

    async def async_log_success_event(self, kwargs: dict, response_obj: Any, start_time: Any, end_time: Any) -> None:
        self._write(kwargs)

    async def async_log_failure_event(self, kwargs: dict, response_obj: Any, start_time: Any, end_time: Any) -> None:
        self._write(kwargs)


_prompt_log: PromptLog | None = None


def __getattr__(name: str) -> Any:
    """Build `prompt_log` once, when LiteLLM first asks for it by name."""
    if name != "prompt_log":
        raise AttributeError(name)
    global _prompt_log
    if _prompt_log is None:
        _prompt_log = PromptLog.from_settings()
        _PROMPT_LOGGER.info(
            "prompt log: writing to %s/%s, kept %d days",
            _prompt_log.dir,
            _prompt_log.pattern,
            _prompt_log.retention_days,
        )
    return _prompt_log
