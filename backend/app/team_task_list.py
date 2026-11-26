"""Render the bounded Team Tasks list from the portal's own authenticated query."""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .reader_limits import requested_record_limit


TEAM_PAGES = frozenset({
    '/licensing/team-management',
    '/content/team-management',
    '/happiness/team-management',
})
# Shared native capability for the application view of these portal pages.
APPLICATION_TASK_PAGES = TEAM_PAGES - {'/happiness/team-management'}

_TEAM_SURFACE = re.compile(r'\bteam (?:management|tasks?|work items?)\b|مهام الفريق|إدارة الفريق|团队(?:任务|管理)', re.I)
_TASK_OBJECT = re.compile(r'\b(?:tasks?|work items?)\b|مهام|任务', re.I)
_SLA = re.compile(r'\b(?:overdue|past (?:the )?sla|sla (?:breach(?:es|ed)?|exceeded)|exceed(?:ing|ed) (?:the )?sla)\b|متأخر|逾期', re.I)
_QUEUE_SCOPE = re.compile(r'\b(?:pending|open|outstanding|to[- ]do|queued|unfinished|completed|closed)\b|قيد الانتظار|مكتمل|待办|已完成', re.I)
_EXTENDED_FILTER = re.compile(
    r'\b(?:group(?:ed)? by|breakdown|average|median|priority|urgent|'
    r'between|before|after|today|yesterday|tomorrow|last|next|this week|this month|'
    r'assigned to (?!each|whom|who)|by owner|per (?:owner|officer)|specific team member|'
    r'newest|oldest|shortest|least overdue|ascending|alphabetic\w*)\b|按人员|优先级', re.I)
_COUNT = re.compile(r'\b(?:how many|count|total|number of)\b|كم|عدد|多少|总数', re.I)
_OWNER = re.compile(r'\b(?:owners?|assignees?|handlers?|who (?:owns|is handling|is assigned)|assigned (?:to|staff))\b|المسؤول|负责人|经办人', re.I)
_COMPLETED = re.compile(r'\b(?:completed|closed)\b|مكتمل|已完成', re.I)

_SUMMARY = re.compile(r'\b(?:summary|overview|dashboard|cards?)\b|ملخص|总览|汇总', re.I)
_TASK_LIST = re.compile(r'\b(?:team tasks?|tasks? (?:list|queue|tab|view)|(?:application|review) tasks?)\b|مهام الفريق|团队任务', re.I)
_OPEN = re.compile(r'\b(?:pending|open|outstanding|to[- ]do|queued|unfinished)\b|قيد الانتظار|待办', re.I)
_COUNT_QUALIFIER = re.compile(
    r'\b(?:by (?:status|type|category|priority|assignee|officer|person|date|day|month)|'
    r'only|excluding|except|filter(?:ed|s)?|with status|'
    r'this (?:page|row)|first page|per (?:status|type|category|employee)|'
    r'for [a-z]+(?:ing|ation) (?:permits?|licenses?|requests?))\b', re.I
)
SUMMARY_COUNT_FIELDS = {'todo': 'todoCount', 'completed': 'completedCount'}

GROUP_FIELDS = {
    'status': ('statusDisplayOnly', 'statusDisplay', 'status'),
    'priority': ('priorityDisplay', 'priorityName', 'priority'),
}
_DIMENSION = r'(?:(?:workflow|task|review)\s+)?status(?:es)?|(?:task\s+)?priorit(?:y|ies)'
_GROUP_CLAUSE = re.compile(
    rf'\b(?:by|per)\s+(?P<fields>(?:{_DIMENSION})'
    rf'(?:\s*(?:,\s*(?:and\s+)?|\band\s+)(?:by\s+)?(?:{_DIMENSION}))*)\b',
    re.I,
)
_BREAKDOWN = re.compile(r'\b(?:break\s*down|distribution|split|group(?:ed|ing)?|counts)\b', re.I)
_UNREPRESENTED_GROUP = re.compile(r'^\s*(?:,\s*(?:and\s+)?|and\s+)(?:by\s+)?([a-z]+)', re.I)
PAGE_SCAN_LIMIT = 24


