"""General bilingual intents for authenticated account reads and portal help.

The resolver uses domain and intent vocabulary. It accepts no caller-selected
identity, endpoint, or record data, and contextual intents require an adjacent
verified binding.
"""

from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

from .application_listing import _adjacent_binding, _cell
from .customer_record_intent import normalize_record_text
from .establishment_review import STATUSES

_MY_ACCOUNT = "/my-account"
_COMPLAINTS = "/complaints"
_REFUNDS = "/refund"
_PAYMENTS = "/payments"

_REFUND = re.compile(r"\brefunds?\b|استرداد|استرجاع")
_PAYMENT = re.compile(r"\b(?:payments?|transaction)\b|دفع|دفعات|معامله")
_SUPPORT = re.compile(r"\b(?:support|help desk|channel|contact)\b|دعم|قناه|التواصل")
_DUPLICATE = re.compile(r"\b(?:duplicate|double|twice)\b|\b(?:two|multiple) (?:charges|debits)\b|خصمين|مكرر|مرتين")
_INFO = re.compile(r"\b(?:information|details|documents|proof|provide|give)\b|معلومات|تفاصيل|مستندات|اقدم")
_TECHNICAL = re.compile(r"\btechnical (?:enquir(?:y|ies)|inquir(?:y|ies)|support|issue)\b|استفسار(?:ا|ات)? تقني(?:ا|ه)?|دعم تقني|بلاغ تقني")
_FAILURE = re.compile(r"\b(?:fail\w*|error|cannot complete|unable to pay|problem)\b|فشل|تعذر|اتمام الدفع|مشكله|خطا")
_HOW = re.compile(r"\b(?:how|where|route|steps|procedure)\b|كيف|اين|المسار|خطوات|الطريقه")
_WRITE = re.compile(r"\b(?:submit|file|cancel|apply)\b|تقديم|تقديمه|اقدم|الغاء|ارسل")
_AGENT = re.compile(r"\b(?:chatbot|assistant|for me|on my behalf|here|can you)\b|المساعد|نيابه عني|من هنا|يمكنك")
_LIST = re.compile(r"\b(?:list|show|view|see|visible|display|which)\b|اعرض|اذكر|اظهر|الظاهره|رويه|رؤيه|رؤيتها")
_LATEST = re.compile(r"\b(?:latest|most recent|last)\b|احدث|اخر")
_COMPLETED = re.compile(r"\b(?:completed|successful)\b|مكتمل(?:ه|ا)?|ناجح(?:ه|ا)?")

_PROFILE = re.compile(r"\bprofiles?\b|ملف(?:ي|اتي)?")
_INDIVIDUAL = re.compile(r"\b(?:individual|personal)\b|فردي|الفرديه|الشخصي")
_ESTABLISHMENT = re.compile(r"\bestablishments?\b|منشا(?:ه|ت|ات)")
_ACCOUNT = re.compile(r"\b(?:my account|sign(?:ed)?[- ]in account|my profile list|my profiles)\b|حسابي|ملفاتي")
_CURRENT = re.compile(r"\b(?:selected|current|my)\b|المحدد(?:ه)?|الحالي(?:ه)?|ملفي")
_REVIEW = re.compile(r"\b(?:review stage|review status|approval status|rejection)\b|مرحله المراجعه|حاله المراجعه|رفض")
_CREATION_RULE = re.compile(r"\b(?:creat\w*|add)\b.*\b(?:additional|another|second|limit|rule)\b|(?:انشاء|اضافه).*(?:اخر|اضافي|قاعده|حد)")
_DOCUMENTS = re.compile(r"\b(?:documents?|papers?)\b|وثيقه|وثائق|مستند(?:ات)?")
_EXPIRY = re.compile(r"\b(?:expir\w*|valid until)\b|انتهاء|ينتهي|تنتهي|صلاحيتها")
_ORDER = re.compile(r"\b(?:first|earliest|soon|next)\b|اولا|اقرب|قريبا")
_LICENSE = re.compile(r"\b(?:licen[cs]es?|permits?)\b|رخص|ترخيص|تصريح")
_RENEW = re.compile(r"\brenew\w*\b|تجديد|تجدد")

_BINDING = "customer.portal.read.binding"


def renewal_request(question):
    text = normalize_record_text(question)
    return bool(_LICENSE.search(text) and _RENEW.search(text))


