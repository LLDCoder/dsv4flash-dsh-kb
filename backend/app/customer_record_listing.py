"""Render the Customer portal's own-account refund and violation lists."""
from __future__ import annotations

import re
from collections import Counter
from datetime import timezone
from typing import Any

from .application_listing import _cell, _date, _display_date
from .customer_record_intent import QUERY_WORDS, normalize_record_text
from .profile_scope import ProfileContext, requested_profile_candidates

PAGE_SIZE = 100
LIST_REQUESTS = {
    "refunds": (
        "umc.refunds.list",
        {"pageIndex": 1, "pageSize": PAGE_SIZE, "sortBy": "createdOn", "sortDirection": 0},
    ),
    "violations": (
        "umc.violations.list",
        {"pageNumber": 1, "pageSize": PAGE_SIZE, "sortField": "SubmissionDate", "sortDescending": True},
    ),
    "pending_fines": (
        "umc.violations.list",
        {"pageNumber": 1, "pageSize": PAGE_SIZE, "sortField": "SubmissionDate", "sortDescending": False},
    ),
}
VIOLATION_STATUSES_PATH = "/api/Appeal/ViolationStatuses"
REFUND_STATUSES_TOOL = "umc.refunds.statuses"
REFUND_WORDS = frozenset("refund refunds استرداد الاسترداد استرجاع الاسترجاع".split())
VIOLATION_WORDS = frozenset(normalize_record_text(
    "violation violations fine fines penalty penalties مخالفة المخالفة مخالفات المخالفات مخالفاتي مخالفاتنا "
    "ومخالفاتي والمخالفات غرامة الغرامة غرامات الغرامات غراماتي غراماتنا وغراماتي والغرامات"
).split())
LIST_WORDS = QUERY_WORDS | frozenset(normalize_record_text(
    "can could you please get see what are is me my mine our the all records record list lists applications "
    "application requests request their statuses and for of in under account current profile this history again "
    "اريد اطلع سجل سجلات طلب طلبات الطلبات طلباتي حالات الحالات حالاتها وحالتها وحالاتها حالتها "
    "الرسوم رسوم المبالغ مبالغ المبلغ جميع كل الخاصه الخاص بي لي لدي عندي حسابي الحالي في من ملف الملف فضلك الان مره اخري مجددا now"
).split())
REFUND_LIST_FIELDS = frozenset(normalize_record_text(
    "include including with reference references number numbers id ids identifiers each its status "
    "my selected active ملفي المحدد النشط وارقامها ارقامها وارقام ارقام الرقم المرجعي المرجعيه رقم طلباتي مع كل لكل "
    "وادرج ادرج واذكر اذكر مراجعها مرجعها ورقمها وحالتها وحالاتها"
).split())
FINE_PAYMENT = re.compile(
    r"\b(?:pending payment|awaiting payment|payment pending|unpaid|outstanding|due for payment|yet to be paid)\b"
    r"|(?:ب?انتظار|قيد|معلقه) (?:الدفع|السداد)|غير (?:المدفوعه|مدفوعه|مسدده|المسدده)"
    r"|(?:ال)?غرامات (?:ال)?مستحقه\b|\bالمستحق(?:ه)? (?:دفعها|سدادها)\b"
)
FINE_LIST_WORDS = LIST_WORDS | VIOLATION_WORDS | frozenset(normalize_record_text(
    "which what any do i have still remain amount amounts total due each one of how much owe "
    "awaiting unpaid outstanding payment fines include including with balance balances "
    "only filter selected active read tell list show "
    "اي هل كم غرامات لدي بانتظار الدفع وما المبلغ المستحق لكل منها والتي يجب علي دفعها للسداد "
    "قيد السداد مع مبالغها مبالغ والمبلغ المستحقه غير المدفوعه المسدده مدفوعه مسدده معلقه "
    "المتبقي الملف المحدد ملفي النشط فقط واذكر اذكر وكم هي"
).split())