@dataclass(frozen=True)
class QueueProjection:
    kind: str
    view: str
    limit: int
    show_rows: bool
    include_owner: bool = False
    group_by: tuple[str, ...] = ()


def named_team_pages(question):
    """Map actual queue labels to their registered pages, independently of access."""
    label = label_words(question)
    return tuple(sorted(page for page in APPLICATION_TASK_PAGES
                        if re.search(rf'\b{re.escape(label_words(page.split("/")[1]))}\s+'
                                     r'team\s+(?:management|tasks?|work items?)\b', label)))


def task_references(question):
    """Preserve one full portal-style reference, including a repeated-task suffix."""
    text = re.sub(r'(?<=[A-Za-z0-9])\s*[-–—]\s*(?=[A-Za-z0-9])', '-', question)
    pattern = r'(?<![A-Za-z0-9_-])[A-Za-z]+(?:-[A-Za-z0-9]+)*-\d[A-Za-z0-9]*(?:_\d+)?(?![A-Za-z0-9_-])'
    return tuple(dict.fromkeys(ref.upper() for ref in re.findall(pattern, text)))


def asks_about_team_queue(question):
    return bool(_TEAM_SURFACE.search(question))


def count_projection(question, *, view):
    """Resolve a plain view total; leave filtered, grouped or compound requests to the general reader."""
    if _OWNER.search(question) or _COUNT_QUALIFIER.search(question) or requested_record_limit(question) is not None:
        return None
    pending = bool(_OPEN.search(question))
    completed = bool(_COMPLETED.search(question))
    if pending and completed:
        return None
    selection = 'completed' if completed else 'todo' if pending else view
    if _SUMMARY.search(question):
        # Overview cards and the application-only table can have different populations.
        if not (pending or completed) or re.search(
            r'\b(?:applications?|tickets?|refunds?|appeals?|profile verifications?|enquiries|complaints|inspections?)\b',
            question, re.I,
        ):
            return None
        return QueueProjection('overview_count', selection, 0, False)
    if _TASK_LIST.search(question):
        return QueueProjection('view_count', selection, 0, False)
    return None


def group_count_projection(question, *, view):
    """Compile supported grouping dimensions while retaining every row predicate."""
    clause = _GROUP_CLAUSE.search(question)
    if not clause or not (_COUNT.search(question) or _BREAKDOWN.search(question)):
        return None
    remainder = question[:clause.start()] + ' ' + question[clause.end():]
    if _SLA.search(remainder) or _SUMMARY.search(remainder) or _OWNER.search(remainder):
        return None
    if not (_TASK_LIST.search(remainder) or
            (asks_about_team_queue(remainder) and _QUEUE_SCOPE.search(remainder))):
        return None
    tail = _UNREPRESENTED_GROUP.match(question[clause.end():])
    if tail and tail[1].casefold() not in {'include', 'state', 'show', 'give', 'provide', 'if', 'where', 'please'}:
        return None
    criteria = _BREAKDOWN.sub(' ', remainder)
    if (_COUNT_QUALIFIER.search(criteria) or _EXTENDED_FILTER.search(criteria)
            or re.search(r'\b(?:joint(?:ly)?|cross[- ]tab|combinations?|each pair)\b', criteria, re.I)):
        return None
    if requested_record_limit(question) is not None:
        return None
    pending, completed = bool(_OPEN.search(criteria)), bool(_COMPLETED.search(criteria))
    if pending and completed:
        return None
    fields = tuple(dict.fromkeys(
        'status' if re.search(r'\bstatus(?:es)?\b', value, re.I) else 'priority'
        for value in re.findall(_DIMENSION, clause['fields'], re.I)
    ))
    selection = 'completed' if completed else 'todo' if pending else view
    return QueueProjection('group_count', selection, 0, False, group_by=fields)


