"""Intent checks and localized facts for authorized, same-record follow-ups."""
from datetime import datetime
import re
from textwrap import shorten

from .admin_read_terms import routing_text
from .ticket_read_api import TICKET_NUMBER
from .finance_read_api import FINANCE_NUMBER
from .inspection_assignment import TASK_NUMBER
from .ticket_lifecycle import RESOLUTION_QUERY, SAME_TICKET
from .ticket_correspondence import CORRESPONDENCE_FOLLOWUP, CORRESPONDENCE_QUERY

_APPLICATION = re.compile(r"\b(?:ML|MC|FM|RE)-[0-9]+-[0-9]+-[0-9]+(?:_[0-9]+)?\b", re.I)
_TICKET_WORD = re.compile(r"\b(?:tickets?|complaints?|enquir(?:y|ies)|inquir(?:y|ies))\b|تذكرة|شكوى|شكاوى|استفسار", re.I)
_TICKET_DRAFT = re.compile(r"\b(?:draft|compose|write)\b.{0,75}\b(?:reply|response|message)\b|صياغة.{0,35}(?:رد|رسالة)|(?:اكتب|صغ).{0,40}(?:رد|رسالة)", re.I)
_SAME_INSPECTION = re.compile(r"\b(?:this|that|same|the same)\s+(?:inspection|task|visit)\b|(?:هذه|تلك|نفس|ذات)\s+(?:المهمة|الزيارة|المعاينة)|التفتيش نفسه|المهمة نفسها", re.I)
_SAME_TRANSACTION = re.compile(r"\b(?:this|that|same)\s+(?:finance\s+)?(?:transaction|payment)\b|(?:هذه|تلك|نفس)\s+(?:المعاملة|الدفعة)|المعاملة نفسها|الدفعة نفسها", re.I)
_DRAFT_SOURCE = re.compile(r'\b(?:same|that|this|its|verified|recorded|above)\b|هذه|ذلك|المثبتة|نفس|تحقق|استناد', re.I)
_APPLICATION_STATUS = re.compile(r'\b(?:status|state|stage|cancel(?:l)?ed|completed)\b|حالة|ملغ|مكتمل|[أا]لغي|اكتمل|إلغاء|إكمال', re.I)
_FEE_EXPLANATION = re.compile(r'\b(?:why(?:\s+\w+){0,5}\s+(?:charge[ds]?|collect(?:ed)?)|fee items?|tax(?:es)?|fee breakdown|itemized charges?)\b|لماذا.{0,45}(?:تحصيل|خصم|رسوم)|بنود الرسوم|الضرائب|تفصيل الرسوم', re.I)


def bound_context(snapshot, fingerprint, page, workflows):
    if (
        fingerprint and snapshot.get("sourcePermissionFingerprint") == fingerprint
        and snapshot.get("sourcePage") == page and snapshot.get("sourceResult") == "success"
        and snapshot.get("sourceWorkflow") in workflows
        and isinstance(snapshot.get("sourceIntentContext"), dict)
    ):
        return snapshot["sourceIntentContext"]
    return {}


def ticket_reference(question, prior):
    question = routing_text(question)
    numbers = set(n.upper() for n in TICKET_NUMBER.findall(question))
    correspondence = CORRESPONDENCE_QUERY.search(question)
    if len(numbers) == 1 and (_TICKET_WORD.search(question) or correspondence) and not _APPLICATION.search(question):
        return numbers.pop()
    same_lifecycle = bool(RESOLUTION_QUERY.search(question) and SAME_TICKET.search(question))
    same_correspondence = bool(correspondence and (SAME_TICKET.search(question) or CORRESPONDENCE_FOLLOWUP.search(question)))
    same_draft = bool(_TICKET_DRAFT.search(question) and _DRAFT_SOURCE.search(question))
    if not numbers and not _APPLICATION.search(question) and (same_lifecycle or same_correspondence or same_draft):
        number = str(prior.get("ticketNumber") or "")
        if TICKET_NUMBER.fullmatch(number):
            return number
    return ""