ORDINALS = {
    "first": 0, "1st": 0, "الاول": 0, "الاولي": 0,
    "second": 1, "2nd": 1, "الثاني": 1, "الثانيه": 1,
    "third": 2, "3rd": 2, "الثالث": 2, "الثالثه": 2,
    "fourth": 3, "4th": 3, "الرابع": 3, "الرابعه": 3,
    "fifth": 4, "5th": 4, "الخامس": 4, "الخامسه": 4,
}
OLDEST_WORDS = {"oldest", "earliest", "اقدم", "باقدم", "لاقدم"}
LIST_REFERENTS = {"one", "item", "record", "entry", "list", "قائمتك", "القائمه", "منها"}
FOLLOWUP_WORDS = frozenset(normalize_record_text(
    "the a an for of its one item record entry from on your that previous list above "
    "طلب الاسترداد طلبات قائمتك القائمه السابقه السابق هذا هذه من في نفس المرتبطه بها منها"
    " show tell give open view display get please can you me read only read-only what's what is was "
    "service name details detail payment amount date due current status reason and any visible shown available "
    "in including with portal the refund refunds fine fines violation violations why reference number "
    "اعرض ارني اظهر افتح اذكر ما هو هي اريد اسم الخدمه وتفاصيل تفاصيل الدفع السداد التي يمكن "
    "الاطلاع عليها فقط مع حالته حالتها الحاليه الحالي واي اي سبب ظاهر الظاهر البوابه من "
    "الغرامه غرامه الغرامات غرامات المخالفه مخالفه والحاله ورقمها المبلغ ومبلغها"
).split())


def record_list_scope_text(content: str) -> str:
    """Strip a closed, trailing separation instruction before owner parsing."""
    text = re.sub(
        r"(?:[.!?؟]+\s*|[،,]\s*)(?:do not|don't|never) mix (?:the )?"
        r"(?:applications?(?: records?)?|requests?) with (?:the )?(?:violations?|fines?)[.!? ]*$"
        r"|(?:[.!?؟]+\s*|[،,]\s*)لا تخلط (?:الطلبات|سجلات الطلبات) (?:مع |ب)"
        r"(?:المخالفات|الغرامات)[.!?؟ ]*$", "", content, flags=re.I,
    )
    return re.sub(r"^(?:clear the filters and |أزل عوامل التصفية و(?=اعرض))", "", text, flags=re.I)


_CONTENT_VIOLATIONS = re.compile(
    r"(?:show|list) only (?:my )?content violations from the last 90 days that are still open"
    r"|اعرض فقط مخالفات المحتوي التي لا تزال مفتوحه والمسجله خلال اخر 90 يوما"
)
_REFUND_POLICY = re.compile(
    r"what is the general refund policy(?: according to official guidance)?"
    r"|ما (?:هي )?السياسه العامه للاسترداد(?: وفقا للارشادات الرسميه)?"
)


def general_refund_policy(content: str) -> bool:
    return bool(_REFUND_POLICY.fullmatch(normalize_record_text(content).strip(" .؟?!")))

def record_list_query(content: str, context: ProfileContext | None) -> tuple[str, int] | tuple[str, int, str] | None:
    """Accept simple read requests. Leave filters, references and actions to existing routes."""
    if not context:
        return None
    text = normalize_record_text(record_list_scope_text(content))
    own_words = set(re.findall(r"\w+", text))
    fine_words = own_words
    if "yet to be paid" in text:
        fine_words = set(re.findall(r"\w+", text.replace("yet to be paid", "unpaid")))
    if (
        not context.is_global_view and own_words & VIOLATION_WORDS and FINE_PAYMENT.search(text)
        and not fine_words - FINE_LIST_WORDS
        and own_words & (QUERY_WORDS | {"which", "what", "do", "any", "read", "tell", "اي", "هل", "كم"})
    ):
        return "pending_fines", PAGE_SIZE
    if _CONTENT_VIOLATIONS.fullmatch(text.strip(" .؟?!")):
        return "violations", 20, "content_filter"
    text = re.sub(r"^(?:now|next|الان|ثم)\s+", "", text)
    for target in requested_profile_candidates(content, context):
        for name in (target.name, *target.aliases):
            normalized = normalize_record_text(name)
            if normalized:
                text = re.sub(r"(?<!\w)" + re.escape(normalized) + r"(?!\w)", " ", text)
    words = set(re.findall(r"\w+", text))
    refunds = bool(words & REFUND_WORDS)
    violations = bool(words & VIOLATION_WORDS)
    allowed = LIST_WORDS | (REFUND_WORDS | REFUND_LIST_FIELDS if refunds else VIOLATION_WORDS)
    if refunds == violations or words - allowed:
        return None
    if not words & (QUERY_WORDS | {"get", "see", "اريد", "اطلع"}):
        return None
    limit = PAGE_SIZE if words & {"all", "جميع", "كل"} else 20
    return ("refunds" if refunds else "violations", limit)


