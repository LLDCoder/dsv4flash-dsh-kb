"""Project explicit Licensing modification requests without exposing reviewer notes verbatim."""

from datetime import datetime, timezone
import re
from uuid import UUID

import httpx

from .admin_read_terms import routing_text
from .team_task_list import read_application_tasks, task_references
from .ticket_read_api import unwrap
from .turn_http_timing import http_stage

TEAM_PAGE = "/licensing/team-management"
APPLICATION_PAGE = "/licensing/applications"
WORKFLOW = "licensing_bound_modification"
DETAIL = "/api/Application/MyReviewDetail"
APPLICATION_NUMBER = re.compile(r"(?:ML|FM)-[A-Z0-9]+(?:-[A-Z0-9]+)+(?:_\d+)?", re.I)
MODIFICATION_TOPIC = re.compile(
    r"\b(?:document(?:s|ation)?|materials?|attachments?|checklist|missing|supporting files?)\b"
    r"|مستند|وثائق|وثيقة|مرفقات|المواد|ملفات|ناقص|الحقل", re.I,
)
REVIEW_TOPIC = re.compile(
    r"\b(?:review(?:er|ing)?|timeline|modification|update|change|missing|requested|required)\w*\b"
    r"|مراجعة|المراجع|تعديل|تحديث|تغيير|تغييرات|استكمال|ناقص|مطلوب", re.I,
)
SAME_APPLICATION = re.compile(
    r"\b(?:this|that|same)\s+(?:same\s+)?(?:licen[cs]ing\s+)?application\b"
    r"|(?:نفس|ذات|هذا|ذلك) (?:طلب|الطلب)(?: الترخيص)?|(?:طلب|الطلب|للطلب) (?:الترخيص )?(?:نفسه|ذاته)", re.I,
)


def same_application_requested(question):
    return bool(SAME_APPLICATION.search(routing_text(question)))

# These are supported field types, never returned note text or applicant values.
DOCUMENT_FIELDS = (
    (r"\b(?:trade|commercial) licen[cs]e (?:number|no\.?|#)|رقم (?:الرخصة|الترخيص) التجاري(?:ة)?",
     "trade license number", "رقم الرخصة التجارية"),
    (r"\b(?:emirates id|identit(?:y|ies)(?: (?:card|document|proof))?|identification document)\b|(?:الهوية|هوي[هة]|بطاقة الهوية)",
     "identity document", "وثيقة الهوية"),
    (r"\bpassport\b|جواز السفر", "passport", "جواز السفر"),
    (r"\b(?:trade|commercial) licen[cs]e\b|(?:الرخصة|الترخيص) التجاري(?:ة)?",
     "trade license", "الرخصة التجارية"),
    (r"\b(?:no.objection certificate|NOC)\b|شهادة عدم ممانعة", "no-objection certificate", "شهادة عدم ممانعة"),
    (r"\b(?:authorization letter|power of attorney)\b|خطاب تفويض|وكالة قانونية",
     "authorization document", "وثيقة التفويض"),
    (r"\bproof of address\b|إثبات العنوان", "proof of address", "إثبات العنوان"),
    (r"\b(?:personal (?:photo|photograph)|passport[- ]size (?:photo|photograph)|headshot)\b|(?:ال)?صور[ةه] (?:ال)?شخصي[ةه]",
     "personal photograph", "صورة شخصية"),
)
ACTIONS = (
    (r"\b(?:enter|record|correct|amend)\b|تسجيل|تصحيح|تعديل", "Correct or enter", "صحّح أو سجّل"),
    (r"\bupdate\b|تحديث", "Update", "حدّث"),
    (r"\breplace\b|استبدال", "Replace", "استبدل"),
    (r"\brenew\b|تجديد", "Renew", "جدّد"),
    (r"\b(?:attach|upload|provide|submit)\b|إرفاق|ارفاق|تحميل|تقديم", "Provide", "قدّم"),
    (r"\bmissing\b|ناقص", "Noted as missing", "مبيّن كمستند ناقص"),
)
NEGATIVE = re.compile(r"\b(?:do not|don.t|no need|not required|already (?:submitted|provided))\b"
                      r"|لا (?:داعي|حاجة|يلزم|ترفق|تحدّث|تحدث)|غير مطلوب", re.I)
MATCH_ATTACHMENT = re.compile(
    r"(?:match|exactly|as (?:shown|recorded)).{0,90}(?:attached|attachment)"
    r"|كما (?:هو )?(?:مسجل|مذكور|موضح).{0,80}مرفق", re.I,
)


def modification_reference(question, prior):
    question = routing_text(question)
    refs = task_references(question)
    if not MODIFICATION_TOPIC.search(question) or not REVIEW_TOPIC.search(question):
        return ""
    if refs:
        return refs[0] if len(refs) == 1 and APPLICATION_NUMBER.fullmatch(refs[0]) else ""
    number = prior.get("licensingApplicationNumber", "")
    return number if same_application_requested(question) and APPLICATION_NUMBER.fullmatch(number) else ""


