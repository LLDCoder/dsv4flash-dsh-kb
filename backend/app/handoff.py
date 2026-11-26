"""Handoff API: UMC Publishing Assistant (agent0) -> NMA Portal Assistant.

Contract: ``POST /api/v1/handoff/messages`` (agent0 base URL ``https://<host>/api``).

Authentication is two-layered:

* ``Authorization: Bearer <service key>`` authenticates the calling agent.
  Keys come from ``HANDOFF_SERVICE_KEYS`` (comma separated, so a new key can be
  added while the old one stays valid during rotation). A missing or wrong key
  is the only case answered with HTTP 401.
* ``X-Customer-Authorization: Bearer <customer NMA token>`` identifies the
  customer and the selected Profile. It is checked locally (JWT ``exp``) and
  forwarded unchanged to UMC tools. A missing, malformed or expired token, or
  an upstream 401 during the turn, is answered with HTTP 200
  ``status=needs_sign_in``.

The caller's ``conversation_id`` is mapped to an internal DSH conversation per
customer, so the same external id never exposes another customer's context.
Mappings and their conversation content are deleted after
``HANDOFF_RETENTION_DAYS`` (default 90) without activity.

``stream=false`` (default) returns one JSON body. ``stream=true`` returns
``text/event-stream`` with ``delta`` events and a final ``done`` event whose
data is exactly the non-streaming JSON body; failures send ``error``.

This module is self-contained: it reuses DSHService.submit_message and the
event broker, and does not change existing chat behaviour.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import DateTime, Index, Integer, String, UniqueConstraint, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, Conversation, MessageFeedback, MessageIdempotency, SessionEvent, SessionLocal, engine, utcnow
from .handoff_context import current_handoff, HandoffTurn
from .principal import Principal, _token_reference


logger = logging.getLogger("uvicorn.error")

SUPPORTED_LANGUAGES = frozenset({"en", "ar"})
SUPPORTED_CHANNELS = frozenset({"nma_customer_portal"})
SUPPORTED_SOURCE_AGENTS = frozenset({"umc_publishing_assistant"})
MAX_MESSAGE_CHARS = 4000
MAX_CONVERSATION_ID_CHARS = 128
MAX_REQUEST_BYTES = 32_768
_active_conversations: set[str] = set()

# Reply language requested by the caller for the current turn. It is set only
# around submit_message; the turn task copies the context when it is created,
# so DSHService reads it without any change to the stored conversation.
_REQUESTED_LANGUAGE: ContextVar[str | None] = ContextVar("handoff_requested_language", default=None)


def requested_response_language() -> str | None:
    """The handoff ``language`` for this turn, or None outside the Handoff API."""
    value = _REQUESTED_LANGUAGE.get()
    return value if value in SUPPORTED_LANGUAGES else None


class HandoffSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HANDOFF_", env_file=".env", case_sensitive=False, extra="ignore")

    service_keys: str = ""
    retention_days: int = Field(default=90, ge=1)
    cleanup_interval_seconds: int = Field(default=3600, ge=60)
    # Longest time one turn may run before the call fails with 504.
    response_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    max_answer_chars: int = Field(default=12_000, ge=1, le=12_000)
    max_references: int = Field(default=10, ge=0, le=10)

    @property
    def service_key_list(self) -> list[str]:
        return [key.strip() for key in self.service_keys.split(",") if key.strip()]


@lru_cache(maxsize=1)
def get_handoff_settings() -> HandoffSettings:
    return HandoffSettings()


class HandoffConversation(Base):
    """Maps the caller's conversation id to an internal DSH conversation."""

    __tablename__ = "handoff_conversation"
    __table_args__ = (
        UniqueConstraint("source_agent", "external_conversation_id", "user_id", "profile_id",
                         name="uq_handoff_external_profile"),
        Index("ix_handoff_last_activity", "last_activity_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_agent: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(64))
    external_conversation_id: Mapped[str] = mapped_column(String(MAX_CONVERSATION_ID_CHARS))
    tenant_id: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    profile_id: Mapped[str] = mapped_column(String(128))
    conversation_id: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# --------------------------------------------------------------------------
# Errors and responses
# --------------------------------------------------------------------------

class HandoffError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_body(code: str, message: str, request_id: str | None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}, "request_id": request_id}


def error_response(exc: HandoffError, request_id: str | None) -> JSONResponse:
    return JSONResponse(error_body(exc.code, exc.message, request_id), status_code=exc.status)


_LINK = re.compile(r"\[([^\]\n]{1,200})\]\(([^)\s]{1,2000})\)")


def extract_references(answer: str, limit: int) -> list[dict[str, str]]:
    """Portal links used in the answer; only ``/`` paths and ``https://`` URLs."""
    references: list[dict[str, str]] = []
    seen: set[str] = set()
    if limit == 0:
        return references
    for label, url in _LINK.findall(answer):
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if "\\" in url or not (
            (url.startswith("/") and not url.startswith("//") and not parsed.netloc)
            or (parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None)
        ):
            continue
        if url in seen:
            continue
        seen.add(url)
        references.append({"label": label.strip(), "url": url})
        if len(references) >= limit:
            break
    return references


def answered_body(external_id: str, answer: str, settings: HandoffSettings, status: str = "answered") -> dict[str, Any]:
    answer = answer[: settings.max_answer_chars]
    return {
        "status": status,
        "conversation_id": external_id,
        "answer": answer,
        "references": extract_references(answer, settings.max_references),
    }


def needs_sign_in_body(external_id: str | None) -> dict[str, Any]:
    return {"status": "needs_sign_in", "conversation_id": external_id, "answer": None, "references": []}


# --------------------------------------------------------------------------
# Request parsing and authentication
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class HandoffRequest:
    request_id: str
    conversation_id: str | None
    message: str
    language: str
    channel: str
    source_agent: str
    stream: bool
    customer_token: str | None


def _bearer(value: str | None) -> str | None:
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def verify_service_key(authorization: str | None, settings: HandoffSettings) -> None:
    supplied = _bearer(authorization)
    keys = settings.service_key_list
    if not keys:
        raise HandoffError(503, "handoff_unavailable", "Handoff is not configured")
    if not supplied or not any(hmac.compare_digest(supplied.encode(), key.encode()) for key in keys):
        raise HandoffError(401, "invalid_service_key", "missing or invalid service key")


def parse_request(headers: Any, raw_body: bytes) -> HandoffRequest:
    request_id = (headers.get("x-request-id") or "").strip()
    try:
        request_id = str(UUID(request_id))
    except ValueError:
        raise HandoffError(400, "invalid_request_id", "X-Request-Id must be a UUID") from None
    try:
        body = json.loads(raw_body or b"")
    except (ValueError, UnicodeDecodeError):
        raise HandoffError(400, "invalid_json", "request body must be JSON") from None
    if not isinstance(body, dict):
        raise HandoffError(400, "invalid_json", "request body must be a JSON object")

    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        raise HandoffError(400, "invalid_message", "message is required")
    if len(message) > MAX_MESSAGE_CHARS:
        raise HandoffError(400, "invalid_message", f"message must be at most {MAX_MESSAGE_CHARS} characters")

    conversation_id = body.get("conversation_id")
    if conversation_id is not None:
        if (not isinstance(conversation_id, str) or not conversation_id.strip()
                or len(conversation_id) > MAX_CONVERSATION_ID_CHARS or not conversation_id.isprintable()):
            raise HandoffError(400, "invalid_conversation_id", "conversation_id must be a non-empty string or null")
        conversation_id = conversation_id.strip()

    language = body.get("language")
    if not isinstance(language, str) or language not in SUPPORTED_LANGUAGES:
        raise HandoffError(400, "invalid_language", "language must be 'en' or 'ar'")
    channel = body.get("channel")
    if not isinstance(channel, str) or channel not in SUPPORTED_CHANNELS:
        raise HandoffError(400, "invalid_channel", "unsupported channel")
    source_agent = body.get("source_agent")
    if not isinstance(source_agent, str) or source_agent not in SUPPORTED_SOURCE_AGENTS:
        raise HandoffError(400, "invalid_source_agent", "unsupported source_agent")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise HandoffError(400, "invalid_stream", "stream must be a boolean")

    return HandoffRequest(
        request_id=request_id,
        conversation_id=conversation_id,
        message=message.strip(),
        language=language,
        channel=channel,
        source_agent=source_agent,
        stream=stream,
        customer_token=_bearer(headers.get("x-customer-authorization")),
    )


async def read_body(request: Request) -> bytes:
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_REQUEST_BYTES:
            raise HandoffError(400, "invalid_json", "request body is too large")
        body.extend(part)
    return bytes(body)


def _jwt_claims(token: str) -> dict[str, Any] | None:
    try:
        _, part, signature = token.split(".")
        if not signature:
            return None
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return claims if isinstance(claims, dict) else None


def _identifier(value: Any) -> str | None:
    identifier = str(value).strip() if type(value) in (str, int) else ""
    return identifier if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier) else None


