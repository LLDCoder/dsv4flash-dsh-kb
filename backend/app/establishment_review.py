"""My Account establishment review status, loaded for the authenticated user."""
import re

from .application_listing import _cell
from .application_payable import _data
from .customer_record_intent import normalize_record_text

INITIAL = re.compile(
    r"(?=.*\b(?:my|i)\b)(?=.*\b(?:profiles?|establishments?)\b).*\bunder review\b(?: in my account)?"
    r"|(?:هل لدي|أي من).*(?:ملف|منشأة|منشآتي).*قيد المراجعة.*",
    re.I,
)
FOLLOW_UP = re.compile(
    r"(?:has|is) (?:that|the same) establishment (?:been )?(?:approved|rejected|under review).*"
    r"|هل (?:تمت الموافقة|تمت موافقة|اعتُمدت|تم اعتماد).*تلك المنشأة|هل.*تلك المنشأة.*قيد المراجعة",
    re.I,
)
# Same documented review-state codes and labels as Customer Portal My Account.
STATUSES = {
    "1": ("Pending Completion", "بانتظار الإكمال"),
    "2": ("Under Review", "قيد المراجعة"),
    "3": ("Approved", "موافق عليه"),
    "4": ("Rejected", "مرفوض"),
    "5": ("Expired", "منتهي الصلاحية"),
    "6": ("Suspended", "موقوف"),
}


def establishment_request(text, history, user):
    normalized = normalize_record_text(text)
    review = re.search(r"\breview status\b|حاله المراجعه", normalized)
    if re.search(r"\b(?:apply|start a new application)\b.*\bunder review\b|بدء طلب.*قيد المراجعه", normalized):
        mode = "eligibility"
    elif INITIAL.fullmatch(text.strip(" .!?؟")):
        return "list", None
    elif review or FOLLOW_UP.fullmatch(text.strip(" .!?؟")):
        mode = "follow"
    else:
        return None
    turns = [event for event in history if event.event_type in {"user.message", "assistant.message", "establishment.review.binding"}]
    if turns and turns[-1].event_type == "user.message":
        turns.pop()
    if len(turns) < 2 or turns[-1].event_type != "assistant.message" or turns[-2].event_type != "establishment.review.binding":
        return ("named", normalized) if review else None
    binding = turns[-2].event_json
    if binding.get("userId") != user or binding.get("requestId") != turns[-1].event_json.get("requestId"):
        return ("named", normalized) if review else None
    return ("named", normalized) if review and binding.get("keys") else (mode, binding.get("keys") or [])


async def read_establishment_reviews(platform, principal):
    identity = _data(await platform.invoke_swagger_tool(
        "GET", "/profiles/establishment-review", {}, umc_token=principal.umc_token, request_id=principal.request_id,
    ))
    profiles = identity.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError("establishment_inventory_invalid")
    rows = {}
    for row in profiles:
        if row.get("kind") != "establishment":
            continue
        key = str(row.get("profileId") or "")
        if not key or key in rows:
            raise ValueError("establishment_identity_invalid")
        status = row.get("reviewStatus")
        status = (status.get("code") or status.get("id") or status.get("nameEn")) if isinstance(status, dict) else status
        code = str(status or "")
        for candidate, names in STATUSES.items():
            if any(normalize_record_text(str(status or "")).replace("_", " ") == normalize_record_text(name) for name in names):
                code = candidate
                break
        rows[key] = (code, row.get("nameEn"), row.get("nameAr"), STATUSES.get(code), row.get("selectable"))
    return rows


def establishment_reply(rows, query, language):
    mode, keys = query
    ar = language == "ar"
    link = "[حسابي](/my-account)" if ar else "[My Account](/my-account)"
    missing = "غير متاح" if ar else "Not available"
    if mode == "named":
        query = keys
        keys = [key for key, (_, en, arabic, _, _) in rows.items() if any(
            re.search(r"(?<!\w)" + re.escape(normalize_record_text(name)) + r"(?!\w)", query) for name in (en, arabic) if name
        )]
        if len(keys) != 1:
            return (("حدد اسم منشأة واحدة كما يظهر في حسابي." if ar else "Specify one establishment by its name in My Account.") + " " + link, [])
    if mode == "list":
        keys = [key for key, row in rows.items() if row[0] == "2"]
        if not keys:
            if any(row[3] is None for row in rows.values()):
                text = "تعذر التحقق من حالة بعض المنشآت." if ar else "Some establishment statuses could not be verified."
            else:
                text = "لا توجد ملفات منشآت قيد المراجعة في حسابك." if ar else "There are no establishment profiles under review in your account."
            return f"{text} {link}", []
        header = f"ملفات المنشآت قيد المراجعة في حسابك: {len(keys)}." if ar else f"Establishment profiles under review in your account: {len(keys)}."
    elif not keys:
        text = "اذكر اسم المنشأة التي تريد الاستفسار عنها." if ar else "Please specify which establishment you mean."
        return f"{text} {link}", []
    elif mode == "named":
        header = "حالة مراجعة المنشأة في حسابي:" if ar else "Establishment review status in My Account:"
    else:
        header = "الحالة الحالية للمنشآت المذكورة في الرد السابق:" if ar else "Current status of the establishments listed in the previous reply:"
    shown = [key for key in keys[:20] if key in rows]
    fields = []
    for key in shown:
        _, en, arabic, labels, selectable = rows[key]
        name = (arabic or en) if ar else (en or arabic)
        fields.append(f"- {_cell(name, missing)} · {_cell(labels[1 if ar else 0] if labels else None, missing)}")
    if mode == "eligibility":
        if len(shown) == 1 and rows[shown[0]][4] is False:
            fields.append("لا يعرض محدد الملفات هذه المنشأة كملف يمكن اختياره الآن، لذلك لا يمكن بدء طلب باسمها من الجلسة الحالية." if ar else
                          "This establishment is not available in the Profile selector. The current session cannot start an application on its behalf.")
        else:
            fields.append("تحقق من توفر الخدمة في ملف المنشأة المحدد. حالة المراجعة وحدها لا تثبت أهلية تقديم طلب جديد." if ar else
                          "Check the service in the selected establishment Profile. Review status alone does not establish eligibility to start a new application.")
    if len(shown) < len(keys):
        fields.append("يعرض الرد السجلات المتاحة فقط. راجع القائمة الكاملة في حسابي." if ar else "This reply shows the available records only. See the full list in My Account.")
    return "\n".join([header, "", *fields, "", link]), shown