def successful_data(response: dict[str, Any]) -> Any:
    body = response.get("result")
    if response.get("ok") and isinstance(body, dict) and body.get("isSuccess") is True:
        return body.get("data")
    return None


def _refund_count_by_status(content: str) -> bool:
    text = normalize_record_text(content).strip(" .؟?!")
    return bool(re.fullmatch(
        r"how many refund (?:applications|requests)(?: do i have)? in each (?:current )?status"
        r"|(?:كم(?: عدد)?|ما (?:هو )?عدد) (?:طلبات|طلباتي) (?:الاسترداد|استرداد(?: الرسوم)?)"
        r"(?: (?:لدي|عندي|في ملفي(?: الحالي)?))?"
        r" (?:في كل|حسب|لكل) (?:الحاله|حاله)(?: (?:الحاليه|حاليه))?",
        text,
    ))


def scoped_list_followup(content, history, profile):
    recent = [event for event in history if event.event_type in {'user.message','assistant.message','record.list.binding'}]
    if recent and recent[-1].event_type == 'user.message':
        recent.pop()
    if len(recent) < 2 or [value.event_type for value in recent[-2:]] != ['record.list.binding','assistant.message']:
        return None
    binding, answer = recent[-2].event_json, recent[-1].event_json
    if binding.get('profileId') != profile or binding.get('requestId') != answer.get('requestId'):
        return None
    kind = binding.get('kind')
    text = content.strip()
    words = set(re.findall(r"\w+", normalize_record_text(text)))
    if not words - FOLLOWUP_WORDS - ORDINALS.keys() - OLDEST_WORDS:
        positions = {ORDINALS[word] for word in words & ORDINALS.keys()}
        references = binding.get("references")
        if (
            kind == "refunds" and isinstance(references, list) and len(positions) == 1
            and not words & (OLDEST_WORDS | VIOLATION_WORDS)
            and words & (REFUND_WORDS | LIST_REFERENTS)
        ):
            index = positions.pop()
            return kind, 20, ("ordinal", references[index] if index < len(references) else None)
        if (
            kind == "pending_fines" and words & OLDEST_WORDS and not positions
            and not words & REFUND_WORDS and "طلب" not in words
            and words & (VIOLATION_WORDS | LIST_REFERENTS)
        ):
            return kind, PAGE_SIZE, ("oldest", binding.get("oldest"))
    if kind == 'violations' and re.fullmatch(r'How many violation records are there in total[?.!]*', text, re.I):
        return kind, 20, 'total'
    if kind == 'refunds' and _refund_count_by_status(text):
        return kind, 20, 'statuses'
    if kind == 'refunds' and re.fullmatch(r'Where can I view those refunds in the Customer Portal[?.!]*\s*Give me a clickable Refunds link[?.!]*', text, re.I):
        return kind, 20, 'link'
    if kind in LIST_REQUESTS and re.fullmatch(r'(?:Show details for the first one|Open the first refund in detail)[?.!]*', text, re.I):
        return (kind, 20, 'first') if kind == 'refunds' or 'refund' not in text.casefold() else None
    return None


def _record_value(row, *names):
    return next((row[name] for name in names if row.get(name) not in (None, "")), None)


def _page(data, reference, context):
    """Accept positive and empty responses only if the page contract holds."""
    if not isinstance(data, dict):
        return None
    total, items = data.get("total"), data.get("items")
    if type(total) is not int or not isinstance(items, list) or len(items) > total or (total and not items):
        return None
    if any(not isinstance(item, dict) or not isinstance(item.get(reference), str)
           or not item[reference].strip() for item in items):
        return None
    if not context.is_global_view and any(
        item.get(field) is not None and str(item[field]) != context.active_profile_id
        for item in items for field in ("profileId", "userProfileId")
    ):
        return None
    return total, items