def queue_projection(question, *, in_queue, view='todo'):
    """Accept only the counts and row projections native fields can satisfy."""
    if not in_queue or _NON_QUEUE_FIELDS.search(question):
        return None
    if re.search(r'\b(?:exclude|excluding|except|returned|rejected|cancelled|canceled|'
                 r'pending modification|initial approval|external approval|application status|'
                 r'only my|my (?:own |current |pending |open )?(?:tasks?|work items?)|assigned to me|'
                 r'all departments|another department|all teams)\b', question, re.I):
        return None
    group_count = group_count_projection(question, view=view)
    if group_count is not None:
        return group_count
    if _EXTENDED_FILTER.search(question) or _GROUP_CLAUSE.search(question):
        return None
    count = bool(_COUNT.search(question))
    if count and not _SLA.search(question):
        if _TASK_OBJECT.search(question) or asks_about_team_queue(question):
            return count_projection(question, view=view)
        return None
    if not _TASK_OBJECT.search(question):
        return None
    listing = bool(re.search(r'\b(?:list|show|display|give|which|top|first)\b|اعرض|列出|显示', question, re.I))
    limit = requested_record_limit(question)
    if limit is None:
        tail = re.search(r'\b(?:first|top) ([1-9]\d*)\b', question, re.I)
        limit = int(tail[1]) if tail else 8
    if limit <= 0:
        return None
    if _SLA.search(question):
        if not (count or listing) or _COMPLETED.search(question) or _OWNER.search(question):
            return None
        return QueueProjection('sla', 'todo', min(limit, 20), listing)
    if not listing or count or not (_QUEUE_SCOPE.search(question) or asks_about_team_queue(question)):
        return None
    chosen = 'completed' if _COMPLETED.search(question) else 'todo' if _QUEUE_SCOPE.search(question) else view
    return QueueProjection('list', chosen, min(limit, 20), True, bool(_OWNER.search(question)))


def queue_row_facts(rows, *, include_owner, language):
    fields = {
        'en': ('Task No.', 'Status', 'Assigned To', 'Not shown'),
        'ar': ('رقم المهمة', 'الحالة', 'المسؤول المعيّن', 'غير معروض'),
        'zh': ('任务编号', '状态', '经办人', '未显示'),
    }
    number, status, owner, absent = fields.get(language, fields['en'])
    result = []
    for row in rows:
        if not str(row.get('taskNo') or '').strip():
            raise ValueError('team_task_api_identity_unverified')
        values = {number: row['taskNo'], status: row.get('statusDisplayOnly') or
                  row.get('statusDisplay') or row.get('status') or absent}
        if include_owner:
            values[owner] = row.get('assignedTo') or absent
        result.append(json.dumps(values, ensure_ascii=False))
    return tuple(result)


# Only display fields carried by the authenticated Team Tasks view.
# Separate workflow-history or applicant-profile fields retain their own reader.
RECORD_FIELDS = {
    'status': (GROUP_FIELDS['status'], 'Status', 'الحالة'),
    'category': (('taskCategoryDisplay',), 'Task Category', 'فئة المهمة'),
    'service': (('serviceName',), 'Service Name', 'اسم الخدمة'),
    'assignee': (('assignedTo',), 'Assigned To', 'المسؤول المعيّن'),
}
_RECORD_FIELD_WORDS = {
    'status': r'\b(?:status|state)\b|الحالة|حالة|状态',
    'category': r'\b(?:task category|record category|category)\b|فئة المهمة|任务类别',
    'service': r'\b(?:type|kind|service(?: name)?)\b|(?:نوع|اسم)\s+(?:الطلب|الخدمة)|业务类型|服务名称',
    'assignee': r'\b(?:owner|assignee|reviewer|handler|handling|assigned (?:to|officer|reviewer|handler)|who (?:owns|is assigned))\b'
                r'|المسؤول|المكلف|负责人|经办人|审阅人',
    'submitter': r'\b(?:submitter|who submitted|submitted by)\b|مقدم الطلب|提交人',
    'next_step': r'\b(?:next (?:step|action|stage)|what happens next)\b|الخطوة التالية|下一步',
    'navigation': r'\b(?:portal link|direct link|link to|where (?:can|do|should) (?:i|we) (?:see|view|open|find))\b'
                  r'|رابط\s+(?:التفاصيل|البوابة)|详情链接|在哪里.*查看',
}
_RECORD_DETAILS = re.compile(r'\b(?:read.only )?(?:(?:task|record|application) )?(?:details|fields)\b|تفاصيل|详情|字段', re.I)
_RECORD_ANAPHORA = re.compile(r'\b(?:this|that|the same) (?:record|application|task|item)\b|\bits\b'
                              r'|(?:ذلك|هذا|نفس)\s+(?:السجل|الطلب|المهمة)|(?:这|刚才那)(?:条|个)', re.I)
