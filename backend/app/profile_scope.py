"""Profile-aware controls shared by Tool Registry and the runtime."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


PROFILE_SCOPE_MODES = frozenset({"token_scoped", "bind_parameter", "not_applicable"})
PROFILE_PARAMETER_NAMES = frozenset({"profileid", "userprofileid"})


def _compact(value: object) -> str:
    return re.sub(r"[^\w]+", "", str(value or "").casefold(), flags=re.UNICODE)


def _profile_parameter(parameters: dict[str, Any] | None) -> str | None:
    properties = (parameters or {}).get("properties") if isinstance(parameters, dict) else None
    if not isinstance(properties, dict):
        return None
    for name in properties:
        if _compact(name) in PROFILE_PARAMETER_NAMES:
            return str(name)
    return None


def infer_profile_scope(parameters: dict[str, Any] | None, http_path: str = "") -> dict[str, str]:
    """Infer a safe OpenAPI default without an LLM."""

    if str(http_path).casefold().startswith("/api/internal/"):
        return {"mode": "not_applicable"}
    parameter = _profile_parameter(parameters)
    if parameter:
        return {"mode": "bind_parameter", "parameter": parameter}
    return {"mode": "token_scoped"}


def normalize_profile_scope(value: object, *, parameters: dict[str, Any] | None, http_path: str = "") -> dict[str, str]:
    """Keep persisted scope metadata valid, falling back to deterministic inference."""

    inferred = infer_profile_scope(parameters, http_path)
    if not isinstance(value, dict):
        return inferred
    mode = str(value.get("mode") or "").strip()
    if mode not in PROFILE_SCOPE_MODES:
        return inferred
    if mode != "bind_parameter":
        return {"mode": mode}
    parameter = str(value.get("parameter") or _profile_parameter(parameters) or "").strip()
    return {"mode": mode, "parameter": parameter} if parameter else inferred


def profile_scope_for_definition(definition: dict[str, Any]) -> dict[str, str]:
    return normalize_profile_scope(
        definition.get("profileScope", definition.get("profile_scope")),
        parameters=definition.get("parameters") if isinstance(definition.get("parameters"), dict) else {},
        http_path=str(definition.get("httpPath", definition.get("http_path", ""))),
    )


@dataclass(frozen=True)
class ProfileReference:
    profile_id: str
    name: str
    kind: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProfileContext:
    active_profile_id: str
    active_profile_name: str
    is_global_view: bool
    profiles: tuple[ProfileReference, ...]
    confirmed_target_id: str | None = None


def profile_context_from_payload(value: object, *, trusted_profile_id: str | None = None) -> ProfileContext | None:
    if not isinstance(value, dict):
        return None
    client_profile_id = str(value.get("activeProfileId") or "").strip()
    active_profile_id = client_profile_id
    if trusted_profile_id is not None:
        active_profile_id = str(trusted_profile_id).strip()
    is_global_view = active_profile_id == "0" if trusted_profile_id is not None else bool(value.get("isGlobalView")) or active_profile_id == "0"
    active_profile_name = str(value.get("activeProfileName") or "").strip()[:256]
    profiles: list[ProfileReference] = []
    for item in value.get("profiles", [])[:50] if isinstance(value.get("profiles"), list) else []:
        if isinstance(item, dict):
            # The Customer portal's wire model uses profileId/profileName;
            # accept the compact id/name form as well for older clients.
            profile_id = str(item.get("id") or item.get("profileId") or "").strip()
            name = str(item.get("name") or item.get("profileName") or "").strip()[:256]
            if profile_id and name:
                kind = str(item.get("profileKind") or "")
                aliases = tuple(str(alias).strip()[:256] for alias in item.get("nameAliases", [])[:4] if isinstance(alias, str) and alias.strip()) if isinstance(item.get("nameAliases"), list) else ()
                profiles.append(ProfileReference(profile_id, name, kind if kind in {"individual", "establishment", "global"} else "", aliases))
    if active_profile_id and active_profile_name and (trusted_profile_id is None or client_profile_id == active_profile_id) and all(item.profile_id != active_profile_id for item in profiles):
        profiles.append(ProfileReference(active_profile_id, active_profile_name))
    active_profile_name = next((item.name for item in profiles if item.profile_id == active_profile_id), active_profile_name)
    if not active_profile_id and not is_global_view:
        return None
    confirmed = str(value.get("confirmedTargetProfileId") or "").strip()
    # This is an intent confirmation, never an authorization override. It may
    # only refer to the Profile already selected by the authenticated token.
    confirmed = confirmed if trusted_profile_id is not None and confirmed == active_profile_id else None
    return ProfileContext(active_profile_id, active_profile_name, is_global_view, tuple(profiles), confirmed)


def _profile_aliases(name: str) -> set[str]:
    compact = _compact(name)
    aliases = {compact} if compact else set()
    simplified = re.sub(r"(?:profile|umc)$", "", compact)
    if len(simplified) >= 4:
        aliases.add(simplified)
    return aliases


def _contains_profile_name(text: str, name: str) -> bool:
    """Match a profile name as whole words, never as a substring.

    A compact substring match makes short profile names unsafe: for example,
    the profile name ``Test`` incorrectly matches the word ``latest``. Keep
    matching punctuation-insensitive, but require the full sequence of words.
    """

    name_words = re.findall(r"[\w]+", name.casefold(), flags=re.UNICODE)
    text_words = re.findall(r"[\w]+", text.casefold(), flags=re.UNICODE)
    if not name_words or len(name_words) > len(text_words):
        return False
    width = len(name_words)
    return any(text_words[index:index + width] == name_words for index in range(len(text_words) - width + 1))


def requested_profile_candidates(text: str, context: ProfileContext | None) -> tuple[ProfileReference, ...]:
    """Match authorized names without silently discarding ambiguous targets."""

    if not context or not text.strip():
        return ()
    words = re.findall(r"[\w]+", text.casefold(), flags=re.UNICODE)
    profile_word_indexes = [index for index, word in enumerate(words) if word == "profile"]
    matches: dict[str, ProfileReference] = {}
    for profile in context.profiles:
        # Global View describes the session; it is not a business-record owner.
        if profile.profile_id == "0" or profile.kind == "global":
            continue
        names = (profile.name, *profile.aliases)
        aliases = set().union(*(_profile_aliases(name) for name in names))
        exact_match = any(_contains_profile_name(text, name) for name in names)
        contextual_match = False
        for index in profile_word_indexes:
            if index == 0:
                continue
            typed = _compact(words[index - 1])
            if len(typed) >= 4 and any(alias.startswith(typed) for alias in aliases):
                contextual_match = True
                break
        if exact_match or contextual_match:
            matches[profile.profile_id] = profile
    return tuple(matches.values())


def requested_profile(text: str, context: ProfileContext | None) -> ProfileReference | None:
    """Resolve one named target; never choose arbitrarily between namesakes."""

    matches = requested_profile_candidates(text, context)
    if context and context.confirmed_target_id == context.active_profile_id:
        confirmed = next((item for item in matches if item.profile_id == context.active_profile_id), None)
        if confirmed:
            return confirmed
    if len(matches) > 1 and context and not context.is_global_view:
        # A question may mention both the current identity and the requested
        # destination. The current identity is context, not another destination.
        current = next((item for item in matches if item.profile_id == context.active_profile_id), None)
        def matched_names(item: ProfileReference) -> set[tuple[str, ...]]:
            return {tuple(re.findall(r"[\w]+", name.casefold())) for name in (item.name, *item.aliases) if _contains_profile_name(text, name)}
        # Two identities sharing the same mentioned name are still ambiguous,
        # including when one of them happens to be currently selected.
        shared_name = current and any(
            matched_names(current) & matched_names(item)
            for item in matches if item.profile_id != current.profile_id
        )
        if not shared_name:
            matches = tuple(item for item in matches if item.profile_id != context.active_profile_id)
    return matches[0] if len(matches) == 1 else None


def requires_profile_switch(definition: dict[str, Any], context: ProfileContext | None, user_text: str) -> ProfileReference | None:
    if profile_scope_for_definition(definition).get("mode") == "not_applicable":
        return None
    target = requested_profile(user_text, context)
    if target and context and (context.is_global_view or target.profile_id != context.active_profile_id):
        return target
    return None


def bind_active_profile(definition: dict[str, Any], arguments: dict[str, Any], context: ProfileContext | None) -> tuple[dict[str, Any] | None, str | None]:
    """Apply the portal's active profile at the gateway trust boundary."""

    scope = profile_scope_for_definition(definition)
    if scope.get("mode") != "bind_parameter":
        return dict(arguments), None
    if not context or context.is_global_view or not context.active_profile_id:
        return None, "profile_selection_required"
    bound = dict(arguments)
    parameter = str(scope["parameter"])
    properties = definition.get("parameters", {}).get("properties", {}) if isinstance(definition.get("parameters"), dict) else {}
    specification = properties.get(parameter) if isinstance(properties, dict) else None
    if isinstance(specification, dict) and specification.get("type") == "integer" and context.active_profile_id.isdigit():
        bound[parameter] = int(context.active_profile_id)
    else:
        bound[parameter] = context.active_profile_id
    return bound, None
