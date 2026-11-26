"""Read-only projection of the authenticated Customer Payments page."""
import asyncio
import re
from datetime import timezone
from decimal import Decimal, InvalidOperation
from unicodedata import decimal

import httpx

from .application_listing import _date, _display_date
from .application_payable import _data
from .customer_record_intent import normalize_record_text

TRANSACTIONS = "/api/payment-center/transactions"
PAYMENTS_PAGE = "/payments"
REFUND_ELIGIBILITY = "/api/Refund/CheckEligibility"
MAX_COMPARISON = 10
_REFERENCE = re.compile(r"(?<![\w-])(?:\d{12,24}|[A-Z]{2,12}(?:-[A-Z]{2,12}){1,3}-[0-9]{1,20})(?![\w-])", re.I)
_PAYMENT = re.compile(r"\b(?:payments?|transactions?|receipts?)\b|دف[ع]|معامل[ةات]|إيصال", re.I)
_SHARED_OBLIGATION = re.compile(
    r"\b(?:same|shared|common)\s+(?:obligation|charge|invoice|payment|order)\b"
    r"|(?:نفس|لنفس)\s+(?:المستحق|الالتزام|الفاتوره|الطلب)", re.I,
)
_LATEST = re.compile(r"\b(?:latest|most recent|last)\b|أحدث|آخر", re.I)
_FOLLOWUP = re.compile(r"\b(?:that|this|same|it|its|receipt)\b|نفس|هذه|تلك|ذلك|ايصال", re.I)
_OTHER_INTENT = re.compile(
    r"\b(?:refunds?|retry|reverse|chargeback|reconcile|bulk|batch|recharge|export|submit|send|upload|switch)\b"
    r"|\b(?:pay|download|cancel|change)\s+(?:it|this|that|the|my|now|a)\b"
    r"|استرداد|إلغاء|إعادة المحاولة|تحميل|تنزيل|تصدير", re.I,
)
_REFUND_AMOUNT = re.compile(r"\b(?:refundable amount|full or partial refund|refund.*(?:full|partial))\b|المبلغ القابل للاسترداد|الاسترداد كامل ام جزئي", re.I)
_DUPLICATE_REFUND = re.compile(
    r"(?=.*\bduplicate\b)(?=.*\brefund\b)(?=.*\b(?:which|eligib\w*|can|qualif\w*)\b)"
    r"|(?=.*استرداد)(?=.*تكرار)(?=.*(?:اي|اهلي|يمكن|يحق))", re.I,
)
_REFUND_WRITE = re.compile(r"^(?:please\s+)?(?:submit|file|initiate|start|process|issue)\b|^(?:قدم|ارسل|انشا|نفذ|ابدا)", re.I)
_COMPLETED_STATUS = 3
_PAYMENT_TYPE = 2
_PAYMENT_STATUS = {
    "1": ("Pending", "قيد الانتظار"), "2": ("Processing", "قيد المعالجة"),
    "3": ("Completed", "مكتمل"), "4": ("Failed", "فشل"),
    "5": ("Pending Completed", "بانتظار الإكمال"),
    "6": ("Refund in Progress", "الاسترداد قيد المعالجة"),
    "7": ("Refund Completed", "اكتمل الاسترداد"),
}


def transaction_request(question, history, profile_id):
    text = normalize_record_text(question)
    text = "".join(str(decimal(char)) if char.isdecimal() else char for char in text)
    text = re.sub(r"(?<![\w-])و(?=[0-9])", "و ", text)
    refs = tuple(dict.fromkeys(value.upper() for value in _REFERENCE.findall(text)))
    if question.lstrip().startswith("/"):
        return None
    if _DUPLICATE_REFUND.search(text) and not _REFUND_WRITE.search(text):
        if 2 <= len(refs) <= MAX_COMPARISON:
            return ("compare_eligibility", refs)
        if not refs:
            refs = _bound_transaction_numbers(history, profile_id)
            if len(refs) >= 2:
                return ("compare_eligibility", refs)
        return None
    if _REFUND_AMOUNT.search(text) and not _REFUND_WRITE.search(text):
        candidates = refs or _bound_transaction_numbers(history, profile_id)
        return ("refund_amount", candidates[0]) if len(candidates) == 1 else None
    if _OTHER_INTENT.search(question):
        return None
    if 2 <= len(refs) <= MAX_COMPARISON and (_PAYMENT.search(question) or _SHARED_OBLIGATION.search(text)):
        return ("compare", refs)
    if _PAYMENT.search(question):
        if len(refs) == 1:
            return ("exact", refs[0])
        if not refs and _LATEST.search(question) and not re.search(
            r"\b(?:payments|transactions|successful transactions only)\b", question, re.I
        ):
            return ("latest", "")
    if refs or not _PAYMENT.search(question) or not _FOLLOWUP.search(text):
        return None
    refs = _bound_transaction_numbers(history, profile_id)
    if len(refs) == 1:
        return ("exact", refs[0])
    if refs:
        return ("compare", refs)
    return None