_NON_QUEUE_FIELDS = re.compile(
    r'\b(?:history|timeline|audit|previous|prior|former|evidence|documents?|attachments?|'
    r'notes?|comments?|legal|rules?|standards?|user profile|passport|email|phone|address|'
    r'applicant|account holder|reviewed by|approved by)\b|الأدلة|السابق|الملاحظات|历史|证据|申请人',
    re.I,
)


def task_record_projection(question):
    """Describe requested list fields without rewriting the user's scope."""
    if _NON_QUEUE_FIELDS.search(question):
        return ()
    wanted = tuple(field for field, pattern in _RECORD_FIELD_WORDS.items() if re.search(pattern, question, re.I))
    if not wanted and _RECORD_DETAILS.search(question):
        return tuple(RECORD_FIELDS)
    return wanted


def prior_team_record(question, context):
    """Bind a clear reference to a previously verified task, never to its old values."""
    previous = context.get('previousIntent') or {}
    if (not _RECORD_ANAPHORA.search(question) or not isinstance(previous, dict)
            or previous.get('resultStatus') != 'success'
            or previous.get('workflowState') != 'team_task_exact_record'):
        return '', ''
    page = previous.get('page')
    identity = str(previous.get('recordIdentity') or '')
    identities = task_references(identity)
    if page not in APPLICATION_TASK_PAGES or len(identities) != 1 or identities[0] != identity.upper():
        return '', ''
    return identities[0], page


def task_record_facts(record, row, requested, *, arabic):
    fields = {'رقم المهمة' if arabic else 'Task No.': record}
    missing = []
    guidance = []
    for name in requested:
        if name in RECORD_FIELDS:
            keys, label_en, label_ar = RECORD_FIELDS[name]
            value = task_group_label(row, keys)
            if value:
                fields[label_ar if arabic else label_en] = value
            else:
                missing.append(name)
                fields[label_ar if arabic else label_en] = 'غير معروض' if arabic else 'Not shown'
        elif name == 'submitter':
            missing.append(name)
            guidance.append('لا تعرض قائمة مهام الفريق هوية مؤكدة لمن قدم هذا السجل.' if arabic else
                            'The Team Tasks list does not show a verified submitter for this record.')
        elif name == 'next_step':
            missing.append(name)
            guidance.append('لا تعرض قائمة مهام الفريق الخطوة التالية لهذا السجل. افتح المهمة في البوابة وراجع الإجراء الموثق المتاح للمسؤول المخول.' if arabic else
                            'Next step: open this exact task in Team Management → Tasks and check the recorded action with the assigned handler. The Team Tasks list does not show a verified next workflow step for this record.')
    return (json.dumps(fields, ensure_ascii=False), *guidance), tuple(missing)


_NAMED_QUEUE = re.compile(
    r"\b(?:in|from|for|of|assigned to|belonging to)\s+(?:the\s+)?"
    r"(?P<name>[A-Za-z][A-Za-z0-9 &'’.-]{0,55}?)\s+team"
    r"(?=[’']s\s+queue\b|\s+queue\b|\s*(?:[.!?,]|$))", re.I)


def named_organizational_queue(question):
    """Recognize a positive request for a distinct named team's records."""
    if not re.search(r'\b(?:show|list|display|find|which|how many|count|give|return|summarize)\b', question, re.I):
        return ''
    match = _NAMED_QUEUE.search(question)
    if not match:
        return ''
    name = ' '.join(match['name'].split())
    if label_words(name) in {'my', 'our', 'this', 'current', 'the current', 'same', 'the same', 'own', 'your', 'the'}:
        return ''
    module_labels = {label_words(page.split('/')[1]) for page in TEAM_PAGES}
    return '' if label_words(name) in module_labels else name


