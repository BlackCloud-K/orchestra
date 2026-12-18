"""The personal MCP proxy, ``orchestra mcp --personal`` (COOP-18 to 23, architecture 6.2).

It is the one ``orchestra`` server registered at user level in Claude Code, Codex and agy. It
finds the personal service only through ``<state>/kernel.json`` and a verified ``/health`` plus
``/service`` (:func:`~orchestra.client.connect_personal`) and never starts it: when none answers,
every tool says why and how to start it. A stale registration is ignored, never connected to.

Four tools: ``ask_models`` (the directory; starts no model), ``ask``, ``ask_get`` and
``ask_cancel`` (:mod:`orchestra.schemas.personal`). ``ask`` sends a request key (one it makes
when the model gives none) and reuses it when it retries, so a lost answer never dispatches
twice; without ``cwd`` the target works in this proxy's working directory, the harness's. That
directory also goes to the service as ``host_cwd`` (never a tool argument): a ``cwd`` the model
names must lie inside it or a folder the user allowed (COOP-16). A continuation
(``continue_from``) keeps the earlier directory. An older service without the ``ask``
capability gets a "not yet available" answer. A delegated session (``ORCHESTRA_DELEGATED=1``)
is refused ``ask``.

A host that declares MCP Tasks (Claude Code) gets an unfinished ``ask`` back as a background
task that it polls itself (:mod:`orchestra.mcp.personal_tasks`, COOP-26, architecture 6.2.3).
The read loop only parses and dispatches: tool calls and task requests run on worker threads,
so a long wait never holds up another call or a cancellation, and every reply is one whole
JSON line written under one lock.
"""

import json
import logging
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import httpx
from pydantic import BaseModel, ValidationError

from orchestra.cli.guard import mcp_refusal
from orchestra.client import (
    ClientError,
    KernelApiError,
    KernelNotRunningError,
    PersonalConnection,
    connect_personal,
)
from orchestra.handshake import (
    CACHE_TTL_MS,
    declares_tasks,
    error_response,
    handshake_reply,
    is_modern,
    request_meta,
    result_response,
)
from orchestra.mcp.personal_tasks import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    TaskProtocolError,
    all_finished,
    prompt_head,
    request_key_from_meta,
    source_note,
    status_line,
    task_fields,
    task_id_for,
    task_param,
)
from orchestra.mcp.session import extract_session_id
from orchestra.mcp.tools import compact_schema, inline_refs
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    DEFAULT_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    TERMINAL_ASK_STATUSES,
    AskCancelRequest,
    AskGetRequest,
    AskGetSubmission,
    AskItem,
    AskRequest,
    AskResponse,
    AskSubmission,
    DeliveryRecord,
    ModelDirectoryView,
    effective_wait,
    parse_target,
)

logger = logging.getLogger(__name__)

ASK_CAPABILITY = "ask"
"""What ``GET /service`` lists once the service runs personal requests (D1)."""
DELIVERY_CAPABILITY = "delivery"
"""What ``GET /service`` lists once it takes ``delivery: deferred`` and ``POST /asks:delivered``
(COOP-26). An older service still running after an upgrade lacks it: the proxy then leaves the
delivery record to the service, as before, rather than send a field it would refuse."""

NOT_YET_AVAILABLE = (
    "Error (not_yet_available): the personal service does not run requests yet, so nothing was "
    "sent to any model.\nHint: update Orchestra and restart the personal service "
    "(`orchestra service stop`, then `orchestra service start`). `ask_models` works now."
)

# ---------------------------------------------------------------------------- tool definitions

ASK_MODELS_DESCRIPTION = (
    "List the models you can ask through Orchestra, one line per model: key, thinking efforts, "
    "key capabilities, whether it is usable now (vendor enabled, not paused, quota), and the "
    "remaining quota with its reset time. A model marked cautious is costly: use it only when "
    "the user explicitly asked for it. Capabilities are what the vendor's CLI can do as a "
    "background delegate; 'unknown' means no basis, not 'no'. Quota is the last reading ('stale' "
    "and 'unknown' differ from 'exhausted'); one pool is shared by all models of a vendor. Pass "
    "detail=true for every capability with its layer, value and source (measured, "
    "vendor_declared, unknown), traits and the current configuration. Reading this starts no "
    "model and reads no quota."
)

