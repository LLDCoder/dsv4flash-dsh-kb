"""Read-only projections of authenticated Happiness workflow evidence."""

import re

RESOLUTION_QUERY = re.compile(
    r"\b(?:customer (?:confirmation|confirm(?:ed|s)?|acknowledg(?:e|ed|ment))|"
    r"confirm(?:ed|ation)? by (?:the )?customer|resolution (?:actor|timeline|history)|"
    r"marked (?:it |the (?:complaint|ticket) )?resolved|closure|(?:can|could) .{0,70} be closed|"
    r"completion (?:action|control|operation))\b"
    r"|تأكيد (?:العميل|المتعامل)|أكد(?:ه)? (?:العميل|المتعامل)|سجل حل|إغلاق الشكوى|إغلاق التذكرة"
    r"|(?:التسلسل الزمني|سجل الأحداث|تاريخ المعالجة)[^.!?؟]{0,65}(?:حل|إغلاق|معالجة)"
    r"|(?:من|متى)\s+(?:سجل|أغلق|حل)\s+(?:الشكوى|التذكرة)", re.I,
)
SAME_TICKET = re.compile(
    r"\b(?:this|that|same)\s+(?:same\s+)?(?:ticket|complaint|enquiry|inquiry)\b"
    r"|(?:هذه|تلك|نفس) (?:التذكرة|الشكوى)|(?:ال|لل)(?:تذكرة|شكوى) (?:نفسها|ذاتها)", re.I,
)
CONFIRMATION_EVENT = re.compile(
    r"(?:customer confirm(?:ed(?: resolution)?|ation)|confirmed by (?:the )?customer|customer accepted resolution|"
    r"customer acknowledg(?:ed resolution|ement)|تأكيد (?:العميل|المتعامل)|تم التأكيد من (?:العميل|المتعامل))",
    re.I,
)
ADMIN_ROLE_LABEL = re.compile(r"super admin(?:istrator)?|system administrator|administrator|admin", re.I)

# The Admin ticket-detail UI hides its status controls for these state/ID
# pairs. Match both fields and scope this claim to normal complaint details.
NO_DETAIL_STATUS_ACTIONS = {
    5: "resolved",
    6: "completed",
    7: "cancelled",
}
UI_CONTRACT = "admin_ticket_detail_status_controls"


def lifecycle_facts(info, events, language):
    """Separate the action actor, customer confirmation, and visible controls."""
    from .reader_bound_records import date_label, label

    ar = language == "ar"
    state = label(info.get("enquiryStatusObj") or info.get("status"), language)
    english_state = label(info.get("enquiryStatusObj") or info.get("status"), "en").casefold()
    number = info["enquiryNumber"]
    facts = [f"رقم التذكرة: {number}" if ar else f"Ticket No.: {number}"]
    if state:
        facts.append(f"الحالة الحالية: {state}" if ar else f"Current status: {state}")
    resolved = [event for event in events if
                label(event.get("changeStatusObj"), "en").casefold() == "resolved"]
    if resolved:
        event = max(resolved, key=lambda value: date_label(value.get("changeOnTime")))
        stamp = date_label(event.get("changeOnTime"))
        actor = str(event.get("createdUerName") or "").strip()
        if stamp:
            facts.append(f"وقت تسجيل الحل: {stamp}" if ar else f"Resolution recorded at: {stamp}")
        if ADMIN_ROLE_LABEL.fullmatch(actor):
            facts.append(f"المنفّذ المسجل لإجراء الحل: {actor}" if ar else
                         f"Recorded actor who marked it Resolved: {actor}")
        else:
            facts.append("لم يثبت حدث الحل أن المتعامل هو من أكده." if ar else
                         "The resolution event does not establish that the customer personally confirmed it.")
    confirmed = any(CONFIRMATION_EVENT.fullmatch(label(event.get("changeStatusObj"), "en")) or
                    CONFIRMATION_EVENT.fullmatch(label(event.get("changeStatusObj"), "ar"))
                    for event in events)
    if confirmed:
        facts.append("يتضمن السجل حدثًا صريحًا لتأكيد المتعامل." if ar else
                     "The ticket timeline records an explicit customer confirmation event.")
    else:
        facts.append("لا يظهر حدث مستقل لتأكيد المتعامل في السجل المقروء." if ar else
                     "No separate customer confirmation event is recorded in the ticket timeline.")
    state_id = info.get("enquiryStatusId")
    applied = (type(state_id) is int and NO_DETAIL_STATUS_ACTIONS.get(state_id) == english_state
               and label(info.get("enquiryTypeObj"), "en").casefold() == "complaint")
    if applied:
        facts.append("لا تعرض صفحة تفاصيل هذه الشكوى للمسؤول إجراء إكمال أو إغلاق في حالتها الحالية." if ar else
                     "The current Admin detail view for this complaint shows no completion or closure action.")
    else:
        facts.append("لم تتحقق بيانات التفاصيل من وجود إجراء إكمال أو إغلاق في عرض المسؤول الحالي." if ar else
                     "The ticket data did not verify a completion or closure action for the current Admin view.")
    return tuple(facts), applied