def has_declared_named_queue(name, permitted_paths):
    """A dedicated team route must be explicitly present in the authorization menu."""
    label = label_words(name)
    queue_labels = {'team management', 'team tasks', 'team queue', 'teams'}
    for path in permitted_paths:
        parts = {label_words(part) for part in urlsplit(path).path.strip('/').split('/')}
        if label in parts and queue_labels.intersection(parts):
            return True
    return False


_TASK_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)


def team_task_detail_target(page, row):
    """Translate one native application-row descriptor using the portal's route contract."""
    if page not in APPLICATION_TASK_PAGES or row.get('sourceType') != 'application':
        return '', ''
    value = row.get('detailTarget')
    if not isinstance(value, str) or len(value) > 600:
        return '', ''
    try:
        target = urlsplit(value)
        query = parse_qs(target.query, max_num_fields=16)
    except ValueError:
        return '', ''
    source_id = row.get('sourceId')
    if (target.scheme or target.netloc or target.fragment or not re.fullmatch(r'applications/[1-9]\d*', target.path)
            or query.get('sourcePage') != ['teamManagement']
            or not isinstance(source_id, str) or not _TASK_UUID.fullmatch(source_id)
            or query.get('taskId') != [source_id]):
        return '', ''
    # These are the portal's view parameters. No mutation capability is carried into a link.
    params = {'taskId': source_id, 'sourcePage': 'teamManagement', 'breadcrumbMode': 'teamManagementTask',
              'teamManagementScope': page.split('/')[1], 'pageTitleKey': 'menu.taskDetails',
              'canReassign': 'false', 'teamTaskSourceType': 'application', 'teamTaskSourceId': source_id}
    return page + '/applicationsDetails?' + urlencode(params), '/api/Application/MyReviewDetail/' + source_id


async def read_task_detail_link(principal, portal_origin, page, row, reference, *, transport=None):
    """Verify the linked view under the same caller and compare its application number."""
    href, endpoint = team_task_detail_target(page, row)
    if not href or not principal.umc_token:
        return '', {}
    headers = {'Authorization': 'Bearer ' + principal.umc_token, 'X-Request-ID': principal.request_id}
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, transport=transport) as client:
        response = await client.get(portal_origin.rstrip('/') + endpoint, headers=headers)
    receipt = {'endpoint': endpoint, 'http': response.status_code, 'detailIdentityVerified': False}
    if response.status_code != 200 or len(response.content) > 2 * 1024 * 1024:
        return '', receipt
    envelope = response.json()
    data = envelope.get('data') if isinstance(envelope, dict) and envelope.get('isSuccess') is True else None
    detail = data.get('detail') if isinstance(data, dict) else None
    identity = detail.get('applicationNumber') if isinstance(detail, dict) else None
    if isinstance(identity, str) and identity.casefold() == reference.casefold():
        return href, {**receipt, 'detailIdentityVerified': True}
    return '', receipt


FIELD_NAMES = {
    'task id': 'Task No.', 'task number': 'Task No.', 'task no': 'Task No.',
    'task ids': 'Task No.', 'task numbers': 'Task No.',
    'id': 'Task No.', 'title': 'Title', 'task title': 'Title', 'task name': 'Title',
    'status': 'Status', 'statuses': 'Status', 'current status': 'Status', 'task status': 'Status',
}
TASK_VIEWS = frozenset({'', 'tasks', 'task list', 'team tasks', 'team task list',
                       'team management tasks', 'team management task list'})


def label_words(value):
    separated = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', value)
    return re.sub(r'[\W_]+', ' ', separated.casefold()).strip()


def is_task_view(view, source):
    # The intent model can copy the page/tab label into its view slot.
    # An explicit workflow or filtered view still requires a separate read.
    label = label_words(view)
    module = source.split('/')[1].replace('-', ' ')
    return label in TASK_VIEWS or label in {
        f'{module} team management tasks', f'{module} team management task list',
    }