def safe_status(value):
    return value.strip() if isinstance(value, str) and re.fullmatch(r"[\w \-]{1,80}", value.strip()) else ""


def _review_timestamp(item):
    value = item.get("approvalTime")
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def review_document_fields(text):
    """Emit recognized field/action pairs and never copy values out of free text."""
    findings = set()
    for part in re.split(r"[,،;؛\n]|\s+(?:and\s+|و)(?=(?:enter|correct|update|replace|attach|upload|provide|تسجيل|تصحيح|تحديث|إرفاق|تقديم))", text, flags=re.I):
        if NEGATIVE.search(part):
            continue
        actions = [(match.start(), i) for i, (pattern, _, _) in enumerate(ACTIONS)
                   if (match := re.search(pattern, part, re.I))]
        if not actions:
            continue
        _, action = min(actions)
        for i, (pattern, _, _) in enumerate(DOCUMENT_FIELDS):
            if re.search(pattern, part, re.I):
                # A clause about the license number is satisfied by the more
                # specific field, even when it also names the attached license.
                if i == 3 and re.search(DOCUMENT_FIELDS[0][0], part, re.I):
                    continue
                findings.add((i, action, i == 0 and bool(MATCH_ATTACHMENT.search(part))))
    return findings


def project_review(detail, timeline, language):
    status = safe_status(detail.get("status"))
    eligible = [(stamp, row) for row in timeline if isinstance(row, dict)
                and str(row.get("approvalResult") or "").strip().casefold() in {"request modification", "طلب تعديل"}
                and (stamp := _review_timestamp(row))]
    if not eligible:
        return status, None, ()
    latest = max(item[0] for item in eligible)
    findings = set()
    for stamp, row in eligible:
        if stamp != latest:
            continue
        for key in ("approvalComment", "reasonEn", "reasonAr"):
            value = row.get(key)
            if isinstance(value, str) and 0 < len(value) <= 4000:
                findings.update(review_document_fields(value))
    facts = []
    for index, action, match_attachment in sorted(findings):
        _, en, ar = DOCUMENT_FIELDS[index]
        if index == 0 and match_attachment:
            facts.append("صحّح رقم الرخصة التجارية ليطابق الرخصة المرفقة." if language == "ar" else
                         "Correct the trade license number to match the attached trade license.")
        else:
            _, en_verb, ar_verb = ACTIONS[action]
            facts.append(f"{ar_verb}: {ar}." if language == "ar" else f"{en_verb}: {en}.")
    raw_time = next(row["approvalTime"] for stamp, row in eligible if stamp == latest)
    return status, raw_time, tuple(facts)


async def read_review(principal, origin, number, language, *, transport=None):
    """Bind the task ID through the caller's queue and verify the detail echo."""
    if not principal.umc_token or not APPLICATION_NUMBER.fullmatch(number):
        raise PermissionError("licensing_review_identity_required")
    receipts = []
    rows = []
    for view in ("todo", "completed"):
        with http_stage("licensing.review_search." + view):
            rows, receipt = await read_application_tasks(
                principal, origin, TEAM_PAGE, query=number, view=view, transport=transport,
            )
        receipts.append({**receipt, "endpoint": "POST " + receipt["endpoint"]})
        if not receipt["complete"] or len(rows) > 1:
            raise ValueError("licensing_review_lookup_unverified")
        if rows:
            break
    if not rows:
        return None, receipts
    task = rows[0]
    if task.get("sourceType") != "application" or str(task.get("taskNo") or "").casefold() != number.casefold():
        raise ValueError("licensing_review_row_unverified")
    raw_id = str(task.get("sourceId") or "")
    task_id = str(UUID(raw_id))
    if raw_id.casefold() != task_id:
        raise ValueError("licensing_review_task_id_invalid")
    headers = {"Authorization": "Bearer " + principal.umc_token, "X-Request-ID": principal.request_id}
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        with http_stage("licensing.review_detail"):
            response = await client.get(origin.rstrip("/") + DETAIL + "/" + task_id, headers=headers)
    if response.status_code in {401, 403}:
        raise PermissionError("licensing_review_source_denied")
    response.raise_for_status()
    if len(response.content) > 4 * 1024 * 1024:
        raise ValueError("licensing_review_body_budget")
    review = unwrap(response.json())
    detail = review.get("detail") if isinstance(review, dict) else None
    timeline = review.get("applicationTimeline") if isinstance(review, dict) else None
    if (not isinstance(detail, dict) or str(detail.get("applicationNumber") or "").casefold() != number.casefold()
            or not isinstance(timeline, list)):
        raise ValueError("licensing_review_detail_binding")
    receipts.append({"endpoint": "GET " + DETAIL + "/{taskId}", "http": 200, "detailIdentityVerified": True})
    return project_review(detail, timeline, language), receipts
