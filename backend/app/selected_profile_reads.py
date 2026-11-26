"""Narrow read intents and localized projections for the selected Profile."""
from __future__ import annotations

from collections import defaultdict
import re

from .application_listing import _cell
from .customer_record_intent import normalize_record_text

PROFILE_TOOLS = {
    "service_eligibility": "umc.services.eligible",
    "profile_status": "umc.profile.summary",
}
_CATALOGUE = re.compile(
    r"(?:can i (?:apply for|view|access|use)|am i eligible to apply for) "
    r"(?:the )?(?:individual|personal) services"
    r"|(?:what|which) (?:individual|personal) services (?:are available to me|can i apply for)"
    r"|(?:هل )?(?:يمكنني|استطيع) (?:التقديم (?:علي|ل)|استعراض|عرض) "
    r"(?:الخدمات|خدمات) (?:(?:المخصصه )?للافراد|الفرديه)"
    r"|ما (?:هي )?(?:الخدمات|خدمات) (?:الفرديه|المخصصه للافراد) المتاحه لي"
)
_PROFILE = re.compile(
    r"(?:is my (?:individual |personal )?profile (?:valid|active|approved)"
    r"|what is (?:the status of my (?:individual |personal )?profile|my (?:individual |personal )?profile status))"
    r"|(?:هل )?ملفي(?: الشخصي| الفردي)? (?:صالح|نشط|فعال|معتمد|ساري(?: المفعول)?)"
    r"|ما (?:هي )?حاله ملفي(?: الشخصي| الفردي)?"
)


_SELECTED = re.compile(
    r"which profile is currently selected|is my (?:individual|personal) profile the profile currently selected in my session"
    r"|ما الملف المحدد حاليا|هل ملفي الفردي هو الملف المحدد حاليا في جلستي"
)
_SUBMISSION = re.compile(
    r"can i submit an application using my (?:individual|personal) profile"
    r"|هل (?:استطيع|يمكنني) تقديم طلب باستخدام ملفي الفردي"
)


def selected_profile_question(content: str) -> str | None:
    text = normalize_record_text(content).strip(" .؟?!")
    if _SELECTED.fullmatch(text):
        return "identity"
    if _SUBMISSION.fullmatch(text):
        return "submission"
    return None

def current_profile_read(content: str) -> str | None:
    normalized = normalize_record_text(content).strip(" .؟?!")
    if _CATALOGUE.fullmatch(normalized):
        return "service_eligibility"
    if _PROFILE.fullmatch(normalized) or selected_profile_question(content):
        return "profile_status"
    return None


def catalogue_answer(result: dict, language: str) -> str | None:
    data = result.get("result")
    if not result.get("ok") or not isinstance(data, dict) or data.get("scope") != "current_profile_available_services":
        return None
    total, services = data.get("total"), data.get("services")
    if type(total) is not int or total < 0 or not isinstance(services, list) or len(services) != total:
        return None
    ar = language == "ar"
    directory = "[دليل الخدمات](/services)" if ar else "[Services](/services)"
    if not total:
        return (f"لا يعرض {directory} خدمات متاحة للملف المحدد حاليًا." if ar
                else f"{directory} does not show any available services for the selected profile.")
    suffix = "Ar" if ar else "En"
    groups = defaultdict(list)
    for service in services[:100]:
        if not isinstance(service, dict):
            return None
        name = service.get("name" + suffix)
        if isinstance(name, str) and name.strip():
            groups[_cell(service.get("categoryName" + suffix) or "", "")].append(_cell(name, ""))
    lines = [
        f"يعرض {directory} **{total}** خدمة للملف المحدد. يمكنك استعراضها أو بدء تقديم طلب؛ وتُحدَّد الأهلية والموافقة لكل خدمة على حدة."
        if ar else f"{directory} shows **{total}** services for the selected profile. You can review them or start an application. Eligibility and approval are determined for each service separately.",
    ]
    for category, names in groups.items():
        if category:
            lines.extend(["", f"**{category}**"])
        elif len(lines) == 1:
            lines.append("")
        lines.extend(f"- {name}" for name in names)
    if sum(map(len, groups.values())) != total:
        lines.extend(["", f"راجع {directory} لعرض بقية الخدمات." if ar else f"See {directory} for the remaining services."])
    return "\n".join(lines)


def profile_status_answer(result: dict, language: str, *, question: str | None = None, name: str | None = None) -> str | None:
    data = result.get("result")
    if not result.get("ok") or not isinstance(data, dict) or data.get("scope") != "current_selected_umc_profile":
        return None
    profile = data.get("selectedProfile")
    details = data.get("selectedProfileDetails")
    if not isinstance(profile, dict):
        return None
    details = details if isinstance(details, dict) else {}
    ar = language == "ar"
    active = details.get("isActive", profile.get("isActive"))
    status = profile.get("profileStatus") or profile.get("reviewStatus") or profile.get("status")
    if isinstance(status, dict):
        status = status.get("nameEn")
    approved = profile.get("isApproved") is True or str(status).strip().casefold() in {"3", "approved", "معتمد", "موافق عليه"}
    kind = str(profile.get("profileKind") or "").casefold()
    if question == "identity" and kind in {"individual", "establishment"} and name:
        label = _cell(name, "")
        type_label = ({"individual": "فردي", "establishment": "منشأة"} if ar else
                      {"individual": "individual", "establishment": "establishment"})[kind]
        return f"الملف المحدد حاليًا هو **{label}** ({type_label})." if ar else f"The currently selected Profile is **{label}** ({type_label})."
    if question == "submission":
        if kind != "individual":
            return ("الملف المحدد ليس ملفًا فرديًا. اختر ملفك الفردي قبل التحقق من الخدمات المتاحة." if ar else
                    "The selected Profile is not individual. Select your individual Profile before checking available services.")
        if active is True and approved:
            return ("ملفك الفردي المحدد نشط ومعتمد. يمكنك بدء تقديم طلب من [دليل الخدمات](/services) إذا كانت الخدمة متاحة لهذا الملف. لم أقدّم أي طلب." if ar else
                    "Your selected individual Profile is active and approved. You can start an application in [Services](/services) if the service is available for this Profile. I have not submitted an application.")
    if active is True and approved:
        return "الملف المحدد نشط ومعتمد." if ar else "The selected profile is active and approved."
    if active is False:
        return "الملف المحدد غير نشط." if ar else "The selected profile is inactive."
    if active is True:
        return ("الملف المحدد نشط، ولم أتمكن من تأكيد حالة الموافقة عليه."
                if ar else "The selected profile is active. Its approval status could not be verified.")
    if approved:
        return ("الملف المحدد معتمد، ولم أتمكن من التحقق مما إذا كان نشطًا حاليًا."
                if ar else "The selected profile is approved. I could not verify whether it is currently active.")
    return None
