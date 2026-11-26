"""Project only the customer-facing correspondence shown in Admin Happiness."""

import html
import re
from textwrap import shorten

from .inspection_deadline import parse_wire_time

CORRESPONDENCE_QUERY = re.compile(
    r"\b(?:correspondence|communication (?:records?|history)|(?:message|repl(?:y|ies)) (?:records?|history)|"
    r"latest (?:visible |customer )?(?:message|reply)|customer (?:messages|replies|communications))\b"
    r"|المراسلات|المراسلة|سجل (?:الرسائل|التواصل)|(?:آخر|أحدث) (?:رسالة|رد|مراسلة)|رسائل (?:العميل|المتعامل)", re.I,
)
CORRESPONDENCE_FOLLOWUP = re.compile(
    r"\b(?:this|that|same|the (?:latest|last)) (?:message|reply|correspondence)\b"
    r"|(?:هذه|تلك) (?:المراسلة|الرسالة)|الرسالة نفسها|ذات الرسالة", re.I,
)
CORRECTION_QUERY = re.compile(
    r"\b(?:delet\w*|remov\w*|correct(?:ion|ing)?|eras\w*|edit\w*)\b|حذف|محو|تصحيح|تعديل", re.I,
)
LATEST_QUERY = re.compile(r"\b(?:latest|newest|last|most recent)\b|الأحدث|أحدث|آخر|اخر", re.I)
ORDER_BY_TIME = re.compile(
    r"\b(?:newest|latest|most recent)\s+(?:first|to (?:the )?oldest)\b"
    r"|(?:من\s+)?(?:الأحدث|أحدث)\s+(?:إلى|الى)\s+(?:الأقدم|أقدم)|الأحدث أولاً", re.I,
)

# The portal calls this field surceTypeId. Its communication list associates
# 1 and 2 with customer/agent replies. Internal notes and workflow events in
# the same DTO are excluded even for accounts that can see them in the UI.
VISIBLE_PARTIES = {1: ("Customer", "المتعامل"), 2: ("Customer Happiness", "إسعاد المتعاملين")}
_REDACT = re.compile(
    r"https?://\S+|(?<!\w)(?:bearer\s+)?eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?<!\w)sk-[A-Za-z0-9_-]{12,}"
    r"|\b(?:pass(?:word|code)|access token|api key)\s*[:=]\s*\S+"
    r"|(?<![A-Za-z0-9])\+?[0-9](?:[ ().-]*[0-9]){7,}(?![A-Za-z0-9])",
    re.I,
)


def correction_requested(question):
    # A read-only constraint alone does not make a history request a
    # correction request. Ignore the directly negated operation span.
    affirmative = re.sub(
        r"\b(?:do not|don't|never)\s+(?:delete(?:\s+or\s+edit)?|edit|remove|correct)\b"
        r"|لا\s+(?:تحذف|تعدّل|تعدل|تغيّر|تغير)", "", question, flags=re.I,
    )
    return bool(CORRECTION_QUERY.search(affirmative))


def _display_text(value, limit):
    from .reader_bound_records import safe_text

    if not isinstance(value, str):
        return ""
    text = _REDACT.sub("[redacted]", html.unescape(value))
    text = shorten(safe_text(text, 2500), width=limit, placeholder="…")
    # Show message text as data, without rendering active links or HTML.
    return re.sub(r"([\\\x60*_\[\]<>])", r"\\\1", text)


def correspondence_facts(info, *, allowed, question, language, limit):
    from .reader_bound_records import date_label, label

    ar = language == "ar"
    number = info["enquiryNumber"]
    state = label(info.get("enquiryStatusObj") or info.get("status"), language)
    facts = [f"رقم التذكرة: {number}" if ar else f"Ticket No.: {number}"]
    if state:
        facts.append(f"الحالة الحالية: {state}" if ar else f"Current status: {state}")
    proof = {"visibleRole": allowed, "selected": 0}

    if not allowed:
        facts.append("لا يتيح عرض الحساب الحالي قراءة مراسلات المتعامل لهذه التذكرة." if ar else
                     "The current account view does not authorize customer correspondence for this ticket.")
        return "no_permission", tuple(facts), proof

    if correction_requested(question):
        facts.append("لا يمكن تعديل المراسلات أو حذفها عبر المحادثة. لم يتم تعديل أي سجل." if ar else
                     "Chat cannot delete or edit the correspondence. No record was changed.")
        facts.append("لا يثبت مصدر المراسلات إجراءً رسميًا لتصحيح هذا السجل." if ar else
                     "The correspondence source does not verify an official correction procedure for this record.")
        return "success", tuple(facts), proof

    rows = info.get("enquiryConversations")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows) or any(
        type(row.get("surceTypeId")) is not int for row in rows
    ):
        facts.append("لم يمكن التحقق من مجموعة المراسلات في تفاصيل التذكرة." if ar else
                     "The ticket detail did not provide a verifiable correspondence collection.")
        return "not_confirmed", tuple(facts), proof
    visible = [row for row in rows if row["surceTypeId"] in VISIBLE_PARTIES]
    proof["visibleCount"] = len(visible)
    if not visible:
        facts.append("لا توجد مراسلات متعامل مرئية في تفاصيل هذه التذكرة." if ar else
                     "The ticket detail contains no visible customer correspondence.")
        return "success", tuple(facts), proof

    dated = [(parse_wire_time(row.get("submissionTime")), row) for row in visible]
    all_dated = all(instant is not None for instant, _ in dated)
    if all_dated:
        dated.sort(key=lambda record: record[0], reverse=True)
    elif len(dated) > 1:
        facts.append("توقيت بعض السجلات غير متاح؛ تعذر التحقق من أحدث مراسلة أو ترتيب المجموعة." if ar else
                     "Some timestamps are unavailable. The latest correspondence and full order could not be verified.")

    latest = bool(LATEST_QUERY.search(ORDER_BY_TIME.sub("", question)))
    if latest and (all_dated or len(dated) == 1):
        newest = dated[0][0]
        selection = [row for instant, row in dated if instant == newest]
        headline = ("أحدث المراسلات المرئية (توقيت متطابق):" if len(selection) > 1 else "أحدث مراسلة مرئية:") if ar else (
            "Latest visible correspondence (tied timestamp):" if len(selection) > 1 else "Latest visible correspondence:")
        facts.append(headline)
    else:
        selection = [row for _, row in dated]
    slots = min(10, max(1, limit - len(facts) - 1))
    shown = selection[:slots]
    omitted = len(selection) - len(shown)
    if not latest or not all_dated or omitted:
        facts.append(f"المراسلات المرئية: {len(visible)}. المعروض: {len(shown)}." if ar else
                     f"Visible correspondence: {len(visible)}. Displayed: {len(shown)}.")
    for row in shown:
        en_role, ar_role = VISIBLE_PARTIES[row["surceTypeId"]]
        role = ar_role if ar else en_role
        # Customers remain identified by role; the authorized staff display
        # name is taken from the same record, never from ticket assignment.
        name = _display_text(row.get("userName"), 75) if row["surceTypeId"] == 2 else ""
        sender = f"{name} ({role})" if name else role
        time = date_label(row.get("submissionTime")) or ("الوقت غير متاح" if ar else "Time not supplied")
        body = _display_text(row.get("messageContent"), 420) or ("لا يوجد نص معروض" if ar else "No message text supplied")
        facts.append(f"{sender} · {time} · {body}")
    proof.update(selected=len(shown), ordered=all_dated)
    return ("success" if not latest or all_dated or len(dated) == 1 else "not_confirmed"), tuple(facts), proof