def _bound_transaction_numbers(history, profile_id):
    # Bind an immediate follow-up only to the preceding assistant turn's
    # verified lookup in this Profile, never to a prior free-text answer.
    events = [event for event in history
              if event.event_type in {"user.message", "assistant.message", "payment.transaction.binding"}]
    if events and events[-1].event_type == "user.message":
        events.pop()
    if len(events) < 2 or events[-1].event_type != "assistant.message":
        return ()
    recent = events[-2]
    marker = recent.event_json
    if (recent.event_type == "payment.transaction.binding"
            and marker.get("requestId") == events[-1].event_json.get("requestId")
            and marker.get("profileId") == profile_id):
        references = marker.get("transactionNos", [marker.get("transactionNo")])
        if (isinstance(references, list) and 1 <= len(references) <= MAX_COMPARISON
                and all(isinstance(value, str) and _REFERENCE.fullmatch(value) for value in references)):
            return tuple(dict.fromkeys(references))
    return ()


async def read_transaction(platform, principal, selection):
    async def read(path, parameters=None):
        return _data(await platform.invoke_swagger_tool(
            "GET", path, parameters, umc_token=principal.umc_token, request_id=principal.request_id
        ))

    mode, number = selection
    params = {"pageIndex": 1, "pageSize": 1 if mode == "latest" else 20,
              "sortBy": "createdOn", "sortDirection": 1}
    if number:
        params["keyWord"] = number
    page = await read(TRANSACTIONS, params)
    rows = page.get("items")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("unexpected_payments_page")
    if mode == "latest":
        rows = rows[:1]
    else:
        rows = [row for row in rows if str(row.get("transactionNo")) == number]
    if not rows:
        return None
    if len(rows) != 1 or not _REFERENCE.fullmatch(str(rows[0].get("transactionNo") or "")):
        raise ValueError("unverified_transaction_identity")

    row = rows[0]
    number = str(row["transactionNo"])
    if row.get("profileId") is not None and str(row["profileId"]) != principal.profile_id:
        raise PermissionError("mismatched_transaction_profile")
    try:
        detail = await read(f"{TRANSACTIONS}/{number}")
    except (httpx.HTTPError, ValueError, TypeError):
        detail = {}
    detail_record = detail.get("transaction")
    if (not isinstance(detail_record, dict) or str(detail_record.get("transactionNo")) != number
            or detail_record.get("profileId") is not None and str(detail_record["profileId"]) != principal.profile_id):
        detail = {}
    return row, detail


def transaction_summary(row, language):
    ar = language == "ar"
    number = row["transactionNo"]
    status_code = str(row.get("statusId") or "")
    status_object = row.get("statusObj")
    status_object = status_object if isinstance(status_object, dict) else {}
    status = (_PAYMENT_STATUS.get(status_code) or (
        status_object.get("nameEn") or "Unverified",
        status_object.get("nameAr") or "غير مؤكدة",
    ))[int(ar)]
    try:
        amount = Decimal(str(row.get("amount")))
        transaction_type = row.get("transactionTypeObj")
        type_id = transaction_type.get("id") if isinstance(transaction_type, dict) else row.get("transactionTypeId")
        # Match the debit/credit sign rendered by the Payments table.
        sign = "+" if str(type_id) in {"1", "4"} else "-" if type_id is not None else ""
        money = f"{sign}{abs(amount):,.2f}" if amount.is_finite() else ""
    except InvalidOperation:
        money = ""
    currency = str(row.get("currencyCode") or row.get("currency") or "AED").upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = ""
    amount_text = f"{currency} {money}".strip() if money else ("غير مؤكد" if ar else "Unverified")
    date = str(row.get("completedAt") or "").strip()
    head = (f"المعاملة {number} — الحالة: {status}، المبلغ: {amount_text}."
            if ar else f"Transaction {number} — Status: {status}. Amount: {amount_text}.")
    return head + (f" ({date})" if date else "")