def field_names(attributes):
    names = [label_words(value) for value in attributes]
    if any(name not in FIELD_NAMES for name in names):
        return ()
    return tuple(dict.fromkeys(FIELD_NAMES[name] for name in names)) or ('Task No.', 'Status')


def requests_task_list(task, source):
    return bool(
        source in TEAM_PAGES and task is not None
        and task.requestKind == 'business_read' and task.readOnly and task.needsLiveData
        and task.outputShape == 'list' and type(task.outputLimit) is int and 0 < task.outputLimit <= 20
        and re.fullmatch(r'(?:team )?(?:tasks?|work items?)', task.businessObject.strip(), re.I)
        and is_task_view(task.view, source)
        and not (task.recordIdentity or task.groupBy or task.requestedMeasures
                 or task.requestedOrdering or task.rowConditions or task.subjectBindings or task.filters
                 or task.timeField or task.timeRange.casefold() not in {'', 'current', 'now', 'unspecified'}
                 or task.deadlineState != 'unspecified' or task.rowSelection not in {'all', 'unspecified'})
        and bool(field_names(task.requestedAttributes))
    )


def task_page_rows(observation, source, limit, attributes, language):
    """Return first-page rows, or an empty tuple only when the native total is zero."""
    if any(
        isinstance(tab, dict) and tab.get('selected') is True
        and re.fullmatch(r'(?:team members|أعضاء الفريق|团队成员)(?:\s+\d+)?',
                         str(tab.get('name') or '').strip(), re.I)
        for tab in observation.get('tabControls') or ()
    ):
        return None
    module = source.split('/')[1]
    operation = f'POST /api/{module}/team-management/tasks/query'
    discovery = observation.get('apiDiscovery') or {}
    candidate = next((item for item in discovery.get('candidates') or ()
                      if isinstance(item, dict) and item.get('operationKey') == operation
                      and item.get('status') == 200 and item.get('policyState') == 'allowed'), None)
    if candidate is None:
        return None
    envelope = candidate.get('responseEvidence')
    if not isinstance(envelope, dict) or envelope.get('isSuccess') is False:
        return None
    data = envelope.get('data')
    page = data.get('page') if isinstance(data, dict) else None
    if not isinstance(page, dict) or page.get('pageIndex', 1) != 1:
        return None
    items, total = page.get('items'), page.get('total')
    if not isinstance(items, list) or type(total) is not int or total < 0:
        return None
    count = min(total, limit)
    if not count:
        return () if not items and candidate.get('responseEvidenceTruncated') is not True else None
    if len(items) < count or len(items) > total:
        return None
    label_absent = {'en': 'Not shown', 'ar': 'غير معروض', 'zh': '未显示'}.get(language, 'Not shown')
    names = field_names(attributes)
    rows = []
    for item in items[:count]:
        if not isinstance(item, dict) or not isinstance(item.get('taskNo'), str):
            return None
        number = item['taskNo'].strip()
        if not number or number in {'-', '—'}:
            return None
        values = {
            'Task No.': number,
            'Title': item.get('taskTitle') or item.get('taskName') or item.get('title'),
            'Status': item.get('statusDisplayOnly') or item.get('status') or item.get('statusDisplay'),
        }
        rows.append(json.dumps({
            name: str(values[name]).strip() if isinstance(values[name], str)
                  and values[name].strip() not in {'', '-', '—'} else label_absent
            for name in names
        }, ensure_ascii=False))
    return tuple(rows)