CONSOLE_HAND_BACK = (
    "In the Orchestra Console a finished request is handed back to you by itself as a "
    "delegation notice (it starts your turn if you are idle), so after wait_seconds=0 do not "
    "poll ask_get just to wait."
)

ASK_DESCRIPTION = (
    "Ask Claude, Codex or Gemini (agy) - one target or two in parallel - with a message or a "
    "task. The target works in its own CLI with its own native tools and permissions; Orchestra "
    "only passes the message and brings back the answer, any saved file path and actions it was "
    "refused. Omit 'model' to use that vendor's default; name a model only when the user asked "
    "for it, and never pick a cautious model on your own. "
    f"'wait_seconds' defaults to {DEFAULT_WAIT_SECONDS} and is at most {MAX_WAIT_SECONDS}: a "
    f"larger value runs as {MAX_WAIT_SECONDS} and the result reports the wait actually used; 0 "
    "returns at once. For anything that may take more than a minute (reviews, refactors, long "
    "analysis) submit with wait_seconds=0 first, keep the returned id, and do other work "
    "meanwhile. Some hosts deliver the result here by themselves when it finishes (a "
    "background task notification); otherwise it stays in Orchestra until you fetch it with "
    "ask_get - or tell the user they can run `orchestra ask get <id>` or `orchestra ask list`. "
    f"{CONSOLE_HAND_BACK} "
    "When retrying the same request, pass the same "
    "'request_key' so it is not run twice. 'cwd' must be inside your working directory or a "
    "folder the user allowed. When a target reports what it finished and what help it needs, "
    "or actions were refused, provide what it needs within your own permissions or ask the "
    "user, then continue its session with 'continue_from' set to that request's id. Never get "
    "round a refusal by a rule with another model, entry or wording. If this tool refuses, do "
    "not work around it by running the other vendor's CLI yourself. Hints, not rules: in a "
    "project folder the target reads its instruction files (AGENTS.md, CLAUDE.md, GEMINI.md); "
    "for several targets, shared background or a plan can go in a local file they read; check "
    "results with the Git diff and tests; for parallel edits in a Git repo give each target its "
    "own worktree as 'cwd' (folders outside your working directory need the user's "
    "delegates.permissions.extra_dirs)."
)

ASK_GET_DESCRIPTION = (
    "Wait for and fetch the result of earlier ask requests by id ('id' for one, 'ids' for "
    "several; with several, 'until' is 'any' (default) or 'all'). "
    f"'wait_seconds' defaults to {DEFAULT_WAIT_SECONDS}, at most {MAX_WAIT_SECONDS} (a larger "
    "value is clamped and the wait actually used is returned); 0 just checks. If it is not "
    "finished yet, call again later with the ids still pending. Waiting blocks your turn: for "
    "a short task wait here, for a long one end your turn or do other work (in the Orchestra "
    "Console the result then reaches you by itself)."
)

ASK_CANCEL_DESCRIPTION = (
    "Cancel one earlier ask request by id. A request that already finished keeps its result."
)


_PROPERTY_DESCRIPTIONS: dict[str, str] = {
    "target": "One vendor: claude, codex, or agy (gemini is the same as agy).",
    "targets": "Two vendors that each answer the same message independently, each with its own "
    "default model. Give either 'target' or 'targets'.",
    "prompt": "The message or task, as the target should receive it.",
    "model": "Exact model id or alias for a single target; omit to use the vendor's default.",
    "effort": "Thinking effort for a single target, if its model supports it.",
    "cwd": "Working directory for the target, inside yours; omit it to use yours (or, with "
    "continue_from, the earlier one).",
    "continue_from": "Id of an earlier request (e.g. Q-021) whose session to continue; target, "
    "model, effort and cwd may be omitted and must match it if given.",
    "request_key": "Reuse the same key when retrying the same request.",
    "id": "The request id returned by ask, e.g. Q-021.",
    "ids": "Several request ids.",
    "until": "With several ids: return when 'any' (default) or 'all' are finished.",
}


