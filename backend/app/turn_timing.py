"""Per-turn stage timing for the Customer chatbot.

Each turn records where its time went:

* ``routeLlmMs``      model call that chooses the Skill (absent when routing was deterministic)
* ``tools``           every ToolGateway call: name, duration, ok/code
* ``answerLlm``       each answer generation attempt: time to first token and total;
                      more than one attempt means the first draft failed validation and
                      the whole answer was generated again
* ``otherMs``         the rest: lock wait, database, deterministic projection, guards
* ``totalMs``         the whole turn

The result is written as one ``turn.timing`` audit record (category ``dsh``,
same ``request_id`` as the turn) and one log line. Measurement wraps four entry
points at class level, so no business code changes: DSHService._run_turn,
LLMAdapter.route_skill, LLMAdapter.stream and ToolGateway.invoke.

Disable with ``TURN_TIMING_ENABLED=false``.
"""

from __future__ import annotations

import functools
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from .db import AuditRecord, Conversation, SessionLocal


logger = logging.getLogger("uvicorn.error")

_CURRENT: ContextVar["TurnTiming | None"] = ContextVar("turn_timing", default=None)
_TOOL_DEPTH: ContextVar[int] = ContextVar("turn_timing_tool_depth", default=0)
_INSTALLED = False


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


@dataclass
class TurnTiming:
    started: float = field(default_factory=time.perf_counter)
    route_llm_ms: float | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    answer_llm: list[dict[str, Any]] = field(default_factory=list)

    def summary(self, total_seconds: float, outcome: str) -> dict[str, Any]:
        total = _ms(total_seconds)
        tool_ms = round(sum(item["ms"] for item in self.tools), 1)
        answer_ms = round(sum(item["totalMs"] for item in self.answer_llm), 1)
        measured = (self.route_llm_ms or 0) + tool_ms + answer_ms
        return {
            "outcome": outcome,
            "totalMs": total,
            "routeLlmMs": self.route_llm_ms,
            "toolCount": len(self.tools),
            "toolMs": tool_ms,
            "tools": self.tools,
            "answerLlmAttempts": len(self.answer_llm),
            "answerLlmMs": answer_ms,
            "answerLlm": self.answer_llm,
            "otherMs": round(max(0.0, total - measured), 1),
        }


def current() -> TurnTiming | None:
    return _CURRENT.get()


def _wrap_run_turn(original):
    @functools.wraps(original)
    async def run_turn(self, principal, conversation_id, *args, **kwargs):
        timing = TurnTiming()
        token = _CURRENT.set(timing)
        outcome = "completed"
        try:
            return await original(self, principal, conversation_id, *args, **kwargs)
        except BaseException as exc:
            outcome = "cancelled" if type(exc).__name__ == "CancelledError" else "error"
            raise
        finally:
            _CURRENT.reset(token)
            summary = timing.summary(time.perf_counter() - timing.started, outcome)
            logger.info(
                "turn_timing request_id=%s conversation_id=%s outcome=%s total_ms=%s route_llm_ms=%s "
                "tools=%d tool_ms=%s answer_attempts=%d answer_ms=%s other_ms=%s",
                principal.request_id, conversation_id, outcome, summary["totalMs"], summary["routeLlmMs"],
                summary["toolCount"], summary["toolMs"], summary["answerLlmAttempts"], summary["answerLlmMs"],
                summary["otherMs"],
            )
            try:
                await _persist(principal, conversation_id, summary)
            except Exception as exc:
                logger.warning("turn_timing persist failed request_id=%s error=%s", principal.request_id, type(exc).__name__)

    return run_turn


async def _persist(principal, conversation_id: str, summary: dict[str, Any]) -> None:
    async with SessionLocal() as db:
        conversation = (await db.execute(
            select(Conversation).where(Conversation.conversation_id == conversation_id)
        )).scalar_one_or_none()
        if conversation is None:
            return
        db.add(AuditRecord(
            tenant_id=conversation.tenant_id,
            user_id=conversation.user_id,
            conversation_id=conversation_id,
            dsh_session_id=conversation.dsh_session_id,
            request_id=str(principal.request_id or "")[:128] or None,
            runtime_id=conversation.runtime_id,
            category="dsh",
            record_type="turn.timing",
            payload=summary,
        ))
        await db.commit()


def _wrap_route_skill(original):
    @functools.wraps(original)
    async def route_skill(self, *args, **kwargs):
        timing = _CURRENT.get()
        started = time.perf_counter()
        try:
            return await original(self, *args, **kwargs)
        finally:
            if timing is not None:
                timing.route_llm_ms = round((timing.route_llm_ms or 0) + _ms(time.perf_counter() - started), 1)

    return route_skill


def _wrap_stream(original):
    @functools.wraps(original)
    async def stream(self, *args, **kwargs):
        timing = _CURRENT.get()
        started = time.perf_counter()
        first: float | None = None
        status = "complete"
        try:
            async for item in original(self, *args, **kwargs):
                if first is None:
                    first = time.perf_counter()
                yield item
        except BaseException:
            status = "error"
            raise
        finally:
            if timing is not None:
                timing.answer_llm.append({
                    "firstTokenMs": _ms(first - started) if first is not None else None,
                    "totalMs": _ms(time.perf_counter() - started),
                    "status": status,
                })

    return stream


def _wrap_invoke(original):
    @functools.wraps(original)
    async def invoke(self, principal, tool_name, *args, **kwargs):
        timing = _CURRENT.get()
        depth = _TOOL_DEPTH.get()
        if timing is None or depth:
            return await original(self, principal, tool_name, *args, **kwargs)
        token = _TOOL_DEPTH.set(depth + 1)
        started = time.perf_counter()
        result: Any = None
        try:
            result = await original(self, principal, tool_name, *args, **kwargs)
            return result
        finally:
            _TOOL_DEPTH.reset(token)
            entry: dict[str, Any] = {"tool": str(tool_name), "ms": _ms(time.perf_counter() - started)}
            if isinstance(result, dict):
                entry["ok"] = bool(result.get("ok"))
                if not result.get("ok") and result.get("code"):
                    entry["code"] = str(result.get("code"))[:64]
            else:
                entry["ok"] = False
                entry["code"] = "exception"
            timing.tools.append(entry)

    return invoke


def install_turn_timing() -> bool:
    """Wrap the four entry points once. Returns whether timing is active."""
    global _INSTALLED
    if os.environ.get("TURN_TIMING_ENABLED", "true").strip().lower() in {"0", "false", "no"}:
        return False
    if _INSTALLED:
        return True
    from .llm import LLMAdapter
    from .service import DSHService
    from .tool_gateway import ToolGateway

    DSHService._run_turn = _wrap_run_turn(DSHService._run_turn)
    LLMAdapter.route_skill = _wrap_route_skill(LLMAdapter.route_skill)
    LLMAdapter.stream = _wrap_stream(LLMAdapter.stream)
    ToolGateway.invoke = _wrap_invoke(ToolGateway.invoke)
    _INSTALLED = True
    return True