async def read_team_task_overview(principal, portal_origin, page, *, view, transport=None):
    """Read exactly one counter from the authenticated Team Management summary."""
    if page not in APPLICATION_TASK_PAGES or not principal.umc_token:
        raise PermissionError('team_task_api_identity_unavailable')
    field = SUMMARY_COUNT_FIELDS.get(view)
    if field is None:
        raise ValueError('team_task_overview_invalid_view')
    path = '/api' + page + '/summary'
    headers = {'Authorization': 'Bearer ' + principal.umc_token, 'X-Request-ID': principal.request_id}
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        response = await client.get(portal_origin.rstrip('/') + path, headers=headers)
        if response.status_code in {401, 403}:
            raise PermissionError('team_task_api_access_denied')
        response.raise_for_status()
        if len(response.content) > 2 * 1024 * 1024:
            raise ValueError('team_task_overview_response_budget_exceeded')
        envelope = response.json()
    data = envelope.get('data') if isinstance(envelope, dict) and envelope.get('isSuccess') is True else None
    total = data.get(field) if isinstance(data, dict) else None
    if type(total) is not int or total < 0:
        raise ValueError('team_task_overview_count_unverified')
    return total, {'endpoint': path, 'http': 200, 'view': view, 'total': total,
                   'complete': True, 'countField': field}


def task_group_label(row, fields):
    for field in fields:
        value = row.get(field)
        if isinstance(value, str):
            label = ' '.join(value.split())
            if label and len(label) <= 120 and label not in {'-', '—'} and not label.isdecimal():
                return label
    return ''


async def read_group_counts(batches, dimensions):
    seen = set()
    groups = {dimension: Counter() for dimension in dimensions}
    unknown = Counter()
    async for batch in batches:
        for row in batch:
            identity = row.get('taskNo')
            if not isinstance(identity, str) or not identity.strip() or identity in seen:
                raise ValueError('team_task_group_identity_unverified')
            seen.add(identity)
            for dimension in dimensions:
                label = task_group_label(row, GROUP_FIELDS[dimension])
                if label:
                    groups[dimension][label] += 1
                else:
                    unknown[dimension] += 1
    return len(seen), dict(groups), {dimension: unknown[dimension] for dimension in dimensions}


def group_count_facts(groups, unknown, dimensions, *, total, arabic=False):
    facts = []
    for dimension in dimensions:
        label = {'status': 'الحالة', 'priority': 'الأولوية'}[dimension] if arabic else dimension
        counts = dict(sorted(groups[dimension].items(), key=lambda pair: (-pair[1], pair[0])))
        if not counts:
            if not total:
                facts.append(f'لا توجد مهام في هذا العرض لتجميعها حسب {label}.' if arabic else
                             f'No tasks in this view to break down by {label}.')
            else:
                facts.append(f'لا يمكن التحقق من توزيع {label}؛ لا تتضمن نتائج هذا العرض قيماً قابلة للاستخدام.' if arabic else
                             f'{label.capitalize()} breakdown unavailable: this view returned no usable {label} values.')
            continue
        display_limit = 20
        rows = list(counts.items())
        heading = f'حسب {label}:' if arabic else f'By {label}:'
        facts.append(heading + '\n' + '\n'.join(f'{key}: {value:,}' for key, value in rows[:display_limit]))
        if len(rows) > display_limit:
            other = sum(count for _, count in rows[display_limit:])
            facts.append(f'الفئات الأخرى: {other:,}.' if arabic else f'Other {label} groups: {other:,} items.')
        if unknown[dimension]:
            amount = f'{unknown[dimension]:,}'
            facts.append(f'{amount} مهمة دون قيمة قابلة للاستخدام في {label}.' if arabic else
                         f'Unclassified ({label} value unavailable): {amount}.')
    return tuple(facts)