def transaction_reply(result, language):
    ar = language == "ar"
    if result is None:
        return (
            "لم أجد المعاملة في [المدفوعات](/payments) ضمن الملف المحدد."
            if ar else "No matching transaction was found in [Payments](/payments) for the selected profile."
        )
    row, detail = result
    receipt = detail.get("receipt") if isinstance(detail.get("receipt"), dict) else {}
    receipt_status = str(receipt.get("status") or "")
    if detail.get("hasReceipt") is True or receipt_status == "3":
        receipt_text = ("الإيصال متاح. افتح المدفوعات، وابحث عن رقم المعاملة، ثم اختر تنزيل الإيصال."
                        if ar else "The receipt is available. In Payments, search for the transaction number and select Download Receipt on its row.")
    elif receipt_status == "2":
        receipt_text = "الإيصال قيد الإنشاء." if ar else "The receipt is still being generated."
    elif receipt_status == "4":
        receipt_text = "تعذر إنشاء الإيصال." if ar else "Receipt generation failed."
    elif detail.get("hasReceipt") is False:
        receipt_text = (
            "الإيصال غير متاح حالياً، ولم تعرض تفاصيل المعاملة سبباً. راجع المعاملة في المدفوعات أو استخدم الدعم الرسمي في البوابة."
            if ar else "The receipt is currently unavailable. The transaction detail does not give a reason. Check the transaction in Payments or use the portal's official support channel."
        )
    else:
        receipt_text = ("لم أتمكن من تأكيد توفر الإيصال." if ar else "Receipt availability could not be confirmed.")
    return transaction_summary(row, language) + "\n\n" + receipt_text + (" [المدفوعات](/payments)" if ar else " [Payments](/payments)")


def transaction_refund_amount_reply(result, language):
    if result is None:
        return transaction_reply(None, language)
    row, detail = result
    ar = language == "ar"
    tx = detail.get("transaction") or {}
    start = transaction_summary({**row, **tx}, language)
    try:
        original = abs(Decimal(str(tx.get("amount", row.get("amount")))))
        limit = Decimal(str(tx.get("refundableAmount", row.get("refundableAmount"))))
        if not original.is_finite() or not limit.is_finite() or not 0 <= limit <= original:
            raise InvalidOperation
    except (InvalidOperation, TypeError):
        result = ("لم تعرض البوابة مبلغًا قابلًا للاسترداد لهذا السجل." if ar else
                  "The Payments record does not show a refundable amount for this transaction.")
    else:
        coverage = ("كامل" if ar else "full") if limit == original else ("جزئي" if ar else "partial") if limit else ("لا يوجد مبلغ قابل للاسترداد" if ar else "no refundable balance")
        result = (f"المبلغ الأصلي: {original:,.2f}، المبلغ القابل للاسترداد: {limit:,.2f} ({coverage}). المبلغ النهائي يخضع لمراجعة طلب الاسترداد." if ar else
                  f"Original amount: {original:,.2f}. Refundable amount: {limit:,.2f} ({coverage}). The final amount depends on review of the refund request.")
    return "\n\n".join([start, result, "[المدفوعات](/payments)" if ar else "[Payments](/payments)"])


async def read_transaction_comparison(platform, principal, selection):
    mode, numbers = selection
    results = await asyncio.gather(
        *(read_transaction(platform, principal, ("exact", number)) for number in numbers),
        return_exceptions=True,
    )
    references = []
    for result in results:
        if not isinstance(result, tuple):
            continue
        transaction = result[1].get("transaction")
        if isinstance(transaction, dict) and isinstance(transaction.get("referenceNumber"), str):
            reference = transaction["referenceNumber"].strip()
            if reference:
                references.append(reference)
    shared_reference = references[0] if len(references) == len(numbers) and len(set(references)) == 1 else None
    eligible = None
    if mode == "compare_eligibility" and shared_reference:
        try:
            data = _data(await platform.invoke_swagger_tool(
                "POST", REFUND_ELIGIBILITY, {"referenceNumber": shared_reference, "transactionNos": list(numbers)},
                umc_token=principal.umc_token, request_id=principal.request_id,
            ))
            eligible = data["refund"] if type(data.get("refund")) is bool else None
        except (TimeoutError, httpx.HTTPError, TypeError, ValueError):
            pass
    return results, shared_reference, eligible