def ticket_draft_requested(question):
    return bool(_TICKET_DRAFT.search(routing_text(question)))


def finance_continuation(question, prior):
    question = routing_text(question)
    number = str(prior.get("financeTransactionNumber") or "")
    if not FINANCE_NUMBER.fullmatch(number):
        return "", ""
    if set(FINANCE_NUMBER.findall(question)) - {number}:
        return "", ""
    references = set(x.upper() for x in _APPLICATION.findall(question))
    if (re.search(r"\b(?:linked|related|associated)\s+application\b|الطلب المرتبط|الطلب المتصل", question, re.I)
            and _APPLICATION_STATUS.search(question)):
        linked = prior.get("linkedApplicationNumbers") or []
        if references:
            linked = [value for value in linked if value in references]
            if not linked:
                return "", ""
        return ("application", number) if len(linked) != 1 else (linked[0], number)
    if not references and _FEE_EXPLANATION.search(question) and (
            _SAME_TRANSACTION.search(question) or number in question
            or re.search(r'\b(?:this|that|the same) amount\b|هذا المبلغ|ذلك المبلغ', question, re.I)):
        return "fee_breakdown", number
    if not references and _SAME_TRANSACTION.search(question):
        if re.search(r"\b(?:dates?|time|amount|currency|status)\b|تاريخ|وقت|مبلغ|عملة|حالة", question, re.I):
            return "transaction", number
    return "", ""


def inspection_continuation(question, prior):
    question = routing_text(question)
    identity = str(prior.get("inspectionTaskNumber") or "")
    if not TASK_NUMBER.fullmatch(identity):
        return ""
    refs = {n.casefold() for n in TASK_NUMBER.findall(question)}
    if refs - {identity.casefold()} or not (refs or _SAME_INSPECTION.search(question)):
        return ""
    if re.search(r"\b(?:report|inspection report)\b|تقرير", question, re.I) and re.search(
        r"\b(?:complete\w*|before|prerequisites?)\b|(?:قبل|مكتمل|متطلبات)", question, re.I,
    ):
        return "report"
    if re.search(r"\b(?:pass(?:ed)?|mark.*(?:result|status))\b|ناجح|اجت(?:از|ياز)|حالة النجاح", question, re.I):
        return "pass"
    if re.search(r"\b(?:prepar\w*|materials?|documents?|steps?|procedures?)\b|تحضير|مواد|مستندات|وثائق|خطوات|إجراءات", question, re.I):
        return "prepare"
    return ""


def safe_text(value, limit=200):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)784[- ]?\d{4}[- ]?\d{7}[- ]?\d(?!\d)"
                  r"|(?<![\w])(?:\+?971|0)[- ]?(?:\d[- ]?){8,9}(?!\d)", "[redacted]", value)
    return " ".join(re.sub(r"<[^>]*>", "", text).split())[:limit]


def label(value, language):
    if isinstance(value, dict):
        value = value.get("nameAr" if language == "ar" else "nameEn") or value.get("name") or value.get("nameEn")
    return safe_text(value)


def date_label(value):
    if not isinstance(value, str) or len(value) > 40:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat(sep=" ")
    except ValueError:
        return ""


def ticket_detail_facts(info, language, question=""):
    ar = language == "ar"
    number = info["enquiryNumber"]
    status = label(info.get("enquiryStatusObj") or info.get("status"), language)
    category = label(info.get("issueCategoryObj") or info.get("enquiryTypeObj"), language)
    issue = shorten(safe_text(info.get("description"), 2500), width=320, placeholder="…")
    owner = label(info.get("currentHander") or info.get("agnetname"), language)
    due = date_label(info.get("slaEndTime"))
    fields = (
        ("رقم التذكرة" if ar else "Ticket No.", number),
        ("ملخص المشكلة" if ar else "Issue summary", issue),
        ("الفئة" if ar else "Category", category),
        ("الحالة الحالية" if ar else "Current status", status),
        ("المسؤول الحالي" if ar else "Current handler", owner),
        ("الموعد النهائي" if ar else "SLA deadline", due),
    )
    status_only = re.search(r"\bstatus\b|الحالة", question, re.I) and not re.search(
        r"\b(?:summar\w*|details?|request|issue|headline|category|handler|owner|sla|due|deadline|assigned|date|notes?)\b"
        r"|ملخص|تفاصيل|الطلب|الفئة|المسؤول|الموعد|تاريخ", question, re.I)
    if status_only:
        fields = (fields[0], fields[3])
    return tuple(f"{key}: {value}" for key, value in fields if value)


