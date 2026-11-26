"""Narrow authenticated readers for fields absent from generic summaries."""
import re

from .application_listing import _cell, _date
from .application_payable import _data
from .customer_record_intent import normalize_record_text
from .enquiry_lookup import read_linked_application


def application_update_reference(question):
    text = normalize_record_text(question)
    if not re.search(r"\b(?:last updated|last update|latest update|last modified)\b|اخر (?:تحديث|تعديل)|متي حدث", text):
        return None
    if not re.search(r"\b(?:application|request|stage)\b|الطلب|طلب|مرحله", text):
        return None
    refs = set(re.findall(r"\b[a-z]{1,8}(?:-\d{1,16}){2,5}(?:_\d{1,8})?\b", text))
    refs = {reference for reference in refs if not reference.startswith(("hc-", "vn-"))}
    return next(iter(refs)).upper() if len(refs) == 1 else None


async def application_update(platform, principal, reference, language):
    _, row = await read_linked_application(platform, principal, reference)
    ar = language == "ar"
    link = "[طلباتي](/my-requests)" if ar else "[My Requests](/my-requests)"
    if row is None:
        return ("لم أجد الطلب في الملف المحدد." if ar else "No matching application was found in the selected Profile.") + " " + link
    labels = ("الطلب", "الحالة", "آخر تحديث") if ar else ("Application", "Status", "Last updated")
    missing = "غير معروض" if ar else "Not shown"
    values = (reference, row.get("statusAr" if ar else "statusEn") or row.get("applicationStatusNameAr" if ar else "applicationStatusNameEn"),
              row.get("lastUpdateTime") or row.get("updatedOn") or row.get("modifiedOn"))
    return "\n".join([*(f"- {label}: {_cell(value, missing)}" for label, value in zip(labels, values)), "", link])


def passport_validity_request(question, history, profile):
    text = normalize_record_text(question)
    if re.search(r"\b(?:passport number|document number)\b|رقم جواز", text):
        return False
    if re.search(r"\bpassport\b|جواز السفر", text) and re.search(r"\b(?:valid\w*|expir\w*|issue date)\b|صلاح|انتهاء|اصدار", text):
        return True
    if not re.search(r"\b(?:missing expiry|missing expiry date|does that mean.*valid)\b|عدم وجود تاريخ انتهاء|غياب تاريخ انتهاء", text):
        return False
    turns = [item for item in history if item.event_type in {"user.message", "assistant.message", "customer.passport.binding"}]
    if turns and turns[-1].event_type == "user.message":
        turns.pop()
    if len(turns) < 2 or turns[-2].event_type != "customer.passport.binding" or turns[-1].event_type != "assistant.message":
        return False
    binding = turns[-2].event_json
    return binding.get("profileId") == profile and binding.get("requestId") == turns[-1].event_json.get("requestId")


async def passport_validity(platform, principal, language):
    payload = await platform.invoke_swagger_tool(
        "GET", "/profiles/individual-identity-expiry", {}, umc_token=principal.umc_token, request_id=principal.request_id,
    )
    record = _data(payload)
    ar = language == "ar"
    if record.get("passportRecorded") is not True:
        result = "لم يظهر سجل جواز سفر في الملف الفردي المحدد." if ar else "No passport record was shown in the selected Individual Profile."
    else:
        issue, expiry = (_date(record.get(key)) for key in ("passportIssueDate", "passportExpiryDate"))
        if ar:
            result = "جواز السفر مسجل في الملف الفردي المحدد."
            result += f" تاريخ الإصدار: {issue.date().isoformat()}." if issue else " تاريخ الإصدار غير معروض."
            result += f" تاريخ الانتهاء: {expiry.date().isoformat()}." if expiry else " تاريخ الانتهاء فارغ، وهذا لا يثبت أن الجواز صالح أو منتهٍ."
        else:
            result = "A passport is recorded in the selected Individual Profile."
            result += f" Issue date: {issue.date().isoformat()}." if issue else " The issue date is not shown."
            result += f" Expiry date: {expiry.date().isoformat()}." if expiry else " The expiry date is blank. This does not establish that the passport is valid or expired."
    return result + (" [حسابي](/my-account)" if ar else " [My Account](/my-account)")
