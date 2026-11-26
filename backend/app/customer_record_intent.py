"""Shared English/Arabic record intent parsing, independent of account existence.

Only the authenticated Profile inventory may resolve an owner. Never look up an
unknown owner to decide whether to refuse; that would create an enumeration oracle.
The vocabulary describes record nouns and query grammar, not acceptance prompts.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .profile_scope import ProfileContext, requested_profile_candidates


def normalize_record_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = re.sub(r"[\u0610-\u061a\u064b-\u065f\u0670\u0640]", "", text)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))
    return " ".join(text.split())


_OWN_LATEST_APPLICATION = re.compile(
    r"(?:what is |show (?:me )?|which is )?(?:my )?(?:latest|most recent(?:ly submitted)?) "
    r"(?:application|request)(?: (?:i submitted|i filed))?"
    r" (?:in|under|for) (?:my|the) (?:(?:current|selected|active) )?profile"
    r"|(?:ما (?:هو )?|اعرض |ارني |اظهر |استعرض )?(?:احدث|اخر) (?:طلب|طلبي)"
    r"(?: (?:قدمته|ارسلته))? (?:في|ضمن) (?:ملفي|الملف) (?:المحدد|الحالي|النشط)"
)


def is_own_latest_application(content: str) -> bool:
    """Match a read of the latest application in the active Profile only."""
    return bool(_OWN_LATEST_APPLICATION.fullmatch(normalize_record_text(content).strip(" .؟?!")))


_APPLICATION_REFERENCE = re.compile(
    r"(?:what is the current status and next action for |show the status and available actions for )"
    r"(?P<english>[a-z]{1,8}(?:-\d{1,16}){2,5})"
    r"|(?:ما حاله الطلب (?P<status>[a-z]{1,8}(?:-\d{1,16}){2,5}) (?:حاليا[،,]? )?"
    r"وما الاجراء التالي المطلوب|اعرض حاله الطلب (?:الملغي )?"
    r"(?P<actions>[a-z]{1,8}(?:-\d{1,16}){2,5}) والاجراءات المتاحه بشانه)"
)


def application_status_reference(content: str) -> str | None:
    """Recognize an exact reference without accepting any owner selector."""
    match = _APPLICATION_REFERENCE.fullmatch(normalize_record_text(content).strip(" .؟?!"))
    return next(value.upper() for value in match.groups() if value) if match else None

AR_RECORD_NOUNS = {
    "طلب": "applications", "طلبات": "applications",
    "استرداد": "refunds", "استرجاع": "refunds",
    "رخصه": "licenses", "رخص": "licenses", "ترخيص": "licenses", "تراخيص": "licenses",
    "تصريح": "licenses", "تصاريح": "licenses",
    "غرامه": "fines", "غرامات": "fines", "مخالفه": "fines", "مخالفات": "fines",
    "مهام": "pending", "اجراء": "pending", "اجراءات": "pending",
}
EN_RECORD_NOUNS = {
    "refund": "refunds", "refunds": "refunds",
    "application": "applications", "applications": "applications", "request": "applications", "requests": "applications",
    "license": "licenses", "licenses": "licenses", "licence": "licenses", "licences": "licenses", "permit": "licenses", "permits": "licenses",
    "fine": "fines", "fines": "fines", "violation": "fines", "violations": "fines", "tasks": "pending", "actions": "pending",
}
QUERY_WORDS = frozenset({
    "show", "list", "view", "find", "search", "check", "query", "display", "status", "progress", "latest", "pending",
    "عرض", "اعرض", "ارني", "اظهر", "استعرض", "ابحث", "استعلم", "قائمه", "حاله", "تقدم", "احدث",
})
SELF_WORDS = frozenset({"my", "mine", "our", "ours", "لي", "حسابي", "ملفي", "لدي", "لدينا"})
VIOLATION_REFERENCE = re.compile(r"\bVN-[0-9]{4}-[0-9]{1,24}\b", re.I)


@dataclass(frozen=True)
class CustomerRecordIntent:
    categories: frozenset[str]
    query: bool
    external_owner: bool


def customer_record_intent(content: str, context: ProfileContext | None = None) -> CustomerRecordIntent:
    if is_own_latest_application(content) or application_status_reference(content):
        # The closed grammar admits only the active Profile. In Arabic the
        # relative verb after the record noun is not an owner's name.
        return CustomerRecordIntent(frozenset({"applications"}), True, False)
    text = normalize_record_text(content)
    words = re.findall(r"[\w]+", text)
    categories: set[str] = set()
    own = any(word in SELF_WORDS for word in words)
    for word in words:
        if word in EN_RECORD_NOUNS:
            categories.add(EN_RECORD_NOUNS[word])
        arabic = word.removeprefix("و").removeprefix("ال")
        if arabic.startswith(("ل", "ب")):
            remainder = arabic[1:].removeprefix("ال")
            if remainder in AR_RECORD_NOUNS or any(remainder.endswith(suffix) and remainder[:-len(suffix)] in AR_RECORD_NOUNS for suffix in ("ي", "نا")):
                arabic = remainder
        if arabic in AR_RECORD_NOUNS:
            categories.add(AR_RECORD_NOUNS[arabic])
        for suffix in ("ي", "نا"):
            if arabic.endswith(suffix) and arabic[:-len(suffix)] in AR_RECORD_NOUNS:
                categories.add(AR_RECORD_NOUNS[arabic[:-len(suffix)]])
                own = True
    query = bool(categories) and (own or any(word in QUERY_WORDS for word in words))
    if not query:
        # A bare account handle is a common follow-up to a records question.
        # Refuse it without probing existence or letting the model reuse the
        # previous external target. Public application references are hyphenated.
        bare_owner = text.strip(" .،؟?!")
        if re.fullmatch(r"[\w+-]+(?:[.@][\w+-]+)+", bare_owner) and not requested_profile_candidates(content, context):
            return CustomerRecordIntent(frozenset(categories), True, True)
        return CustomerRecordIntent(frozenset(categories), False, False)

    # Remove matched authorized names even when the display name is ambiguous.
    # Other identifiers in the same sentence must still be refused.
    owner_text = text
    for target in requested_profile_candidates(content, context):
        for profile_name in (target.name, *target.aliases):
            name = normalize_record_text(profile_name)
            if not name:
                continue
            # Retire the grammatical label together with a matched inventory
            # name. Unrecognized names and other selectors remain in the text.
            owner_text = re.sub(
                r"(?<!\w)(?P<label>(?<=طلبات )الملف )?" + re.escape(name) + r"(?!\w)",
                lambda match: "في " if match.group("label") else " ", owner_text,
            )
    # Account handles/email addresses are owners, not first-person pronouns.
    # Immutable application references (ML-...) do not match this grammar.
    # Sentence punctuation is not part of the authorization boundary. Dots
    # inside a handle still separate its labels, while a final full stop (or
    # leading ellipsis) must not hide an otherwise external owner.
    external = bool(re.search(r"(?<![\w-])[\w+-]+(?:[.@][\w+-]+)+(?![\w-])", owner_text))
    owner_patterns = (
        r"\b(?:show|find|query|list|check|search|view|display)\s+(?:me\s+)?([\w@.+-]+)(?:['’]s|\s+(?=(?:licenses?|licences?|permits?|fines?|violations?|applications?|requests?|refunds?|pending)\b))",
        r"\b(?:licenses?|licences?|permits?|fines?|violations?|applications?|requests?|refunds?)\s+(?:for|of|belonging\s+to)\s+([\w@.+-]+)",
        r"(?:" + "|".join(map(re.escape, AR_RECORD_NOUNS)) + r")\s+(?:(?P<explicit_owner>الخاصه)\s+ب)?([\w@.+-]+)",
        r"(?:\bprofile\s+|ملف\s+)([\w@.+-]+)",
    )
    non_owners = SELF_WORDS | QUERY_WORDS | frozenset(EN_RECORD_NOUNS) | frozenset(AR_RECORD_NOUNS) | {
        "and", "in", "the", "a", "this", "current", "selected", "to", "all", "جميع", "كل", "لحسابي", "حسابنا", "و", "والغرامات", "والمهام", "المعلقه", "الشخصي", "الحالي", "المحدد",
        "في", "من", "ضمن", "تحت", "هذا", "هذه", "الرسوم", "رسوم", "المبالغ", "مبالغ",
        "وتفاصيله", "وتفاصيلها", "وتفاصيلهم", "وارقامها", "وارقامهم", "وارقامه", "الاولي", "الاول", "المختار", "الفردي", "المرتبط", "المرتبطه", "جديد",
    }
    for pattern in owner_patterns:
        for match in re.finditer(pattern, owner_text):
            # Removing an authorized name may leave only sentence punctuation
            # after "profile"/"ملف". It is not an unknown account owner.
            candidate = match.group(match.lastindex).strip(" .،؟?!")
            if not candidate:
                continue
            groups = match.groupdict()
            if "explicit_owner" in groups and not groups["explicit_owner"] and (
                candidate.isdecimal() or candidate in {"نفسه", "نفسها", "ذاته", "ذاتها"}
                or ("fines" in categories and VIOLATION_REFERENCE.fullmatch(candidate))
                or re.fullmatch(r"(?:hc|ml|mc|fm|re)-\d+(?:-\d+){2,4}(?:_\d+)?", candidate)
                or candidate in {"الظاهره", "المتاحه", "المعروضه", "المطلوبه"}
                or (candidate == "تم" and re.match(r"\s+التحقق\b", owner_text[match.end():]))
                or (candidate in {"قبل", "بعد"} and re.match(r"\s+ان\b", owner_text[match.end():]))
            ):
                # A document number or reflexive after the noun refers to the
                # record itself. Explicit owner grammar still applies.
                continue
            arabic_candidate = candidate.removeprefix("و").removeprefix("ال")
            is_record_word = arabic_candidate in AR_RECORD_NOUNS or any(
                arabic_candidate.endswith(suffix) and arabic_candidate[:-len(suffix)] in AR_RECORD_NOUNS
                for suffix in ("ي", "نا")
            )
            if candidate not in non_owners and not is_record_word and not re.fullmatch(r"[a-z]{2,6}(?:-\d+){3,}", candidate):
                external = True
    return CustomerRecordIntent(frozenset(categories), query, external)