def ticket_reply_draft(info, timeline, language):
    number = info["enquiryNumber"]
    status = label(info.get("enquiryStatusObj") or info.get("status"), language)
    if not status:
        return ()
    resolved = any(label(row.get("changeStatusObj") or row.get("status"), "en").casefold() in {"resolved", "تم الحل", "تم حلها"}
                   or isinstance(row.get("changeStatusObj"), dict) and
                   str(row["changeStatusObj"].get("statusName") or "").casefold().strip() == "resolved"
                   for row in timeline)
    if language == "ar":
        draft = f"مرحبًا، الحالة المسجلة للتذكرة {number} هي «{status}»."
        if resolved:
            draft += " ويظهر في سجلّها حدث يؤكد حل المشكلة."
        return ("مسودة لم تُرسل:", draft)
    draft = f"Hello, the recorded status of ticket {number} is {status}."
    if resolved:
        draft += " Its history includes a recorded resolution."
    return ("Unsent customer draft:", draft)


def inspection_workflow_facts(kind, prior, language):
    number = prior["inspectionTaskNumber"]
    status = prior.get("inspectionStatus")
    method = prior.get("inspectionMethod")
    ar = language == "ar"
    facts = [f"رقم مهمة التفتيش: {number}" if ar else f"Inspection task: {number}"]
    if status:
        facts.append(f"الحالة المسجلة: {status}" if ar else f"Recorded status: {status}")
    if method:
        facts.append(f"طريقة التفتيش: {method}" if ar else f"Inspection method: {method}")
    if kind == "prepare":
        facts.extend((
            "راجع قائمة التحقق المرتبطة بهذه المهمة في [التفتيش / المهام](/inspection/tasks)."
            if ar else "Use the checklist linked to this exact task in [Inspection / Tasks](/inspection/tasks) to prepare.",
            "لم تُثبت تفاصيل المهمة قائمة مواد معتمدة أو ترتيبًا رسميًا للخطوات؛ تحقّق من تعليمات الجهة المسؤولة عن التفتيش."
            if ar else "The task evidence did not verify an approved materials list or an official sequence of steps. Check the instructions for this inspection type with the responsible inspection team.",
        ))
    elif kind == "pass":
        facts.extend((
            "لا يمكن للمساعد تغيير نتيجة المهمة أو تعليمها كناجحة." if ar else "Chat cannot mark this inspection as Passed or change its result.",
            "تُراجع النتائج والأدلة والإجراءات المصرح بها في صفحة المهمة. لم تُعرف من السجل شروط اعتماد نتيجة ناجحة."
            if ar else "An authorized inspector can review recorded findings, evidence and available actions in the task detail. This record did not verify the evidence or approval required to mark it as Passed.",
        ))
    else:
        facts.extend((
            "لا يمكن للمساعد إنشاء تقرير تفتيش مكتمل. استخدم تقرير المهمة عند توفر نتيجة تفتيش موثقة."
            if ar else "I cannot create a completed inspection report. Use the task's report when an actual inspection outcome is recorded.",
            "راجع تفاصيل المهمة للتحقق من نتيجة الزيارة أو أي شروط موثقة للتقرير."
            if ar else "Check the task detail for the visit outcome and any published report prerequisites. The current status does not itself verify a completed visit or report.",
        ))
    return tuple(facts)


