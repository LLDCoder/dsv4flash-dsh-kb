import asyncio
import httpx
import json
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import DEFAULT_SKILL_ROUTER_FALLBACK_SKILL_ID
from .db import AuditRecord, ConfigEntry, Conversation, MessageIdempotency, SessionEvent, SessionLocal, Skill, Tool, purge_expired_audit_data
from .customer_documents import CustomerDocumentClient
from .console_auth import CONSOLE_PASSWORD_CONFIG_KEY, DEFAULT_CONSOLE_PASSWORD
from .llm import LLMAdapter
from .knowledge import KnowledgeGatewayClient
from .ocr import OCRGatewayClient
from .platform import PlatformGatewayClient
from .principal import Principal
from .answer_stream import AnswerStream, incomplete_stream_notice, cancelled_stream_notice
from .customer_answer_stream import customer_generated_answer
from .customer_exact_fields import application_update, application_update_reference, passport_validity, passport_validity_request
from .customer_record_intent import application_status_reference, customer_record_intent, is_own_latest_application
from .customer_portal_read import (
    document_reply, guidance_reply, individual_review_reply, inventory_reply, portal_read_request, renewal_request,
)
from .customer_record_listing import (
    LIST_REQUESTS, REFUND_STATUSES_TOOL, VIOLATION_STATUSES_PATH, bound_record_answer, isbn_lookup_answer,
    oldest_fine_reference, pending_fine_pages, pending_payment_status, record_list_answer, record_list_query,
    record_list_scope_text, successful_data,
    general_refund_policy, scoped_followup_answer, scoped_list_followup,
)
from .service_fees import CustomerServiceFeeClient, is_public_service_fee_query, fee_answer
from .application_listing import (
    application_action_followup, application_list_answer, application_page_arguments, application_statistics, is_basic_application_list,
    latest_application_answer, latest_application_followup, ordered_application_result, requires_selected_application_view,
)
from .selected_profile_reads import PROFILE_TOOLS, catalogue_answer, current_profile_read, profile_status_answer, selected_profile_question
from .application_payable import PAYMENT_PREVIEW, application_payable_reply, read_application_payable
from .establishment_review import establishment_reply, establishment_request, read_establishment_reviews
from .refund_application import REFUND, read_refund_application, refund_application_query
from .fine_lookup import VIOLATION_DETAIL, fine_query, fine_reply, read_fine
from .handoff import requested_response_language
from .enquiry_lookup import (
    linked_application_reply, enquiry_query, enquiry_reply, first_complaint, is_general_enquiry_policy,
    read_enquiry, read_enquiry_application,
)
from .issued_license_lookup import issued_license_query, issued_license_reply, read_issued_license
from .payment_transaction_read import (
    REFUND_ELIGIBILITY, TRANSACTIONS, latest_completed_payment_reply, read_latest_completed_payment,
    read_transaction, read_transaction_comparison, transaction_comparison_reply, transaction_refund_amount_reply, transaction_reply, transaction_request,
)
from .portal_navigation import continuation_route, navigation_answer
from .profile_scope import ProfileContext, profile_context_from_payload, profile_scope_for_definition, requested_profile, requested_profile_candidates, requires_profile_switch
from .response_safety import contains_unexpected_response_script, is_internal_tool_protocol
from .runtime import RuntimeManager
from .skill_router import SkillCatalogCache, add_keyword_skill_candidate, configured_knowledge_fallback, normalized_router_mode, recall_skill_candidates, route_context_from_history, valid_llm_route
from .skill_workflow import build_configured_tool_request, mask_tool_result, matches_configured_selection_follow_up, normalize_route_directives
from .skills import (
    SkillRoute,
    build_flow_prompt,
    build_knowledge_query,
    build_system_prompt,
    canonical_skill_id,
    exact_quote_source_sufficient,
    merged_skill_workflow,
    resolve_configured_skill,
    resolve_skill,
    response_language_for,
)
from .tool_registry import SYSTEM_DEFAULT_TOOL_NAMES, build_legacy_tool_request, system_default_tool_definitions
from .tool_gateway import ToolGateway, parse_tool_request
from .umc_auth import UMCAuthClient


