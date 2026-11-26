"""Read-only quote for an application in the authenticated Customer Profile."""
from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
import json
import logging
import re
from typing import Any

import httpx


logger = logging.getLogger(__name__)


def _data(payload: Any) -> dict:
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict) or payload.get("isSuccess") is False or payload.get("success") is False:
        raise ValueError("payment_source_unavailable")
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise ValueError("payment_source_shape")
    return data


def _amount(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("invalid_payment_amount")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("invalid_payment_amount")
    return amount


def _id(value: Any) -> int | None:
    value = str(value)
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,17}", value) else None


def _application_list_match(result, question, previous_question):
    data = _data(result)
    items = (data.get("applicationPage") or {}).get("items")
    if not isinstance(items, list):
        return None
    pattern = r"(?<![A-Z0-9])[A-Z]{2}-[0-9]+-[0-9]+-[0-9]+(?![A-Z0-9])"
    references = set(re.findall(pattern, question.upper()))
    if not references and re.search(r"\b(?:that|this|same)\s+(?:application|request)\b|(?:ذلك الطلب|هذا الطلب|الطلب نفسه)", question, re.I):
        references = set(re.findall(pattern, previous_question.upper()))
    if len(references) != 1:
        return None
    matches = [row for row in items if isinstance(row, dict)
               and str(row.get("applicationNumber") or "").upper() in references]
    return matches[0] if len(matches) == 1 else None


PAYMENT_PREVIEW = "/api/payment-center/service-applications/pay-now/validate"
_PAYMENT_QUERY = re.compile(
    r"\b(?:pay(?:ment|able)?|amount\s+due|how much (?:is|do))\b"
    r"|الدفع|المستحق|المبلغ|السداد|سداد", re.I,
)
_RELATED_PAYMENT_TASK = re.compile(r"\b(?:wallet|refund|receipt)\b|محفظ[هة]|استرداد|إيصال", re.I)


async def read_application_payable(platform, principal, context, tool_name, arguments, result, question, previous_question):
    """Read the same single-order preview used by the portal before checkout."""
    if (not result.get("ok") or not context or context.is_global_view
            or not context.active_profile_id or not principal.umc_token
            or principal.profile_id != context.active_profile_id
            or tool_name not in {"umc.applications", "umc.application_detail", "umc.application_payment_detail"}):
        return None

    try:
        record = (_application_list_match(result["result"], question, previous_question)
                  if tool_name == "umc.applications" else _data(result["result"]))
    except (KeyError, TypeError, ValueError):
        return None
    if not record:
        return None

    record_id = _id(record.get("applicationId"))
    if record_id is None and tool_name != "umc.application_payment_detail":
        record_id = _id(record.get("id"))
    selected_id = record_id if tool_name == "umc.applications" else _id(arguments.get("applicationId"))
    if selected_id is None or (record_id is not None and record_id != selected_id):
        return None
    if record.get("profileId") is not None and str(record["profileId"]) != principal.profile_id:
        return None
    status = str(record.get("applicationStatusNameEn") or record.get("statusEn") or "").strip()
    if tool_name != "umc.application_payment_detail" and status.casefold() != "pending payment":
        return None

    reference = str(record.get("applicationNumber") or "").strip()
    evidence = {"applicationNumber": reference, "payableStatus": "unconfirmed"}
    if status.casefold() == "pending payment":
        evidence["applicationStatus"] = status
    amount = record.get("amount") if tool_name == "umc.application_payment_detail" else record.get("orderAmount")
    currency = str(record.get("currencyCode") or "").upper()
    if amount is not None and re.fullmatch(r"[A-Z]{3}", currency):
        try:
            evidence.update(baseOrderAmount=str(_amount(amount)), currencyCode=currency)
        except (InvalidOperation, ValueError):
            pass

    try:
        preview = _data(await asyncio.wait_for(platform.invoke_swagger_tool(
            "POST", PAYMENT_PREVIEW, {"applicationIds": [selected_id]},
            umc_token=principal.umc_token, request_id=principal.request_id,
        ), timeout=12))
        ids = preview.get("applicationIds")
        if (not isinstance(ids, list) or [_id(item) for item in ids] != [selected_id]
                or str(preview.get("profileId")) != principal.profile_id):
            raise ValueError("payment_preview_unbound")
        if preview.get("canPayNow") is not True:
            return evidence
        currency = str(preview.get("currencyCode") or "").upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("payment_preview_currency_missing")
        return {**evidence, "applicationStatus": "Pending Payment", "payableStatus": "confirmed",
                "currencyCode": currency, "totalPayable": str(_amount(preview.get("totalAmount")))}
    except (TimeoutError, httpx.HTTPError, InvalidOperation, TypeError, ValueError) as exc:
        logger.info("application_payment_quote_unavailable request_id=%s failure=%s",
                    principal.request_id, type(exc).__name__)
        return evidence


def application_payable_reply(question, evidence, language):
    if (not evidence.get("applicationNumber") or not evidence.get("applicationStatus")
            or not _PAYMENT_QUERY.search(question) or _RELATED_PAYMENT_TASK.search(question)):
        return None
    ar = language == "ar"
    reference = evidence["applicationNumber"]
    if evidence.get("payableStatus") == "confirmed":
        amount = evidence["totalPayable"]
        currency = evidence["currencyCode"]
        amount_text = (f"المبلغ الإجمالي المستحق وفق معاينة الدفع: **{amount} {currency}**."
                       if ar else f"Total payable in the portal preview: **{currency} {amount}**.")
    elif evidence.get("baseOrderAmount") is not None:
        amount = evidence["baseOrderAmount"]
        currency = evidence["currencyCode"]
        amount_text = (f"المبلغ الأساسي: **{amount} {currency}**. تعذر التحقق من الإجمالي المستحق."
                       if ar else f"Base order amount: **{currency} {amount}**. The final payable total could not be confirmed.")
    else:
        amount_text = ("تعذر التحقق من إجمالي المبلغ المستحق." if ar else
                       "The payable total could not be confirmed.")
    if ar:
        return (f"الطلب **{reference}** بحالة **بانتظار الدفع**. {amount_text} "
                "افتح الطلب في [طلباتي](/my-requests) واختر «إجراء الدفع». لم يبدأ أي دفع.")
    return (f"Application **{reference}** is **Pending Payment**. {amount_text} "
            "Open it in [My Requests](/my-requests) and choose **Make Payment**. No payment was initiated.")