def locked_finance_refunds(question):
    return bool("/financial-payment/refunds" in question or
                re.search(r"\b(?:finance|financial(?: payment)?)\b.{0,30}\brefunds?\b|"
                          r"\brefunds?\b.{0,30}\b(?:finance|financial payment)\b|"
                          r"(?:المدفوعات المالية|قسم المالية).{0,35}استرداد|استرداد.{0,30}(?:المدفوعات المالية|قسم المالية)", question, re.I))


def ticket_sla_intent(question):
    question = routing_text(question)
    if not _TICKET_WORD.search(question) or TICKET_NUMBER.search(question) or re.search(
        r"\b(?:yesterday|today|completed|closed|by employee|by agent|assigned to|my team|date range|between|since)\b"
        r"|اليوم|أمس|المكتملة|المغلقة|فريقي|المسندة إلى|بين تاريخين|منذ", question, re.I,
    ):
        return ""
    complaint = re.search(r"\bcomplaints?\b|شكوى|شكاوى", question, re.I)
    inquiry = re.search(r"\b(?:enquir|inquir)(?:y|ies)\b|الاستفسارات|استفسار", question, re.I)
    if complaint and inquiry and re.search(r"\b(?:pending|outstanding|open|to do)\b|قيد المعالجة|معلقة", question, re.I) and re.search(r"\bSLA\b|مستوى الخدمة", question, re.I):
        return "group"
    if complaint and not inquiry and re.search(r"\b(?:overdue|past SLA)\b|متأخر|تجاوز", question, re.I) and re.search(r"\b(?:list|show|sort|order|rank)\b|اعرض|رتب", question, re.I):
        return "overdue"
    return ""


def ticket_sla_facts(rows, intent, question, language):
    ar = language == "ar"
    types = {"complaint": [], "inquiry": []}
    for row in rows:
        kind = label(row.get("enquiryTypeObj"), "en").casefold()
        if kind in {"inquiry", "enquiry"}:
            types["inquiry"].append(row)
        elif kind == "complaint":
            types["complaint"].append(row)
    if intent == "group":
        facts = []
        for kind, members in types.items():
            overdue = sum(row.get("isOverDue") is True for row in members)
            on_time = sum(row.get("isOverDue") is False for row in members)
            unknown = len(members) - overdue - on_time
            name = ("الشكاوى" if kind == "complaint" else "الاستفسارات") if ar else ("Complaints" if kind == "complaint" else "Enquiries")
            facts.append((f"{name}: {len(members)}، متأخر: {overdue}، ضمن المهلة: {on_time}، غير مؤكد: {unknown}." if ar else
                          f"{name}: {len(members)}. SLA overdue: {overdue}; within SLA: {on_time}; unverified: {unknown}."))
        return tuple(facts)
    overdue = [row for row in types["complaint"] if row.get("isOverDue") is True]
    unknown = sum(type(row.get("isOverDue")) is not bool for row in types["complaint"])
    severity = "severity" if any("severity" in row for row in overdue) else "severityObj"
    ranks = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    requested_severity = re.search(r"\bseverity\b|الشدة|الخطورة", question, re.I)
    order_key = severity if requested_severity else "priorityObj"
    alerts = []
    if overdue and all(label(row.get(order_key), "en").casefold() in ranks for row in overdue):
        overdue.sort(key=lambda row: -ranks[label(row[order_key], "en").casefold()])
    elif requested_severity and overdue:
        alerts.append("لم يثبت مصدر البوابة درجة الخطورة لكل سجل. نعرض الأولوية المسجلة عند توفرها." if ar else
                      "The portal source did not verify severity for every complaint, so a severity sort cannot be confirmed. Recorded priority is shown where available.")
    from .reader_query_requirements import fact_output_limit

    header_count = 1 + bool(unknown) + len(alerts)
    show = overdue[:max(0, fact_output_limit("bounded", "ticket_sla_scoped") - header_count)]
    facts = [f"إجمالي الشكاوى المتأخرة المؤكدة: {len(overdue)}. المعروض: {len(show)}." if ar else
             f"Verified overdue complaints: {len(overdue)}. Displayed: {len(show)}."]
    if unknown:
        facts.append(f"شكاوى غير مؤكدة من حيث المهلة: {unknown}." if ar else f"Complaints with unverified SLA: {unknown}.")
    facts.extend(alerts)
    for row in show:
        state = label(row.get("enquiryStatusObj"), language)
        priority = label(row.get("priorityObj"), language)
        severity_label = label(row.get(severity), language)
        fields = [str(row["enquiryNumber"]), state,
                  (("درجة الخطورة: " if ar else "Severity: ") + severity_label) if severity_label else "",
                  (("الأولوية: " if ar else "Priority: ") + priority) if priority else ""]
        facts.append(" · ".join(v for v in fields if v))
    return tuple(facts)