async def read_application_tasks(principal, portal_origin, page, *, query=None, view='todo',
                                 list_limit=None, group_by=(), transport=None):
    """Read the portal's authenticated application-task view; bind exact numbers locally."""
    if page not in APPLICATION_TASK_PAGES or not principal.umc_token:
        raise PermissionError('team_task_api_identity_unavailable')
    path = '/api' + page + '/tasks/query'
    size = 20 if query else list_limit or 500
    body = {'view': view, 'category': 'applications', 'applicationTaskOnly': True,
            'sortBy': 'sla', 'sortDirection': 1, 'pageSize': size}
    if query:
        body['keyword'] = query
    headers = {'Authorization': 'Bearer ' + principal.umc_token, 'X-Request-ID': principal.request_id}
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        async def fetch(index):
            response = await client.post(portal_origin.rstrip('/') + path, headers=headers,
                                         json={**body, 'pageIndex': index})
            if response.status_code in {401, 403}:
                raise PermissionError('team_task_api_access_denied')
            response.raise_for_status()
            if len(response.content) > 8 * 1024 * 1024:
                raise ValueError('team_task_api_response_budget_exceeded')
            envelope = response.json()
            data = envelope.get('data') if isinstance(envelope, dict) else None
            native = data.get('page') if isinstance(data, dict) else None
            if (not isinstance(native, dict) or envelope.get('isSuccess') is False
                    or native.get('pageIndex') != index or native.get('pageSize') != size
                    or type(native.get('total')) is not int or native['total'] < 0
                    or not isinstance(native.get('items'), list)
                    or not all(isinstance(row, dict) for row in native['items'])):
                raise ValueError('team_task_api_unexpected_page')
            total, rows = native['total'], native['items']
            if len(rows) != min(size, max(0, total - (index - 1) * size)):
                raise ValueError('team_task_api_incomplete_page')
            return total, rows

        total, rows = await fetch(1)
        if query:
            exact = [row for row in rows if str(row.get('taskNo') or '').casefold() == query.casefold()]
            return exact, {'endpoint': path, 'http': 200, 'view': view, 'total': total,
                           'rowCount': len(rows), 'complete': total <= size, 'exactMatches': len(exact)}

        if list_limit is not None:
            return rows, {'endpoint': path, 'http': 200, 'view': view, 'total': total,
                          'rowCount': len(rows), 'complete': total == len(rows)}

        from .ticket_read_api import gather_reads

        pages = (total + size - 1) // size
        # Do not present a partial scan as the entire queue. Keep only the
        # identifiers, SLA flags and sorted overdue display values in memory.
        scanned_pages = min(pages, PAGE_SCAN_LIMIT)

        async def batches():
            yield rows
            for start in range(2, scanned_pages + 1, 4):
                results = await gather_reads(*(fetch(index) for index in range(start, min(start + 4, scanned_pages + 1))))
                for reported_total, batch in results:
                    if total != reported_total:
                        raise ValueError('team_task_api_population_changed')
                    yield batch

        if group_by:
            if not all(dimension in GROUP_FIELDS for dimension in group_by):
                raise ValueError('team_task_group_dimension_unsupported')
            if pages > PAGE_SCAN_LIMIT:
                return {}, {'endpoint': path, 'http': 200, 'view': view, 'total': total,
                            'rowCount': len(rows), 'complete': False, 'groupBy': list(group_by)}
            size_read, groups, unknown = await read_group_counts(batches(), group_by)
            return groups, {'endpoint': path, 'http': 200, 'view': view, 'total': total,
                            'rowCount': size_read, 'complete': size_read == total,
                            'groupBy': list(group_by), 'unknownByGroup': unknown}

        seen, top = set(), []
        overdue = unknown = 0

        def collect(batch):
            nonlocal overdue, unknown
            for row in batch:
                number = row.get('taskNo')
                if not isinstance(number, str) or not number.strip() or number in seen:
                    raise ValueError('team_task_api_sla_identity_unverified')
                seen.add(number)
                sla = row.get('sla') if isinstance(row.get('sla'), dict) else {}
                label = str(sla.get('displayText') or '').strip()
                flag = sla.get('isOverdue')
                if type(flag) is not bool or label in {'', '-', '—'}:
                    unknown += 1
                    continue
                if flag:
                    overdue += 1
                    # Earlier due dates correspond to longer overdue work.
                    # The display label is always preserved verbatim.
                    try:
                        due = datetime.fromisoformat(str(sla.get('dueOn') or '')).replace(tzinfo=None)
                    except ValueError:
                        raise ValueError('team_task_api_sla_due_date_unverified') from None
                    top.append((due, number, label))
            top.sort()
            del top[300:]

        async for batch in batches():
            collect(batch)
        return [(number, label) for _, number, label in top], {
            'endpoint': path, 'http': 200, 'view': view, 'total': total, 'rowCount': len(seen),
            'complete': len(seen) == total, 'overdue': overdue, 'unknownSla': unknown,
        }