def pending_payment_status(data):
    """Resolve the portal's own payment-status code from its live lookup table."""
    if not isinstance(data, list):
        return None
    codes = {
        str(row.get("code")) for row in data if isinstance(row, dict)
        and normalize_record_text(row.get("nameEn")) == "pending payment"
    }
    if len(codes) != 1:
        return None
    code = codes.pop()
    return int(code) if re.fullmatch(r"[1-9][0-9]{0,8}", code) else None


async def pending_fine_pages(read, arguments, status, context):
    """Collect the filtered, same-profile set before making an ordering claim."""
    collected, seen = [], set()
    total = None
    for index in range(1, 101):
        data = await read({**arguments, "pageNumber": index, "StatusId": status})
        page = _page(data, "violationNo", context)
        if page is None or (total is not None and total != page[0]):
            return None
        total, items = page
        for item in items:
            ref = item["violationNo"]
            if ref in seen or str(item.get("statusId")) != str(status):
                return None
            seen.add(ref)
            collected.append(item)
        if len(collected) >= total:
            return {"total": total, "items": collected} if len(collected) == total else None
    return None


def oldest_fine_reference(items):
    if len(items) < 2:
        return items[0]["violationNo"] if items else None
    dates = [_date(_record_value(row, "issuedDate", "issuedTime")) for row in items]
    if any(value is None for value in dates):
        return None
    times = [value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp() for value in dates]
    earliest = min(times)
    return items[times.index(earliest)]["violationNo"] if times.count(earliest) == 1 else None


def bound_record_answer(kind, selection, data, statuses, language):
    mode, target = selection
    ar = language == "ar"
    fines = kind == "pending_fines"
    link = (
        "[المخالفات والغرامات](/violations-fines)" if ar else "[Violations and Fines](/violations-fines)"
    ) if fines else ("[طلبات الاسترداد](/refund)" if ar else "[Refunds](/refund)")
    if target is None:
        if fines and not data["total"]:
            return ("لا توجد غرامات بانتظار الدفع في الملف المحدد، لذلك لا توجد غرامة أقدم لعرضها." if ar else
                    "There are no fines awaiting payment in the selected Profile, so there is no oldest fine to show.")
        if fines:
            return ("لم أتمكن من تحديد أقدم غرامة من القائمة السابقة. حدّث القائمة أو اختر رقم مخالفة." if ar else
                    "I couldn’t verify the oldest fine from the previous list. Refresh the list or choose a violation number.")
        return ("القائمة السابقة لا تحتوي على طلب استرداد في هذا الموضع. يمكنك طلب القائمة مجددًا." if ar else
                "The previous list did not contain a refund request at that position. You can ask for the list again.")

    field = "violationNo" if fines else "applicationNumber"
    matches = [row for row in data["items"] if row[field] == target]
    if len(matches) != 1:
        return (f"لم يعد السجل متاحًا في {link} للملف المحدد." if ar else
                f"The record is no longer available in {link} for the selected Profile.")

    row = matches[0]
    missing = "لا يظهر في سجل البوابة" if ar else "Not shown in the portal record"
    if fines:
        labels = ("رقم المخالفة", "الخدمة", "الحالة", "المبلغ المستحق", "تاريخ المخالفة", "موعد استحقاق الدفع") if ar else (
            "Violation number", "Service", "Status", "Amount due", "Issue date", "Payment due date")
        values = (
            target, row.get("serviceNameAr" if ar else "serviceNameEn"),
            "بانتظار الدفع" if ar else "Pending Payment",
            _record_value(row, "fineAmount", "fineAmountDisplay"),
            _display_date(_record_value(row, "issuedDate", "issuedTime"), language),
            _display_date(row.get("paymentDueDate"), language),
        )
    else:
        name = "nameAr" if ar else "nameEn"
        status, reason = row.get("statusObj"), row.get("reasonObj")
        label = status.get(name) if isinstance(status, dict) else None
        if not label and isinstance(statuses, list):
            label = next((item.get(name) for item in statuses if isinstance(item, dict)
                          and str(item.get("id")) == str(row.get("statusId"))), None)
        labels = ("رقم طلب الاسترداد", "الحالة الحالية", "سبب الاسترداد") if ar else (
            "Refund request number", "Current status", "Refund reason")
        values = (target, label, reason.get(name) if isinstance(reason, dict) else None)
    return "\n".join([*(f"- {label}: {_cell(value, missing)}" for label, value in zip(labels, values)), "", link])