def _profiles(identity: dict[str, Any]) -> list[dict[str, str]]:
    profiles = [{"profileId": "0", "profileName": "Global View", "profileKind": "global"}]
    names = {}
    establishments = identity.get("userEstablishments")
    for item in establishments if isinstance(establishments, list) else []:
        if isinstance(item, dict) and (key := _identifier(item.get("userProfileId"))) not in (None, "0"):
            name = item.get("nameEn") or item.get("nameAr") or ""
            names[key] = str(name)[:256]
    individual_name = " ".join(str(identity.get(k) or "") for k in ("firstName", "lastName")).strip()
    profile_list = identity.get("listUserProfile")
    for item in profile_list if isinstance(profile_list, list) else []:
        if isinstance(item, dict) and (key := _identifier(item.get("id"))) not in (None, "0") and key not in names:
            profiles.append({"profileId": key, "profileName": individual_name[:256] or "Individual Profile",
                             "profileKind": "individual"})
    profiles.extend({"profileId": key, "profileName": name or "Establishment Profile",
                     "profileKind": "establishment"} for key, name in names.items())
    return profiles


async def verify_customer(service: Any, request: HandoffRequest) -> tuple[Principal, dict[str, Any]] | None:
    token = request.customer_token
    claims = _jwt_claims(token) if token else None
    if not claims:
        return None
    try:
        expiry = float(claims["exp"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(expiry) or expiry <= time.time():
        return None
    settings = service.settings
    try:
        async with httpx.AsyncClient(timeout=settings.umc_login_timeout_seconds, follow_redirects=False) as client:
            response = await client.post(
                f"{settings.umc_document_service_base_url.rstrip('/')}/api/User/GetUserInfo",
                headers={"Authorization": f"Bearer {token}", "X-Request-Id": request.request_id},
                json={},
            )
        if response.status_code in {401, 403}:
            return None
        response.raise_for_status()
        payload = response.json()
    except httpx.TimeoutException:
        raise HandoffError(504, "identity_timeout", "Customer Portal identity verification timed out") from None
    except (httpx.HTTPError, ValueError):
        raise HandoffError(502, "identity_unavailable", "Customer Portal identity could not be verified") from None
    if not isinstance(payload, dict):
        raise HandoffError(502, "identity_unavailable", "Customer Portal returned no identity")
    if str(payload.get("statusCode")) in {"401", "403"}:
        return None
    identity = payload.get("data")
    if (payload.get("isSuccess") is not True and payload.get("success") is not True) or not isinstance(identity, dict):
        raise HandoffError(502, "identity_unavailable", "Customer Portal returned no verified identity")
    user_id = _identifier(identity.get("id") or identity.get("userId"))
    claimed_user = _identifier(claims.get("umc_user_id") or claims.get("user_id") or claims.get("UserID") or claims.get("sub"))
    profile_id = _identifier(claims.get("UserProFileId"))
    if not user_id or user_id != claimed_user or profile_id is None:
        return None
    profiles = _profiles(identity)
    selected = next((p for p in profiles if p["profileId"] == profile_id), None)
    if not selected:
        return None
    scope = hashlib.sha256(json.dumps([user_id, profile_id]).encode()).hexdigest()
    principal = Principal(user_id=user_id, tenant_id=f"umc:handoff:{scope}", request_id=request.request_id,
                          token_ref=_token_reference(f"Bearer {token}"), umc_token=token, profile_id=profile_id)
    return principal, {"activeProfileId": profile_id, "activeProfileName": selected["profileName"],
                       "isGlobalView": profile_id == "0", "profiles": profiles}


# --------------------------------------------------------------------------
# Conversation mapping and retention
# --------------------------------------------------------------------------

async def resolve_conversation(service: Any, principal: Principal, request: HandoffRequest) -> tuple[str, str]:
    """Return (external_id, internal_conversation_id), creating the mapping when needed."""
    external_id = request.conversation_id or str(uuid5(NAMESPACE_URL, principal.tenant_id + "/" + request.request_id))
    async with SessionLocal() as db:
        query = select(HandoffConversation).where(
            HandoffConversation.source_agent == request.source_agent,
            HandoffConversation.external_conversation_id == external_id,
            HandoffConversation.user_id == principal.user_id,
            HandoffConversation.profile_id == principal.profile_id,
        )
        mapping = (await db.execute(query)).scalar_one_or_none()
        if mapping is not None:
            mapping.last_activity_at = utcnow()
            if mapping.tenant_id != principal.tenant_id:
                raise HandoffError(500, "conversation_unavailable", "conversation could not be opened")
            await db.commit()
            return external_id, mapping.conversation_id

        conversation = await service.create_conversation(db, principal, "handoff", "default", "default", commit=False)
        conversation_id = conversation.conversation_id
        db.add(HandoffConversation(
            source_agent=request.source_agent,
            channel=request.channel,
            external_conversation_id=external_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            profile_id=principal.profile_id,
            conversation_id=conversation_id,
            last_activity_at=utcnow(),
        ))
        try:
            await db.commit()
        except IntegrityError:
            # A concurrent first call created the mapping; use that one.
            await db.rollback()
            mapping = (await db.execute(query)).scalar_one()
            return external_id, mapping.conversation_id
        return external_id, conversation_id


async def purge_expired(retention_days: int, *, now: datetime | None = None) -> int:
    """Delete expired mappings with their conversation, events and idempotency rows."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=max(1, int(retention_days)))
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(HandoffConversation.id, HandoffConversation.conversation_id)
            .where(HandoffConversation.last_activity_at < cutoff)
            .with_for_update(skip_locked=True)
            .limit(500)
        )).all()
        if not rows:
            return 0
        ids = [row.id for row in rows]
        conversation_ids = [row.conversation_id for row in rows]
        await db.execute(delete(SessionEvent).where(SessionEvent.conversation_id.in_(conversation_ids)))
        await db.execute(delete(MessageIdempotency).where(MessageIdempotency.conversation_id.in_(conversation_ids)))
        await db.execute(delete(MessageFeedback).where(MessageFeedback.conversation_id.in_(conversation_ids)))
        await db.execute(delete(Conversation).where(Conversation.conversation_id.in_(conversation_ids)))
        await db.execute(delete(HandoffConversation).where(HandoffConversation.id.in_(ids)))
        await db.commit()
        return len(rows)


async def ensure_table() -> None:
    """Create only the handoff mapping table; no other table is touched."""
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: HandoffConversation.__table__.create(sync, checkfirst=True))


# --------------------------------------------------------------------------
# Turn execution
# --------------------------------------------------------------------------

@dataclass
class TurnOutcome:
    content: str | None = None
    needs_sign_in: bool = False
    error: str | None = None
    cancelled: bool = False
    timed_out: bool = False
    out_of_scope: bool = False


async def run_turn(service: Any, principal: Principal, conversation_id: str, request: HandoffRequest,
                   settings: HandoffSettings, profile_context: dict[str, Any]) -> AsyncIterator[tuple[str, Any]]:
    """Submit one turn and yield ``("delta", text)`` items, then ``("outcome", TurnOutcome)``."""
    queue = service.broker.subscribe(conversation_id)
    outcome = TurnOutcome()
    handoff_turn = HandoffTurn()
    accepted_turn = False
    ended = False
    if conversation_id in _active_conversations:
        service.broker.unsubscribe(conversation_id, queue)
        raise HandoffError(429, "conversation_busy", "a previous message in this conversation is still being answered")
    _active_conversations.add(conversation_id)
    try:
        language_token = _REQUESTED_LANGUAGE.set(request.language)
        handoff_token = current_handoff.set(handoff_turn)
        deadline = time.monotonic() + settings.response_timeout_seconds
        try:
            # The worker task inherits this request's language and auth outcome state.
            accepted = await asyncio.wait_for(
                service.submit_message(principal, conversation_id, request.message, request.request_id,
                                       profile_context=profile_context),
                timeout=settings.response_timeout_seconds,
            )
        except asyncio.TimeoutError:
            yield "outcome", TurnOutcome(timed_out=True)
            return
        except LookupError:
            raise HandoffError(500, "conversation_unavailable", "conversation could not be opened") from None
        finally:
            _REQUESTED_LANGUAGE.reset(language_token)
            current_handoff.reset(handoff_token)
        if accepted.get("duplicate"):
            raise HandoffError(409, "duplicate_request", "this X-Request-Id was already processed")
        if accepted.get("busy"):
            raise HandoffError(429, "conversation_busy", "a previous message in this conversation is still being answered")
        accepted_turn = accepted.get("accepted") is True
        user_seq = int(accepted.get("seq") or 0)

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcome.timed_out = True
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                outcome.timed_out = True
                break
            if int(event.get("seq") or 0) <= user_seq:
                continue
            event_type = event.get("eventType")
            data = event.get("data") or {}
            if data.get("requestId") and data["requestId"] != request.request_id:
                continue
            if event_type == "assistant.chunk":
                text = str(data.get("content") or "")
                if text and not (handoff_turn.needs_sign_in or outcome.needs_sign_in or handoff_turn.out_of_scope):
                    yield "delta", text
            elif event_type == "tool.result":
                if data.get("code") == "permission_denied" and data.get("status") == 401:
                    outcome.needs_sign_in = True
            elif event_type == "assistant.message":
                outcome.content = str(data.get("content") or "")
            elif event_type == "runtime.error":
                outcome.error = str(data.get("error") or "runtime error")[:300]
                ended = True
                break
            elif event_type == "turn.cancelled":
                outcome.cancelled = True
                ended = True
                break
            elif event_type == "turn.completed":
                ended = True
                break

        outcome.needs_sign_in |= handoff_turn.needs_sign_in
        outcome.out_of_scope = handoff_turn.out_of_scope
        if outcome.content is None and ended and outcome.error is None:
            # Live events can be dropped for a full queue; the persisted answer is authoritative.
            outcome.content = await _persisted_answer(service, conversation_id, user_seq, request.request_id)
        if outcome.timed_out and accepted_turn:
            with suppress(Exception):
                await asyncio.wait_for(service.cancel(principal, conversation_id), timeout=3)
            ended = True
        yield "outcome", outcome
    finally:
        service.broker.unsubscribe(conversation_id, queue)
        try:
            if accepted_turn and not ended:
                with suppress(Exception):
                    await asyncio.wait_for(service.cancel(principal, conversation_id), timeout=3)
        finally:
            _active_conversations.discard(conversation_id)


async def _persisted_answer(service: Any, conversation_id: str, after_seq: int, request_id: str) -> str | None:
    async with SessionLocal() as db:
        conversation = (await db.execute(select(Conversation).where(Conversation.conversation_id == conversation_id))).scalar_one_or_none()
        if conversation is None:
            return None
        events = await service.list_events(db, conversation, after_seq=after_seq, event_type="assistant.message")
    for event in reversed(events):
        if event.event_json.get("requestId") == request_id:
            return str(event.event_json.get("content") or "")
    return None


def outcome_result(outcome: TurnOutcome, external_id: str, settings: HandoffSettings, language: str) -> tuple[int, dict[str, Any]]:
    """Map a finished turn to (HTTP status, body)."""
    if outcome.needs_sign_in:
        return 200, needs_sign_in_body(external_id)
    if outcome.timed_out:
        return 504, {"error": {"code": "answer_timeout", "message": "the answer was not ready in time"}}
    if outcome.error is not None:
        return 502, {"error": {"code": "answer_failed", "message": "the assistant could not complete the answer"}}
    if outcome.cancelled:
        return 503, {"error": {"code": "answer_cancelled", "message": "the answer was cancelled"}}
    if outcome.out_of_scope:
        answer = ("لا يمكن تنفيذ هذا الإجراء عبر المساعد. استخدم الخدمة الرسمية في البوابة."
                  if language == "ar" else
                  "This assistant cannot carry out that action. Please use the official service in the Customer Portal.")
        return 200, answered_body(external_id, answer, settings, status="out_of_scope")
    if not outcome.content:
        return 502, {"error": {"code": "empty_answer", "message": "the assistant returned no answer"}}
    return 200, answered_body(external_id, outcome.content, settings)


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# --------------------------------------------------------------------------
# Router and lifespan
# --------------------------------------------------------------------------

def make_handoff_router(service: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/handoff", tags=["Handoff"])

    @router.post(
        "/messages",
        summary="Answer one customer turn handed off by the UMC Publishing Assistant",
        description=(
            "Headers: Authorization (service key, 401 when invalid), X-Customer-Authorization "
            "(customer NMA token), X-Request-Id (UUID), Content-Type application/json. "
            "Body: conversation_id (string or null), message (1-4000 chars), language (en|ar), "
            "channel (nma_customer_portal), source_agent (umc_publishing_assistant), "
            "stream (bool, default false). Non-streaming 200 body: status "
            "(answered|needs_sign_in|out_of_scope), conversation_id, answer, references. stream=true returns "
            "text/event-stream: delta {text}, then done {same JSON as non-streaming} or "
            "error {code, message, http_status, request_id} over HTTP 200 after the stream has begun. "
            "Errors: 400 invalid request, 401 service key, 409 duplicate X-Request-Id, "
            "429 conversation busy, 5xx service failure (502 answer_failed, 504 answer_timeout)."
        ),
    )
    async def handoff_message(request: Request):
        settings = get_handoff_settings()
        started = time.perf_counter()
        request_id = request.headers.get("x-request-id")
        try:
            verify_service_key(request.headers.get("authorization"), settings)
            handoff = parse_request(request.headers, await read_body(request))
            verified_customer = await verify_customer(service, handoff)
        except HandoffError as exc:
            _log(request_id, None, exc.code, exc.status, started)
            return error_response(exc, request_id)

        if verified_customer is None:
            body = needs_sign_in_body(handoff.conversation_id)
            _log(handoff.request_id, handoff.conversation_id, "needs_sign_in", 200, started)
            if handoff.stream:
                return _stream_response([_sse("done", body)], handoff.conversation_id)
            return JSONResponse(body)
        principal, profile_context = verified_customer

        try:
            external_id, conversation_id = await resolve_conversation(service, principal, handoff)
        except Exception as exc:
            logger.warning("handoff conversation mapping failed request_id=%s error=%s", handoff.request_id, type(exc).__name__)
            _log(handoff.request_id, handoff.conversation_id, "internal_error", 500, started)
            return error_response(HandoffError(500, "internal_error", "the service failed"), handoff.request_id)

        if handoff.stream:
            chunks = _stream_turn(service, principal, conversation_id, external_id, handoff, settings, started, profile_context)
            return _stream_response(chunks, external_id)

        try:
            outcome = TurnOutcome()
            async for kind, value in run_turn(service, principal, conversation_id, handoff, settings, profile_context):
                if kind == "outcome":
                    outcome = value
        except HandoffError as exc:
            _log(handoff.request_id, external_id, exc.code, exc.status, started)
            return error_response(exc, handoff.request_id)
        except Exception as exc:
            logger.warning("handoff turn failed request_id=%s error=%s", handoff.request_id, type(exc).__name__)
            _log(handoff.request_id, external_id, "internal_error", 500, started)
            return error_response(HandoffError(500, "internal_error", "the service failed"), handoff.request_id)
        status, body = outcome_result(outcome, external_id, settings, handoff.language)
        if status != 200:
            body["request_id"] = handoff.request_id
        _log(handoff.request_id, external_id, body.get("status") or body["error"]["code"], status, started)
        return JSONResponse(body, status_code=status)

    return router


async def _stream_turn(service: Any, principal: Principal, conversation_id: str, external_id: str,
                       handoff: HandoffRequest, settings: HandoffSettings, started: float,
                       profile_context: dict[str, Any]) -> AsyncIterator[str]:
    sent = 0
    try:
        async for kind, value in run_turn(service, principal, conversation_id, handoff, settings, profile_context):
            if kind == "delta":
                # Never stream past the answer limit of the final body.
                room = settings.max_answer_chars - sent
                if room > 0:
                    text = value[:room]
                    sent += len(text)
                    yield _sse("delta", {"text": text})
                continue
            status, body = outcome_result(value, external_id, settings, handoff.language)
            if status == 200:
                _log(handoff.request_id, external_id, body["status"], 200, started)
                yield _sse("done", body)
            else:
                _log(handoff.request_id, external_id, body["error"]["code"], status, started)
                yield _sse("error", {**body["error"], "http_status": status, "request_id": handoff.request_id})
    except HandoffError as exc:
        _log(handoff.request_id, external_id, exc.code, exc.status, started)
        yield _sse("error", {"code": exc.code, "message": exc.message, "http_status": exc.status, "request_id": handoff.request_id})
    except Exception as exc:
        logger.warning("handoff stream failed request_id=%s error=%s", handoff.request_id, type(exc).__name__)
        _log(handoff.request_id, external_id, "internal_error", 500, started)
        yield _sse("error", {"code": "internal_error", "message": "the service failed", "http_status": 500, "request_id": handoff.request_id})


def _stream_response(chunks: Any, external_id: str | None) -> StreamingResponse:
    async def iterate() -> AsyncIterator[str]:
        if isinstance(chunks, list):
            for chunk in chunks:
                yield chunk
        else:
            async for chunk in chunks:
                yield chunk

    headers = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
    if external_id:
        if external_id.isascii():
            headers["X-Conversation-Id"] = external_id
    return StreamingResponse(iterate(), media_type="text/event-stream", headers=headers)


def _log(request_id: str | None, conversation_id: str | None, outcome: str, status: int, started: float) -> None:
    # Never log the service key or the customer token.
    logger.info(
        "handoff request_id=%s conversation_id=%s status=%s outcome=%s latency_ms=%d",
        repr((request_id or "")[:128]), repr((conversation_id or "")[:128]), status, outcome,
        int((time.perf_counter() - started) * 1000),
    )


@asynccontextmanager
async def handoff_lifespan():
    """Create the mapping table and run the retention sweeper."""
    settings = get_handoff_settings()
    if not settings.service_key_list:
        yield
        return
    await ensure_table()
    stop = asyncio.Event()

    async def sweeper() -> None:
        while not stop.is_set():
            try:
                while await purge_expired(settings.retention_days) >= 500:
                    pass
            except Exception as exc:
                logger.warning("handoff retention sweep failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(60, int(settings.cleanup_interval_seconds)))
            except asyncio.TimeoutError:
                continue

    task = asyncio.create_task(sweeper())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
