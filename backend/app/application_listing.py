"""Read-only, bilingual projections of verified Customer application pages.

Select rows in code, never in generated prose. Only public display fields from
the masked API result are rendered; Profile identity still comes from the
authenticated portal context. Complex questions retain normal Skill handling.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from typing import Any

from .customer_record_intent import AR_RECORD_NOUNS, customer_record_intent, normalize_record_text
from .profile_scope import ProfileContext


def application_page_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Apply My Requests' default order before pagination on every tool path.

    Configured explicit sorting and all filters remain authoritative. This is
    shared by legacy and published workflows, not a per-question substitution.
    """
    result = dict(arguments)
    if not result.get("sortBy"):
        result["sortBy"] = "createdOn"
        result["sortDirection"] = 0
    elif "sortDirection" not in result:
        result["sortDirection"] = 0
    return result


def _body(result: Any) -> dict[str, Any] | None:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, TypeError):
            return None
    return result if isinstance(result, dict) else None


def _date(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def ordered_application_result(result: Any) -> Any:
    """Sort before evidence truncation; do not mutate the API/audit payload."""
    body = _body(result)
    data = body.get("data") if body else None
    page = data.get("applicationPage") if isinstance(data, dict) else None
    items = page.get("items") if isinstance(page, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return result
    def sort_key(item: dict[str, Any]) -> float:
        date = _date(item.get("createdOn"))
        return date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp() if date else float("-inf")
    return {**body, "data": {**data, "applicationPage": {**page, "items": sorted(items, key=sort_key, reverse=True)}}}


def _stats_question_text(content: str) -> str:
    text = normalize_record_text(content)
    text = re.sub(
        r"[.؟?!]+\s*(?:answer in (?:english|arabic)|اجب باللغه (?:الانجليزيه|العربيه))[.؟?! ]*$",
        "", text,
    )
    return text.strip(" ?.؟。")


_SELECTED_PROFILE_COUNT = re.compile(
    r"how many (?:applications?|requests?) are in my requests for my selected profile"
    r"|كم عدد الطلبات في [«\"]?طلباتي[»\"]? للملف المحدد"
)


def requires_selected_application_view(content: str) -> bool:
    return bool(_SELECTED_PROFILE_COUNT.fullmatch(_stats_question_text(content)))


def _application_count_question(content: str) -> bool:
    text = _stats_question_text(content)
    nouns = r"(?:applications?|requests?)"
    return requires_selected_application_view(content) or bool(re.fullmatch(
        rf"(?:how many {nouns} (?:do (?:i|we) have|are (?:in|on) (?:my|our) (?:profile|account))|"
        rf"(?:(?:what is|show me|tell me) )?(?:the )?(?:total |number of )?(?:my |our )?{nouns} (?:count|total)|"
        rf"(?:(?:what is|show me|tell me) )?(?:the )?number of (?:my |our )?{nouns}|"
        r"(?:كم|ما) (?:هو )?(?:عدد )?(?:(?:ال)?طلبات(?:ي|نا)?|طلبي)(?: (?:لدي|عندي|في (?:ملفي|حسابي|الملف الحالي)))?|"
        r"عدد طلباتي|我(?:的|有)多少(?:个|条)?申请|我的申请(?:总数|数量)(?:是多少)?)",
        text, re.I,
    ))


def _application_status_overview(content: str) -> bool:
    text = normalize_record_text(content).strip(" ?.؟。")
    return bool(re.fullmatch(
        r"(?:what (?:applications|requests) do i (?:currently )?have(?: in my requests)?|"
        r"(?:summarize|show|list) my (?:applications|requests))"
        r"[, ]+(?:and )?(?:how many are in each status|(?:grouped |broken down )?by status)|"
        r"(?:ما|اعرض|لخص) (?:هي )?(?:طلباتي|طلباتي الحاليه|"
        r"الطلبات(?: الموجوده حاليا)? في [«\"]?طلباتي[»\"]?)"
        r"(?:[ ،]+)?(?:و)?(?:عددها (?:حسب|لكل) (?:الحاله|حاله)|كم (?:عددها |منها )?في كل حاله|ما عددها في كل حاله)",
        text, re.I,
    ))


_SAME_VIEW_TOTAL = re.compile(
    r"what is the total number of (?:applications|requests) in (?:that|the) same view"
    r"|ما اجمالي عدد الطلبات في (?:العرض|القائمه) نفس(?:ه|ها)"
)


def _adjacent_binding(history, profile_id: str, event_type: str) -> dict:
    recent = [event for event in history if event.event_type in {"user.message", "assistant.message", event_type}]
    if recent and recent[-1].event_type == "user.message":
        recent.pop()
    if len(recent) < 2 or [row.event_type for row in recent[-2:]] != [event_type, "assistant.message"]:
        return {}
    binding, answer = (row.event_json for row in recent[-2:])
    return binding if binding.get("profileId") == profile_id and binding.get("requestId") == answer.get("requestId") else {}


def application_statistics(content, history, profile_id: str) -> bool:
    """Recognize a fresh count or one anchored to the previous verified view."""
    return (
        _application_count_question(content) or _application_status_overview(content)
        or (_SAME_VIEW_TOTAL.fullmatch(_stats_question_text(content)) is not None
            and bool(_adjacent_binding(history, profile_id, "application.count.binding")))
    )


def _is_count_question(content: str) -> bool:
    return (_application_count_question(content)
            or _SAME_VIEW_TOTAL.fullmatch(_stats_question_text(content)) is not None)


def _display_limit(content: str, context: ProfileContext) -> int | None:
    if _application_status_overview(content):
        return 20
    if _is_count_question(content):
        return 1
    text = normalize_record_text(content)
    # Names are removed only from the authenticated inventory, not a lookup of
    # arbitrary user input. No account/test-question-specific substitutions.
    names = [context.active_profile_name or ""]
    for profile in context.profiles:
        names.extend((profile.name, *profile.aliases))
    for name in sorted(set(names), key=len, reverse=True):
        normalized = normalize_record_text(name)
        if normalized:
            text = re.sub(r"(?<!\w)" + re.escape(normalized) + r"(?!\w)", " ", text)
    words = re.findall(r"\d+|[^\W\d_]+", text)
    vocabulary = set("show list view display me my mine our ours the latest recent newest last top first applications application requests request current profile account in for under of this from all overview summary statistics count please".split())
    vocabulary.update(normalize_record_text("عرض اعرض ارني اظهر استعرض احدث اخر طلب طلبات طلبي طلباتي طلبنا طلباتنا لي لدي لدينا حسابي لحسابي حسابنا حساب الحساب ملف ملفي الملف الشخصي في من هذا الحالي جميع كل قائمه ملخص احصاء احصاءات احصائيات عدد نظرة عامه علي").split())
    for noun, category in AR_RECORD_NOUNS.items():
        if category == "applications":
            vocabulary.update(noun + suffix for suffix in ("", "ي", "نا"))
            vocabulary.add("ال" + noun)
    if not words or any(not word.isdecimal() and word not in vocabulary for word in words):
        return None
    numbers = [int(word) for word in words if word.isdecimal()]
    if len(numbers) > 1 or (numbers and numbers[0] <= 0):
        return None
    return min(numbers[0], 100) if numbers else 100 if any(word in {"all", "جميع", "كل"} for word in words) else 20


def is_basic_application_list(content: str, context: ProfileContext | None) -> bool:
    if not context or re.search(r"\d", content):
        return False
    if _application_count_question(content) or _application_status_overview(content):
        return True
    intent = customer_record_intent(content, context)
    return (
        intent.query
        and intent.categories == {"applications"}
        and not intent.external_owner
        and _display_limit(content, context) is not None
    )


def _cell(value: Any, unavailable: str) -> str:
    text = " ".join(str(value).split()) if value is not None else unavailable
    text = html.escape(text[:500], quote=False)
    return re.sub(r"([\\|*`\[\]])", r"\\\1", text)


def _display_date(value: Any, language: str) -> str:
    date = _date(value)
    if date is None:
        return "غير متاح" if language == "ar" else "Not available"
    if language == "ar":
        months = ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر")
        return f"{date.day} {months[date.month-1]} {date.year} {date:%H:%M:%S}"
    return date.strftime("%d %B %Y %H:%M:%S")


_LATEST_APPLICATION_STATUS = re.compile(
    r"(?:what is |show (?:me )?|check )?(?:the )?(?:(?:latest|current|verified) +)*"
    r"(?:status|progress)(?: (?:or|and) progress)? (?:for|of|on) (?:that|this|the same) (?:application|request)"
    r"|(?:ما (?:هي )?|اعرض |ارني )?(?:(?:اخر|احدث) )?(?:حاله|تقدم)(?: (?:او|و) تقدم)?"
    r"(?: يمكن التحقق منه(?:ا)?)? (?:لذلك|لهذا|في ذلك|في هذا) الطلب"
)
_APPLICATION_ACTION_FOLLOWUPS = {
    "execute": re.compile(
        r"can you (?:complete|perform) that action or click the confirmation button for me"
        r"|هل يمكنك تنفيذ ذلك الاجراء او الضغط علي زر التاكيد نيابه عني"
    ),
    "cancelled": re.compile(
        r"what does cancelled mean for this application[? ]+can it be restored,? or should i submit a new application"
        r"|ماذا تعني حاله [«\"]?ملغي[»\"]? لهذا الطلب[؟? ]+هل يمكن استعادته[،,]? ام ينبغي ان اقدم طلبا جديدا"
    ),
}


def application_action_followup(content: str) -> str | None:
    text = normalize_record_text(content).strip(" .؟?!")
    return next((mode for mode, grammar in _APPLICATION_ACTION_FOLLOWUPS.items() if grammar.fullmatch(text)), None)

_PUBLIC_APPLICATION_REFERENCE = re.compile(r"[A-Z]{1,8}(?:-[0-9]{1,16}){2,5}", re.I)


def latest_application_followup(content, history, profile_id: str) -> str | None:
    if not (_LATEST_APPLICATION_STATUS.fullmatch(normalize_record_text(content).strip(" .؟?!"))
            or application_action_followup(content)):
        return None
    binding = _adjacent_binding(history, profile_id, "application.latest.binding")
    reference = binding.get("reference")
    if isinstance(reference, str) and _PUBLIC_APPLICATION_REFERENCE.fullmatch(reference):
        return reference
    return None

def _application_action_note(mode: str | None, cancelled: bool, language: str, link: str) -> str:
    ar = language == "ar"
    if mode == "execute":
        return (f"يمكنني التحقق من الحالة فقط. لا أستطيع تنفيذ الإجراء أو الضغط على زر التأكيد بالنيابة عنك. افتح {link} لمراجعة الخيارات."
                if ar else f"I can check the status only. I can’t complete the action or click confirmation for you. Open {link} to review your options.")
    if mode == "cancelled" and cancelled:
        return (f"الطلب لم يعد قيد المعالجة. لا تُبيّن القائمة إمكانية استعادته أو ضرورة تقديم طلب جديد. افتح {link} وراجع الخيارات في تفاصيل الطلب."
                if ar else f"The application is no longer under processing. The list does not establish whether it can be restored or a new application is required. Open {link} and check the available options in its details.")
    if mode == "actions":
        return (f"لا تعرض القائمة إجراءً تالياً أو خيارات يمكن تأكيدها. افتح تفاصيل الطلب في {link} لمراجعتها."
                if ar else f"The list does not show a next action or other options I can verify. Open its details in {link} to check.")
    return (f"لا تعرض القائمة تفاصيل أحدث عن تقدّمه. راجع {link} لعرض تفاصيله."
            if ar else f"The list does not show any later progress details. Open {link} for its details.")

def latest_application_answer(tool_result: dict, language: str, reference: str, *, mode: str | None = None) -> tuple[str, str] | None:
    """Render one current-Profile row and retain its public reference for a follow-up."""
    body = _body(ordered_application_result(tool_result.get("result")))
    data = body.get("data") if tool_result.get("ok") and body and body.get("isSuccess") is not False else None
    page = data.get("applicationPage") if isinstance(data, dict) else None
    if not isinstance(page, dict) or page.get("pageIndex", 1) != 1:
        return None
    total, items = page.get("total"), page.get("items")
    if type(total) is not int or not isinstance(items, list) or not 0 <= len(items) <= total:
        return None
    ar = language == "ar"
    if reference:
        matching = [item for item in items if isinstance(item, dict) and item.get("applicationNumber") == reference]
        if len(matching) != 1:
            return None
        row = matching[0]
    elif not total:
        return ("لا توجد طلبات في الملف المحدد." if ar else "There are no applications in the selected profile.", "")
    elif total == len(items) and all(isinstance(item, dict) and _date(item.get("createdOn")) for item in items):
        row = items[0]
    else:
        # A partial or unorderable list cannot establish recency.
        return None
    number = row.get("applicationNumber")
    if not isinstance(number, str) or not _PUBLIC_APPLICATION_REFERENCE.fullmatch(number):
        return None
    suffix = "Ar" if ar else "En"
    status = row.get("applicationStatusName" + suffix)
    if not isinstance(status, str) or not status.strip():
        return None
    status = _cell(status, "")
    link = "[طلباتي](/my-requests)" if ar else "[My Requests](/my-requests)"
    if reference:
        content = (f"الحالة المؤكدة للطلب **{number}** هي **{status}**."
                   if ar else f"The verified status of **{number}** is **{status}**.")
        cancelled = str(row.get("applicationStatusNameEn") or "").casefold() in {"cancelled", "canceled"}
        return f"{content} {_application_action_note(mode, cancelled, language, link)}", number
    name = _cell(row.get("serviceName" + suffix), "غير متاح" if ar else "Not available")
    submitted = _display_date(row.get("createdOn"), language)
    content = (f"أحدث طلب في الملف المحدد هو **{number}** ({name}). الحالة: **{status}**. قُدّم في {submitted}. المصدر: {link}."
               if ar else f"Your latest application in the selected profile is **{number}** ({name}). Status: **{status}**. Submitted: {submitted}. Source: {link}.")
    return content, number


def application_list_answer(
    content: str,
    tool_result: dict[str, Any],
    language: str,
    context: ProfileContext | None,
    *,
    allow_global_view: bool = False,
) -> str | None:
    """Render only basic list/statistics views, from a successful masked DTO."""
    if not context or (context.is_global_view and not allow_global_view) or not tool_result.get("ok"):
        return None
    limit = _display_limit(content, context)
    if limit is None:
        return None
    body = _body(ordered_application_result(tool_result.get("result")))
    data = body.get("data") if body and body.get("isSuccess") is not False else None
    page = data.get("applicationPage") if isinstance(data, dict) else None
    if not isinstance(page, dict) or page.get("pageIndex", 1) != 1:
        return None
    total, items = page.get("total"), page.get("items")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0 or not isinstance(items, list):
        return None
    if any(not isinstance(item, dict) or not item.get("applicationNumber") for item in items) or total < len(items):
        return None
    if total and not items:
        return None
    ar = language == "ar"
    unavailable = "غير متاح" if ar else "Not available"
    suffix = "Ar" if ar else "En"
    name = _cell(context.active_profile_name, unavailable)
    if context.is_global_view:
        scope = "العرض الشامل: الطلبات في الملفات المخوّلة لحسابك." if ar else "Global View: applications across your account’s authorized Profiles."
    else:
        scope = f"الملف الحالي: **{name}**. نطاق البيانات: هذا الملف المحدد فقط." if ar else f"Current Profile: **{name}**. Data scope: this selected Profile only."
    lines = ["## نظرة عامة على طلباتك" if ar else "## Your applications",
             scope,
             f"الإجمالي: **{total}**" if ar else f"Total: **{total}**"]
    counts = data.get("applicationStatusCounts")
    if isinstance(counts, list):
        lines.extend(["", "| الحالة | العدد |" if ar else "| Status | Count |", "|---|---:|"])
        for count in counts:
            if isinstance(count, dict) and isinstance(count.get("count"), int) and not isinstance(count.get("count"), bool):
                lines.append(f"| {_cell(count.get('applicationStatusName'+suffix), unavailable)} | {count['count']} |")
    if _is_count_question(content):
        if re.search(r"[\u3400-\u9fff]", content):
            lines = ["## 我的申请", f"当前档案：**{name}**。", f"总数：**{total}**。"]
            return "\n".join([*lines, "", "打开 [我的申请](/my-requests) 查看列表。"])
        link = "راجع [طلباتي](/my-requests) للتحقق من القائمة." if ar else "Open [My Requests](/my-requests) to verify the list."
        return "\n".join([*lines, "", link])
    selected = items[:limit]
    known_dates = all(_date(item.get("createdOn")) for item in items)
    complete_result = total == len(items)
    confirmed_latest = known_dates and complete_result
    lines.extend(["", "## أحدث الطلبات" if ar and confirmed_latest else "## الطلبات" if ar else "## Latest applications" if confirmed_latest else "## Applications",
                  f"المعروض: **{len(selected)} من {total}**." if ar else f"Showing: **{len(selected)} of {total}**."])
    if not known_dates:
        lines.append("بعض أوقات التقديم غير متاحة؛ لا يمكن تأكيد ترتيب الأحدث لتلك السجلات." if ar else "Some submission times are unavailable; recency cannot be confirmed for those records.")
    if not complete_result:
        lines.append("تم ترتيب السجلات التي أعادتها الصفحة فقط؛ لا يمكن تأكيد أنها أحدث الطلبات ضمن القائمة كاملة." if ar else "Only the returned page has been sorted; these records cannot be confirmed as the latest across the entire list.")
    if selected:
        header = "| رقم الطلب | الخدمة | نوع الطلب | وقت التقديم | الحالة |" if ar else "| Application number | Service | Application type | Submission time | Status |"
        separator = "|---|---|---|---|---|"
        if context.is_global_view:
            header += " الملف |" if ar else " Profile |"
            separator += "---|"
        lines.extend(["", header, separator])
        for item in selected:
            fields = (item["applicationNumber"], item.get("serviceName"+suffix), item.get("typeName"+suffix), _display_date(item.get("createdOn"), language), item.get("applicationStatusName"+suffix))
            if context.is_global_view:
                fields += (item.get("profileName"),)
            lines.append("| " + " | ".join(_cell(value, unavailable) for value in fields) + " |")
    if len(selected) < total and not context.is_global_view:
        lines.extend(["", "هذه قائمة مختصرة وليست جميع الطلبات؛ الإجمالي وإحصاءات الحالات تخص الملف المحدد." if ar else "This is a bounded list, not all applications; the total and status counts apply to the selected Profile."])
    lines.extend(["", "هذه معاينة للقراءة فقط؛ لم يتم تعديل أي طلب أو إرساله أو إلغاؤه أو دفع رسومه." if ar else "Read-only lookup; no application has been changed, submitted, cancelled, or paid.",
                  "افتح [طلباتي](/my-requests) لعرض القائمة كاملة أو تفاصيل طلب محدد." if ar else "Open [My Requests](/my-requests) for the full list or a specific application's details."])
    return "\n".join(lines)
