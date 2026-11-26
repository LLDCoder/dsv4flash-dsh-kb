"""Read the exact issued document in the selected Customer Profile."""
import re
from unicodedata import decimal
import httpx

from .application_listing import _cell, _date
from .application_payable import _data
from .customer_record_intent import normalize_record_text

PAGE = "/permits-license"
REFERENCE = r"(?:[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+|[0-9]{5,20})"
TYPED = re.compile(
    rf"(?:\b(?:licen[cs]e|permit)(?:\s+(?:number|no\.?))?"
    rf"|(?:رقم )?(?:الترخيص|الرخصه|التصريح|للترخيص|للرخصه|للتصريح|لرخصه|رخصه|ترخيص)(?: الصادره?)?(?: رقم)?)"
    rf"\s*[:#]?\s*({REFERENCE})(?![\w-])", re.I,
)
READ = re.compile(
    r"\b(?:status|validity|valid|expir\w*|effective|dates?|actions?|warning|match\w*|found|lookup|find|check|visible)\b"
    r"|الحاله|حاله|السريان|الصلاحيه|ينتهي|انتهاء|اجراءات|تحذير|تنبيه|انذار|تطابق|مطابق|يطابق|تحقق|ابحث|يظهر", re.I,
)
RENEWAL_GUIDANCE = re.compile(
    r"\brenew\w*\b|تجديد",
    re.I,
)
ACTIONS = re.compile(r"\b(?:actions?|pending actions?|to do)\b|اجراءات|المهام المطلوبه", re.I)
WARNING = re.compile(r"\b(?:warning|reminder|red)\b|تنبيه|تحذير|انذار|الاحمر", re.I)
EXPIRY = re.compile(r"\bexpir\w*\b|انتهاء|تنتهي|ينتهي|الصلاحيه", re.I)
BARE_NUMBER = re.compile(r"(?<![\w-])[0-9]{5,20}(?![\w-])")
FOLLOWUP = re.compile(r"\b(?:this|that|same|it|its)\b|نفس|هذا|هذه|ذلك|تلك|لها|له|صلاحيتها", re.I)
WRITE = re.compile(r"^(?:please\s+)?(?:renew|cancel|pay|change|modify|download|transfer)\b|^(?:جدد|ألغ|ادفع|عدّل|نزّل|انقل)\b", re.I)
STATUSES = {
    "201": ("Active", "نشط"), "ACTIVE": ("Active", "نشط"),
    "202": ("Expired", "منتهٍ"), "EXPIRED": ("Expired", "منتهٍ"),
    "203": ("Cancelled", "ملغى"), "CANCELLED": ("Cancelled", "ملغى"),
    "204": ("Suspended", "موقوف"), "SUSPENDED": ("Suspended", "موقوف"), "DISABLED": ("Suspended", "موقوف"),
    "205": ("Expire Soon", "ينتهي قريباً"), "EXPIRE_SOON": ("Expire Soon", "ينتهي قريباً"),
}


def issued_license_query(question, history, profile_id):
    normalized = normalize_record_text(question)
    normalized = "".join(str(decimal(char)) if char.isdecimal() else char for char in normalized)
    renewal = bool(RENEWAL_GUIDANCE.search(normalized))
    warning = bool(WARNING.search(normalized))
    ask_actions = renewal or bool(ACTIONS.search(question) or ACTIONS.search(normalized))
    if re.search(r"\bissued licen[cs]es\b|الرخص الصادره|التراخيص الصادره", normalized) and re.search(
            r"\b(?:see|list|show|view|visible)\b|رؤيتها|اعرض|الظاهره", normalized) and not WRITE.search(question):
        return None, False, False
    if WRITE.search(question.lstrip()) or not (READ.search(normalized) or renewal or warning):
        return None
    candidates = {number.upper() for number in TYPED.findall(normalized)}
    date_and_actions = re.search(r"\b(?:expir\w*|validity|effective)\b|انتهاء|صلاحيه|سريان", normalized) and re.search(
        r"\b(?:status|action\w*|warning|reminder)\b|الحاله|اجراءات|تنبيه", normalized,
    ) and not re.search(r"\b(?:applications?|transactions?|payment|passport|id card)\b|معامله|جواز|هويه", normalized)
    in_profile = re.search(r"\bvisible in (?:my|the) (?:selected )?individual profile\b|يظهر .*ملفي الفردي", normalized)
    if not candidates and (date_and_actions or in_profile or (warning and EXPIRY.search(normalized))):
        # A single displayed document number can be resolved only in the current Profile.
        candidates = set(BARE_NUMBER.findall(normalized))
    if candidates:
        if len(candidates) == 1:
            number = candidates.pop()
            if any(ch.isdigit() for ch in number) and not re.fullmatch(r"(?:ML|MC|FM|HC)-\d+-\d+-\d+",number):
                return number, ask_actions, warning
        return None
    if (not (FOLLOWUP.search(normalized) or renewal) or BARE_NUMBER.search(normalized) or
            re.search(r"\b(?:another|different)\b|رخصه اخري|ترخيص اخر", normalized)):
        return None
    turns = [e for e in history if e.event_type in {"user.message", "assistant.message", "license.record.binding"}]
    if turns and turns[-1].event_type == "user.message":
        turns.pop()
    if len(turns) < 2 or turns[-1].event_type != "assistant.message" or turns[-2].event_type != "license.record.binding":
        return None
    binding = turns[-2].event_json
    number = str(binding.get("number") or "")
    if binding.get("profileId") == profile_id and binding.get("requestId") == turns[-1].event_json.get("requestId") and re.fullmatch(REFERENCE,number):
        return number, ask_actions, warning
    return None