def scoped_followup_answer(kind, mode, data, statuses, language):
    ar = language == 'ar'
    label = 'طلبات الاسترداد' if ar else 'Refunds'
    refund_link = f'[{label}](/refund)'
    if mode == 'link':
        return (f'افتح {refund_link} لعرض طلبات الاسترداد في الملف المحدد.' if ar else
                f'Open {refund_link} to view refunds for the selected Profile.')
    total, items = data['total'], data['items']
    if mode == 'content_filter':
        if not total:
            return ("لا توجد مخالفات في الملف المحدد، وبالتالي لا توجد مخالفات محتوى مفتوحة خلال آخر 90 يومًا." if ar else
                    "The selected Profile has zero violations, so there are no open content violations from the last 90 days.")
        return ("لا يمكنني تأكيد هذا الجمع بين النوع والحالة والفترة من البيانات المتاحة. استخدم عوامل التصفية في [المخالفات والغرامات](/violations-fines)." if ar else
                "I can’t verify that combination of type, status and date from the available data. Apply the filters in [Violations and Fines](/violations-fines).")
    if mode == 'total':
        return f'الإجمالي في الملف المحدد: **{total}**.' if ar else f'Total for the selected Profile: **{total}** violation records.'
    if not total:
        return ('لا توجد سجلات مطابقة في الملف المحدد، ولا يوجد سجل أول لعرضه.' if ar else
                'There are **0 matching records** for the selected Profile. There is no first record to open.') if mode == 'first' else (
                'لا توجد طلبات استرداد في الملف المحدد (الإجمالي: 0).' if ar else
                'Total refund requests: **0**. There are no requests to count by status.')
    if mode == 'first':
        field = 'applicationNumber' if kind == 'refunds' else 'violationNo'
        page = refund_link if kind == 'refunds' else ('[المخالفات والغرامات](/violations-fines)' if ar else '[Violations and Fines](/violations-fines)')
        ref = _cell(items[0][field], '—')
        return f'السجل الأول: **{ref}**. افتح {page} للتفاصيل.' if ar else f'First record: **{ref}**. Open {page} to view its details.'
    if len(items) != total:
        return ('هذه قائمة جزئية؛ لا يمكن تأكيد التوزيع الإجمالي حسب الحالة.' if ar else
                'The list is partial; a complete status breakdown cannot be verified.')
    name = 'nameAr' if ar else 'nameEn'
    mapping = {str(row.get('id')):row.get(name) for row in statuses or [] if isinstance(row,dict)}
    counts = Counter()
    for item in items:
        status = item.get('statusObj') or {}
        status = status.get(name) if isinstance(status,dict) else None
        counts[_cell(status or mapping.get(str(item.get('statusId'))), 'غير متاح' if ar else 'Not available')] += 1
    title = f'طلبات الاسترداد حسب الحالة (الإجمالي: {total})' if ar else f'Refund requests by current status (total: {total})'
    return '\n'.join([title, *(f'- {status}: {count}' for status,count in sorted(counts.items()))])