def finance_transaction_facts(row, number, language):
    ar = language == "ar"
    obj = row.get("statusObj") or {}
    state = label(obj, language) or label(row.get("status"), language)
    amount = row.get("amount")
    currency = safe_text(row.get("currency"))
    return tuple(f"{key}: {value}" for key, value in (
        ("رقم المعاملة" if ar else "Transaction number", number),
        ("الحالة" if ar else "Status", state),
        ((f"المبلغ ({currency})" if ar else f"Amount in {currency}") if currency else ("المبلغ" if ar else "Amount"),
         f"{amount:,.2f}" if type(amount) in {int, float} else ""),
        ("وقت إنشاء المعاملة" if ar else "Transaction created at", date_label(row.get("createdOn"))),
        ("وقت إتمام المعاملة" if ar else "Transaction completed at", date_label(row.get("completedAt"))),
        ("الطلبات المرتبطة" if ar else "Related applications", ", ".join(row.get("applicationNumbers") or ())),
    ) if value)


def transaction_fee_scope(language):
    if language == "ar":
        return "توضح المعاملة المبلغ المحصل والطلب المرتبط عند توفره. لا تثبت تفاصيلها بنود الرسوم أو مبالغ الضرائب أو سبب كل رسم. تحقّق من الفاتورة الرسمية لمعرفة التفصيل الفعلي."
    return ("The transaction verifies the amount charged and the linked application when available. "
            "Its details do not verify individual fee items, tax amounts, or the reason for each charge. "
            "Check the official invoice for the actual breakdown.")


def inspection_task_context(task, identity):
    if not isinstance(task, dict) or str(task.get("taskNo") or "").casefold() != identity.casefold():
        return {}
    return {
        "inspectionTaskNumber": identity,
        "inspectionStatus": safe_text(task.get("statusName")),
        "inspectionMethod": safe_text(task.get("inspectionMethodName")),
    }