def _matches(row, number):
    return number in {str(row.get(key) or "").strip().upper() for key in ("showLicenseNumber", "licensePermitNo")}


async def read_issued_license(platform, principal, query, *, include_service=False):
    number, ask_actions, explain_warning = query
    async def read(method, path, parameters=None):
        return await platform.invoke_swagger_tool(
            method, path, parameters, umc_token=principal.umc_token, request_id=principal.request_id,
        )
    page = _data(await read("POST", "/api/licenses-permits/query", {
        **({"keyword": number} if number else {}), "statuses": [], "documentTypes": [], "pageIndex": 1,
        "pageSize": 50, "sortDirection": 0,
    }))
    rows, count = page.get("items"), page.get("total")
    if not isinstance(rows,list) or type(count) is not int or len(rows) != min(count, 50) or any(not isinstance(row,dict) for row in rows):
        raise ValueError("invalid_license_query_page")
    if any(row.get("profileId") is not None and str(row["profileId"]) != principal.profile_id for row in rows):
        raise PermissionError("license_profile_mismatch")
    if number is None:
        return (count, rows)
    if count != len(rows):
        raise ValueError("issued_license_query_not_complete")
    matches = [row for row in rows if _matches(row,number)]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("ambiguous_license_identity")
    record = matches[0]
    if record.get("profileId") is not None and str(record["profileId"]) != principal.profile_id:
        raise PermissionError("license_profile_mismatch")
    if include_service:
        service = {}
        reference = str(record.get("applicationNo") or "")
        if re.fullmatch(r"[A-Z]{1,8}(?:-[0-9]{1,16}){2,5}(?:_[0-9]{1,8})?", reference):
            try:
                applications = _data(await read("POST", "/api/MyRequest/ApplicationPage", {
                    "pageIndex": 1, "pageSize": 20, "keyword": reference,
                })).get("applicationPage") or {}
                rows = applications.get("items") or []
                linked = [row for row in rows if isinstance(row, dict) and row.get("applicationNumber") == reference
                          and str(row.get("profileId") or principal.profile_id) == principal.profile_id
                          and str(row.get("serviceId")) == str(record.get("serviceId"))]
                if len(linked) == 1:
                    service = {key: linked[0].get(key) for key in ("serviceNameEn", "serviceNameAr")}
            except (httpx.HTTPError, TypeError, ValueError):
                pass
        record = {**record, "verifiedService": service}
    actions = None
    if ask_actions or explain_warning:
        body = await read("GET", "/api/licenses-permits/action-needed")
        if isinstance(body,dict) and body.get("isSuccess") is True and isinstance(body.get("data"),list):
            actions = [item for item in body["data"] if isinstance(item,dict) and _matches(item,number)]
            if any(item.get("profileId") is not None and str(item["profileId"]) != principal.profile_id for item in actions):
                raise PermissionError("license_action_profile_mismatch")
    document_id = str(record.get("documentId") or "")
    document_type = record.get("documentType")
    if ask_actions and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", document_id) and document_type in {"LICENSE", "PERMIT"}:
        try:
            decision = _data(await read("POST", "/api/licenses-permits/actions/validate", {
                "documentId": document_id, "documentType": document_type, "action": "RENEW", "licenseReference": number,
            }))
            if type(decision.get("isAllowed")) is bool:
                record = {**record, "renewalAllowed": decision["isAllowed"]}
        except (httpx.HTTPError, TypeError, ValueError):
            pass
    return record, actions