def record_list_answer(
    kind: str,
    data: Any,
    statuses: Any,
    limit: int,
    language: str,
    context: ProfileContext,
) -> str | None:
    refunds = kind == "refunds"
    fines = kind == "pending_fines"
    reference = "applicationNumber" if refunds else "violationNo"
    page = _page(data, reference, context)
    if page is None:
        return None
    total, items = page
    ar = language == "ar"
    unavailable = "غير متاح" if ar else "Not available"
    status_field = "nameAr" if ar else "nameEn"
    status_names = {
        str(row["id"]): row.get(status_field)
        for row in statuses
        if isinstance(row, dict) and row.get("id") is not None
    } if isinstance(statuses, list) else {}
    title = {
        "refunds": ("Refund requests", "طلبات استرداد الرسوم"),
        "violations": ("Violations and fines", "المخالفات والغرامات"),
        "pending_fines": ("Fines awaiting payment", "الغرامات بانتظار الدفع"),
    }[kind][ar]
    if context.is_global_view:
        scope = "العرض الشامل: الملفات المخوّلة لحسابك." if ar else "Global View: your account’s authorized Profiles."
    else:
        profile = _cell(context.active_profile_name, unavailable)
        scope = f"الملف الحالي: **{profile}**." if ar else f"Current Profile: **{profile}**."
    displayed = items[:limit]
    lines = [
        f"## {title}", scope,
        f"الإجمالي: **{total}**" if ar else f"Total: **{total}**",
        f"المعروض: **{len(displayed)} من {total}**." if ar else f"Showing: **{len(displayed)} of {total}**.",
    ]
    if not displayed:
        return "\n".join(lines + ["لا توجد سجلات في هذا النطاق." if ar else "There are no records in this scope."])
    columns = ["رقم الطلب" if refunds else "رقم المخالفة", "المبلغ المستحق (درهم)" if fines else "المبلغ (درهم)", "التاريخ", "الحالة"] if ar else [
        "Refund request number" if refunds else "Violation number", "Amount due (AED)" if fines else "Amount (AED)", "Date", "Status",
    ]
    if context.is_global_view:
        columns.append("الملف" if ar else "Profile")
    lines += ["", "| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for item in displayed:
        if refunds:
            status_object = item.get("statusObj")
            status = status_object.get(status_field) if isinstance(status_object, dict) else None
            status = status or status_names.get(str(item.get("statusId")))
            amount, date = item.get("amount"), item.get("createdOn")
        else:
            status = item.get("statusAr" if ar else "status")
            amount, date = _record_value(item, "fineAmount", "fineAmountDisplay"), _record_value(item, "issuedDate", "issuedTime")
            if fines:
                status = "بانتظار الدفع" if ar else "Pending Payment"
        values = [item[reference], amount, _display_date(date, language), status]
        if context.is_global_view:
            values.append(item.get("profileName"))
        lines.append("| " + " | ".join(_cell(value, unavailable) for value in values) + " |")
    if refunds:
        lines += ["", "عرض القائمة الكاملة في [طلبات الاسترداد](/refund)." if ar else "Open [Refunds](/refund) for the full list."]
    else:
        lines += ["", "عرض القائمة الكاملة في [المخالفات والغرامات](/violations-fines)." if ar else "Open [Violations and Fines](/violations-fines) for the full list."]
    return "\n".join(lines)


BOOK_FIELDS = (
    ("title", "Title", "العنوان"),
    ("authorName", "Author", "المؤلف"),
    ("isbn", "ISBN", "الرقم الدولي المعياري للكتاب"),
    ("versionNumber", "Version", "الإصدار"),
    ("printYear", "Print year", "سنة الطباعة"),
    ("language", "Language", "اللغة"),
    ("subjectCategory", "Subject category", "التصنيف الموضوعي"),
    ("subjectSubCategory", "Subject subcategory", "التصنيف الفرعي"),
    ("nationalDepositoryNo", "National deposit number", "رقم الإيداع الوطني"),
)


def isbn_lookup_answer(isbn: str, result: dict[str, Any], language: str) -> str:
    """Project verified bibliographic fields and preserve their original scripts."""
    rows = successful_data(result)
    ar = language == "ar"
    unavailable = "غير متاح" if ar else "Not available"
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not row.get("isbn") for row in rows
    ):
        return (
            "تعذر التحقق من نتيجة البحث عن الكتاب حالياً. يرجى المحاولة مرة أخرى."
            if ar else "I couldn’t verify the book lookup right now. Please try again."
        )
    heading = f"## ISBN {_cell(isbn, unavailable)}"
    if not rows:
        return f"{heading}\n\n" + (
            "لم يعثر البحث على سجلات مطابقة." if ar else "The lookup returned no matching records."
        )

    lines = [heading, "", f"**السجلات المطابقة: {len(rows)}**" if ar else f"**Matching records: {len(rows)}**"]
    for index, row in enumerate(rows, start=1):
        lines.extend([
            "", f"### السجل {index}" if ar else f"### Record {index}", "",
            "| الحقل | القيمة |" if ar else "| Field | Value |", "|---|---|",
        ])
        for field, en_label, ar_label in BOOK_FIELDS:
            value = row.get(field)
            if field == "language" and isinstance(value, list):
                value = ("، " if ar else ", ").join(v for v in value if isinstance(v, str) and v.strip())
            if type(value) not in (str, int, float) or value == "":
                value = None
            lines.append(f"| {ar_label if ar else en_label} | {_cell(value, unavailable)} |")
    return "\n".join(lines)