def portal_read_request(question, history, principal):
    text = normalize_record_text(question)
    previous = _adjacent_binding(history, principal.profile_id, _BINDING)
    previous_kind = previous.get("kind") if previous.get("userId") == principal.user_id else None
    refund, payment = _REFUND.search(text), _PAYMENT.search(text)
    write, how = _WRITE.search(text), _HOW.search(text)

    if payment and refund and _LIST.search(text) and _LATEST.search(text) and _COMPLETED.search(text) and not write:
        return "refund_activity"
    if (refund and (how or (write and _AGENT.search(text)))) or (
        previous_kind in {"refund_guidance", "refund_activity"} and write and _AGENT.search(text)
    ):
        return "refund_guidance"
    if _SUPPORT.search(text) and (
        (payment and _DUPLICATE.search(text)) or (previous_kind == "duplicate_payment_help" and _INFO.search(text))
    ):
        return "duplicate_payment_help"
    if _TECHNICAL.search(text) and (payment or _FAILURE.search(text)) and (how or write):
        return "technical_enquiry_help"

    if _PROFILE.search(text) and _INDIVIDUAL.search(text) and _CREATION_RULE.search(text) and (
        _ACCOUNT.search(text) or previous_kind == "profile_inventory"
    ):
        return "profile_creation_rule"
    if _PROFILE.search(text) and _INDIVIDUAL.search(text) and _CURRENT.search(text) and _REVIEW.search(text):
        return "individual_review"
    if _PROFILE.search(text) and _ACCOUNT.search(text) and _LIST.search(text):
        return "profile_inventory"
    if _DOCUMENTS.search(text) and _EXPIRY.search(text):
        if previous_kind in {"establishment_documents", "document_expiry_order"} and _ORDER.search(text):
            return "document_expiry_order"
        if _ESTABLISHMENT.search(text) and _CURRENT.search(text) and _LIST.search(text):
            return "establishment_documents"
    return None


def _link(ar, path, english, arabic):
    return f"[{arabic if ar else english}]({path})"


def guidance_reply(kind, language):
    ar = language == "ar"
    complaints = _link(ar, _COMPLAINTS, "Enquiries & Complaints", "الاستفسارات والشكاوى")
    refunds = _link(ar, _REFUNDS, "Refund Requests", "طلبات الاسترداد")
    payments = _link(ar, _PAYMENTS, "Payments", "المدفوعات")
    account = _link(ar, _MY_ACCOUNT, "My Account", "حسابي")
    if kind == "duplicate_payment_help":
        return (
            f"استخدم {complaints} في البوابة لطلب مراجعة الخصم المكرر. أخبر الدعم بأن دفعة واحدة ظهرت كخصمين واطلب مطابقة العمليتين. "
            "أرفق مرجع كل عملية إن وُجد، وتاريخها ووقتها ومبلغها وعملتها وحالتها، مع الإيصال أو صورة منقحة تخفي بيانات البطاقة. "
            "لا تدفع مرة أخرى قبل التحقق. لم أرسل بلاغًا."
            if ar else
            f"Use the portal’s {complaints} page to ask support to review the duplicate charge. Explain that one intended payment produced two charges and ask support to reconcile them. "
            "Include each reference if available, date and time, amount and currency, status, and a receipt or redacted screenshot. "
            "Avoid another payment while the charges are being checked. I have not submitted a ticket."
        )
    if kind == "technical_enquiry_help":
        return (
            f"افتح {complaints} في البوابة وابدأ استفسارًا عن مشكلة الدفع. اختر التصنيف المناسب من الخيارات التي تظهر لك. "
            "جهّز رقم المعاملة إن وُجد، ووقت المحاولة، ورسالة الخطأ، ولقطة شاشة تخفي بيانات الدفع الحساسة. "
            "يمكنك مراجعة الاستفسار وإرساله بنفسك؛ لا أستطيع إرساله أو إعادة محاولة الدفع نيابةً عنك."
            if ar else
            f"Open {complaints} in the portal and start an enquiry about the payment problem. Choose an appropriate category from the options displayed. "
            "Include the transaction reference if available, time of the attempt, exact error, and a screenshot with sensitive payment details removed. "
            "You can review and submit the enquiry yourself. I cannot submit it or retry the payment for you."
        )
    if kind == "refund_guidance":
        return (
            f"تحقّق من الطلبات وخياراتها في {refunds}، ومن حالة الدفعة ورقمها في {payments}. "
            f"إذا لم يظهر خيار الاسترداد أو كان المسار غير واضح، اسأل الجهة التي حصّلت الدفعة أو استخدم {complaints}. "
            "تعتمد الخيارات على المعاملة والطلب الفعليين. لا أستطيع تقديم طلب استرداد أو إلغاءه أو إجراء دفعة نيابةً عنك."
            if ar else
            f"Check refund requests and their available actions in {refunds}, and verify the payment status and reference in {payments}. "
            f"If no refund option is displayed or the process is unclear, contact the payment provider or use {complaints}. "
            "Options depend on the actual transaction and request. I cannot submit or cancel a refund request or make a payment for you."
        )
    if kind == "profile_creation_rule":
        return (
            f"تعرض قائمة {account} الملفات المتاحة لحسابك حاليًا. لا يثبت العدد الحالي أهلية إنشاء ملف فردي إضافي أو حدًا أقصى. "
            f"تحقّق من خيارات حسابك في البوابة أو اطلب القاعدة الرسمية عبر {complaints}."
            if ar else
            f"The list in {account} shows the profiles currently available to your account. The current number does not establish a creation limit or eligibility for another individual profile. "
            f"Check the options in your portal account or ask for the official rule through {complaints}."
        )
    return None