def _tool_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema as a tool input: no Python docstring, a short line per field."""
    schema = compact_schema(inline_refs(model.model_json_schema()))
    schema.pop("description", None)
    properties = cast("dict[str, dict[str, Any]]", schema.get("properties", {}))
    for name, prop in properties.items():
        if name in _PROPERTY_DESCRIPTIONS:
            prop["description"] = _PROPERTY_DESCRIPTIONS[name]
        if name == "targets":
            cast("dict[str, Any]", prop.get("items", {})).pop("description", None)
    return schema


ASK_MODELS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "vendor": {
            "type": "string",
            "enum": ["claude", "codex", "agy", "gemini"],
            "description": "Only this vendor (gemini is agy); omit for all.",
        },
        "detail": {
            "type": "boolean",
            "description": "true: every capability with layer, value and source; default: "
            "one line per model.",
        },
    },
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class PersonalTool:
    name: str
    description: str
    input_schema: dict[str, Any]

    def to_mcp_tool(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


PERSONAL_TOOLS: tuple[PersonalTool, ...] = (
    PersonalTool("ask_models", ASK_MODELS_DESCRIPTION, ASK_MODELS_SCHEMA),
    PersonalTool("ask", ASK_DESCRIPTION, _tool_schema(AskRequest)),
    PersonalTool("ask_get", ASK_GET_DESCRIPTION, _tool_schema(AskGetRequest)),
    PersonalTool("ask_cancel", ASK_CANCEL_DESCRIPTION, _tool_schema(AskCancelRequest)),
)
PERSONAL_TOOLS_BY_NAME: dict[str, PersonalTool] = {tool.name: tool for tool in PERSONAL_TOOLS}

Connector = Callable[[Vendor, str | None], PersonalConnection]
"""Finds and verifies the personal service for one call (harness, session id)."""


class ByteSink(Protocol):
    """Where replies go: ``sys.stdout.buffer`` or a test's stand-in."""

    def write(self, data: bytes, /) -> object: ...

    def flush(self) -> object: ...


_THREADED_METHODS = frozenset({"tools/call", "tasks/get", "tasks/cancel"})
"""Requests that may wait on the personal service, so each runs on its own worker thread."""


@dataclass(slots=True)
class _Handover:
    """The finished results one reply hands to the host. They are recorded as delivered
    (COOP-26) only once that reply was written: one the host cancelled, that comes after EOF or
    that cannot be written delivers nothing, so the session's turn-end notice still hands them
    over (M2 integration review, item 1)."""

    session_id: str | None = None
    ids: list[str] = field(default_factory=list[str])

    def take(self, items: Iterable[AskItem]) -> None:
        for item in items:
            if item.status in TERMINAL_ASK_STATUSES and item.id not in self.ids:
                self.ids.append(item.id)


@dataclass(frozen=True, slots=True)
class _Origin:
    """What this proxy process remembers of a task it handed out; never persisted."""

    prompt_head: str
    created_at: datetime