async def read_bound_admin_turn(reader, principal, question, language, permission_context, permission_audit, deadline):
    """Run only registered record/queue reads after verifying the live permission context."""
    import httpx

    from .finance_read_api import read_refund_overview, read_transaction_number
    from .ticket_read_api import pending_ticket_sla_queue, read_ticket_exact
    from .portal_reader import (
        PortalReadRequest, ReaderOutcome, ReaderResult, ReaderStageTimeout, _await_reader_stage,
        _bound_record_identity, _happiness_ticket_handoff_result, _permission_result_scope, _ticket_handoff_requested,
    )

    snapshot = getattr(reader, "_completed_answer_snapshot", {}) or {}
    fingerprint = permission_audit.get("fingerprint")
    tickets = "/happiness/tickets"
    finance = "/financial-payment/transactions"
    inspection = "/inspection/tasks"
    refunds = "/financial-payment/refunds"
    ar = language == "ar"
    origin = reader.policy.portal_origin
    budget = reader.timeout_budget.portal_read_seconds

    def permitted(page):
        return not reader.policy.validate(PortalReadRequest(page, ({"type": "observe"},)), permission_context)

    def outcome(stage, page, status, facts=(), *, binding=None, missing=(), reads=(), read=False):
        result = ReaderResult(
            status=status, page=page, scope=_permission_result_scope(permission_context),
            summary="Authorized Admin portal evidence.", answer_shape="detail",
            facts=tuple(facts), missing=tuple(missing), completeness="bounded",
            workflow_state=stage, intent_context=binding or {},
        )
        return ReaderOutcome(result, {
            "stage": stage, "permission": permission_audit, "nativeReads": list(reads),
            "terminalBoundary": True, "liveDataRead": read, "result": result.public_json(),
        })

    async def query(operation, stage):
        return await _await_reader_stage(operation, stage=stage, cap_seconds=budget, deadline=deadline)

    from .license_review_api import (
        APPLICATION_PAGE, TEAM_PAGE, WORKFLOW, modification_reference, read_review,
    )
    prior_review = bound_context(snapshot, fingerprint, TEAM_PAGE, {WORKFLOW})
    application = modification_reference(question, prior_review)
    if application:
        if not (permitted(TEAM_PAGE) and permitted(APPLICATION_PAGE)):
            return outcome(WORKFLOW, TEAM_PAGE, "no_permission", missing=("licensing_review_page_denied",))
        try:
            review, reads = await query(read_review(principal, origin, application, language), WORKFLOW)
        except PermissionError:
            return outcome(WORKFLOW, TEAM_PAGE, "no_permission", missing=("licensing_review_source_denied",))
        except (ReaderStageTimeout, httpx.HTTPError, ValueError, TypeError):
            return outcome(WORKFLOW, TEAM_PAGE, "load_failed", missing=("licensing_review_unverified",))
        if review is None:
            return outcome(WORKFLOW, TEAM_PAGE, "no_data", reads=reads, read=True)
        status, requested_at, document_fields = review
        facts = [f"رقم الطلب: {application}" if ar else f"Application number: {application}"]
        if status:
            arabic_states = {"Pending Modification": "بانتظار التعديل", "Completed": "مكتمل", "Cancelled": "ملغى"}
            facts.append(f"الحالة الحالية: {arabic_states.get(status, status)}" if ar else f"Current status: {status}")
        if requested_at and document_fields:
            facts.append(f"أحدث طلب تعديل مسجل: {date_label(requested_at)}" if ar else
                         f"Latest recorded modification request: {date_label(requested_at)}")
            facts.extend(document_fields)
        else:
            facts.append("لم تؤكد بيانات المراجعة تعليمات لفئات المستندات التي يمكن عرضها." if ar else
                         "The review data did not verify a displayable document instruction.")
        facts.append("للمراجعة، افتح الطلب المطابق في [الترخيص / إدارة الفريق](/licensing/team-management) ثم سجل المراجعة." if ar else
                     "Open the matching application in [Licensing / Team Management](/licensing/team-management) and review its timeline.")
        return outcome(WORKFLOW, TEAM_PAGE, "success" if status and document_fields else "not_confirmed",
                       facts, reads=reads, read=True, binding={"licensingApplicationNumber": application})

    prior_inspection = bound_context(snapshot, fingerprint, inspection, {"inspection_detail_full", "inspection_bound_workflow"})
    inspection_intent = inspection_continuation(question, prior_inspection)
    if inspection_intent:
        stage = "inspection_bound_workflow"
        if not permitted(inspection):
            return outcome(stage, inspection, "no_permission", missing=("inspection_page_denied",))
        return outcome(stage, inspection, "success",
                       inspection_workflow_facts(inspection_intent, prior_inspection, language), binding=prior_inspection)

    prior_finance = bound_context(snapshot, fingerprint, finance, {"exact_finance_record", "finance_bound_record"})
    finance_intent, transaction = finance_continuation(question, prior_finance)
    if finance_intent:
        stage = "finance_bound_record"
        if not permitted(finance):
            return outcome(stage, finance, "no_permission", missing=("finance_page_denied",))
        if finance_intent == "application":
            return outcome(stage, finance, "not_confirmed", (
                "حدّد رقم الطلب المرتبط الذي تريد التحقق منه." if ar else "Specify which verified linked application to check.",
            ), missing=("ambiguous_linked_application",))
        try:
            row = await query(read_transaction_number(
                principal, origin, transaction, include_currency=finance_intent in {"transaction", "fee_breakdown"},
            ), stage)
            fields = ()
            if row:
                if finance_intent == "fee_breakdown":
                    fields = finance_transaction_facts(row, transaction, language) + (transaction_fee_scope(language),)
                elif finance_intent == "transaction":
                    fields = finance_transaction_facts(row, transaction, language)
                elif finance_intent in row["applicationNumbers"]:
                    application = finance_intent
                    state = label(row["applicationStatuses"].get(application), language)
                    if state:
                        fields = (
                            (f"رقم المعاملة: {transaction}" if ar else f"Transaction number: {transaction}"),
                            (f"الطلب المرتبط: {application}" if ar else f"Linked application: {application}"),
                            (f"حالة الطلب: {state}" if ar else f"Application status: {state}"),
                        )
            unverified = ("تعذر تأكيد الحقول المطلوبة من تفاصيل المعاملة المرتبطة." if ar else
                          "The requested fields could not be verified in the linked transaction detail.")
            return outcome(stage, finance, "success" if fields else "not_confirmed", fields or (unverified,),
                binding=prior_finance if fields else None, missing=() if fields else ("finance_linked_fields_unverified",),
                reads=row["readReceipts"] if row else (),
                read=True)
        except PermissionError:
            return outcome(stage, finance, "no_permission", missing=("finance_source_denied",))
        except (ReaderStageTimeout, httpx.HTTPError, ValueError, TypeError):
            return outcome(stage, finance, "load_failed", missing=("finance_bound_source_unavailable",))

    prior_ticket = bound_context(snapshot, fingerprint, tickets, {"ticket_bound_exact"})
    ticket = ticket_reference(question, prior_ticket)
    if ticket:
        stage = "ticket_bound_exact"
        if not permitted(tickets):
            return outcome(stage, tickets, "no_permission", missing=("ticket_page_denied",))
        draft = ticket_draft_requested(question)
        handoff = _ticket_handoff_requested(question)
        lifecycle = not (draft or handoff) and bool(RESOLUTION_QUERY.search(routing_text(question)))
        correspondence = not (draft or handoff or lifecycle) and bool(CORRESPONDENCE_QUERY.search(question))
        try:
            info, timeline, proof = await query(read_ticket_exact(
                principal, origin, ticket, with_timeline=draft or handoff or lifecycle,
            ), stage)
            reads = tuple({"endpoint": proof[k], "http": 200,
                           **({"views": proof["views"], "exactMatches": proof["matched"]} if k == "endpoint" else {})}
                          for k in ("endpoint", "detail", "timeline") if k in proof)
            if not info:
                return outcome(stage, tickets, "no_data", (
                    f"لم أجد تذكرة مطابقة للرقم {ticket} في قوائم التذاكر المصرّح بقراءتها." if ar else
                    f"No exact ticket {ticket} was found in the authorized ticket queues.",
                ), reads=reads, read=True)
            if correspondence:
                from .reader_query_requirements import fact_output_limit
                from .ticket_correspondence import correspondence_facts

                status, facts, evidence = correspondence_facts(
                    info, allowed=proof.get("correspondenceVisible") is True, question=question,
                    language=language, limit=fact_output_limit("bounded", stage),
                )
                result = outcome(stage, tickets, status, facts,
                    binding={"ticketNumber": ticket} if status == "success" else None, reads=reads, read=True)
                return ReaderOutcome(result.result, {**result.audit_evidence, "correspondenceEvidence": evidence})
            if lifecycle:
                from .ticket_lifecycle import UI_CONTRACT, lifecycle_facts

                facts, action_rules_applied = lifecycle_facts(info, timeline, language)
                result = outcome(stage, tickets, "success", facts, binding={"ticketNumber": ticket},
                                 reads=reads, read=True)
                policy_evidence = {"source": UI_CONTRACT, "applied": action_rules_applied,
                                   "stateId": info.get("enquiryStatusId")}
                return ReaderOutcome(result.result, {**result.audit_evidence, "portalActionEvidence": policy_evidence})
            if handoff and not draft:
                result = _happiness_ticket_handoff_result(None, ticket, question=question,
                    scope=_permission_result_scope(permission_context), info=info, timeline=timeline)
                facts = result.facts if result else ticket_detail_facts(info, language)
            else:
                facts = ticket_reply_draft(info, timeline, language) if draft else ticket_detail_facts(info, language, question)
            return outcome(stage, tickets, "success" if facts else "not_confirmed", facts,
                binding={"ticketNumber": ticket} if facts else None, reads=reads, read=True)
        except PermissionError:
            return outcome(stage, tickets, "no_permission", missing=("ticket_source_denied",))
        except (ReaderStageTimeout, httpx.HTTPError, ValueError, TypeError):
            return outcome(stage, tickets, "load_failed", missing=("ticket_bound_source_unavailable",))

    ticket_metric = ticket_sla_intent(question)
    if ticket_metric:
        stage = "ticket_sla_scoped"
        if not permitted(tickets):
            return outcome(stage, tickets, "no_permission", missing=("ticket_page_denied",))
        try:
            rows, endpoint = await query(pending_ticket_sla_queue(principal, origin), stage)
            facts = ticket_sla_facts(rows, ticket_metric, question, language)
            return outcome(stage, tickets, "success", facts,
                reads=({"endpoint": endpoint, "view": "todo", "http": 200, "total": len(rows), "complete": True},), read=True)
        except PermissionError:
            return outcome(stage, tickets, "no_permission", missing=("ticket_sla_source_denied",))
        except (ReaderStageTimeout, httpx.HTTPError, ValueError, TypeError):
            return outcome(stage, tickets, "load_failed", missing=("ticket_sla_collection_incomplete",))

    basic_refund = locked_finance_refunds(question) and not _bound_record_identity(question) and not re.search(
        r"\b(?:today|pending|awaiting|overdue|yesterday|date|between|last [0-9]+|by status|by currency)\b|اليوم|أمس|قيد|حسب", question, re.I,
    )
    if basic_refund and re.search(r"\b(?:show|list|visible|any|are there|how many|current)\b|اعرض|كم|هل|الحالي", question, re.I):
        stage = "finance_refunds_locked"
        if not permitted(refunds):
            return outcome(stage, refunds, "no_permission", missing=("finance_refund_page_denied",))
        try:
            count, rows = await query(read_refund_overview(principal, origin), stage)
            facts = [f"عدد سجلات الاسترداد في صفحة المالية المصرّح بها: {count}." if ar else
                     f"Verified total in the authorized Finance Refunds view: {count}."]
            first_only = bool(re.search(r"\bfirst\b|الأول", question, re.I))
            shown = rows[:1] if first_only else rows[:10]
            if shown:
                facts.append(f"المعروض: {len(shown)}." if ar else f"Displayed: {len(shown)}.")
            for row in shown:
                reference = safe_text(row.get("refundNo") or row.get("refundNumber") or row.get("applicationNo") or row.get("transactionNo"))
                state = label(row.get("statusObj") or row.get("status"), language)
                amount = row.get("amount")
                money = (" ".join((str(amount), safe_text(row.get("currency")))).strip()
                         if type(amount) in {int, float} else "")
                facts.append(" · ".join(x for x in (reference, state, money) if x)
                             or ("تعذر تأكيد حقول العرض." if ar else "Display fields were not verified."))
            return outcome(stage, refunds, "success", facts, read=True,
                reads=({"endpoint": "GET /api/admin/payments/refunds", "http": 200, "total": count, "rowCount": len(shown)},))
        except PermissionError:
            return outcome(stage, refunds, "no_permission", missing=("finance_refund_source_denied",))
        except (ReaderStageTimeout, httpx.HTTPError, ValueError, TypeError):
            return outcome(stage, refunds, "load_failed", missing=("finance_refund_source_unavailable",))
    return None