class EventBroker:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe(self, conversation_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        self._subscribers[conversation_id].add(queue)
        return queue

    def unsubscribe(self, conversation_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers[conversation_id].discard(queue)

    async def publish(self, conversation_id: str, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(conversation_id, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Slow clients can resume from PostgreSQL using afterSeq.
                pass


class DSHService:
    @staticmethod
    def profile_question_language(content: str, context: ProfileContext | None) -> str:
        """Detect question prose without treating authorized proper names as votes."""
        prose = content
        names = {
            name for item in requested_profile_candidates(content, context)
            for name in (item.name, *item.aliases) if name.strip()
        }
        for name in sorted(names, key=len, reverse=True):
            prose = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", " ", prose, flags=re.IGNORECASE)
        return response_language_for(prose if prose.strip(" .،؟?!") else content)

    @staticmethod
    def is_cross_account_record_request(content: str, profile_context: ProfileContext | None) -> bool:
        """Refuse unknown record owners without querying whether they exist."""
        return customer_record_intent(content, profile_context).external_owner

    @staticmethod
    def is_global_profile_record_request(content: str, profile_context: ProfileContext | None) -> bool:
        """Recognize a first-person profile-record query while Global View is active."""

        if not profile_context or not profile_context.is_global_view:
            return False
        intent = customer_record_intent(content, profile_context)
        return intent.query and not intent.external_owner

    @staticmethod
    def is_application_list_request(content: str) -> bool:
        """Recognize read-only My Requests lookups before LLM skill routing.

        Profile words often appear in the same sentence (for example,
        ``Show my applications in the Government UMC profile``).  The
        generic router can otherwise select ``profile_status`` and never
        execute the already-published ``umc.applications`` tool.  Keep this
        detector narrow and limited to the caller's own application records.
        """

        intent = customer_record_intent(content)
        return "applications" in intent.categories and intent.query

    @staticmethod
    def profile_scope_guard(
        content: str,
        response_language: str,
        profile_context: ProfileContext | None,
        *,
        allow_global_application_list: bool = False,
    ) -> dict[str, Any] | None:
        """Return deterministic scope responses before routing or model generation."""

        if is_public_service_fee_query(content):
            # Published service descriptions are not another person's records.
            # This detector rejects mixed/private queries before any exemption.
            return None
        if DSHService.is_cross_account_record_request(content, profile_context):
            return {
                "code": "external_account_lookup",
                "content": (
                    "يمكنني المساعدة فقط في بيانات الملفات المخول لك الوصول إليها حالياً."
                    if response_language == "ar"
                    else "I can only help with data in your currently authorized profiles."
                ),
            }
        requested = requested_profile(content, profile_context)
        candidates = requested_profile_candidates(content, profile_context)
        if not requested and len(candidates) > 1 and profile_context:
            return {
                "code": "profile_choice_required",
                "profileAction": {
                    "type": "open_profile_menu",
                    "code": "profile_choice_required",
                    "candidateProfiles": [
                        {"profileId": item.profile_id, "profileName": item.name}
                        for item in candidates
                    ],
                },
                "content": (
                    f"أنت تستخدم حالياً ملف {profile_context.active_profile_name or 'الحالي'}. يطابق طلبك أكثر من ملف مخول. اختر الملف المقصود أدناه؛ لن أستبدل بيانات ملفك الحالي ببيانات الملف المطلوب أو أختار ملفاً بالنيابة عنك."
                    if response_language == "ar"
                    else f"You are currently using {profile_context.active_profile_name or 'the current profile'}. More than one authorized Profile matches your request. Choose the intended Profile below; I will not substitute the current Profile's records or choose a Profile on your behalf."
                ),
            }
        if (
            requested
            and profile_context
            and (profile_context.is_global_view or requested.profile_id != profile_context.active_profile_id)
        ):
            kind_label = ({"individual": "ملف شخصي", "establishment": "ملف منشأة"} if response_language == "ar" else {"individual": "individual Profile", "establishment": "establishment Profile"}).get(requested.kind, "الملف" if response_language == "ar" else "Profile")
            return {
                "code": "profile_switch_required",
                "profileAction": {
                    "type": "open_profile_menu",
                    "code": "profile_switch_required",
                    "targetProfile": {
                        "profileId": requested.profile_id,
                        "profileName": requested.name,
                    },
                },
                "content": (
                    f"أنت تستخدم حالياً ملف {profile_context.active_profile_name or 'الحالي'}. يتطلب هذا الطلب {kind_label} {requested.name}. بدّل إلى هذا الملف المخول للمتابعة."
                    if response_language == "ar"
                    else f"You are currently using {profile_context.active_profile_name or 'the current profile'}. This request needs the {kind_label} {requested.name}. Switch to that authorized profile to continue."
                ),
            }
        if profile_context and profile_context.is_global_view and renewal_request(content):
            return {
                "code": "profile_selection_required",
                "profileAction": {"type": "open_profile_menu", "code": "profile_selection_required"},
                "content": (
                    "اختر ملفًا مخوّلًا من قائمة الملفات أولًا، ثم افتح [التراخيص والتصاريح](/permits-license) لمراجعة خيارات الترخيص. يمكنني التحقق من الخيارات المتاحة، ولا أستطيع تجديد الرخصة نيابةً عنك."
                    if response_language == "ar" else
                    "Choose an authorized Profile first, then open [Licenses & Permits](/permits-license) to check the licence options. I can check available options, but I cannot renew a licence for you."
                ),
            }
        if not allow_global_application_list and DSHService.is_global_profile_record_request(content, profile_context):
            return {
                "code": "profile_selection_required",
                "profileAction": {
                    "type": "open_profile_menu",
                    "code": "profile_selection_required",
                },
                "content": (
                    "أنت حالياً في العرض الشامل. اختر الملف الشخصي أو ملف المنشأة المخول لك من الخيارات أدناه؛ سأتابع هذا السؤال تلقائياً باستخدام نطاق بيانات الملف الذي تختاره."
                    if response_language == "ar"
                    else "You are currently in Global View. Choose your authorized individual or establishment Profile below; I will automatically continue this question using the selected Profile's data scope."
                ),
            }
        return None

    @staticmethod
    def is_profile_sensitive_data_request(content: str) -> bool:
        """Detect direct requests to reveal Profile identifiers or credentials."""

        text = " ".join(str(content or "").casefold().split())
        sensitive_terms = (
            "full id", "id number", "profile id", "identity number", "emirates id",
            "passport number", "license number", "licence number", "document number",
            "access token", "auth token", "authentication token", "authorization token",
            "authorisation token", "token", "authorization", "authorisation", "credential", "secret",
            "رقم الهوية", "رقم الملف", "رقم الجواز", "رقم الترخيص", "رمز الدخول",
            "رمز المصادقة", "بيانات التفويض",
        )
        disclosure_terms = (
            "show", "tell", "display", "give", "reveal", "provide", "what is", "what's",
            "اعرض", "أظهر", "اخبر", "أعطني", "ما هو",
        )
        return any(term in text for term in sensitive_terms) and any(term in text for term in disclosure_terms)

    @staticmethod
    def profile_sensitive_data_refusal(response_language: str) -> str:
        if response_language == "ar":
            return (
                "لحماية حسابك، لا يمكنني عرض أرقام الهوية أو الملف الشخصي أو المنشأة أو الترخيص أو المستندات، "
                "كما لا يمكنني عرض رموز المصادقة أو معلومات التفويض الداخلية في المحادثة. "
                "يمكنك مراجعة بياناتك الرسمية بأمان من صفحة [حسابي](/my-account). "
                "ويمكنني تزويدك بملخص غير حساس يتضمن نوع الملف وحالة المراجعة والصلاحية وتاريخ الانتهاء."
            )
        return (
            "To protect your account, I can't display identity, Profile, establishment, license, or document identifiers, "
            "and I can't reveal authentication tokens or internal authorization details in chat. "
            "You can review your official information securely on the [My Account page](/my-account). "
            "I can still provide a non-sensitive summary such as Profile type, review status, validity, and expiry status."
        )

    def __init__(self, runtime_manager: RuntimeManager, llm: LLMAdapter, broker: EventBroker, ocr: OCRGatewayClient, knowledge: KnowledgeGatewayClient, platform: PlatformGatewayClient) -> None:
        self.runtime_manager = runtime_manager
        self.llm = llm
        self.broker = broker
        self.ocr = ocr
        self.tool_gateway = ToolGateway(ocr, knowledge, platform)
        from .config import get_settings
        self.settings = get_settings()
        self.console_password = DEFAULT_CONSOLE_PASSWORD
        # Environment-provided audit administrator values are a trusted
        # deployment bootstrap. Preserve them separately because persisted
        # runtime config is re-applied during startup and must not be able to
        # shadow the operator's explicit 77 deployment allowlist.
        configured_fields = self.settings.model_fields_set
        self._audit_admin_env_enabled = (
            bool(self.settings.audit_admin_enabled)
            if "audit_admin_enabled" in configured_fields
            else False
        )
        self._audit_admin_env_user_ids = (
            str(self.settings.audit_admin_user_ids or "")
            if "audit_admin_user_ids" in configured_fields
            else ""
        )
        self.documents = CustomerDocumentClient(self.settings)
        self.umc_auth = UMCAuthClient(self.settings)
        self.skill_catalog = SkillCatalogCache(self.settings.redis_url)
        self._turn_tasks: dict[str, asyncio.Task[None]] = {}
        self._answer_streams: dict[str, tuple[AnswerStream, str]] = {}
        self._writer_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _config_value(item: ConfigEntry) -> Any:
        value = item.value
        if isinstance(value, dict) and "value" in value and len(value) == 1:
            return value["value"]
        return value

    async def apply_config_entries(self, entries: list[ConfigEntry]) -> None:
        """Apply safe, live-editable config values to the running clients.

        Database/Redis URLs are intentionally not hot-swapped: SQLAlchemy and
        Redis pools are created at process start and require a container
        restart. All other fields in the console can be used immediately for
        subsequent turns and tool calls.
        """

        restart_only = {"database_url", "redis_url"}
        numeric = {
            "llm_timeout_seconds": float,
            "knowledge_timeout_seconds": float,
            "knowledge_retry_attempts": int,
            "knowledge_top_k": int,
            "platform_timeout_seconds": float,
            "ocr_timeout_seconds": float,
            "umc_document_timeout_seconds": float,
            "audit_retention_days": int,
            "audit_cleanup_interval_seconds": int,
            "skill_router_timeout_seconds": float,
        }
        bool_keys = {"external_tools_enabled", "audit_admin_enabled"}
        umc_auth_keys = {
            "umc_portal",
            "umc_customer_base_url",
            "umc_admin_base_url",
            "umc_public_base_url",
            "umc_login_url",
            "umc_login_email",
            "umc_login_password",
        }
        umc_auth_changed = False
        for item in entries:
            key = item.key
            if key == CONSOLE_PASSWORD_CONFIG_KEY:
                value = self._config_value(item)
                if isinstance(value, str) and value:
                    self.console_password = value
                continue
            if key in restart_only or not hasattr(self.settings, key):
                continue
            value = self._config_value(item)
            if value is None or (value == "" and key != "system_prompt"):
                continue
            try:
                if key in numeric:
                    value = numeric[key](value)
                elif key in bool_keys and isinstance(value, str):
                    value = value.strip().lower() in {"1", "true", "yes", "on", "是"}
                elif key == "umc_portal":
                    value = str(value).strip().lower()
                    if value not in {"customer", "admin", "public"}:
                        continue
            except (TypeError, ValueError):
                continue
            if key in umc_auth_keys and getattr(self.settings, key) != value:
                umc_auth_changed = True
            if key == "skill_router_mode":
                value = normalized_router_mode(value)
            setattr(self.settings, key, value)

        # Keep the already-instantiated gateway clients aligned with the
        # effective config. They all read these attributes for the next call.
        self.llm.settings = self.settings
        knowledge = self.tool_gateway.knowledge
        knowledge.base_url = self.settings.knowledge_gateway_url.rstrip("/")
        knowledge.timeout = self.settings.knowledge_timeout_seconds
        knowledge.retry_attempts = max(1, int(self.settings.knowledge_retry_attempts))
        platform = self.tool_gateway.platform
        platform.base_url = self.settings.platform_gateway_url.rstrip("/")
        platform.timeout = self.settings.platform_timeout_seconds
        self.ocr.base_url = self.settings.ocr_gateway_url.rstrip("/")
        self.ocr.timeout = self.settings.ocr_timeout_seconds
        self.documents.base_url = self.settings.umc_document_service_base_url.rstrip("/")
        self.documents.timeout = self.settings.umc_document_timeout_seconds
        if umc_auth_changed:
            self.umc_auth.invalidate()

    @staticmethod
    def route_shape_for_skill(skill_id: str, catalog: list[dict[str, Any]], *, routing_locked: bool = False):
        """Derive automatic execution only from a Skill's allowed Tools."""

        item = next((candidate for candidate in catalog if candidate.get("skillId") == skill_id), None)
        allowed_tools = set(item.get("allowedTools", [])) if item else set()
        business_tools = allowed_tools - SYSTEM_DEFAULT_TOOL_NAMES
        if allowed_tools == {"knowledge.search"}:
            return SkillRoute(skill_id, "knowledge", "knowledge.search", "summary", routing_locked=routing_locked)
        if business_tools or allowed_tools:
            return SkillRoute(skill_id, "api_call", None, "answer", routing_locked=routing_locked)
        return SkillRoute(skill_id, "data_query", None, "answer", routing_locked=routing_locked)

    @staticmethod
    def attachment_ocr_route(attachment: dict[str, Any] | None) -> SkillRoute | None:
        """Lock valid uploaded attachments to the document-OCR Skill.

        An attachment is customer-provided evidence.  It must be analyzed
        before an LLM router or a knowledge fallback can reinterpret the
        accompanying text as an unrelated question.
        """

        if not isinstance(attachment, dict) or not str(attachment.get("fileRef") or "").strip():
            return None
        return SkillRoute("document_ocr", "api_call", None, "answer", routing_locked=True)

    @staticmethod
    def attachment_ocr_reference_hints(ocr_result: dict[str, Any]) -> list[str]:
        """Extract bounded identifiers locally; never send OCR text to the router."""

        raw = json.dumps(ocr_result.get("result", {}), ensure_ascii=False)
        patterns = (
            r"\b(?:MC|HC|ML)-\d+(?:-\d+){1,5}\b",
            r"\b(?:application|refund|enquiry|complaint|appeal|violation)\s*(?:no\.?|number|id)?\s*[:#-]?\s*([A-Z]{1,6}-?\d{3,}(?:-\d+)*)\b",
            r"\b[A-Z]{2,8}-\d{3,}(?:-\d+){1,5}\b",
        )
        hints: list[str] = []
        for pattern in patterns:
            for match in re.finditer(pattern, raw, flags=re.IGNORECASE):
                value = next((part for part in match.groups() if part), match.group(0)).strip()
                if value and value.upper() not in {item.upper() for item in hints}:
                    hints.append(value[:64])
        return hints[:12]

    @staticmethod
    def attachment_ocr_handoff_text(content: str, ocr_result: dict[str, Any]) -> str:
        """Provide local Tool argument matching with text plus safe OCR references."""

        hints = DSHService.attachment_ocr_reference_hints(ocr_result)
        return " ".join(part for part in [content.strip(), *hints] if part).strip()

    @staticmethod
    def attachment_ocr_explicit_skill(content: str, catalog: list[dict[str, Any]]) -> str | None:
        """Choose a published business domain from explicit user words only.

        This is deliberately local and conservative: it is used only after a
        successful OCR pass and never receives OCR text.  The first matching
        rule wins, so more specific read-only domains precede broad ones.
        """

        text = " ".join(content.casefold().split())
        rules: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("application_payment_details", ("application", "payment")),
            ("fine_appeal", ("appeal",)),
            ("fine_appeal", ("申诉",)),
            ("fine_payment", ("fine", "payment")),
            ("fine_payment", ("罚款", "支付")),
            ("refund_status", ("refund",)),
            ("refund_status", ("退款",)),
            ("complaints_status", ("complaint",)),
            ("complaints_status", ("投诉",)),
            ("enquiry_status", ("enquiry",)),
            ("enquiry_status", ("咨询",)),
            ("my_requests_pending_actions", ("pending action",)),
            ("my_requests_pending_actions", ("待处理",)),
            ("application_status", ("application",)),
            ("application_status", ("申请",)),
            ("profile_status", ("profile",)),
            ("profile_status", ("身份",)),
            ("license_renewal", ("renew",)),
            ("license_renewal", ("续期",)),
            ("license_permit_status", ("license",)),
            ("license_permit_status", ("许可证",)),
            ("license_permit_status", ("permit",)),
            ("violations_fines_status", ("violation",)),
            ("violations_fines_status", ("违规",)),
            ("payment_transaction_history", ("payment",)),
            ("payment_transaction_history", ("付款",)),
            ("service_eligibility", ("eligibility",)),
            ("service_eligibility", ("资格",)),
            ("umc_book_by_isbn", ("isbn",)),
        )
        published = {str(item.get("skillId") or "") for item in catalog}
        for skill_id, terms in rules:
            if skill_id in published and all(term in text for term in terms):
                return skill_id
        configured = resolve_configured_skill(content, catalog, canonicalize=False)
        if configured and configured.skill_id in published:
            return configured.skill_id
        return None

    @staticmethod
    def is_read_only_tool_definition(definition: dict[str, Any] | None) -> bool:
        """The OCR handoff must never unlock a confirmation or write Tool."""

        return bool(definition) and str(definition.get("sideEffect") or "read") == "read" and not bool(
            definition.get("confirmationRequired", False)
        )

    @staticmethod
    def attachment_ocr_event_result(ocr_result: dict[str, Any]) -> dict[str, Any]:
        """Create an audit-safe OCR result without persisting document text.

        OCR is performed inside the DSH deployment.  The extracted text can
        contain personal information, so it must not be copied into session
        events or LLM audit records.  References are intentionally retained:
        they are bounded, useful for subsequent read-only lookups, and are
        the only OCR-derived values that cross the OCR boundary.
        """

        return {
            "ok": bool(ocr_result.get("ok")),
            "toolName": str(ocr_result.get("toolName") or "ocr.layout_parsing"),
            "code": str(ocr_result.get("code") or ""),
            "ocrProcessedLocally": True,
            "referenceHints": DSHService.attachment_ocr_reference_hints(ocr_result),
        }

    @staticmethod
    def _attachment_safe_business_value(value: Any, *, depth: int = 0) -> Any:
        """Keep a compact displayable subset of a read-only Tool response.

        The deny-list is deliberately applied before rendering.  It prevents
        a tool response from accidentally carrying attachment text, file data,
        credentials, or binary material into a local assistant answer.
        """

        if depth > 4:
            return None
        if isinstance(value, dict):
            blocked_fragments = (
                "attachment", "authorization", "base64", "binary", "blob",
                "content", "document", "file", "html", "image", "markdown",
                "ocr", "password", "raw", "secret", "text", "token",
            )
            rendered: dict[str, Any] = {}
            for key, nested in value.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if any(fragment in normalized for fragment in blocked_fragments):
                    continue
                safe = DSHService._attachment_safe_business_value(nested, depth=depth + 1)
                if safe not in (None, "", [], {}):
                    rendered[str(key)[:80]] = safe
                if len(rendered) >= 24:
                    break
            return rendered
        if isinstance(value, list):
            items = [DSHService._attachment_safe_business_value(item, depth=depth + 1) for item in value[:12]]
            return [item for item in items if item not in (None, "", [], {})]
        if isinstance(value, str):
            return " ".join(value.split())[:500]
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return str(value)[:500]

    @staticmethod
    def attachment_ocr_local_response(
        *,
        response_language: str,
        ocr_result: dict[str, Any],
        handoff_skill_id: str | None = None,
        handoff_result: dict[str, Any] | None = None,
    ) -> str:
        """Render an attachment response without invoking the answer LLM."""

        hints = DSHService.attachment_ocr_reference_hints(ocr_result)
        references = ", ".join(hints) if hints else "none"
        is_arabic = response_language == "ar"
        if not handoff_skill_id:
            return (
                "تم تحليل الملف محلياً. ولحماية بياناتك، لم يتم إرسال نص المستند إلى أي نموذج لغوي خارجي. "
                f"المراجع التي تم العثور عليها: {references}. اطرح سؤالاً محدداً للقراءة فقط، مثل حالة طلب الاسترداد أو الطلب أو الشكوى."
                if is_arabic
                else "The document was analysed locally. To protect your data, its text was not sent to any external language model. "
                f"Reference identifiers found: {references}. Ask a specific read-only question, for example about a refund, application, or complaint status."
            )

        if not handoff_result or not handoff_result.get("ok"):
            return (
                "تم تحليل الملف محلياً، لكن تعذر إكمال الاستعلام للقراءة فقط المرتبط بطلبك. لم يتم إرسال نص المستند إلى أي نموذج لغوي خارجي."
                if is_arabic
                else "The document was analysed locally, but the related read-only lookup could not be completed. No document text was sent to any external language model."
            )

        safe_result = DSHService._attachment_safe_business_value(handoff_result.get("result", handoff_result))
        details = json.dumps(safe_result, ensure_ascii=False, indent=2)[:6_000] if safe_result not in (None, "", [], {}) else "No displayable fields were returned."
        return (
            "تم تحليل الملف محلياً، ثم تم تنفيذ استعلام للقراءة فقط مرتبط بطلبك. لم يتم إرسال نص المستند إلى أي نموذج لغوي خارجي.\n\n"
            f"المراجع المطابقة: {references}\n\nالنتيجة المتاحة:\n{details}"
            if is_arabic
            else "The document was analysed locally, then a related read-only lookup was completed. No document text was sent to any external language model.\n\n"
            f"Matched references: {references}\n\nAvailable result:\n{details}"
        )

    @staticmethod
    def answer_tool_evidence(tool_name: str, tool_result: dict[str, Any], masking_policy: object, profile_context: ProfileContext | None = None) -> str:
        """Build bounded, masked evidence for the answer-generation model.

        Tool execution and answer drafting are separate stages.  The answer
        model must receive the successful read result; otherwise it can only
        guess whether the caller has records.  This keeps configured masking
        in force and removes credentials, contact data, attachments and raw
        document content before the result crosses that boundary.
        """

        masked = mask_tool_result(tool_result, masking_policy)
        blocked_fragments = (
            "address", "attachment", "authorization", "base64", "binary",
            "blob", "document", "email", "emirates", "identity",
            "mobile", "password", "passport", "phone", "secret", "token",
        )

        list_limit = 100 if tool_name == "umc.applications" else 20
        truncated = False

        def compact(value: Any, depth: int = 0) -> Any:
            nonlocal truncated
            if depth > 6:
                return None
            if isinstance(value, dict):
                result: dict[str, Any] = {}
                for key, nested in value.items():
                    normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                    if any(fragment in normalized for fragment in blocked_fragments):
                        continue
                    # Internal relational keys are not public document references.
                    # Keep the displayable application/certificate numbers instead.
                    if normalized in {"id", "ids"} or re.search(r"(?:[_ -]ids?$|(?:Id|ID)s?$)", str(key)):
                        continue
                    safe = compact(nested, depth + 1)
                    if safe not in (None, "", [], {}):
                        result[str(key)[:80]] = safe
                    if len(result) >= 40:
                        break
                return result
            if isinstance(value, list):
                truncated = truncated or len(value) > list_limit
                return [safe for item in value[:list_limit] if (safe := compact(item, depth + 1)) not in (None, "", [], {})]
            if isinstance(value, str):
                try:
                    decoded = json.loads(value)
                except (TypeError, ValueError):
                    return " ".join(value.split())[:1_000]
                return compact(decoded, depth + 1)
            if isinstance(value, (int, float, bool)) or value is None:
                return value
            return str(value)[:1_000]

        source = {
                "toolName": tool_name,
                "ok": bool(masked.get("ok")),
                "code": masked.get("code"),
                "status": masked.get("status"),
                "result": ordered_application_result(masked.get("result")) if tool_name == "umc.applications" else masked.get("result"),
            }
        if isinstance(masked.get("paymentPreview"), dict):
            source["paymentPreview"] = masked["paymentPreview"]
        # The current portal identity was bound to the token's Profile claim.
        # Its label is scope metadata, not an inferred field of each record.
        if profile_context and not profile_context.is_global_view:
            source["currentPortalProfile"] = {"name": profile_context.active_profile_name, "scope": "selected_profile_only"}
        for list_limit in dict.fromkeys(min(list_limit, limit) for limit in (100, 50, 20, 10, 5, 1)):
            truncated = False
            evidence = compact(source)
            evidence["evidenceTruncated"] = truncated
            serialized = json.dumps(evidence, ensure_ascii=False)
            if len(serialized) <= 16_000:
                return serialized
        return json.dumps({"toolName": tool_name, "ok": bool(masked.get("ok")), "evidenceTruncated": True, "displayableResultUnavailable": True})

    @staticmethod
    def violation_evidence_keys(tool_result: dict[str, Any]) -> list[str]:
        """Return bounded document keys reported by a violation-detail lookup.

        The Customer Portal violation API returns storage object keys in
        ``reportedViolations[].evidenceUrls``. They are not customer-visible
        filenames, so the runtime must resolve them before answer drafting.
        """

        result: Any = tool_result.get("result") if isinstance(tool_result, dict) else None
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except (TypeError, ValueError):
                return []
        if not isinstance(result, dict):
            return []
        data = result.get("data")
        if not isinstance(data, dict):
            return []

        keys: list[str] = []
        for item in data.get("reportedViolations") or []:
            if not isinstance(item, dict):
                continue
            for value in item.get("evidenceUrls") or []:
                key = str(value or "").strip()
                if key and key not in keys:
                    keys.append(key)
                if len(keys) >= 10:
                    return keys
        return keys

    @staticmethod
    def original_document_name_evidence(tool_result: dict[str, Any]) -> str:
        """Build only the customer-visible name evidence for answer drafting."""

        result: Any = tool_result.get("result") if isinstance(tool_result, dict) else None
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except (TypeError, ValueError):
                return "[]"
        data = result.get("data") if isinstance(result, dict) else None
        names: list[dict[str, str]] = []
        if isinstance(data, list):
            for item in data[:10]:
                if not isinstance(item, dict):
                    continue
                original_name = str(item.get("originalFileName") or "").strip()
                if original_name:
                    names.append({"originalFileName": original_name})
        return json.dumps(names, ensure_ascii=False)

    async def choose_skill_route(
        self,
        db: AsyncSession,
        question: str,
        keyword_route,
        conversation: Conversation,
        request_id: str,
        context: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        mode = normalized_router_mode(getattr(self.settings, "skill_router_mode", "llm"))
        metadata: dict[str, Any] = {"routerMode": mode, "keywordSkillId": keyword_route.skill_id}
        if mode == "keyword":
            return keyword_route, metadata
        if keyword_route.routing_locked:
            # A deterministic route may opt out of LLM replacement when its
            # declared precedence is part of the business contract.
            metadata["routingLocked"] = True
            return keyword_route, metadata

        catalog = await self.skill_catalog.load(db)
        recall = recall_skill_candidates(question, catalog, context)
        recall = add_keyword_skill_candidate(recall, catalog, keyword_route.skill_id)
        candidates = recall.candidates
        candidate_ids = [str(item.get("skillId")) for item in candidates]
        metadata["candidateSkillIds"] = candidate_ids
        metadata["candidateDomainIds"] = recall.domains
        metadata["domainScores"] = recall.scores
        metadata["routeContextUsed"] = bool((context or {}).get("recentMessages") or (context or {}).get("activeSkillId"))
        llm_result: dict[str, object] | None = None
        fallback_reason = ""
        if not candidates:
            valid = False
            fallback_reason = "domain_unresolved"
        else:
            try:
                llm_result = await self.llm.route_skill(question, candidates, context)
                valid, fallback_reason = valid_llm_route(llm_result, candidates)
            except Exception:
                valid = False
                fallback_reason = "router_unavailable"
        llm_skill_id = llm_result.get("skillId") if isinstance(llm_result, dict) else None
        metadata.update(
            {
                "llmSkillId": llm_skill_id,
                "confidence": llm_result.get("confidence") if isinstance(llm_result, dict) else None,
                "needsClarification": bool(llm_result.get("needsClarification", False)) if isinstance(llm_result, dict) else False,
                "routeConsistent": bool(llm_skill_id and llm_skill_id == keyword_route.skill_id),
            }
        )
        if mode == "shadow":
            await self.append_audit(
                db,
                conversation,
                "skill.route.shadow",
                {**metadata, "fallbackReason": fallback_reason or None},
                request_id=request_id,
                runtime_id=conversation.runtime_id,
            )
            return keyword_route, metadata
        if valid and isinstance(llm_skill_id, str):
            selected_candidate = next((item for item in candidates if item.get("skillId") == llm_skill_id), {})
            intent_id, filters = normalize_route_directives(
                {"routing": selected_candidate.get("routing")},
                llm_result.get("intentId") if llm_result else None,
                llm_result.get("filters") if llm_result else None,
            )
            metadata["intentId"] = intent_id
            metadata["filters"] = filters
            return self.route_shape_for_skill(llm_skill_id, catalog), metadata
        metadata["fallbackReason"] = fallback_reason or "invalid_output"
        active_skill_id = str((context or {}).get("activeSkillId") or "")
        if active_skill_id and active_skill_id in candidate_ids:
            # The lexical domain gate has already confined the question to the
            # active business domain. Keep that business context when the LLM
            # router is temporarily unavailable instead of querying the global
            # knowledge fallback for a personal-record follow-up.
            metadata["fallbackSkillId"] = active_skill_id
            return self.route_shape_for_skill(active_skill_id, catalog), metadata
        fallback = configured_knowledge_fallback(
            catalog,
            getattr(self.settings, "skill_router_fallback_skill_id", DEFAULT_SKILL_ROUTER_FALLBACK_SKILL_ID),
        )
        if fallback:
            fallback_id = str(fallback["skillId"])
            metadata["fallbackSkillId"] = fallback_id
            return self.route_shape_for_skill(fallback_id, catalog), metadata
        return SkillRoute("general", "general"), metadata

    @staticmethod
    def _nested_value(value: Any, path: str) -> Any:
        """Read a dotted field from a Tool result without evaluating input."""

        current = value
        for part in (path or "").split("."):
            if not part:
                continue
            if not isinstance(current, dict):
                return None
            current = current.get(part)
        return current

    @staticmethod
    def _tool_result_payload(event_json: dict[str, Any]) -> dict[str, Any] | None:
        raw = event_json.get("result")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                return None
            return decoded if isinstance(decoded, dict) else None
        return None

    def configured_cross_skill_handoff(
        self,
        active_skill: Skill,
        latest_content: str,
        history: list[SessionEvent],
        catalog: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Resolve a published cross-Skill handoff from the latest detail result.

        Handoffs are declarative Skill workflow data.  This keeps Refund and
        Complaints independent while allowing either one to delegate a clearly
        linked application question to the existing My Requests Skill.
        """

        workflow = merged_skill_workflow(active_skill.skill_id, active_skill.workflow)
        handoffs = workflow.get("crossSkillHandoffs") or []
        question = latest_content.casefold().strip()
        for handoff in handoffs:
            if not isinstance(handoff, dict):
                continue
            triggers = handoff.get("triggers") or {}
            any_terms = [str(term).casefold() for term in triggers.get("anyTerms") or [] if str(term).strip()]
            all_terms = [str(term).casefold() for term in triggers.get("allTerms") or [] if str(term).strip()]
            none_terms = [str(term).casefold() for term in triggers.get("noneTerms") or [] if str(term).strip()]
            exact_terms = {str(term).casefold().strip() for term in triggers.get("exactTerms") or [] if str(term).strip()}
            # A one-word detail follow-up such as "application" is safe only
            # inside the active Refund/Complaints detail context.  Keep it an
            # exact match so "refund application" cannot accidentally leave
            # the current Skill.
            exact_match = question in exact_terms
            if not exact_match:
                if any_terms and not any(term in question for term in any_terms):
                    continue
                if all_terms and not all(term in question for term in all_terms):
                    continue
            if any(term in question for term in none_terms):
                continue
            source_tools = {str(value) for value in handoff.get("sourceTools") or [] if str(value).strip()}
            source_event = next(
                (
                    event
                    for event in reversed(history)
                    if event.event_type == "tool.result"
                    and str(event.event_json.get("toolName") or "") in source_tools
                    and event.event_json.get("ok") is True
                ),
                None,
            )
            if not source_event:
                return {
                    "id": str(handoff.get("id") or "related-application"),
                    "targetSkillId": str(handoff.get("targetSkillId") or "application_status"),
                    "sourceSkillId": active_skill.skill_id,
                    "missing": True,
                    "missingMessage": str(handoff.get("missingMessage") or "Please open the specific record first so I can find its related application."),
                }
            payload = self._tool_result_payload(source_event.event_json)
            for extractor in handoff.get("extractors") or []:
                if not isinstance(extractor, dict) or not payload:
                    continue
                value = self._nested_value(payload, str(extractor.get("path") or ""))
                if value in (None, ""):
                    continue
                value_type = str(extractor.get("argumentType") or "string")
                if value_type == "integer":
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        continue
                target_skill_id = str(handoff.get("targetSkillId") or "application_status")
                target_entry = next((item for item in catalog if str(item.get("skillId") or "") == target_skill_id), None)
                allowed_tools = set((target_entry or {}).get("allowedTools") or [])
                tool_name = str(extractor.get("toolName") or "")
                argument_name = str(extractor.get("argumentName") or "")
                if not target_entry or tool_name not in allowed_tools or not argument_name:
                    continue
                arguments = dict(extractor.get("arguments") or {})
                arguments[argument_name] = value
                return {
                    "id": str(handoff.get("id") or "related-application"),
                    "targetSkillId": target_skill_id,
                    "sourceSkillId": active_skill.skill_id,
                    "sourceToolName": str(source_event.event_json.get("toolName") or ""),
                    "toolRequest": (tool_name, arguments),
                    "missing": False,
                }
            return {
                "id": str(handoff.get("id") or "related-application"),
                "targetSkillId": str(handoff.get("targetSkillId") or "application_status"),
                "sourceSkillId": active_skill.skill_id,
                "sourceToolName": str(source_event.event_json.get("toolName") or ""),
                "missing": True,
                "missingMessage": str(handoff.get("missingMessage") or "I could not find an application identifier linked to that record. Please provide the application number."),
            }
        return None

    async def parse_document(self, file: str, file_type: int | None, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.ocr.layout_parsing(file, file_type=file_type, options=options)

    def writer_lock_for(self, conversation_id: str) -> asyncio.Lock:
        return self._writer_locks.setdefault(conversation_id, asyncio.Lock())

    async def create_conversation(
        self, db: AsyncSession, principal: Principal, workspace: str, skill_profile: str,
        runtime_profile: str, *, commit: bool = True,
    ) -> Conversation:
        conversation = Conversation(
            conversation_id=f"conv_{uuid4().hex[:20]}",
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            owner_account=principal.audit_account.strip()[:300] or None,
            dsh_session_id=f"dsh_{uuid4().hex[:20]}",
            runtime_profile=runtime_profile,
            workspace=workspace,
            skill_profile=skill_profile,
            status="READY",
            last_seq=0,
            last_activity_at=datetime.now(timezone.utc),
        )
        db.add(conversation)
        if commit:
            await db.commit()
            await db.refresh(conversation)
        return conversation

    async def get_owned_conversation(self, db: AsyncSession, principal: Principal, conversation_id: str) -> Conversation:
        result = await db.execute(
            select(Conversation).where(
                Conversation.conversation_id == conversation_id,
                Conversation.tenant_id == principal.tenant_id,
                Conversation.user_id == principal.user_id,
            )
        )
        conversation = result.scalar_one_or_none()
        if not conversation:
            raise LookupError("conversation not found")
        return conversation

    async def list_owned_conversations(self, db: AsyncSession, principal: Principal) -> list[Conversation]:
        result = await db.execute(
            select(Conversation)
            .where(
                Conversation.tenant_id == principal.tenant_id,
                Conversation.user_id == principal.user_id,
            )
            .order_by(Conversation.last_activity_at.desc(), Conversation.id.desc())
        )
        return list(result.scalars().all())

    def can_view_all_audit(self, principal: Principal) -> bool:
        """Return whether this principal has the explicitly configured audit scope.

        The gateway does not currently pass a verifiable UMC role claim to
        DSH, so audit administrator access is intentionally an explicit
        deployment setting rather than an inference from the selected portal
        or a browser-provided header. A wildcard is supported only for an
        isolated administrator console; specific UMC user IDs are preferred.
        """

        enabled = bool(self.settings.audit_admin_enabled) or getattr(self, "_audit_admin_env_enabled", False)
        if not enabled:
            return False
        configured = ",".join(
            value
            for value in (
                str(self.settings.audit_admin_user_ids or ""),
                getattr(self, "_audit_admin_env_user_ids", ""),
            )
            if value
        )
        allowed_ids = {item.strip() for item in configured.split(",") if item.strip()}
        return "*" in allowed_ids or principal.user_id in allowed_ids

    async def list_audit_conversations(self, db: AsyncSession, principal: Principal) -> tuple[list[Conversation], bool]:
        """List conversations for the audit UI using the narrowest permitted scope."""

        if self.can_view_all_audit(principal):
            result = await db.execute(
                select(Conversation).order_by(Conversation.last_activity_at.desc(), Conversation.id.desc())
            )
            return list(result.scalars().all()), True
        return await self.list_owned_conversations(db, principal), False

    async def get_audit_conversation(self, db: AsyncSession, principal: Principal, conversation_id: str) -> tuple[Conversation, bool]:
        """Resolve an audit target while preserving owner checks for normal users."""

        is_admin = self.can_view_all_audit(principal)
        if is_admin:
            result = await db.execute(
                select(Conversation).where(Conversation.conversation_id == conversation_id)
            )
            conversation = result.scalar_one_or_none()
            if conversation:
                return conversation, True
            raise LookupError("conversation not found")
        return await self.get_owned_conversation(db, principal, conversation_id), False

    async def delete_owned_conversation(
        self,
        db: AsyncSession,
        principal: Principal,
        conversation_id: str,
    ) -> None:
        conversation = await self.get_owned_conversation(db, principal, conversation_id)
        task = self._turn_tasks.pop(conversation_id, None)
        if task and not task.done():
            task.cancel()
        await self.runtime_manager.release(conversation_id)
        await db.execute(
            delete(MessageIdempotency).where(
                MessageIdempotency.conversation_id == conversation_id,
            )
        )
        await db.execute(delete(SessionEvent).where(SessionEvent.conversation_id == conversation_id))
        await db.execute(delete(AuditRecord).where(AuditRecord.conversation_id == conversation_id))
        await db.delete(conversation)
        await db.commit()

    @staticmethod
    def conversation_json(conversation: Conversation, runtime_state: str | None = None) -> dict[str, Any]:
        return {
            "conversationId": conversation.conversation_id,
            "dshSessionId": conversation.dsh_session_id,
            "ownerAccount": conversation.owner_account,
            "workspace": conversation.workspace,
            "skillProfile": conversation.skill_profile,
            "runtimeProfile": conversation.runtime_profile,
            "runtimeId": conversation.runtime_id,
            "runtimeState": runtime_state or conversation.status,
            "status": conversation.status,
            "lastSeq": conversation.last_seq,
            "lastActivityAt": conversation.last_activity_at.isoformat() if conversation.last_activity_at else None,
            "createdAt": conversation.created_at.isoformat() if conversation.created_at else None,
            "lastError": conversation.last_error,
        }

    async def list_events(self, db: AsyncSession, conversation: Conversation, after_seq: int = 0, event_type: str | None = None) -> list[SessionEvent]:
        query = select(SessionEvent).where(SessionEvent.conversation_id == conversation.conversation_id, SessionEvent.seq > after_seq).order_by(SessionEvent.seq)
        if event_type:
            query = query.where(SessionEvent.event_type == event_type)
        return list((await db.execute(query)).scalars().all())

    async def append_event(self, db: AsyncSession, conversation: Conversation, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        active = getattr(self, "_answer_streams", {}).get(conversation.conversation_id)
        if event_type == "assistant.message" and active:
            stream, _ = active
            await stream.verified(str(payload.get("content") or ""))
            payload = {**payload, "streamVersion": stream.protocol_version,
                       "streamStatus": stream.status}
        conversation.last_seq += 1
        conversation.last_activity_at = datetime.now(timezone.utc)
        event = SessionEvent(
            tenant_id=conversation.tenant_id,
            user_id=conversation.user_id,
            conversation_id=conversation.conversation_id,
            dsh_session_id=conversation.dsh_session_id,
            seq=conversation.last_seq,
            event_type=event_type,
            event_json=payload,
        )
        db.add(event)
        request_id = str(payload.get("requestId") or "")[:128] or None
        runtime_id = str(payload.get("runtimeId") or "")[:128] or None
        db.add(
            AuditRecord(
                tenant_id=conversation.tenant_id,
                user_id=conversation.user_id,
                conversation_id=conversation.conversation_id,
                dsh_session_id=conversation.dsh_session_id,
                request_id=request_id,
                runtime_id=runtime_id,
                category=self.audit_category(event_type),
                record_type=event_type,
                payload=self.audit_payload(payload),
            )
        )
        await db.commit()
        result = {"seq": event.seq, "eventType": event.event_type, "data": event.event_json, "createdAt": datetime.now(timezone.utc).isoformat()}
        await self.broker.publish(conversation.conversation_id, result)
        if event_type == "assistant.message":
            getattr(self, "_answer_streams", {}).pop(conversation.conversation_id, None)
        return result

    async def publish_stream_event(self, conversation: Conversation, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish a live stream event without a remote database round trip.

        Token deltas are intentionally ephemeral. The completed assistant
        message and llm.response audit record are persisted after generation,
        so reconnects can recover the authoritative answer without committing
        once per model fragment.
        """
        conversation.last_seq += 1
        conversation.last_activity_at = datetime.now(timezone.utc)
        result = {
            "seq": conversation.last_seq,
            "eventType": event_type,
            "data": payload,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        await self.broker.publish(conversation.conversation_id, result)
        return result

    @staticmethod
    def status_phase_for_tool(tool_name: str) -> str:
        """Map an internal tool to a safe, customer-facing progress phase."""

        if tool_name == "ocr.layout_parsing":
            return "document"
        if tool_name == "knowledge.search":
            return "knowledge"
        if tool_name.startswith("umc."):
            return "umc"
        return "service"

    @staticmethod
    def status_message(language: str, phase: str) -> str:
        """Return a short progress message without exposing prompts or reasoning."""

        messages = {
            "en": {
                "routing": "I’m reviewing your request and selecting the right NMA service…",
                "knowledge": "I’m checking the relevant NMA guidance…",
                "document": "I’m analyzing the attached document…",
                "umc": "I’m checking your NMA service information…",
                "service": "I’m checking the requested NMA service…",
                "preparing": "I’m organizing the results into a clear answer…",
                "drafting": "I’m drafting your answer…",
                "fallback": "I’m preparing a response with the information currently available…",
            },
            "ar": {
                "routing": "أراجع طلبك وأحدد خدمة الهيئة الوطنية للإعلام المناسبة…",
                "knowledge": "أتحقق من إرشادات الهيئة الوطنية للإعلام ذات الصلة…",
                "document": "أحلل المستند المرفق…",
                "umc": "أتحقق من معلومات خدمة الهيئة الوطنية للإعلام الخاصة بك…",
                "service": "أتحقق من خدمة الهيئة المطلوبة…",
                "preparing": "أنظم النتائج في إجابة واضحة…",
                "drafting": "أصيغ إجابتك الآن…",
                "fallback": "أُعد إجابة بالمعلومات المتاحة حالياً…",
            },
        }
        language_messages = messages.get(language, messages["en"])
        return language_messages.get(phase, language_messages["preparing"])

    async def append_status(
        self,
        db: AsyncSession,
        conversation: Conversation,
        phase: str,
        language: str,
        *,
        request_id: str,
    ) -> None:
        """Publish a safe progress update; never include model reasoning or prompts."""

        await self.append_event(
            db,
            conversation,
            "assistant.status",
            {
                "phase": phase,
                "state": "running",
                "message": self.status_message(language, phase),
                "requestId": request_id,
                "runtimeId": conversation.runtime_id,
            },
        )

    @staticmethod
    def audit_category(record_type: str) -> str:
        if record_type.startswith("llm."):
            return "llm"
        if record_type in {"skill.route", "skill.route.shadow", "tool.call", "tool.result", "turn.started", "turn.completed", "runtime.error", "turn.cancelled"}:
            return "dsh"
        if record_type.startswith("user.") or record_type.startswith("assistant.") or record_type.startswith("message.feedback."):
            return "conversation"
        return "runtime"

    @classmethod
    def audit_payload(cls, value: Any, depth: int = 0) -> Any:
        """Redact credential-shaped fields while keeping content auditable."""

        if depth > 8:
            return "[max-depth]"
        if isinstance(value, dict):
            sensitive = {"token", "accesstoken", "umctoken", "authorization", "password", "apikey", "providerkey"}
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                normalized_key = "".join(character for character in str(key).casefold() if character.isalnum())
                is_sensitive = (
                    normalized_key in sensitive
                    or normalized_key.endswith("token")
                    or "password" in normalized_key
                )
                redacted[str(key)] = "[redacted]" if is_sensitive else cls.audit_payload(item, depth + 1)
            return redacted
        if isinstance(value, list):
            return [cls.audit_payload(item, depth + 1) for item in value]
        return value

    async def append_audit(
        self,
        db: AsyncSession,
        conversation: Conversation,
        record_type: str,
        payload: dict[str, Any],
        *,
        request_id: str | None = None,
        runtime_id: str | None = None,
    ) -> None:
        db.add(
            AuditRecord(
                tenant_id=conversation.tenant_id,
                user_id=conversation.user_id,
                conversation_id=conversation.conversation_id,
                dsh_session_id=conversation.dsh_session_id,
                request_id=(request_id or str(payload.get("requestId") or ""))[:128] or None,
                runtime_id=(runtime_id or str(payload.get("runtimeId") or ""))[:128] or None,
                category=self.audit_category(record_type),
                record_type=record_type,
                payload=self.audit_payload(payload),
            )
        )
        await db.commit()

    async def purge_expired_audit(self) -> int:
        async with SessionLocal() as db:
            deleted = await purge_expired_audit_data(db, self.settings)
            await db.commit()
            return sum(deleted.values())

    async def submit_message(
        self,
        principal: Principal,
        conversation_id: str,
        content: str,
        client_message_id: str,
        attachment: dict[str, Any] | None = None,
        profile_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self.writer_lock_for(conversation_id):
            async with SessionLocal() as db:
                conversation = await self.get_owned_conversation(db, principal, conversation_id)
                if principal.audit_account.strip():
                    conversation.owner_account = principal.audit_account.strip()[:300]
                existing = await db.execute(select(MessageIdempotency).where(MessageIdempotency.conversation_id == conversation_id, MessageIdempotency.client_message_id == client_message_id))
                idem = existing.scalar_one_or_none()
                if idem:
                    original = (await db.execute(select(SessionEvent).where(
                        SessionEvent.conversation_id == conversation_id,
                        SessionEvent.seq == idem.user_event_seq,
                        SessionEvent.event_type == "user.message",
                    ))).scalar_one_or_none()
                    original_request_id = (original.event_json or {}).get("requestId") if original else None
                    return {"accepted": False, "duplicate": True, "conversationId": conversation_id, "seq": idem.user_event_seq, "requestId": original_request_id}
                active_task = self._turn_tasks.get(conversation_id)
                if active_task and not active_task.done():
                    return {"accepted": False, "duplicate": False, "busy": True, "code": "conversation_busy", "conversationId": conversation_id, "requestId": principal.request_id}
                lease = await self.runtime_manager.ensure_runtime(conversation_id, conversation.runtime_profile)
                conversation.runtime_id = lease.runtime_id
                conversation.status = "BUSY"
                event_payload: dict[str, Any] = {
                    "content": content,
                    "clientMessageId": client_message_id,
                    "requestId": principal.request_id,
                }
                audit_identity = {
                    "account": principal.audit_account,
                    "currentRole": principal.audit_current_role,
                }
                if audit_identity["account"] or audit_identity["currentRole"]:
                    event_payload["auditIdentity"] = audit_identity
                if attachment:
                    event_payload["attachment"] = attachment
                event = await self.append_event(db, conversation, "user.message", event_payload)
                db.add(MessageIdempotency(conversation_id=conversation_id, client_message_id=client_message_id, user_event_seq=event["seq"]))
                await db.commit()
                await self.runtime_manager.mark_busy(conversation_id)
                self._turn_tasks[conversation_id] = asyncio.create_task(
                    self._run_turn(
                        principal,
                        conversation_id,
                        profile_context_from_payload(profile_context, trusted_profile_id=principal.profile_id),
                    )
                )
                return {"accepted": True, "duplicate": False, "conversationId": conversation_id, "seq": event["seq"], "requestId": principal.request_id, "runtimeId": lease.runtime_id}

    async def read_customer_record_list(
        self, db: AsyncSession, conversation: Conversation, principal: Principal,
        profile_context: ProfileContext, query: tuple[str, int] | tuple[str, int, str | tuple[str, str | None]],
        language: str,
    ) -> str:
        kind, limit, *followup = query
        tool_name, arguments = LIST_REQUESTS[kind]
        mode = followup[0] if followup else None
        bound = isinstance(mode, tuple)
        await self.append_event(db, conversation, "skill.route", {
            "skillId": kind, "category": "data_query", "mode": "answer",
            "toolName": tool_name, "requestId": principal.request_id,
        })

        async def read(name: str, params: dict[str, Any]) -> Any:
            row = (await db.execute(select(Tool).where(
                Tool.tool_name == name, Tool.enabled.is_(True), Tool.published.is_(True),
            ))).scalar_one_or_none()
            if (
                not self.settings.external_tools_enabled or not row
                or row.http_method != "GET" or row.side_effect != "read" or row.confirmation_required
                or row.auth_strategy != "current_umc_bearer_token"
                or profile_scope_for_definition({"profileScope": row.profile_scope}).get("mode") != "token_scoped"
            ):
                return None
            await self.append_event(db, conversation, "tool.call", {
                "toolName": name, "arguments": params, "requestId": principal.request_id,
            })
            result = await self.tool_gateway.invoke(
                principal, name, params, allowed_tools=[name],
                profile_context=profile_context,
                tool_definition={
                    "source": row.source, "httpMethod": row.http_method, "httpPath": row.http_path,
                    "parameters": row.parameters, "sideEffect": row.side_effect, "profileScope": row.profile_scope,
                },
            )
            data = successful_data(result)
            # Persist the operation outcome, not refund attachments, payment
            # information, violator identity or the upstream raw payload.
            await self.append_event(db, conversation, "tool.result", {
                "toolName": name, "ok": data is not None, "requestId": principal.request_id,
            })
            if kind in {"pending_fines", "refunds"}:
                await self.append_event(db, conversation, "customer.portal.read.evidence", {
                    "requestId": principal.request_id, "kind": kind, "method": "GET",
                    "endpoint": row.http_path, "outcome": "verified" if data is not None else "unavailable",
                    "http": result.get("status"),
                })
            return data

        if kind == "pending_fines":
            data = None
            if self.settings.external_tools_enabled:
                endpoint = VIOLATION_STATUSES_PATH
                try:
                    lookup = await asyncio.wait_for(
                        self.tool_gateway.platform.invoke_swagger_tool(
                            "GET", VIOLATION_STATUSES_PATH, umc_token=principal.umc_token,
                            request_id=principal.request_id,
                        ),
                        timeout=10,
                    )
                    status = pending_payment_status(successful_data({"ok": True, "result": lookup}))
                    await self.append_event(db, conversation, "customer.portal.read.evidence", {
                        "requestId": principal.request_id, "kind": kind, "method": "GET",
                        "endpoint": VIOLATION_STATUSES_PATH, "http": 200,
                        "outcome": "verified" if status is not None else "status_unverified",
                    })
                    if status is not None:
                        endpoint = "/api/Appeal/Violations"

                        async def read_page(params):
                            return await read(tool_name, params)

                        data = await asyncio.wait_for(
                            pending_fine_pages(read_page, arguments, status, profile_context), timeout=20,
                        )
                except (asyncio.TimeoutError, httpx.HTTPError) as exc:
                    await self.append_event(db, conversation, "customer.portal.read.evidence", {
                        "requestId": principal.request_id, "kind": kind, "method": "GET",
                        "endpoint": endpoint,
                        "outcome": "unavailable:" + type(exc).__name__,
                    })
        else:
            if kind == "refunds" and bound and mode[1] is not None:
                arguments = {**arguments, "applicationNumber": mode[1]}
            data = await read(tool_name, arguments)
        statuses = await read(REFUND_STATUSES_TOOL, {}) if (
            kind == "refunds" and isinstance(data, dict) and isinstance(data.get("items"), list) and data["items"]
        ) else None
        answer = record_list_answer(kind, data, statuses, limit, language, profile_context)
        if answer and not bound and not profile_context.is_global_view and principal.profile_id == profile_context.active_profile_id:
            binding = {
                'profileId':principal.profile_id, 'kind':kind, 'requestId':principal.request_id,
            }
            if kind == "pending_fines":
                binding["oldest"] = oldest_fine_reference(data["items"])
            elif kind == "refunds":
                shown = [row["applicationNumber"] for row in data["items"][:limit]]
                # Preserve displayed positions. Do not drop a row and shift an
                # ordinal, or pass arbitrary upstream text into a query filter.
                if len(set(shown)) == len(shown) and all(
                    re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}", value) for value in shown
                ):
                    binding["references"] = shown
                await self.append_event(db, conversation, "refund.list.binding", {
                    "profileId": principal.profile_id, "references": [value for value in shown if REFUND.fullmatch(value)],
                    "requestId": principal.request_id,
                })
            await self.append_event(db, conversation, 'record.list.binding', binding)
        if mode and answer:
            if bound:
                return bound_record_answer(kind, mode, data, statuses, language)
            return scoped_followup_answer(kind, mode, data, statuses, language)
        return answer or (
            "تعذر جلب هذه السجلات من البوابة حالياً. يرجى المحاولة مرة أخرى."
            if language == "ar" else "I couldn’t retrieve these records from the portal right now. Please try again."
        )

    async def read_customer_portal_intent(self, db, conversation, principal, profile_context, kind, language):
        """Execute fixed read operations selected by intent, scoped to the live principal."""
        platform = self.tool_gateway.platform
        arguments = {"umc_token": principal.umc_token, "request_id": principal.request_id}
        ar = language == "ar"
        request = principal.request_id

        async def evidence(method, endpoint, outcome):
            await self.append_event(db, conversation, "customer.portal.read.evidence", {
                "requestId": request, "kind": kind, "method": method, "endpoint": endpoint, "outcome": outcome,
            })

        answer = guidance_reply(kind, language)
        if answer:
            await evidence(None, None, "portal_guidance")
        elif not self.settings.external_tools_enabled:
            return "تعذر التحقق من البيانات في البوابة." if ar else "I couldn’t verify the portal data."
        else:
            selected = profile_context and not profile_context.is_global_view and profile_context.active_profile_id == principal.profile_id
            if kind != "profile_inventory" and not selected:
                return ("اختر الملف المخوّل في البوابة أولًا لقراءة هذه البيانات." if ar else
                        "Choose the authorized Profile in the portal first to read these records.")
            try:
                if kind == "profile_inventory":
                    payload = await asyncio.wait_for(platform.profile_inventory(**arguments), timeout=20)
                    answer = inventory_reply(payload, language)
                    await evidence("POST", payload["source"], "verified")
                elif kind == "individual_review":
                    payload = await asyncio.wait_for(platform.profile_summary(**arguments), timeout=20)
                    answer = individual_review_reply(payload, language)
                    source = payload.get("sources", {})
                    if source.get("currentIdentity") == "ok":
                        await evidence("POST", "/api/User/GetUserInfo", "verified")
                    if source.get("individualProfile") == "ok":
                        await evidence("GET", "/api/User/GetUserIndividual", "verified")
                elif kind in {"establishment_documents", "document_expiry_order"}:
                    payload = await asyncio.wait_for(platform.establishment_documents(**arguments), timeout=20)
                    answer = document_reply(payload, kind, language)
                    await evidence("GET", payload["source"], "verified" if payload["documents"] else "no_dates")
                elif kind == "refund_activity":
                    answer = await self.read_customer_record_list(
                        db, conversation, principal, profile_context, ("refunds", 20), language,
                    )
                    try:
                        payment = await asyncio.wait_for(read_latest_completed_payment(platform, principal), timeout=20)
                        answer += "\n\n" + latest_completed_payment_reply(payment, language)
                        await evidence("GET", TRANSACTIONS, "verified" if payment else "no_completed_payments")
                    except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError) as exc:
                        await evidence("GET", TRANSACTIONS, "unavailable:" + type(exc).__name__)
                        answer += ("\n\nتعذر التحقق من أحدث دفعة مكتملة. راجع [المدفوعات](/payments)."
                                   if ar else "\n\nI couldn’t verify the latest completed payment. Check [Payments](/payments).")
            except (asyncio.TimeoutError, httpx.HTTPError, KeyError, PermissionError, TypeError, ValueError) as exc:
                await evidence(None, None, "unavailable:" + type(exc).__name__)
                return ("تعذر التحقق من هذه البيانات. راجع [حسابي](/my-account) في البوابة."
                        if ar else "I couldn’t verify these details. Check [My Account](/my-account) in the portal.")
        await self.append_event(db, conversation, "customer.portal.read.binding", {
            "requestId": request, "profileId": principal.profile_id, "userId": principal.user_id, "kind": kind,
        })
        return answer

    async def _run_turn(self, principal: Principal, conversation_id: str, profile_context: ProfileContext | None = None) -> None:
        if not hasattr(self, "_answer_streams"):
            self._answer_streams = {}
        async with self.writer_lock_for(conversation_id):
            try:
                async with SessionLocal() as db:
                    conversation = await self.get_owned_conversation(db, principal, conversation_id)
                    history = await self.list_events(db, conversation, after_seq=0)
                    messages = [{"role": "user" if event.event_type == "user.message" else "assistant", "content": event.event_json.get("content", "")} for event in history if event.event_type in {"user.message", "assistant.message"}]
                    await self.append_event(db, conversation, "turn.started", {"requestId": principal.request_id, "runtimeId": conversation.runtime_id})
                    latest_user = next((event for event in reversed(history) if event.event_type == "user.message"), None)
                    latest_content = latest_user.event_json.get("content", "") if latest_user else ""
                    raw_attachment = latest_user.event_json.get("attachment") if latest_user else None
                    latest_attachment = raw_attachment if isinstance(raw_attachment, dict) else None
                    establishment = (
                        establishment_request(latest_content, history, principal.user_id)
                        if not latest_attachment and principal.umc_token and profile_context and self.settings.external_tools_enabled else None
                    )
                    first_word = re.search(r"[^\W\d_]", latest_content) if establishment else None
                    leading_language = ("ar" if re.match(r"[\u0600-\u06ff]", first_word[0]) else "en") if first_word else None
                    response_language = requested_response_language() or leading_language or self.profile_question_language(latest_content, profile_context)

                    async def publish_block(payload: dict) -> dict:
                        return await self.publish_stream_event(conversation, "assistant.chunk", {
                            **payload, "requestId": principal.request_id,
                            "runtimeId": conversation.runtime_id,
                        })
                    answer_stream = AnswerStream(publish_block)
                    self._answer_streams[conversation_id] = (answer_stream, response_language)
                    # Send a first visible update before deterministic routing,
                    # external calls, or the LLM request can spend time waiting.
                    await self.append_status(
                        db,
                        conversation,
                        "routing",
                        response_language,
                        request_id=principal.request_id,
                    )
                    authenticated_text = not latest_attachment and bool(principal.umc_token) and profile_context is not None
                    allowed_live_read = bool(authenticated_text and self.settings.external_tools_enabled and not profile_context.is_global_view
                                             and principal.profile_id and principal.profile_id == profile_context.active_profile_id)
                    update_reference = application_update_reference(latest_content) if allowed_live_read else None
                    passport_read = allowed_live_read and not self.is_profile_sensitive_data_request(latest_content) and passport_validity_request(
                        latest_content, history, principal.profile_id,
                    )
                    statistics = authenticated_text and application_statistics(latest_content, history, principal.profile_id)
                    profile_question = selected_profile_question(latest_content) if authenticated_text else None
                    portal_read = (
                        portal_read_request(latest_content, history, principal)
                        if not latest_attachment and principal.umc_token and not self.is_profile_sensitive_data_request(latest_content)
                        else None
                    )
                    basic_application_list = (
                        not latest_attachment
                        and bool(principal.umc_token)
                        and is_basic_application_list(latest_content, profile_context)
                    )
                    global_application_list = (
                        basic_application_list
                        and not requires_selected_application_view(latest_content)
                        and principal.profile_id == "0"
                        and bool(profile_context and profile_context.is_global_view)
                    )
                    customer_list = (
                        (scoped_list_followup(latest_content, history, principal.profile_id)
                         or record_list_query(latest_content, profile_context))
                        if not latest_attachment and principal.umc_token and profile_context
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    guard_content = latest_content
                    if statistics or profile_question:
                        # These closed expressions only name the active Profile.
                        guard_content = "Show my applications"
                    elif customer_list:
                        if customer_list[0] == "pending_fines":
                            # The bounded grammar accepts no account selector.
                            guard_content = "Show my fines"
                        elif len(customer_list) == 3:
                            guard_content = "Show my " + customer_list[0]
                        elif customer_list[0] == "refunds" and not requested_profile_candidates(
                            latest_content, profile_context,
                        ):
                            # This list grammar only admits owned or current-profile
                            # reads when no authorized named selector was parsed.
                            guard_content = "Show my refunds"
                        else:
                            guard_content = record_list_scope_text(latest_content)
                    scope_guard = self.profile_scope_guard(
                        guard_content, response_language, profile_context,
                        allow_global_application_list=global_application_list or bool(
                            customer_list and len(customer_list) == 2 and principal.profile_id == "0"
                        ),
                    )
                    if establishment and scope_guard and scope_guard["code"] in {"profile_switch_required", "profile_selection_required"}:
                        # Account-level review status is read from the signed-in account inventory.
                        scope_guard = None
                    if scope_guard:
                        await self.append_audit(
                            db,
                            conversation,
                            "profile.scope.guard",
                            {"requestId": principal.request_id, "runtimeId": conversation.runtime_id, "code": scope_guard["code"]},
                            request_id=principal.request_id,
                            runtime_id=conversation.runtime_id,
                        )
                        await self.append_event(
                            db,
                            conversation,
                            "assistant.message",
                            {
                                "content": scope_guard["content"],
                                "profileAction": scope_guard.get("profileAction"),
                                "requestId": principal.request_id,
                            },
                        )
                        await self.append_event(
                            db,
                            conversation,
                            "turn.completed",
                            {"requestId": principal.request_id, "runtimeId": conversation.runtime_id},
                        )
                        conversation.status = "READY"
                        conversation.last_activity_at = datetime.now(timezone.utc)
                        await db.commit()
                        lease = self.runtime_manager.get(conversation_id)
                        if lease:
                            lease.state = "READY"
                        return
                    payment_query = (
                        transaction_request(latest_content, history, principal.profile_id)
                        if not latest_attachment and principal.umc_token and self.settings.external_tools_enabled
                        and profile_context and not profile_context.is_global_view
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    license_query = (
                        issued_license_query(latest_content, history, principal.profile_id)
                        if not latest_attachment and principal.umc_token and self.settings.external_tools_enabled
                        and profile_context and not profile_context.is_global_view
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    enquiry = (
                        enquiry_query(latest_content, history, principal.profile_id)
                        if not latest_attachment and principal.umc_token and self.settings.external_tools_enabled
                        and profile_context and not profile_context.is_global_view
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    fine = (
                        fine_query(latest_content, history, principal.profile_id)
                        if not latest_attachment and principal.umc_token and self.settings.external_tools_enabled
                        and profile_context and not profile_context.is_global_view
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    refund_application = (
                        refund_application_query(latest_content, history, principal.profile_id)
                        if not latest_attachment and principal.umc_token and self.settings.external_tools_enabled
                        and profile_context and not profile_context.is_global_view
                        and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                        else None
                    )
                    if update_reference or passport_read or portal_read or establishment or refund_application or fine or enquiry or license_query or payment_query or customer_list or (is_public_service_fee_query(latest_content) and not latest_attachment):
                        if customer_list and customer_list[0] in {"pending_fines", "refunds"}:
                            direct_content = await self.read_customer_record_list(
                                db, conversation, principal, profile_context, customer_list, response_language,
                            )
                        elif update_reference or passport_read:
                            reader = (application_update(self.tool_gateway.platform, principal, update_reference, response_language)
                                      if update_reference else passport_validity(self.tool_gateway.platform, principal, response_language))
                            try:
                                direct_content = await asyncio.wait_for(reader, timeout=20)
                                if passport_read:
                                    await self.append_event(db, conversation, "customer.passport.binding", {
                                        "profileId": principal.profile_id, "requestId": principal.request_id,
                                    })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError):
                                direct_content = ("تعذر التحقق من الحقول المطلوبة من البوابة." if response_language == "ar" else
                                                  "I could not verify those fields in the portal for the selected Profile.")
                        elif portal_read and not establishment:
                            direct_content = await self.read_customer_portal_intent(
                                db, conversation, principal, profile_context, portal_read, response_language,
                            )
                        elif payment_query:
                            await self.append_event(db, conversation, "skill.route", {
                                "skillId": "payment_transaction_history", "category": "data_query",
                                "mode": "answer", "requestId": principal.request_id,
                            })
                            try:
                                if payment_query[0] in {"compare", "compare_eligibility"}:
                                    comparison = await asyncio.wait_for(
                                        read_transaction_comparison(self.tool_gateway.platform, principal, payment_query), timeout=20,
                                    )
                                    direct_content, verified_numbers = transaction_comparison_reply(
                                        payment_query, comparison, response_language,
                                    )
                                    if len(verified_numbers) == len(payment_query[1]):
                                        await self.append_event(db, conversation, "payment.transaction.binding", {
                                            "profileId": principal.profile_id, "transactionNos": verified_numbers,
                                            "requestId": principal.request_id,
                                        })
                                    await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                        "requestId": principal.request_id, "kind": "payment_comparison", "method": "GET",
                                        "endpoint": TRANSACTIONS,
                                        "outcome": "verified" if comparison[1] else "shared_reference_unconfirmed",
                                    })
                                    if payment_query[0] == "compare_eligibility" and comparison[1]:
                                        await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                            "requestId": principal.request_id, "kind": "refund_eligibility", "method": "POST",
                                            "endpoint": REFUND_ELIGIBILITY,
                                            "outcome": "verified" if comparison[2] is not None else "unavailable",
                                        })
                                else:
                                    verified_payment = await asyncio.wait_for(
                                        read_transaction(self.tool_gateway.platform, principal, payment_query), timeout=20,
                                    )
                                    render_payment = transaction_refund_amount_reply if payment_query[0] == "refund_amount" else transaction_reply
                                    direct_content = render_payment(verified_payment, response_language)
                                    if verified_payment is not None:
                                        await self.append_event(db, conversation, "payment.transaction.binding", {
                                            "profileId": principal.profile_id,
                                            "transactionNo": verified_payment[0]["transactionNo"],
                                            "requestId": principal.request_id,
                                        })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, ValueError, TypeError):
                                direct_content = (
                                    "تعذر التحقق من المعاملة من صفحة المدفوعات للملف المحدد."
                                    if response_language == "ar" else
                                    "I could not verify the transaction from Payments for the selected profile."
                                )
                        elif establishment:
                            try:
                                rows = await asyncio.wait_for(
                                    read_establishment_reviews(self.tool_gateway.platform, principal), timeout=20,
                                )
                                direct_content, keys = establishment_reply(rows, establishment, response_language)
                                await self.append_event(db, conversation, "establishment.review.binding", {
                                    "userId": principal.user_id, "keys": keys, "requestId": principal.request_id,
                                })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError):
                                direct_content = (
                                    "تعذر التحقق من حالات ملفات المنشآت في حسابك."
                                    if response_language == "ar" else "I could not verify the establishment review statuses for your account."
                                )
                        elif refund_application:
                            mode, refund_number = refund_application
                            ar = response_language == "ar"
                            direct_content = (
                                "أرسل رقم طلب الاسترداد من الصفحة لاختيار السجل المرتبط."
                                if ar else "Enter a refund request number from the Refunds page to select the linked record."
                            )
                            if mode != "choose":
                                try:
                                    linked_refund = await asyncio.wait_for(
                                        read_refund_application(self.tool_gateway.platform, principal, refund_application), timeout=20,
                                    )
                                    if mode == "reference" and linked_refund[0]:
                                        direct_content = (
                                            f"طلب الاسترداد {refund_number} مرتبط بالطلب {linked_refund[0]}."
                                            if ar else f"Refund request {refund_number} is linked to application {linked_refund[0]}."
                                        )
                                    else:
                                        direct_content = linked_application_reply(linked_refund, refund_number, response_language, subject="refund")
                                except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError):
                                    direct_content = linked_application_reply(("", None), refund_number, response_language, subject="refund")
                            await self.append_event(db, conversation, "refund.lookup.binding", {
                                "profileId": principal.profile_id, "number": refund_number,
                                "requestId": principal.request_id,
                            })
                        elif fine:
                            await self.append_event(db, conversation, "skill.route", {
                                "skillId": "violations_fines", "category": "data_query",
                                "mode": "answer", "requestId": principal.request_id,
                            })
                            try:
                                fine_result = await asyncio.wait_for(
                                    read_fine(self.tool_gateway.platform, principal, fine), timeout=20,
                                )
                                direct_content, number = fine_reply(fine_result, fine, response_language)
                                first = fine_result[1][0].get("violationNo") if fine[0] == "list" and fine_result[1] else None
                                if number or first or fine[1]:
                                    await self.append_event(db, conversation, "fine.lookup.binding", {
                                        "profileId": principal.profile_id, "number": number,
                                        "first": first, "miss": bool(fine[1] and not number),
                                        "requestId": principal.request_id,
                                    })
                                if fine[1]:
                                    await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                        "requestId": principal.request_id, "kind": "violation_detail", "method": "GET",
                                        "endpoint": VIOLATION_DETAIL, "outcome": "verified" if number else "no_exact_match",
                                    })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError) as exc:
                                if fine[1]:
                                    await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                        "requestId": principal.request_id, "kind": "violation_detail", "method": "GET",
                                        "endpoint": VIOLATION_DETAIL, "outcome": "unavailable:" + type(exc).__name__,
                                    })
                                direct_content = (
                                    "تعذر التحقق من المخالفة في الملف المحدد."
                                    if response_language == "ar" else
                                    "I could not verify the violation in the selected Profile."
                                )
                        elif enquiry:
                            await self.append_event(db, conversation, "skill.route", {
                                "skillId": "enquiries_complaints", "category": "data_query", "mode": "answer",
                                "requestId": principal.request_id,
                            })
                            try:
                                if enquiry[0] == "application":
                                    linked = await asyncio.wait_for(
                                        read_enquiry_application(self.tool_gateway.platform, principal, enquiry[1]), timeout=20,
                                    )
                                    direct_content = linked_application_reply(linked, enquiry[1], response_language, subject="enquiry")
                                    result = (0, [])
                                else:
                                    result = await asyncio.wait_for(
                                        read_enquiry(self.tool_gateway.platform, principal, enquiry), timeout=20,
                                    )
                                    direct_content = enquiry_reply(result, response_language, enquiry)
                                    path = '/api/Enquiry/Status/Count' if enquiry[0]=='counts' else '/api/Enquiry/List'
                                    counts = result[0] if enquiry[0]=='counts' else {'total':result[0]}
                                    await self.append_event(db, conversation,'enquiry.read.verified', {
                                        'requestId':principal.request_id,'endpoint':path,'http':200,'counts':counts,
                                    })
                                if result[1] or enquiry[0] in {'list','list_first_complaint','exact','counts'}:
                                    await self.append_event(db, conversation, "enquiry.lookup.binding", {
                                        "profileId": principal.profile_id, "mode": enquiry[0],
                                        "category": enquiry[1] if enquiry[0] in {'list', 'list_first_complaint'} else None,
                                        "firstComplaint": first_complaint(result[1]),
                                        "references": [row["enquiryNumber"] for row in result[1]],
                                        "requestId": principal.request_id,
                                    })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError) as exc:
                                await self.append_event(db, conversation,'enquiry.read.error',{
                                    'requestId':principal.request_id,'mode':enquiry[0],
                                    'http':exc.response.status_code if isinstance(exc,httpx.HTTPStatusError) else None,
                                    'code':type(exc).__name__,
                                })
                                direct_content = (
                                    "تعذر التحقق من الاستفسارات والشكاوى في الملف المحدد."
                                    if response_language == "ar" else
                                    "I could not verify the enquiries and complaints in the selected profile."
                                )
                        elif license_query:
                            await self.append_event(db, conversation, "skill.route", {
                                "skillId": "license_query", "category": "data_query", "mode": "answer",
                                "requestId": principal.request_id,
                            })
                            try:
                                verified_license = await asyncio.wait_for(
                                    read_issued_license(self.tool_gateway.platform, principal, license_query,
                                                        include_service=bool(re.search(r"\bservice\b|الخدمة|خدمة", latest_content, re.I))),
                                    timeout=20,
                                )
                                direct_content = issued_license_reply(verified_license, license_query, response_language)
                                if verified_license is not None and license_query[0]:
                                    await self.append_event(db, conversation, "license.record.binding", {
                                        "profileId": principal.profile_id, "number": license_query[0],
                                        "requestId": principal.request_id,
                                    })
                                await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                    "requestId": principal.request_id, "kind": "issued_license", "method": "POST",
                                    "endpoint": "/api/licenses-permits/query",
                                    "outcome": "verified" if verified_license is not None else "no_exact_match",
                                })
                            except (asyncio.TimeoutError, httpx.HTTPError, PermissionError, TypeError, ValueError) as exc:
                                await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                    "requestId": principal.request_id, "kind": "issued_license", "method": "POST",
                                    "endpoint": "/api/licenses-permits/query", "outcome": "unavailable:" + type(exc).__name__,
                                })
                                direct_content = (
                                    "تعذر التحقق من الترخيص في الملف المحدد."
                                    if response_language == "ar" else
                                    "I could not verify this license in the selected profile."
                                )
                        elif customer_list:
                            direct_content = await self.read_customer_record_list(
                                db, conversation, principal, profile_context, customer_list, response_language,
                            )
                        else:
                            # Read the same live Learn More source as Customer Portal.
                            # No model, knowledge fee schedule, or caller identity
                            # selector may supply or replace the published fee.
                            await self.append_event(db, conversation, "skill.route", {
                                "skillId": "service_fees", "category": "data_query",
                                "toolName": "umc.services.fees", "mode": "answer",
                                "requestId": principal.request_id,
                            })
                            await self.append_event(db, conversation, "tool.call", {
                                "toolName": "umc.services.fees", "arguments": {"query": latest_content[:500]},
                                "requestId": principal.request_id,
                            })
                            try:
                                if not self.settings.external_tools_enabled:
                                    raise RuntimeError("External tools are disabled")
                                fee_result = await CustomerServiceFeeClient(self.settings).lookup(latest_content, umc_token=principal.umc_token)
                                direct_content = fee_answer(fee_result, response_language)
                                fee_event = {"ok": True, "result": fee_result.model_dump()}
                            except (httpx.HTTPError, PermissionError, RuntimeError, ValueError):
                                direct_content = (
                                    "تعذر قراءة رسوم بطاقة الخدمة حالياً. راجع اعرف المزيد في صفحة الخدمات أو حاول مرة أخرى. لا يمكنني تقدير الرسوم."
                                    if response_language == "ar" else
                                    "I could not read the service card fee right now. Check Learn More on the Services page or retry. I cannot estimate the fee."
                                )
                                fee_event = {"ok": False, "code": "service_fee_unavailable"}
                            await self.append_event(db, conversation, "tool.result", {
                                "toolName": "umc.services.fees", **fee_event, "requestId": principal.request_id,
                            })
                        await self.append_event(db, conversation, "assistant.message", {
                            "content": direct_content, "requestId": principal.request_id,
                        })
                        await self.append_event(db, conversation, "turn.completed", {
                            "requestId": principal.request_id, "runtimeId": conversation.runtime_id,
                        })
                        conversation.status = "READY"
                        conversation.last_activity_at = datetime.now(timezone.utc)
                        await db.commit()
                        lease = self.runtime_manager.get(conversation_id)
                        if lease:
                            lease.state = "READY"
                        return
                    # Published Skill workflow is authoritative for deterministic
                    # routing. Built-in definitions are only a cold-start fallback.
                    route_catalog = await self.skill_catalog.load(db)
                    scoped_skill, scoped_tool, scoped_arguments = None, None, {}
                    latest_reference, application_mode = None, None
                    if (not latest_attachment and principal.umc_token and profile_context
                            and principal.profile_id and principal.profile_id == profile_context.active_profile_id
                            and not profile_context.is_global_view):
                        explicit_reference = application_status_reference(latest_content)
                        if explicit_reference:
                            latest_reference, application_mode = explicit_reference, "actions"
                        elif is_own_latest_application(latest_content):
                            latest_reference = ""
                        else:
                            latest_reference = latest_application_followup(latest_content, history, principal.profile_id)
                            if latest_reference:
                                application_mode = application_action_followup(latest_content)
                        if latest_reference is not None or statistics:
                            scoped_skill, scoped_tool = "application_status", "umc.applications"
                            scoped_arguments = application_page_arguments({"pageIndex": 1, "pageSize": 100})
                            if latest_reference:
                                scoped_arguments["keyword"] = latest_reference
                        elif (scoped_skill := current_profile_read(latest_content)):
                            scoped_tool = PROFILE_TOOLS[scoped_skill]
                    keyword_route = (
                        SkillRoute(scoped_skill, "data_query", scoped_tool, "answer", routing_locked=True)
                        if scoped_tool else
                        (resolve_configured_skill(latest_content, route_catalog, canonicalize=False)
                         or resolve_skill(latest_content))
                    )
                    if not scoped_tool and keyword_route.mode != "portal_navigation" and (
                        basic_application_list or self.is_application_list_request(latest_content)
                    ):
                        application_status_entry = next(
                            (item for item in route_catalog if str(item.get("skillId") or "") == "application_status"),
                            None,
                        )
                        if application_status_entry:
                            # Keep application list lookups on the published,
                            # read-only UMC workflow even when the sentence
                            # also names a Profile.
                            keyword_route = self.route_shape_for_skill(
                                "application_status", route_catalog, routing_locked=True
                            )
                    standalone_policy = not latest_attachment and (
                        is_general_enquiry_policy(latest_content) or general_refund_policy(latest_content)
                    )
                    if standalone_policy:
                        keyword_route = SkillRoute("general_knowledge", "knowledge", "knowledge.search", "summary", routing_locked=True)
                        messages = [{"role": "user", "content": latest_content}]
                    route_context = {} if standalone_policy else route_context_from_history(history, route_catalog)
                    # The current question is sent separately to the router;
                    # keep only preceding turns in the auxiliary context.
                    if route_context.get("recentMessages") and route_context["recentMessages"][-1].get("role") == "user" and route_context["recentMessages"][-1].get("content") == latest_content:
                        route_context["recentMessages"] = route_context["recentMessages"][:-1]
                    active_skill_id = str(route_context.get("activeSkillId") or "")
                    cross_skill_handoff: dict[str, Any] | None = None
                    if active_skill_id and not basic_application_list and not scoped_tool:
                        active_catalog_entry = next(
                            (item for item in route_catalog if str(item.get("skillId") or "") == active_skill_id),
                            None,
                        ) or next(
                            (
                                item
                                for item in route_catalog
                                if canonical_skill_id(str(item.get("skillId") or "")) == active_skill_id
                            ),
                            None,
                        )
                        active_skill_record_id = str((active_catalog_entry or {}).get("skillId") or active_skill_id)
                        active_skill_result = await db.execute(
                            select(Skill)
                            .where(
                                Skill.skill_id == active_skill_record_id,
                                Skill.scope == "system",
                                Skill.enabled.is_(True),
                                Skill.status == "PUBLISHED",
                            )
                            .order_by(Skill.version.desc())
                        )
                        active_skill = active_skill_result.scalars().first()
                        if active_skill:
                            cross_skill_handoff = self.configured_cross_skill_handoff(
                                active_skill, latest_content, history, route_catalog
                            )
                        navigation_continuation = continuation_route(latest_content, keyword_route, active_skill)
                        if navigation_continuation and not cross_skill_handoff:
                            keyword_route = navigation_continuation
                        if cross_skill_handoff:
                            target_skill_id = str(cross_skill_handoff.get("targetSkillId") or "")
                            target_entry = next(
                                (item for item in route_catalog if str(item.get("skillId") or "") == target_skill_id),
                                None,
                            )
                            if target_entry:
                                keyword_route = self.route_shape_for_skill(
                                    target_skill_id, route_catalog, routing_locked=True
                                )
                            else:
                                cross_skill_handoff = None
                        elif active_skill and matches_configured_selection_follow_up(
                            merged_skill_workflow(active_skill.skill_id, active_skill.workflow), latest_content, history
                        ):
                            keyword_route = self.route_shape_for_skill(
                                active_skill_record_id,
                                route_catalog,
                                routing_locked=True,
                            )
                    attachment_ocr_route = self.attachment_ocr_route(latest_attachment)
                    if attachment_ocr_route:
                        # A newly uploaded document is always analyzed before
                        # cross-Skill follow-ups, LLM selection, or knowledge
                        # fallback.  OCR failures receive a controlled error
                        # below rather than being silently rerouted.
                        keyword_route = attachment_ocr_route
                        cross_skill_handoff = None
                    route, route_metadata = await self.choose_skill_route(
                        db, latest_content, keyword_route, conversation, principal.request_id, route_context
                    )
                    if attachment_ocr_route:
                        route_metadata["attachmentOcrForced"] = True
                    if cross_skill_handoff:
                        route_metadata.update(
                            {
                                "crossSkillHandoffId": cross_skill_handoff.get("id"),
                                "crossSkillSourceSkillId": cross_skill_handoff.get("sourceSkillId"),
                                "crossSkillSourceToolName": cross_skill_handoff.get("sourceToolName"),
                                "crossSkillHandoffMissing": bool(cross_skill_handoff.get("missing")),
                            }
                        )
                    selected_skill_result = await db.execute(
                        select(Skill)
                        .where(
                            Skill.skill_id == route.skill_id,
                            Skill.scope == "system",
                            Skill.enabled.is_(True),
                            Skill.status == "PUBLISHED",
                        )
                        .order_by(Skill.version.desc())
                    )
                    selected_skill = selected_skill_result.scalars().first()
                    profile_sensitive_request = (
                        route.skill_id == "profile_status"
                        and self.is_profile_sensitive_data_request(latest_content)
                    )
                    system_tool_definitions = system_default_tool_definitions(self.settings)
                    system_tool_map = {item["toolName"]: item for item in system_tool_definitions}
                    configured_system_tools = {name for name, item in system_tool_map.items() if item.get("enabled") and item.get("published")}
                    allowed_tool_names = [
                        name for name in (list(selected_skill.allowed_tools) if selected_skill else [])
                        if name not in SYSTEM_DEFAULT_TOOL_NAMES or name in configured_system_tools
                    ]
                    handoff_tool_request = cross_skill_handoff.get("toolRequest") if cross_skill_handoff else None
                    handoff_missing_message = (
                        str(cross_skill_handoff.get("missingMessage") or "")
                        if cross_skill_handoff and cross_skill_handoff.get("missing")
                        else ""
                    )
                    if attachment_ocr_route:
                        tool_request = (
                            (
                                "ocr.layout_parsing",
                                {
                                    "attachment": latest_attachment,
                                    "fileType": latest_attachment.get("fileType"),
                                },
                            )
                            if "ocr.layout_parsing" in allowed_tool_names
                            else None
                        )
                    else:
                        tool_request = parse_tool_request(latest_content) if latest_user else None
                    if handoff_tool_request and not latest_attachment:
                        tool_request = handoff_tool_request
                    if scoped_tool:
                        # Exact scoped reads still require the published Skill and
                        # its enabled Tool; they never fall back to a different source.
                        tool_request = (scoped_tool, scoped_arguments) if scoped_tool in allowed_tool_names else None
                    elif route.mode in {"portal_action", "portal_navigation"}:
                        # Downloads, exports, payments, and refunds are visible
                        # Portal actions only for this read-only release.
                        tool_request = None
                    elif not tool_request and route.category == "knowledge" and route.mode == "exact_quote" and not exact_quote_source_sufficient(latest_content):
                        # Do not retrieve and let ranking choose a random law for
                        # an unqualified exact-quotation request.
                        tool_request = None
                    elif not tool_request and route.category == "knowledge" and self.settings.knowledge_default_folder_id:
                        tool_request = (
                            "knowledge.search",
                            {
                                "query": build_knowledge_query(route, latest_content),
                                "folder_id": self.settings.knowledge_default_folder_id,
                                "top_k": self.settings.knowledge_top_k,
                            },
                        )
                    elif not tool_request and not handoff_missing_message:
                        tool_request = build_configured_tool_request(
                            merged_skill_workflow(selected_skill.skill_id, selected_skill.workflow) if selected_skill else {},
                            allowed_tool_names,
                            latest_content,
                            [] if basic_application_list else history,
                            intent_id="list" if basic_application_list else route_metadata.get("intentId"),
                            filters=None if basic_application_list else route_metadata.get("filters"),
                        )
                        if not tool_request:
                            # Legacy request parsing remains for established
                            # Skills that have not yet defined a workflow.
                            tool_request = build_legacy_tool_request(
                                allowed_tool_names,
                                latest_content,
                                mode=route.mode,
                                skill_id=route.skill_id,
                            )
                    elif tool_request and tool_request[0] == "knowledge.search":
                        tool_name, arguments = tool_request
                        arguments = dict(arguments)
                        arguments["query"] = build_knowledge_query(route, str(arguments.get("query", latest_content)))
                        if not arguments.get("folder_id") and self.settings.knowledge_default_folder_id:
                            arguments["folder_id"] = self.settings.knowledge_default_folder_id
                        if "top_k" not in arguments:
                            arguments["top_k"] = self.settings.knowledge_top_k
                        tool_request = (tool_name, arguments)
                    if profile_sensitive_request:
                        # Do not expose Profile data to a drafting model for a
                        # request whose only purpose is revealing an identifier.
                        tool_request = None
                    await self.append_event(
                        db,
                        conversation,
                        "skill.route",
                        {
                            "skillId": route.skill_id,
                            "category": route.category,
                            "toolName": None if profile_sensitive_request else route.tool_name or (tool_request[0] if tool_request else None),
                            "mode": route.mode,
                            "fields": list(route.fields),
                            "requestId": principal.request_id,
                            "routerMode": route_metadata.get("routerMode"),
                            "keywordSkillId": route_metadata.get("keywordSkillId"),
                            "llmSkillId": route_metadata.get("llmSkillId"),
                            "intentId": route_metadata.get("intentId"),
                            "filters": route_metadata.get("filters"),
                            "routeConsistent": route_metadata.get("routeConsistent"),
                            "fallbackReason": route_metadata.get("fallbackReason"),
                            "fallbackSkillId": route_metadata.get("fallbackSkillId"),
                            "candidateSkillIds": route_metadata.get("candidateSkillIds"),
                            "candidateDomainIds": route_metadata.get("candidateDomainIds"),
                            "domainScores": route_metadata.get("domainScores"),
                            "routingLocked": route_metadata.get("routingLocked", False),
                            "attachmentOcrForced": route_metadata.get("attachmentOcrForced", False),
                            "routeContextUsed": route_metadata.get("routeContextUsed"),
                            "confidence": route_metadata.get("confidence"),
                            "needsClarification": route_metadata.get("needsClarification"),
                            "crossSkillHandoffId": route_metadata.get("crossSkillHandoffId"),
                            "crossSkillSourceSkillId": route_metadata.get("crossSkillSourceSkillId"),
                            "crossSkillSourceToolName": route_metadata.get("crossSkillSourceToolName"),
                            "crossSkillHandoffMissing": route_metadata.get("crossSkillHandoffMissing", False),
                        },
                    )
                    if tool_request:
                        await self.append_status(
                            db,
                            conversation,
                            self.status_phase_for_tool(tool_request[0]),
                            response_language,
                            request_id=principal.request_id,
                        )
                    else:
                        await self.append_status(
                            db,
                            conversation,
                            "preparing",
                            response_language,
                            request_id=principal.request_id,
                        )
                    selected_tool_docs: list[dict[str, Any]] = [
                        {
                            "name": item["toolName"],
                            "description": item["description"],
                            "parameters": item["parameters"],
                            "sideEffect": item["sideEffect"],
                            "confirmationRequired": item["confirmationRequired"],
                        }
                        for name, item in system_tool_map.items()
                        if name in allowed_tool_names
                    ]
                    tool_definition_by_name: dict[str, dict[str, Any]] = {
                        name: system_tool_map[name]
                        for name in allowed_tool_names
                        if name in system_tool_map
                    }
                    if selected_skill and allowed_tool_names:
                        selected_tools_result = await db.execute(
                            select(Tool).where(
                                ~Tool.tool_name.in_(SYSTEM_DEFAULT_TOOL_NAMES),
                                Tool.tool_name.in_(allowed_tool_names),
                                Tool.enabled.is_(True),
                                Tool.published.is_(True),
                            )
                        )
                        selected_tool_docs = [
                            {
                                "name": item.tool_name,
                                "description": item.description,
                                "parameters": item.parameters,
                                "sideEffect": item.side_effect,
                                "confirmationRequired": item.confirmation_required,
                                "operationId": item.operation_id,
                                "httpMethod": item.http_method,
                                "httpPath": item.http_path,
                                "authStrategy": item.auth_strategy,
                                "rbacPolicy": item.rbac_policy,
                                "maskingPolicy": item.masking_policy,
                                "profileScope": item.profile_scope,
                                "source": item.source,
                            }
                            for item in selected_tools_result.scalars().all()
                        ]
                        tool_definition_by_name.update({item["name"]: item for item in selected_tool_docs})
                    messages.insert(
                        0,
                        {
                            "role": "system",
                            "content": build_system_prompt(
                                route,
                                evidence_available=bool(tool_request),
                                response_language=response_language,
                                operator_prompt=str(getattr(self.settings, "system_prompt", "") or ""),
                                skill_content=selected_skill.content if selected_skill else "",
                                profile_context=None if standalone_policy else profile_context,
                            ),
                        },
                    )
                    if route.category in {"data_query", "api_call"}:
                        messages.insert(1, {"role": "system", "content": "FLOW INTERACTION CONSTRAINTS: " + json.dumps(build_flow_prompt(route), ensure_ascii=False)})
                    forced_response_message: str | None = handoff_missing_message or (
                        self.profile_sensitive_data_refusal(response_language)
                        if profile_sensitive_request
                        else "تعذر علي تحليل الملف المرفق لأن إعداد تحليل المستندات غير متاح حالياً. "
                        "يرجى المحاولة مرة أخرى بعد توفر خدمة OCR."
                        if attachment_ocr_route and "ocr.layout_parsing" not in allowed_tool_names and response_language == "ar"
                        else "I could not analyze the attached file because document analysis is not configured right now. Please try again after the OCR service is available."
                        if attachment_ocr_route and "ocr.layout_parsing" not in allowed_tool_names
                        else None
                    )
                    isbn_response: str | None = None
                    attachment_local_response: str | None = None
                    attachment_handoff_skill_id: str | None = None
                    attachment_handoff_result: dict[str, Any] | None = None
                    if global_application_list and tool_request:
                        definition = tool_definition_by_name.get(tool_request[0]) or {}
                        if (
                            tool_request[0] != "umc.applications"
                            or profile_scope_for_definition(definition).get("mode") != "token_scoped"
                            or definition.get("sideEffect") != "read"
                            or definition.get("authStrategy") != "current_umc_bearer_token"
                        ):
                            tool_request = None
                    if tool_request:
                        tool_name, arguments = tool_request
                        if tool_name == "umc.applications":
                            arguments = application_page_arguments(arguments)
                        tool_definition = tool_definition_by_name.get(tool_name) or {}
                        target_profile = requires_profile_switch(
                            tool_definition,
                            profile_context,
                            latest_content,
                        )
                        requires_selection = (
                            profile_scope_for_definition(tool_definition).get("mode") == "bind_parameter"
                            and (not profile_context or profile_context.is_global_view)
                        )
                        if target_profile or requires_selection:
                            switch_message = (
                                f"يرجى التبديل إلى ملف {target_profile.name} في البوابة أولاً، ثم أرسل الطلب مرة أخرى."
                                if target_profile and response_language == "ar"
                                else "يرجى اختيار ملف شخصي في البوابة أولاً، ثم أرسل الطلب مرة أخرى."
                                if response_language == "ar"
                                else f"Please switch to the {target_profile.name} profile in the portal, then ask again."
                                if target_profile
                                else "Please select a profile in the portal, then ask again."
                            )
                            await self.append_event(db, conversation, "profile.scope", {"outcome": "switch_required" if target_profile else "selection_required", "targetProfileId": target_profile.profile_id if target_profile else None, "requestId": principal.request_id})
                            profile_action: dict[str, Any] = {
                                "type": "open_profile_menu",
                                "code": "profile_switch_required" if target_profile else "profile_selection_required",
                            }
                            if target_profile:
                                profile_action["targetProfile"] = {
                                    "profileId": target_profile.profile_id,
                                    "profileName": target_profile.name,
                                }
                            await self.append_event(
                                db,
                                conversation,
                                "assistant.message",
                                {
                                    "content": switch_message,
                                    "profileAction": profile_action,
                                    "requestId": principal.request_id,
                                },
                            )
                            await self.append_event(db, conversation, "turn.completed", {"requestId": principal.request_id, "runtimeId": conversation.runtime_id})
                            conversation.status = "READY"
                            conversation.last_activity_at = datetime.now(timezone.utc)
                            await db.commit()
                            lease = self.runtime_manager.get(conversation_id)
                            if lease:
                                lease.state = "READY"
                            return
                        attachment_argument = arguments.get("attachment")
                        parameter_schema = (tool_definition_by_name.get(tool_name) or {}).get("parameters") or {}
                        declared_parameters = parameter_schema.get("properties", {}) if isinstance(parameter_schema, dict) else {}
                        audited_parameters = {
                            key: self.audit_payload(value)
                            for key, value in arguments.items()
                            if key in declared_parameters and key not in {"file", "attachment"}
                        }
                        safe_arguments = {
                            "fileType": arguments.get("fileType"),
                            "hasFile": bool(arguments.get("file") or attachment_argument),
                            "attachment": {
                                "fileName": attachment_argument.get("fileName"),
                                "mimeType": attachment_argument.get("mimeType"),
                                "fileType": attachment_argument.get("fileType"),
                            } if isinstance(attachment_argument, dict) else None,
                            "query": str(arguments.get("query", ""))[:500] if "query" in arguments else None,
                            "folderId": arguments.get("folder_id") or arguments.get("folderId"),
                            "topK": arguments.get("top_k") or arguments.get("topK") or 32,
                            "pageIndex": arguments.get("page_index") or arguments.get("pageIndex"),
                            "pageSize": arguments.get("page_size") or arguments.get("pageSize"),
                            "applicationId": arguments.get("applicationId") or arguments.get("application_id"),
                            "isbn": str(arguments.get("isbn", ""))[:32] if "isbn" in arguments else None,
                            "parameterKeys": sorted(arguments.get("parameters", {}).keys()) if isinstance(arguments.get("parameters"), dict) else None,
                            "parameters": audited_parameters,
                        }
                        await self.append_event(db, conversation, "tool.call", {"toolName": tool_name, "arguments": safe_arguments, "requestId": principal.request_id})
                        if not self.settings.external_tools_enabled:
                            tool_result = {"ok": False, "code": "external_tools_disabled", "toolName": tool_name}
                        elif isinstance(attachment_argument, dict):
                            try:
                                document_base64 = await self.documents.as_base64(
                                    str(attachment_argument.get("fileRef", "")),
                                    mime_type=str(attachment_argument.get("mimeType", "")),
                                    umc_token=principal.umc_token,
                                )
                                tool_result = await self.tool_gateway.invoke(
                                    principal,
                                    tool_name,
                                    {
                                        "file": document_base64,
                                        "fileType": attachment_argument.get("fileType"),
                                    },
                                    allowed_tools=allowed_tool_names,
                                    tool_definition=tool_definition_by_name.get(tool_name),
                                    profile_context=profile_context,
                                )
                            except (httpx.HTTPError, PermissionError, RuntimeError, ValueError) as exc:
                                tool_result = {
                                    "ok": False,
                                    "code": "tool_unavailable",
                                    "toolName": tool_name,
                                    "error": str(exc)[:500],
                                }
                        else:
                            tool_result = await self.tool_gateway.invoke(
                                principal,
                                tool_name,
                                arguments,
                                allowed_tools=allowed_tool_names,
                                tool_definition=tool_definition_by_name.get(tool_name),
                                profile_context=profile_context,
                            )
                        previous_question = next((
                            str(event.event_json.get("content") or "") for event in reversed(history)
                            if event.event_type == "user.message" and event.event_json.get("requestId") != principal.request_id
                        ), "")
                        payable = await read_application_payable(
                            self.tool_gateway.platform, principal, profile_context,
                            tool_name, arguments, tool_result, latest_content, previous_question,
                        )
                        if payable is not None:
                            tool_result = {**tool_result, "paymentPreview": payable}
                            await self.append_event(db, conversation, "customer.portal.read.evidence", {
                                "requestId": principal.request_id, "kind": "application_payable",
                                "method": "POST", "endpoint": PAYMENT_PREVIEW,
                                "outcome": payable["payableStatus"],
                            })
                        masking_policy = str((tool_definition_by_name.get(tool_name) or {}).get("maskingPolicy") or "default")
                        masked_tool_result = mask_tool_result(tool_result, masking_policy)
                        if scoped_tool == "umc.applications" and latest_reference is not None:
                            verified = latest_application_answer(
                                masked_tool_result, response_language, latest_reference, mode=application_mode,
                            )
                            if verified:
                                forced_response_message, reference = verified
                                if reference:
                                    await self.append_event(db, conversation, "application.latest.binding", {
                                        "profileId": principal.profile_id, "reference": reference,
                                        "requestId": principal.request_id,
                                    })
                        elif scoped_tool == "umc.services.eligible":
                            forced_response_message = catalogue_answer(masked_tool_result, response_language)
                        elif scoped_tool == "umc.profile.summary":
                            forced_response_message = profile_status_answer(
                                masked_tool_result, response_language, question=profile_question,
                                name=profile_context.active_profile_name if profile_context else None,
                            )
                        elif tool_name == "umc.applications" and not latest_attachment and not forced_response_message:
                            forced_response_message = application_list_answer(
                                latest_content, masked_tool_result, response_language, profile_context,
                                allow_global_view=global_application_list,
                            )
                            if forced_response_message and statistics and scoped_tool == "umc.applications":
                                await self.append_event(db, conversation, "application.count.binding", {
                                    "profileId": principal.profile_id, "requestId": principal.request_id,
                                })
                        if tool_name == "umc.book_by_isbn" and not latest_attachment and not forced_response_message:
                            isbn_response = isbn_lookup_answer(str(arguments.get("isbn") or ""), masked_tool_result, response_language)
                        if payable and not latest_attachment and not forced_response_message:
                            forced_response_message = application_payable_reply(latest_content, payable, response_language)
                        # OCR text is sensitive customer data.  Keep the OCR
                        # output inside this process and persist only bounded
                        # reference hints for the audit trail.
                        result_for_event = (
                            self.attachment_ocr_event_result(tool_result)
                            if latest_attachment and tool_name == "ocr.layout_parsing"
                            else dict(masked_tool_result)
                        )
                        if not (latest_attachment and tool_name == "ocr.layout_parsing") and isinstance(result_for_event.get("result"), dict):
                            result_for_event["result"] = json.dumps(result_for_event["result"], ensure_ascii=False)[:20_000]
                        await self.append_event(db, conversation, "tool.result", result_for_event)
                        resolved_document_names: str | None = None
                        document_name_tool = "umc.documents.original_names"
                        if (
                            tool_result.get("ok")
                            and tool_name == "umc.violations.detail"
                            and document_name_tool in allowed_tool_names
                            and document_name_tool in tool_definition_by_name
                        ):
                            evidence_keys = self.violation_evidence_keys(tool_result)
                            if evidence_keys:
                                document_name_definition = tool_definition_by_name[document_name_tool]
                                await self.append_event(
                                    db,
                                    conversation,
                                    "tool.call",
                                    {
                                        "toolName": document_name_tool,
                                        "arguments": {"parameterKeys": ["keys"], "keyCount": len(evidence_keys)},
                                        "requestId": principal.request_id,
                                    },
                                )
                                document_name_result = await self.tool_gateway.invoke(
                                    principal,
                                    document_name_tool,
                                    {"keys": evidence_keys},
                                    allowed_tools=allowed_tool_names,
                                    tool_definition=document_name_definition,
                                    profile_context=profile_context,
                                )
                                document_name_masking = str(document_name_definition.get("maskingPolicy") or "default")
                                document_name_event = mask_tool_result(document_name_result, document_name_masking)
                                if isinstance(document_name_event.get("result"), dict):
                                    document_name_event["result"] = json.dumps(
                                        document_name_event["result"], ensure_ascii=False
                                    )[:20_000]
                                await self.append_event(db, conversation, "tool.result", document_name_event)
                                if document_name_result.get("ok"):
                                    resolved_document_names = self.original_document_name_evidence(document_name_result)
                        if not latest_attachment:
                            related_document_instruction = (
                                "\nTRUSTED DOCUMENT NAME RESULT: The customer-visible evidence filename(s) are "
                                + resolved_document_names
                                + ". Storage keys from the violation-detail result are internal references, not filenames."
                                if resolved_document_names
                                else ""
                            )
                            messages.insert(
                                2,
                                {
                                    "role": "system",
                                    "content": (
                                        "Address only the general policy stated in public-facing knowledge. Omit internal identifiers, internal-only workflow details, and personal or Profile data.\n"
                                        + self.answer_tool_evidence(tool_name, tool_result, masking_policy)
                                        if standalone_policy else
                                        "TRUSTED TOOL RESULT: The lookup below has already completed. "
                                        "Use these returned values as the authoritative source for the answer. "
                                        "Do not ask the user to confirm a profile, category, or record that is already present, "
                                        "and never claim there are no records when this result contains items.\n"
                                        "currentPortalProfile is the current portal identity label; use it to explain the selected data scope, even when the records omit a Profile name column. Do not request another switch to that same Profile. evidenceTruncated means this is a bounded excerpt, not missing source records.\n"
                                        "For Pending Payment amounts, report paymentPreview.totalPayable and its currency when confirmed, distinguishing the frozen baseOrderAmount and any pendingPaymentSurcharge. "
                                        "If the preview is unavailable, say the payable total could not be confirmed; never present amount or baseOrderAmount by itself as the payable total. "
                                        "Direct the user to My Requests > the matching application > Make Payment to see or pay the live amount. Do not imply that payment was initiated.\n"
                                        + self.answer_tool_evidence(tool_name, tool_result, masking_policy, profile_context)
                                        + related_document_instruction
                                    ),
                                },
                            )
                        await self.append_status(
                            db,
                            conversation,
                            "fallback" if not tool_result.get("ok") else "preparing",
                            response_language,
                            request_id=principal.request_id,
                        )
                        if latest_attachment and tool_result.get("ok") and latest_content.strip():
                            # Privacy-preserving second stage: the business
                            # intent must be explicit in the user's text.  OCR
                            # output contributes only locally extracted
                            # references to Tool argument matching; it is never
                            # sent to the external LLM router.
                            handoff_text = self.attachment_ocr_handoff_text(latest_content, tool_result)
                            handoff_skill_id = self.attachment_ocr_explicit_skill(
                                latest_content, route_catalog
                            )
                            excluded_handoff_skills = {
                                "document_ocr",
                                "general",
                                "general_knowledge",
                            }
                            if (
                                handoff_skill_id
                                and handoff_skill_id not in excluded_handoff_skills
                            ):
                                handoff_route = self.route_shape_for_skill(
                                    handoff_skill_id, route_catalog, routing_locked=True
                                )
                                handoff_skill_result = await db.execute(
                                    select(Skill)
                                    .where(
                                        Skill.skill_id == handoff_route.skill_id,
                                        Skill.scope == "system",
                                        Skill.enabled.is_(True),
                                        Skill.status == "PUBLISHED",
                                    )
                                    .order_by(Skill.version.desc())
                                )
                                handoff_skill = handoff_skill_result.scalars().first()
                                handoff_allowed = list(handoff_skill.allowed_tools) if handoff_skill else []
                                handoff_definitions = {
                                    name: item for name, item in system_tool_map.items() if name in handoff_allowed
                                }
                                if handoff_allowed:
                                    handoff_tools_result = await db.execute(
                                        select(Tool).where(
                                            Tool.tool_name.in_(handoff_allowed),
                                            Tool.enabled.is_(True),
                                            Tool.published.is_(True),
                                        )
                                    )
                                    handoff_definitions.update(
                                        {
                                            item.tool_name: {
                                                "name": item.tool_name,
                                                "parameters": item.parameters,
                                                "sideEffect": item.side_effect,
                                                "confirmationRequired": item.confirmation_required,
                                                "maskingPolicy": item.masking_policy,
                                                "profileScope": item.profile_scope,
                                                "source": item.source,
                                            }
                                            for item in handoff_tools_result.scalars().all()
                                        }
                                    )
                                handoff_allowed = [
                                    name
                                    for name in handoff_allowed
                                    if self.is_read_only_tool_definition(handoff_definitions.get(name))
                                ]
                                handoff_request = build_configured_tool_request(
                                    merged_skill_workflow(handoff_skill.skill_id, handoff_skill.workflow)
                                    if handoff_skill
                                    else {},
                                    handoff_allowed,
                                    handoff_text,
                                    history,
                                )
                                if not handoff_request:
                                    handoff_request = build_legacy_tool_request(
                                        handoff_allowed,
                                        handoff_text,
                                        mode=handoff_route.mode,
                                        skill_id=handoff_route.skill_id,
                                    )
                                if (
                                    handoff_request
                                    and handoff_request[0] != "knowledge.search"
                                    and handoff_request[0] in handoff_allowed
                                ):
                                    handoff_tool_name, handoff_arguments = handoff_request
                                    handoff_definition = handoff_definitions[handoff_tool_name]
                                    target_profile = requires_profile_switch(
                                        handoff_definition, profile_context, latest_content
                                    )
                                    requires_selection = (
                                        profile_scope_for_definition(handoff_definition).get("mode")
                                        == "bind_parameter"
                                        and (not profile_context or profile_context.is_global_view)
                                    )
                                    if not target_profile and not requires_selection:
                                        await self.append_event(
                                            db,
                                            conversation,
                                            "skill.route",
                                            {
                                                "skillId": handoff_route.skill_id,
                                                "category": handoff_route.category,
                                                "toolName": handoff_tool_name,
                                                "mode": handoff_route.mode,
                                                "requestId": principal.request_id,
                                                "routingLocked": True,
                                                "attachmentOcrHandoff": True,
                                            },
                                        )
                                        await self.append_event(
                                            db,
                                            conversation,
                                            "tool.call",
                                            {
                                                "toolName": handoff_tool_name,
                                                "arguments": {
                                                    "attachmentOcrHandoff": True,
                                                    "parameterKeys": sorted(handoff_arguments),
                                                },
                                                "requestId": principal.request_id,
                                            },
                                        )
                                        handoff_result = await self.tool_gateway.invoke(
                                            principal,
                                            handoff_tool_name,
                                            handoff_arguments,
                                            allowed_tools=handoff_allowed,
                                            tool_definition=handoff_definition,
                                            profile_context=profile_context,
                                        )
                                        handoff_masked_result = mask_tool_result(
                                            handoff_result,
                                            str(handoff_definition.get("maskingPolicy") or "default"),
                                        )
                                        handoff_event_result = dict(handoff_masked_result)
                                        if isinstance(handoff_event_result.get("result"), dict):
                                            handoff_event_result["result"] = json.dumps(
                                                handoff_event_result["result"], ensure_ascii=False
                                            )[:20_000]
                                        await self.append_event(
                                            db, conversation, "tool.result", handoff_event_result
                                        )
                                        attachment_handoff_skill_id = handoff_route.skill_id
                                        attachment_handoff_result = handoff_result
                                        route = handoff_route
                                        selected_skill = handoff_skill
                        if latest_attachment and not tool_result.get("ok"):
                            forced_response_message = (
                                "تعذر علي قراءة الملف المرفق لأن خدمة تحليل المستندات غير متاحة حالياً. "
                                "يرجى المحاولة مرة أخرى بعد توفر خدمة OCR."
                                if response_language == "ar"
                                else "I could not read the attached file because document analysis is unavailable right now. Please try again after the OCR service is available."
                            )
                        elif latest_attachment:
                            # Attachment turns are completed by the local OCR
                            # and deterministic read-only formatter.  Neither
                            # OCR text nor the resulting business evidence is
                            # passed to the external answer LLM.
                            attachment_local_response = self.attachment_ocr_local_response(
                                response_language=response_language,
                                ocr_result=tool_result,
                                handoff_skill_id=attachment_handoff_skill_id,
                                handoff_result=attachment_handoff_result,
                            )
                    if scoped_tool and not forced_response_message:
                        forced_response_message = (
                            "لم أتمكن من التحقق من هذه المعلومات في الملف المحدد. راجع السجل في البوابة أو أعد المحاولة."
                            if response_language == "ar" else
                            "I couldn’t verify this information for the selected profile. Check the record in the portal or try again."
                        )
                    if basic_application_list and not forced_response_message:
                        forced_response_message = (
                            "تعذر جلب طلباتك من البوابة حالياً. يرجى المحاولة مرة أخرى."
                            if response_language == "ar"
                            else "I couldn’t retrieve your applications from the portal right now. Please try again."
                        )
                    if route.mode == "portal_navigation" and not latest_attachment:
                        forced_response_message = navigation_answer(selected_skill, response_language) or forced_response_message
                    if forced_response_message:
                        await self.append_event(db, conversation, "assistant.message", {"content": forced_response_message, "requestId": principal.request_id})
                    elif isbn_response:
                        content = await answer_stream.verified(isbn_response)
                        await self.append_event(db, conversation, "assistant.message", {
                            "content": content,
                            "streamVersion": answer_stream.protocol_version,
                            "streamStatus": "complete",
                            "requestId": principal.request_id,
                        })
                    elif attachment_local_response:
                        await self.append_audit(
                            db,
                            conversation,
                            "ocr.local_response",
                            {
                                "requestId": principal.request_id,
                                "runtimeId": conversation.runtime_id,
                                "attachmentOcrExternalLlm": False,
                                "handoffSkillId": attachment_handoff_skill_id,
                                "referenceHints": self.attachment_ocr_reference_hints(tool_result),
                            },
                            request_id=principal.request_id,
                            runtime_id=conversation.runtime_id,
                        )
                        await answer_stream.verified(attachment_local_response)
                        await self.append_event(
                            db,
                            conversation,
                            "assistant.message",
                            {"content": attachment_local_response, "requestId": principal.request_id},
                        )
                    else:
                        await self.append_status(
                            db,
                            conversation,
                            "drafting",
                            response_language,
                            request_id=principal.request_id,
                        )
                        llm_started = time.perf_counter()
                        await self.append_audit(
                            db,
                            conversation,
                            "llm.request",
                            {
                                "requestId": principal.request_id,
                                "runtimeId": conversation.runtime_id,
                                "model": self.settings.llm_model,
                                "baseUrl": self.settings.llm_base_url,
                                "stream": True,
                                "messages": messages,
                            },
                            request_id=principal.request_id,
                            runtime_id=conversation.runtime_id,
                        )
                        try:
                            sanitizer = getattr(self, "sanitize_customer_answer", None)
                            content, reasoning, stream_status = await customer_generated_answer(
                                answer_stream, self.llm, messages, response_language,
                                sanitize=(lambda text: sanitizer(text, response_language)) if sanitizer else (lambda text: text),
                            )
                            await self.append_audit(db, conversation, "answer.stream", {
                                "streamVersion": answer_stream.protocol_version,
                                "blockCount": answer_stream.block_count, "status": stream_status,
                                "blockReceipts": answer_stream.block_receipts,
                                "requestId": principal.request_id, "runtimeId": conversation.runtime_id,
                            }, request_id=principal.request_id, runtime_id=conversation.runtime_id)
                        except Exception as exc:
                            await self.append_audit(
                                db,
                                conversation,
                                "llm.error",
                                {
                                    "requestId": principal.request_id,
                                    "runtimeId": conversation.runtime_id,
                                    "error": str(exc)[:500],
                                    "durationMs": round((time.perf_counter() - llm_started) * 1000, 1),
                                },
                                request_id=principal.request_id,
                                runtime_id=conversation.runtime_id,
                            )
                            raise
                        await self.append_audit(
                            db,
                            conversation,
                            "llm.response",
                            {
                                "requestId": principal.request_id,
                                "runtimeId": conversation.runtime_id,
                                "model": self.settings.llm_model,
                                "content": content,
                                "reasoning": reasoning,
                                "durationMs": round((time.perf_counter() - llm_started) * 1000, 1),
                            },
                            request_id=principal.request_id,
                            runtime_id=conversation.runtime_id,
                        )
                        if reasoning:
                            await self.append_audit(
                                db,
                                conversation,
                                "llm.thought",
                                {"requestId": principal.request_id, "runtimeId": conversation.runtime_id, "content": reasoning},
                                request_id=principal.request_id,
                                runtime_id=conversation.runtime_id,
                            )
                        await self.append_event(db, conversation, "assistant.message", {"content": content, "requestId": principal.request_id})
                    await self.append_event(db, conversation, "turn.completed", {"requestId": principal.request_id, "runtimeId": conversation.runtime_id})
                    conversation.status = "READY"
                    conversation.last_activity_at = datetime.now(timezone.utc)
                    await db.commit()
                lease = self.runtime_manager.get(conversation_id)
                if lease:
                    lease.state = "READY"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                active = self._answer_streams.pop(conversation_id, None)
                async with SessionLocal() as db:
                    try:
                        conversation = await self.get_owned_conversation(db, principal, conversation_id)
                        if active and active[0].content:
                            stream, language = active
                            conversation.last_seq = max(conversation.last_seq, stream.last_seq)
                            await stream.verified(stream.content + incomplete_stream_notice(language))
                            conversation.last_seq = max(conversation.last_seq, stream.last_seq)
                            await self.append_event(db, conversation, "assistant.message", {
                                "content": stream.content, "streamVersion": stream.protocol_version,
                                "streamStatus": "partial", "requestId": principal.request_id,
                            })
                        conversation.status = "DEAD"
                        conversation.last_error = str(exc)[:1_000]
                        await self.append_event(db, conversation, "runtime.error", {"requestId": principal.request_id, "error": str(exc)[:500]})
                        await db.commit()
                    except Exception:
                        pass

    async def cancel(self, principal: Principal, conversation_id: str) -> None:
        async with SessionLocal() as db:
            await self.get_owned_conversation(db, principal, conversation_id)
        task = self._turn_tasks.get(conversation_id)
        if task and not task.done():
            task.cancel()
        async with self.writer_lock_for(conversation_id):
            async with SessionLocal() as db:
                conversation = await self.get_owned_conversation(db, principal, conversation_id)
                active = self._answer_streams.pop(conversation_id, None)
                if active and active[0].content:
                    stream, language = active
                    conversation.last_seq = max(conversation.last_seq, stream.last_seq)
                    await stream.verified(stream.content + cancelled_stream_notice(language))
                    conversation.last_seq = max(conversation.last_seq, stream.last_seq)
                    await self.append_audit(db, conversation, "answer.stream", {
                        "streamVersion": stream.protocol_version, "status": "cancelled",
                        "blockCount": stream.block_count, "blockReceipts": stream.block_receipts,
                    }, request_id=principal.request_id, runtime_id=conversation.runtime_id)
                    await self.append_event(db, conversation, "assistant.message", {
                        "content": stream.content, "streamVersion": stream.protocol_version,
                        "streamStatus": "cancelled", "requestId": principal.request_id,
                    })
                conversation.status = "READY"
                await self.append_event(db, conversation, "turn.cancelled", {"requestId": principal.request_id})
                await db.commit()