class PersonalMcpServer:
    """The stdio MCP server of the personal entry. It keeps no connection between calls: each
    call finds the service again, so a restarted or stopped service is noticed at once."""

    def __init__(
        self,
        harness: Vendor,
        *,
        config_dir: Path | None = None,
        state_dir: Path | None = None,
        env: Mapping[str, str] | None = None,
        connector: Connector | None = None,
        transport: httpx.BaseTransport | None = None,
        new_key: Callable[[], str] | None = None,
        cwd: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._harness = harness
        self._cwd = cwd or os.getcwd
        self._env = env if env is not None else os.environ
        self._new_key = new_key or (lambda: f"mcp-{uuid.uuid4().hex}")
        self._now = now or (lambda: datetime.now(UTC))
        self._origins: dict[str, _Origin] = {}
        self._origins_lock = threading.Lock()

        def default_connector(vendor: Vendor, session_id: str | None) -> PersonalConnection:
            return connect_personal(
                config_dir,
                state_dir=state_dir,
                entry="mcp",
                vendor=vendor,
                session_id=session_id,
                transport=transport,
            )

        self._connect = connector or default_connector

    # ------------------------------------------------------------------ JSON-RPC

    def serve_streams(self, inp: Iterable[bytes], out: ByteSink) -> None:
        """Read newline-delimited JSON-RPC from ``inp`` and write responses to ``out``.

        The loop only parses and dispatches. Tool calls and task requests run on daemon worker
        threads; everything else is answered at once. At EOF it returns without waiting for the
        workers, whose late replies are then dropped.
        """
        writer = _ReplyWriter(out)
        try:
            for raw in inp:
                self._dispatch_line(raw, writer)
        finally:
            writer.close()

    def _dispatch_line(self, raw: bytes, writer: "_ReplyWriter") -> None:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            writer.write(error_response(None, -32700, f"Parse error: {exc}"))
            return
        if not isinstance(msg, dict):
            writer.write(error_response(None, -32600, "Invalid Request: expected JSON object"))
            return
        message = cast("dict[str, Any]", msg)
        method = message.get("method")
        rid = message.get("id")
        if method == "notifications/cancelled":
            params = message.get("params")
            if isinstance(params, dict):
                writer.cancel(cast("dict[str, Any]", params).get("requestId"))
            return
        if rid is not None and method is not None:
            started = writer.start(rid) if method in _THREADED_METHODS else None
            if started == "busy" or (started is None and writer.busy(rid)):
                # A second request with the id of one still running: answering it would make
                # two replies with one id, running it a second dispatch. The first goes on.
                logger.warning("ignoring request %r: a request with its id is still running", rid)
                return
            if started == "started":
                worker = threading.Thread(
                    target=self._work,
                    args=(message, rid, writer),
                    name=f"orchestra-mcp-{method}",
                    daemon=True,
                )
                worker.start()
                return
        resp, handover = self._respond(message)
        if resp is not None and writer.write(resp):
            self._acknowledge(handover)

    def _work(self, message: dict[str, Any], rid: Any, writer: "_ReplyWriter") -> None:
        handover = _Handover()
        try:
            resp, handover = self._respond(message)
        except Exception:
            logger.exception("personal MCP request %r failed", rid)
            resp = error_response(
                rid,
                INTERNAL_ERROR,
                "Internal error in the Orchestra personal proxy; see its log on stderr.",
            )
        if writer.finish(rid, resp):
            self._acknowledge(handover)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch one JSON-RPC 2.0 message; returns ``None`` for notifications. The results
        it returns are recorded as delivered: returning the reply hands it over."""
        resp, handover = self._respond(msg)
        self._acknowledge(handover)
        return resp

    def _respond(self, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, _Handover]:
        """The reply to one message and the results it hands over, not yet acknowledged."""
        handover = _Handover()
        return self._reply_to(msg, handover), handover

    def _acknowledge(self, handover: _Handover) -> None:
        """Record the results of a reply that reached the host as delivered (COOP-26). A
        failure is logged: the session's turn-end notice then hands them over once more."""
        if handover.session_id is None or not handover.ids:
            return
        try:
            conn = self._connect(self._harness, handover.session_id)
        except ClientError as exc:
            logger.warning("could not record delivered results: %s", exc.reason)
            return
        try:
            conn.client.ask_delivered(handover.ids)
        except ClientError as exc:
            logger.warning("could not record delivered results: %s", exc.reason)
        except Exception:  # best effort: a failure must not end the worker
            logger.warning("could not record delivered results", exc_info=True)
        finally:
            conn.client.close()

    def _reply_to(self, msg: dict[str, Any], handover: _Handover) -> dict[str, Any] | None:
        method = msg.get("method")
        rid = msg.get("id")
        params_raw = msg.get("params")
        params: dict[str, Any] = (
            cast("dict[str, Any]", params_raw) if isinstance(params_raw, dict) else {}
        )
        if method == "notifications/initialized" or rid is None:
            return None
        reply = handshake_reply(msg)
        if reply is not None:
            return reply.response
        meta = request_meta(params)
        modern = is_modern(meta)
        try:
            result = self._answer(method, params, handover, modern=modern)
        except TaskProtocolError as exc:
            return error_response(rid, exc.code, exc.message)
        if result is None:
            return error_response(rid, -32601, f"Method not found: {method}")
        if (modern or str(method).startswith("tasks/")) and "resultType" not in result:
            result = {"resultType": "complete", **result}
        return result_response(rid, result)

    def _answer(
        self, method: object, params: dict[str, Any], handover: _Handover, *, modern: bool
    ) -> dict[str, Any] | None:
        """The result of one request, ``None`` for an unknown method."""
        if method == "tools/list":
            listed: dict[str, Any] = {"tools": [t.to_mcp_tool() for t in PERSONAL_TOOLS]}
            if modern:
                listed |= {"ttlMs": CACHE_TTL_MS, "cacheScope": "public"}
            return listed
        if method == "tools/call":
            return self._call_tool(params, handover)
        if method == "tasks/get":
            return self._get_task(params, handover)
        if method == "tasks/cancel":
            return self.cancel_task(params)
        return None

    # ------------------------------------------------------------------ tools

    def call_tool(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Run one ``tools/call`` and return its MCP result (errors as ``isError`` results).

        An ``ask`` that is not finished within its wait comes back as a background task when
        the request declares MCP Tasks and the session is known (COOP-26). The results it
        returns are recorded as delivered.
        """
        handover = _Handover()
        result = self._call_tool(params, handover)
        self._acknowledge(handover)
        return result

    def _call_tool(self, params: Mapping[str, Any], handover: _Handover) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in PERSONAL_TOOLS_BY_NAME:
            known = ", ".join(PERSONAL_TOOLS_BY_NAME)
            return _tool_error(f"Unknown tool {name!r}. Available: {known}.")
        refusal = mcp_refusal(name, self._env)
        if refusal is not None:
            return _tool_error(refusal)
        raw_args = params.get("arguments")
        args: dict[str, Any] = (
            cast("dict[str, Any]", raw_args) if isinstance(raw_args, dict) else {}
        )
        meta = request_meta(params)
        session_id = extract_session_id(self._harness, meta=meta, env=self._env)
        handover.session_id = session_id
        return self._guarded(name, args, session_id, meta, handover)

    def _guarded(
        self,
        name: str,
        args: dict[str, Any],
        session_id: str | None,
        meta: Mapping[str, object] | None,
        handover: _Handover,
    ) -> dict[str, Any]:
        """Run the tool; every failure becomes a tool error with its reason and next step."""
        try:
            return self._run(name, args, session_id, meta, handover)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}"
                for err in exc.errors()
            )
            return _tool_error(f"Invalid arguments for {name}: {problems}")
        except ValueError as exc:
            return _tool_error(f"Invalid arguments for {name}: {exc}")
        except KernelApiError as exc:
            if exc.error.code == "not_in_personal_kernel":
                return _tool_error(NOT_YET_AVAILABLE)
            return _tool_error(f"Error ({exc.error.code}): {exc.reason}\nHint: {exc.hint}")
        except ClientError as exc:
            return _tool_error(f"Orchestra personal service: {exc.reason}\nHint: {exc.hint}")

    def _run(
        self,
        name: str,
        args: dict[str, Any],
        session_id: str | None,
        meta: Mapping[str, object] | None,
        handover: _Handover,
    ) -> dict[str, Any]:
        if name == "ask_models":
            return self._ask_models(args, session_id)
        if name == "ask":
            asked = AskRequest.model_validate(args)  # the model's arguments only
            here = self._cwd()
            body = AskSubmission.model_validate(
                {
                    **asked.model_dump(),
                    "wait_seconds": effective_wait(asked.wait_seconds),
                    "request_key": asked.request_key
                    or request_key_from_meta(meta)
                    or self._new_key(),
                    # A continuation keeps the earlier directory unless the model names one.
                    "cwd": asked.cwd if asked.continue_from else asked.cwd or here,
                    "host_cwd": here,
                }
            )
            as_task = session_id is not None and declares_tasks(meta)
            return self._with_ask_capability(
                session_id,
                lambda conn: self._submit_ask(
                    conn, body, handover, can_retry=session_id is not None, as_task=as_task
                ),
            )
        if name == "ask_get":
            asked_get = AskGetRequest.model_validate(args)  # the model's arguments only
            get_body = AskGetSubmission.model_validate(
                {
                    **asked_get.model_dump(exclude_unset=True),
                    "wait_seconds": effective_wait(asked_get.wait_seconds),
                }
            )
            return self._with_ask_capability(
                session_id, lambda conn: self._fetch(conn, get_body, handover)
            )
        cancel_body = AskCancelRequest.model_validate(args)
        return self._with_ask_capability(
            session_id, lambda conn: _text(conn.client.ask_cancel(cancel_body))
        )

    def _ask_models(self, args: dict[str, Any], session_id: str | None) -> dict[str, Any]:
        unknown = sorted(set(args) - {"vendor", "detail"})
        if unknown:
            raise ValueError(
                f"unknown argument(s) {', '.join(unknown)}; only 'vendor' and 'detail' are known"
            )
        detail = args.get("detail", False)
        if not isinstance(detail, bool):
            raise ValueError("'detail' must be true or false")  # noqa: TRY004 - argument errors are ValueError
        raw = args.get("vendor")
        vendor = parse_target(raw) if isinstance(raw, str) and raw.strip() else None
        conn = self._connect(self._harness, session_id)
        try:
            view = conn.client.model_directory(vendor)
            if detail:
                return _text(view)
            return {"content": [{"type": "text", "text": compact_directory(view)}]}
        finally:
            conn.client.close()

    def _fetch(
        self, conn: PersonalConnection, body: AskGetSubmission, handover: _Handover
    ) -> dict[str, Any]:
        delivery = _delivery(conn)
        answer = conn.client.ask_get(body.model_copy(update={"delivery": delivery}))
        if delivery == "deferred":
            handover.take(answer.items)
        return _text(answer)

    def _submit_ask(
        self,
        conn: PersonalConnection,
        body: AskSubmission,
        handover: _Handover,
        *,
        can_retry: bool,
        as_task: bool,
    ) -> dict[str, Any]:
        body = body.model_copy(update={"delivery": _delivery(conn)})
        if can_retry:
            answer = _retry_once(lambda: conn.client.ask(body))
        else:
            try:
                answer = conn.client.ask(body)
            except KernelNotRunningError:
                return _tool_error(
                    "Error (connection_lost): the connection to the Orchestra personal service "
                    "dropped while submitting this ask, and because this MCP session's identity "
                    "is unknown it was not retried automatically to avoid duplicate execution. "
                    "The request may already have been accepted.\n"
                    "Hint: check `orchestra ask list` in a terminal or open the personal Console "
                    "before asking again."
                )
        if as_task and answer.items and not all_finished(answer.items):
            return self._hand_out_task(answer, body.prompt)  # hands over no result
        if body.delivery == "deferred":
            handover.take(answer.items)
        return _text(answer)

    def _hand_out_task(self, answer: AskResponse, prompt: str) -> dict[str, Any]:
        """The ``resultType: task`` answer for an ``ask`` still running after its wait."""
        task_id = task_id_for([item.id for item in answer.items])
        now = self._now()
        with self._origins_lock:
            known = self._origins.get(task_id)
            created = known.created_at if known is not None else now
            self._origins[task_id] = _Origin(prompt_head(prompt), created)
        return {
            "resultType": "task",
            **task_fields(
                task_id,
                "working",
                created_at=created,
                updated_at=now,
                status_message=status_line(answer.items),
            ),
        }

    def _with_ask_capability(
        self, session_id: str | None, call: Callable[[PersonalConnection], dict[str, Any]]
    ) -> dict[str, Any]:
        conn = self._connect(self._harness, session_id)
        try:
            if ASK_CAPABILITY not in conn.info.capabilities:
                return _tool_error(NOT_YET_AVAILABLE)
            return call(conn)
        finally:
            conn.client.close()

    # ------------------------------------------------------------------ MCP Tasks

    def get_task(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """``tasks/get``: the task's requests as seen by this session, without waiting and
        without submitting anything. A service that cannot be reached leaves it ``working``.
        A completed task's results are recorded as delivered."""
        handover = _Handover()
        result = self._get_task(params, handover)
        self._acknowledge(handover)
        return result

    def _get_task(self, params: Mapping[str, Any], handover: _Handover) -> dict[str, Any]:
        task_id, ids = task_param(params)
        session_id = extract_session_id(self._harness, meta=request_meta(params), env=self._env)
        now = self._now()
        with self._origins_lock:
            origin = self._origins.get(task_id)
        created = origin.created_at if origin is not None else now

        def working(message: str) -> dict[str, Any]:
            return task_fields(
                task_id, "working", created_at=created, updated_at=now, status_message=message
            )

        try:
            conn = self._connect(self._harness, session_id)
        except ClientError as exc:
            return working(f"The Orchestra personal service is not reachable: {exc.reason}")
        try:
            if ASK_CAPABILITY not in conn.info.capabilities:
                raise _unknown_task(task_id, "the personal service does not run requests")
            delivery = _delivery(conn)
            query = AskGetSubmission(ids=ids, until="all", wait_seconds=0, delivery=delivery)
            try:
                answer = conn.client.ask_get(query)
            except KernelApiError as exc:
                if exc.status_code in (403, 404):
                    raise _unknown_task(task_id, exc.reason) from exc
                return working(f"The Orchestra personal service answered: {exc.reason}")
            except ClientError as exc:
                return working(f"The Orchestra personal service is not reachable: {exc.reason}")
        finally:
            conn.client.close()
        if not all_finished(answer.items):
            return working(status_line(answer.items))  # a finished answer stays hidden
        if delivery == "deferred":
            handover.session_id = session_id
            handover.take(answer.items)
        note = source_note(answer.items, origin.prompt_head if origin is not None else None)
        report = _text(answer)["content"][0]["text"]
        result = {"content": [{"type": "text", "text": f"{note}\n\n{report}"}], "isError": False}
        return {
            **task_fields(task_id, "completed", created_at=created, updated_at=now),
            "result": result,
        }

    def cancel_task(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """``tasks/cancel``: ``ask_cancel`` for each request of the task. A request that already
        ended keeps its status; the stop is only asked for (COOP-26)."""
        task_id, ids = task_param(params)
        session_id = extract_session_id(self._harness, meta=request_meta(params), env=self._env)
        try:
            conn = self._connect(self._harness, session_id)
        except ClientError as exc:
            raise _service_error("cancel", exc) from exc
        unknown: list[str] = []
        try:
            if ASK_CAPABILITY not in conn.info.capabilities:
                raise _unknown_task(task_id, "the personal service does not run requests")
            self._check_own(conn, task_id, ids)
            for ask_id in ids:
                try:
                    conn.client.ask_cancel(AskCancelRequest(id=ask_id))
                except KernelApiError as exc:
                    if exc.status_code not in (403, 404):
                        raise _service_error("cancel", exc) from exc
                    unknown.append(ask_id)
                except ClientError as exc:
                    raise _service_error("cancel", exc) from exc
        finally:
            conn.client.close()
        if unknown:
            raise _unknown_task(task_id, f"no request {', '.join(unknown)} of this session")
        return {}

    @staticmethod
    def _check_own(conn: PersonalConnection, task_id: str, ids: tuple[str, ...]) -> None:
        """Before anything is cancelled: every request of the task is this session's, so a
        task id naming one that is not cancels none (M2 integration review, item 3). Only
        reads; records nothing as delivered."""
        query = AskGetSubmission(ids=ids, until="any", wait_seconds=0, delivery=_delivery(conn))
        try:
            conn.client.ask_get(query)
        except KernelApiError as exc:
            if exc.status_code in (403, 404):
                raise _unknown_task(task_id, exc.reason) from exc
            raise _service_error("cancel", exc) from exc
        except ClientError as exc:
            raise _service_error("cancel", exc) from exc


class _ReplyWriter:
    """Writes whole JSON lines under one lock and drops replies to requests the host cancelled
    (``notifications/cancelled``) or that finish after EOF."""

    def __init__(self, out: ByteSink) -> None:
        self._out = out
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._cancelled: set[str] = set()
        self._closed = False

    def start(self, rid: object) -> Literal["started", "busy", "untracked"]:
        """Note a request handed to a worker: ``busy`` when one with its id is still running
        (nothing is noted), ``untracked`` when its id cannot be tracked."""
        key = _id_key(rid)
        if key is None:
            return "untracked"
        with self._lock:
            if key in self._in_flight:
                return "busy"
            self._in_flight.add(key)
        return "started"

    def busy(self, rid: object) -> bool:
        """Whether a request with the id ``rid`` is still running."""
        key = _id_key(rid)
        with self._lock:
            return key is not None and key in self._in_flight

    def cancel(self, rid: object) -> None:
        """The host gave up on ``rid``: its reply is never written. Unknown ids are ignored."""
        key = _id_key(rid)
        with self._lock:
            if key is not None and key in self._in_flight:
                self._cancelled.add(key)

    def finish(self, rid: object, payload: dict[str, Any] | None) -> bool:
        """Write the reply of a worker's request; whether it reached the host's pipe."""
        key = _id_key(rid)
        with self._lock:
            if key is not None:
                self._in_flight.discard(key)
                if key in self._cancelled:
                    self._cancelled.discard(key)
                    logger.info("dropping the reply to cancelled request %s", key)
                    return False
            return payload is not None and self._emit(payload)

    def write(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            return self._emit(payload)

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _emit(self, payload: dict[str, Any]) -> bool:
        if self._closed:
            return False
        try:
            _write_line(self._out, payload)
        except (OSError, ValueError):
            logger.warning("could not write a reply; the host has probably gone")
            return False
        return True


def _delivery(conn: PersonalConnection) -> DeliveryRecord:
    """``deferred`` (the proxy records the delivery once its reply reached the host) when the
    service takes it, else ``now``."""
    return "deferred" if DELIVERY_CAPABILITY in conn.info.capabilities else "now"


def _id_key(rid: object) -> str | None:
    """A JSON-RPC id as a set key that keeps ``1`` and ``"1"`` apart."""
    if isinstance(rid, bool) or not isinstance(rid, (str, int)):
        return None
    return json.dumps(rid)


def _unknown_task(task_id: str, why: str) -> TaskProtocolError:
    return TaskProtocolError(INVALID_PARAMS, f"Invalid or nonexistent taskId {task_id!r}: {why}.")


def _service_error(action: str, exc: ClientError) -> TaskProtocolError:
    return TaskProtocolError(
        INTERNAL_ERROR,
        f"Could not {action} the Orchestra request: {exc.reason}. Hint: {exc.hint}",
    )


def _retry_once[T](call: Callable[[], T]) -> T:
    """Run ``call``; if the connection dropped, once more. ``ask`` carries a request key, so a
    retry returns the original ids instead of dispatching again."""
    try:
        return call()
    except KernelNotRunningError:
        logger.info("personal service did not answer; retrying once with the same request key")
        return call()


def _when(moment: datetime) -> str:
    return moment.isoformat(timespec="minutes")


def compact_directory(view: ModelDirectoryView) -> str:
    """The directory as short lines: per vendor what its CLI can do as a delegate and its quota
    (one pool for all its models), per model its efforts and usability. Pure; the quota is what
    the view already holds."""
    pools = {p.id: p for p in view.pools}
    lines: list[str] = [
        "Capabilities are for background delegates; 'unknown' = no basis. "
        "ask_models with detail=true gives sources."
    ]
    for vendor in view.vendors:
        pool = pools.get(vendor.pool)
        by_value: dict[str, list[str]] = {"yes": [], "no": [], "unknown": []}
        for cap in vendor.delegate_capabilities:
            by_value[cap.value].append(cap.name)
        caps = "; ".join(f"{k}: {','.join(v)}" for k, v in by_value.items() if v)
        header = f"{vendor.vendor.value} (default: {vendor.default_model or 'none'})"
        quota = "quota unknown"
        if pool is not None:
            parts = [
                f"{w.name} {w.remaining_percent:.0f}% left"
                + (f" (resets {_when(w.resets_at)})" if w.resets_at else "")
                for w in pool.windows
            ]
            quota = f"quota {pool.state}" + (": " + ", ".join(parts) if parts else "")
            if pool.state == "paused" and pool.paused_until is not None:
                quota += f" until {_when(pool.paused_until)}"
            if pool.sampled_at is not None:
                quota += f" [read {_when(pool.sampled_at)}]"
        lines.append(f"{header} - {caps}" if caps else header)
        lines.append(f"  {quota} (shared by all {vendor.vendor.value} models)")
        if vendor.default_problem:
            lines.append(f"  note: {vendor.default_problem}")
        for model in vendor.models:
            marks = [
                m for m, on in (("default", model.is_default), ("cautious", model.cautious)) if on
            ]
            vision = next((c for c in model.capability_items if c.name == "vision"), None)
            efforts = "/".join(model.efforts) or "no efforts listed"
            usable = (
                "usable now"
                if model.usable_now == "yes"
                else (
                    f"NOT usable: {model.usable_reason}"
                    if model.usable_now == "no"
                    else "usable: unknown"
                )
            )
            parts = [
                model.key,
                f"efforts {efforts}",
                f"vision {vision.value}" if vision is not None else "vision unknown",
                usable,
            ]
            lines.append("  " + " | ".join(parts) + (f" [{', '.join(marks)}]" if marks else ""))
        if vendor.list_error:
            lines.append(f"  ({vendor.list_error})")
    return "\n".join(lines)


def _text(result: BaseModel) -> dict[str, Any]:
    body = result.model_dump_json(exclude_none=True, indent=1)
    return {"content": [{"type": "text", "text": body}]}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _write_line(out: ByteSink, payload: dict[str, Any]) -> None:
    out.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    out.flush()


def serve_personal_stdio(
    harness: Vendor,
    *,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    lines: Iterable[bytes] | None = None,
) -> None:
    """Run the personal MCP proxy until EOF, logging only to stderr.

    ``lines`` replaces stdin as the input; the fast entry uses it to hand over the request that
    ended its handshake and everything after it, in order.
    """
    logging.basicConfig(
        stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    server = PersonalMcpServer(harness, config_dir=config_dir, state_dir=state_dir)
    server.serve_streams(sys.stdin.buffer if lines is None else lines, sys.stdout.buffer)