def transaction_comparison_reply(selection, comparison, language):
    mode, numbers = selection
    results, shared_reference, eligible = comparison
    ar = language == "ar"
    lines = []
    verified = []
    for number, result in zip(numbers, results, strict=True):
        if isinstance(result, tuple):
            lines.append(transaction_summary(result[0], language))
            verified.append(number)
        elif result is None:
            lines.append(f"لم أجد المعاملة {number} ضمن الملف المحدد." if ar else
                         f"Transaction {number} was not found in the selected profile.")
        else:
            lines.append(f"تعذر التحقق من المعاملة {number} ضمن الملف المحدد." if ar else
                         f"Transaction {number} could not be verified in the selected profile.")
    if shared_reference:
        lines.append(f"المرجع المشترك في سجلات الدفع: **{shared_reference}**." if ar else
                     f"Shared reference in the payment records: **{shared_reference}**.")
    else:
        lines.append("تعذر تأكيد ارتباط المعاملات بالمرجع نفسه." if ar else
                     "A shared reference could not be confirmed.")
    if mode == "compare_eligibility":
        if eligible is False:
            lines.append("فحص الأهلية في البوابة لم يجد دفعة مؤهلة للاسترداد لهذا المرجع." if ar else
                         "The portal eligibility check found no refundable payment for this reference.")
        elif eligible is True:
            lines.append("تسمح البوابة بطلب الاسترداد لهذا المرجع، لكنها لم تحدد أي معاملة مؤهلة بسبب تكرار الدفع." if ar else
                         "The portal reports refund eligibility for this reference, but does not identify a specific transaction as a duplicate payment.")
        else:
            lines.append("تعذر التحقق من أهلية الاسترداد من البوابة." if ar else
                         "Refund eligibility could not be verified from the portal.")
    lines.append("[المدفوعات](/payments)" if ar else "[Payments](/payments)")
    return "\n\n".join(lines), verified


async def read_latest_completed_payment(platform, principal):
    """Find the newest completed payment from the selected Profile's full page set."""
    rows = {}
    total = None
    for page_index in range(1, 11):
        page = _data(await platform.invoke_swagger_tool(
            "GET", TRANSACTIONS, {
                "pageIndex": page_index, "pageSize": 50, "sortBy": "createdOn", "sortDirection": 1,
                "statusId": _COMPLETED_STATUS, "transactionTypeId": _PAYMENT_TYPE,
            },
            umc_token=principal.umc_token, request_id=principal.request_id,
        ))
        count = page.get("total")
        items = page.get("items")
        if (type(count) is not int or not 0 <= count <= 500 or not isinstance(items, list)
                or (total is not None and count != total) or len(rows) + len(items) > count
                or (not items and len(rows) < count)):
            raise ValueError("incomplete_payment_page")
        total = count
        for row in items:
            ref = str(row.get("transactionNo", "")) if isinstance(row, dict) else ""
            if not _REFERENCE.fullmatch(ref) or ref in rows:
                raise ValueError("invalid_or_duplicate_payment")
            if row.get("profileId") is not None and str(row["profileId"]) != principal.profile_id:
                raise PermissionError("mismatched_payment_profile")
            rows[ref] = row
        if len(rows) == total:
            break
    if len(rows) != total:
        raise ValueError("incomplete_payment_history")

    completed = []
    for row in rows.values():
        if str(row.get("statusId")) != str(_COMPLETED_STATUS):
            continue
        # A non-payment credit can use the same status. Match the portal's
        # Payment transaction type before reporting a payment.
        kind = row.get("transactionTypeObj")
        kind_id = kind.get("id") if isinstance(kind, dict) else row.get("transactionTypeId")
        if str(kind_id) != str(_PAYMENT_TYPE):
            continue
        completed_on = _date(row.get("completedAt"))
        if completed_on is None:
            raise ValueError("completed_payment_without_timestamp")
        completed.append((completed_on.replace(tzinfo=completed_on.tzinfo or timezone.utc), str(row["transactionNo"]), row))
    return max(completed, default=(None, "", None))[2]


def latest_completed_payment_reply(row, language):
    ar = language == "ar"
    link = "[المدفوعات](/payments)" if ar else "[Payments](/payments)"
    if row is None:
        return (f"لا توجد دفعات مكتملة في {link} للملف المحدد." if ar else
                f"There are no completed payments in {link} for the selected Profile.")
    completed = _display_date(row["completedAt"], language)
    number = row["transactionNo"]
    return (f"أحدث دفعة مكتملة: **{number}**، اكتملت في {completed}. راجع {link}." if ar else
            f"Latest completed payment: **{number}**, completed on {completed}. See {link}.")
