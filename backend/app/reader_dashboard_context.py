"""Carry applied Dashboard hints as constraints, never as observed facts."""
from datetime import date
import re
from urllib.parse import urlsplit


def dashboard_scope_changed(previous, current):
    if not isinstance(current, dict) or current.get('route') != '/dashboard':
        return False
    names = {'timeFilter', 'department', 'roleVariant'}

    def selected(page):
        return {item['name']: item.get('value') for item in (page.get('filters') or [])
                if isinstance(item, dict) and item.get('name') in names}

    return (not isinstance(previous, dict) or previous.get('route') != '/dashboard'
            or selected(previous) != selected(current))


def dashboard_read_context(page, current_page, user_id):
    if (urlsplit(page).path != '/dashboard' or not current_page
            or current_page.get('route') != '/dashboard'
            or not current_page.get('routeAuthorized')):
        return None
    filters = current_page.get('filters') or []
    if not filters:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        from .generic_reader import PipelineError
        raise PipelineError('dashboard_identity_unverified', 'permission')
    # Preserve the exact hint. Strict gateway validation rejects unknown,
    # duplicate, draft/custom and mismatched values instead of dropping them.
    return {'route': current_page['route'], 'view': current_page.get('view', ''),
            'filters': filters, 'userId': user_id,
            'browserTimezone': current_page.get('browserTimezone', 'UTC')}


def verify_dashboard_context(expected, observation, user_id):
    if expected is None:
        return
    from .generic_reader import PipelineError
    from .reader_collection import projection_hash
    receipt = observation.get('dashboardContextReceipt') or {}
    timezone_receipt = receipt.get('browserTimezone') or {}
    if (receipt.get('verified') is not True or receipt.get('route') != expected['route']
            or receipt.get('view') != expected['view']
            or receipt.get('principalHash') != projection_hash(user_id)
            or receipt.get('requestedFiltersHash') != projection_hash(expected['filters'])
            or receipt.get('sameOrigin') is not True
            or timezone_receipt.get('requested') != expected['browserTimezone']
            or not timezone_receipt.get('observed')
            or timezone_receipt.get('observed') != timezone_receipt.get('resolvedRequested')):
        raise PipelineError('dashboard_page_context_unverified', 'planning')


_DASHBOARD_CARD_LABELS = {
    'serviceApplicationCard': ('Service applications', 'طلبات الخدمات'),
    'profileVerificationCard': ('Profile verifications', 'عمليات التحقق من الملفات الشخصية'),
    'enquiryCard': ('Enquiries', 'الاستفسارات'),
    'refundCard': ('Refunds', 'المبالغ المستردة'),
    'appealCard': ('Appeals', 'التظلمات'),
}


def dashboard_overview_facts(receipt, language):
    """Format the verified portal's live date bounds and aggregate card counts."""
    overview = receipt.get('overview')
    if receipt.get('verified') is not True or not isinstance(overview, dict):
        return (), None
    source = overview.get('sourcePath')
    counts = overview.get('cardCounts')
    start, end = overview.get('startDate'), overview.get('endDate')
    if (not isinstance(source, str) or not re.fullmatch(r'/api/(?:[A-Za-z0-9_-]+/)*dashboard/overview', source)
            or overview.get('httpStatus') != 200 or not isinstance(counts, dict)
            or not all(isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) for value in (start, end))):
        return (), None
    try:
        if date.fromisoformat(end) < date.fromisoformat(start):
            return (), None
    except ValueError:
        return (), None
    ar = language == 'ar'
    cards = tuple(f'{label[ar]}: {counts[key]}' for key, label in _DASHBOARD_CARD_LABELS.items()
                  if type(counts.get(key)) is int and counts[key] >= 0)
    if not cards:
        return (), None
    label = receipt.get('periodLabel')
    period = f'{label} ({start} to {end})' if isinstance(label, str) and re.fullmatch(r'[A-Za-z0-9 ()-]{1,80}', label) else f'{start} to {end}'
    heading = f'نطاق تاريخ لوحة المعلومات: من {start} إلى {end}.' if ar else f'Dashboard date range: {period}.'
    return (heading, *cards), {'endpoint': f'GET {source}', 'http': 200, 'startDate': start, 'endDate': end}