def inventory_reply(data, language):
    ar = language == "ar"
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or any(not isinstance(row, dict) or row.get("kind") not in ("individual", "establishment") for row in profiles):
        raise ValueError("invalid_profile_inventory")
    link = _link(ar, _MY_ACCOUNT, "My Account", "حسابي")
    lines = [f"الملفات التي يعرضها حسابك في {link}:" if ar else f"Profiles visible to your account in {link}:"]
    types = {"individual": ("Individual", "فردي"), "establishment": ("Establishment", "منشأة")}
    for row in profiles[:50]:
        key, fallback = ("nameAr", "nameEn") if ar else ("nameEn", "nameAr")
        name = _cell(row.get(key) or row.get(fallback), "الاسم غير متاح" if ar else "Name unavailable")
        lines.append(f"- {name} · {types[row['kind']][int(ar)]}")
    if not profiles:
        lines.append("لم يُرجع الحساب ملفات متاحة." if ar else "The account returned no available profiles.")
    elif len(profiles) > 50:
        lines.append("راجع البوابة للاطلاع على القائمة الكاملة." if ar else "Open the portal for the full list.")
    return "\n".join(lines)


def individual_review_reply(data, language):
    ar = language == "ar"
    selected = data.get("selectedProfile")
    if data.get("scope") != "current_selected_umc_profile" or not isinstance(selected, dict) or selected.get("profileKind") != "individual":
        return ("اختر ملفك الفردي في البوابة لقراءة مرحلة مراجعته."
                if ar else "Select your individual profile in the portal to check its review stage.")
    details = data.get("selectedProfileDetails")
    details = details if isinstance(details, dict) else {}
    status = selected.get("profileStatus") or selected.get("reviewStatus") or selected.get("status")
    if isinstance(status, dict):
        status = status.get("code") or status.get("nameEn") or status.get("nameAr")
    text = str(status or "").casefold()
    labels = STATUSES.get(text)
    if labels is None:
        labels = next((pair for pair in STATUSES.values() if text in {label.casefold() for label in pair}), None)
    label = labels[int(ar)] if labels else ("غير ظاهرة" if ar else "Not shown")
    result = [f"مرحلة مراجعة ملفك الفردي: **{label}**." if ar else f"Individual Profile review stage: **{label}**."]
    if labels == STATUSES["4"]:
        reason = details.get("rejectionReasonAr" if ar else "rejectionReasonEn") or details.get("rejectionReason")
        result.append((_cell(reason, "") if isinstance(reason, str) and reason.strip() else
                       "لا يعرض المصدر سبب الرفض." if ar else "The source does not show a rejection reason."))
    elif labels:
        result.append("لا يعرض الملف حالة رفض." if ar else "The profile does not show a rejection.")
    return " ".join(result) + " " + _link(ar, _MY_ACCOUNT, "My Account", "حسابي")


def document_reply(data, kind, language):
    ar = language == "ar"
    documents = data.get("documents")
    if not isinstance(documents, dict):
        raise ValueError("invalid_establishment_documents")
    labels = {"trade_license": ("Trade licence", "الرخصة التجارية"), "tenancy_contract": ("Tenancy contract", "عقد الإيجار")}
    entries = sorted((date.fromisoformat(value), labels[key][int(ar)]) for key, value in documents.items() if key in labels)
    link = _link(ar, _MY_ACCOUNT, "My Account", "حسابي")
    if not entries:
        return (f"لم يعرض ملف المنشأة تواريخ انتهاء مسجّلة. راجع {link}." if ar else
                f"The establishment profile shows no recorded expiry dates. Check {link}.")
    if kind == "document_expiry_order":
        earliest = entries[0][0]
        names = ("، " if ar else ", ").join(name for expiry, name in entries if expiry == earliest)
        days = (earliest - datetime.now(ZoneInfo("Asia/Dubai")).date()).days
        period = (f"متبقي {days} يومًا" if days >= 0 else f"انتهى قبل {-days} يومًا") if ar else (
            f"{days} days remaining" if days >= 0 else f"expired {-days} days ago")
        heading = (f"أقرب انتهاء من التواريخ المسجّلة: **{names}** — **{earliest}** ({period})." if ar else
                   f"Earliest recorded expiry: **{names}** — **{earliest}** ({period}).")
        lines = [heading]
    else:
        heading = "تواريخ انتهاء وثائق المنشأة المحددة:" if ar else "Recorded document expiry dates for the selected establishment:"
        lines = [heading, *(f"- {name}: **{expiry}**" for expiry, name in entries)]
    if len(entries) < len(labels):
        missing = ("، " if ar else ", ").join(label[int(ar)] for key, label in labels.items() if key not in documents)
        lines.append(f"لا يظهر تاريخ انتهاء لـ {missing}، لذا لا يمكن إدراجه في الترتيب." if ar else
                     f"No expiry date is shown for {missing}, so it cannot be included in the order.")
    lines.append(link)
    return "\n".join(lines)