def issued_license_reply(result, query, language):
    number, ask_actions, explain_warning = query
    ar = language == "ar"
    link = "المصدر: [التراخيص والتصاريح](/permits-license)." if ar else "Source: [Licenses & Permits](/permits-license)."
    if number is None:
        count, rows = result
        items = [row for row in rows if row.get("documentType") == "LICENSE"]
        if not items and count == len(rows):
            return ("لا توجد تراخيص صادرة في الملف المحدد." if ar else "No issued licences are visible in the selected Profile.") + " " + link
        title = ("التراخيص الصادرة الظاهرة في الملف المحدد:" if ar else "Issued licences visible in the selected Profile:")
        listed = [f"- {_cell(row.get('showLicenseNumber') or row.get('licensePermitNo'), '—')} · {_cell(row.get('documentName'), '—')}" for row in items]
        if count != len(rows):
            listed.append("تُعرض الصفحة الأولى فقط." if ar else "Showing the first page only.")
        return "\n".join([title, *listed, "", link])
    if result is None:
        lines = [f"لم أجد ترخيصًا يطابق **{number}** في الملف المحدد." if ar else
                 f"No issued licence matches **{number}** in the selected Profile."]
        if ask_actions:
            lines.append(
                "افتح قسم التراخيص والتصاريح وتحقق من أنك تستخدم الملف الذي يحتوي على الرخصة. تظهر خيارات التجديد في سجل الرخصة إذا كانت متاحة."
                if ar else "Open Licenses & Permits and check that you are using the Profile that holds the licence. Any renewal options appear on the licence record."
            )
        return "\n\n".join([*lines, link])
    record, actions = result
    code = str(record.get("status") or "").upper()
    status = STATUSES.get(code, ("Unverified", "غير مؤكد"))[int(ar)]
    unavailable = "غير متاح" if ar else "Not available"
    title = _cell(record.get("nameAr" if ar else "nameEn") or record.get("documentName"),unavailable)
    effective = _date(record.get("effectiveDate"))
    expiry = _date(record.get("expireDate"))
    start, end = (date.date().isoformat() if date else unavailable for date in (effective,expiry))
    if ar:
        lines = [f"الترخيص **{number}** — {title}", f"الحالة: **{status}**", f"تاريخ السريان: {start}", f"تاريخ الانتهاء: {end}"]
    else:
        lines = [f"License **{number}** — {title}", f"Status: **{status}**", f"Effective date: {start}", f"Expiry date: {end}"]
    if isinstance(service := record.get("verifiedService"), dict):
        name = service.get("serviceNameAr" if ar else "serviceNameEn") or service.get("serviceNameEn")
        lines.append(("الخدمة: " if ar else "Service: ") + _cell(name, unavailable))
    if explain_warning:
        alert = (actions[0].get("expireLabel") if actions and len(actions) == 1 else None)
        if isinstance(alert, str) and alert.strip():
            lines.append(("تنبيه البوابة: " if ar else "Portal warning: ") + _cell(alert, unavailable))
        if code in {"202", "EXPIRED"}:
            lines.append("يشير التنبيه إلى أن الترخيص منتهي الصلاحية." if ar else "The expiry warning indicates that this licence has expired.")
        elif code in {"205", "EXPIRE_SOON"}:
            lines.append("يشير التنبيه إلى قرب انتهاء الترخيص. راجع خيارات التجديد في البوابة." if ar else
                         "The warning means the license is approaching expiry. Check the renewal options in the portal.")
        lines.append("سجل الترخيص لا يحدد مدة ظهور التنبيه." if ar else
                     "The license record does not specify how far in advance the warning appears.")
    if ask_actions:
        action_names = {"RENEW": ("Renew", "تجديد"), "DOWNLOAD": ("Download", "تنزيل"),
                        "CANCEL": ("Cancel", "إلغاء"), "MODIFY": ("Modify", "تعديل"),
                        "TRANSFER": ("Transfer", "نقل"), "PARTNER_MANAGEMENT": ("Manage partners", "إدارة الشركاء")}
        codes = [entry.get("action") for entry in (record.get("allowedActions") or []) if isinstance(entry, dict)]
        visible = [action_names[code][int(ar)] for code in dict.fromkeys(codes) if code in action_names]
        if visible:
            lines.append(("الإجراءات المتاحة: " if ar else "Available actions: ") + ("، " if ar else ", ").join(visible) + ".")
        allowed = record.get("renewalAllowed")
        if type(allowed) is bool:
            messages = (
                ("أكّد فحص البوابة أن التجديد متاح. افتح سجل الرخصة واختر «تجديد». لا يعرض هذا الفحص رسوم التجديد." if ar else
                 "The portal confirms renewal is available. Open the record in Licenses & Permits and choose Renew. This check does not show renewal fees.")
                if allowed else ("أكّد فحص البوابة أن التجديد غير متاح في حالة هذا الترخيص الحالية." if ar else
                                 "The portal confirms renewal is unavailable for the current status of this licence.")
            )
            lines.append(messages)
        if actions is None:
            note = "تعذر التحقق من قائمة الإجراءات المطلوبة." if ar else "The Action Needed list could not be verified."
        elif not actions:
            note = "لا يظهر هذا الترخيص في قائمة الإجراءات المطلوبة حالياً." if ar else "This license has no entry in Action Needed."
        else:
            note = "يظهر الترخيص في قائمة الإجراءات المطلوبة. افتح القائمة للتحقق من الخيارات المتاحة." if ar else "This license is listed in Action Needed. Open that list to see the available options."
        lines.append(note)
    return "\n\n".join([*lines,link])
