"""Authenticated enquiry detail reads, bound through the caller's task queues.

No browser, user-supplied URL, role override or mutation endpoint. Record numbers
are matched locally to server-returned source IDs before either detail GET.
"""
import asyncio
import hashlib
import json
import re
import httpx
from .turn_http_timing import http_stage

async def gather_reads(*operations):
    """No sibling HTTP read survives a failed or cancelled parent stage."""
    tasks=[asyncio.create_task(operation)for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


def queue_signature(rows):
    # Remaining minutes change while a read is in flight. Use source identity,
    # ownership, status and update version, not a wall-clock countdown.
    fields=('sourceType','sourceId','taskNo','assignedToUserId','assignedTo',
            'statusCode','status','lastUpdatedOn','applyFor','assignedUsers')
    projected=[{k:r.get(k)for k in fields}for r in rows]
    projected.sort(key=lambda r:(str(r['sourceType']),str(r['sourceId'])))
    return hashlib.sha256(json.dumps(projected,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def bind_enquiry(rows, number):
    matches={}
    for row in rows:
        if str(row.get('taskNo')or'').casefold()!=number.casefold():continue
        if row.get('sourceType')!='enquiry':
            raise ValueError('ticket_source_type_conflict')
        source=str(row.get('sourceId')or'')
        if not re.fullmatch(r'[1-9]\d*',source):
            raise ValueError('ticket_source_id_invalid')
        matches[source]=row
    if len(matches)>1:raise ValueError('ticket_identity_ambiguous')
    return next(iter(matches),None)


def unwrap(body):
    if (not isinstance(body,dict)or body.get('isSuccess')is False
            or body.get('success')is False or 'data'not in body):
        raise ValueError('ticket_response_envelope_invalid')
    return body['data']


BASE_PATH = "/api/Enquiry/Management"
TICKET_NUMBER = re.compile(r"HC-[0-9]{2}-(?:[0-9]{2}|[0-9]{4})-[0-9]+", re.I)
PAGE_SIZE = 100
MAX_PAGES = 50


async def ticket_get(client, principal, origin, suffix, *, stage, params=None):
    if not principal.umc_token:
        raise PermissionError("ticket_identity_unavailable")
    with http_stage(stage):
        r = await client.get(origin.rstrip("/") + BASE_PATH + suffix, params=params, headers={
            "Authorization": "Bearer " + principal.umc_token, "X-Request-ID": principal.request_id,
        })
    if r.status_code in {401, 403}:
        raise PermissionError("ticket_source_denied")
    r.raise_for_status()
    if len(r.content) > 4 * 1024 * 1024:
        raise ValueError("ticket_response_budget_exceeded")
    return unwrap(r.json())


async def ticket_account(client, principal, origin):
    account = await ticket_get(client, principal, origin, "/UserInfo", stage="tickets.scope")
    if not isinstance(account, dict) or type(account.get("isLeader")) is not bool:
        raise ValueError("ticket_queue_scope_unverified")
    return account


def _queue_source(account):
    return "/TeamTask/List" if account["isLeader"] else "/List"


async def ticket_list_source(client, principal, origin):
    return _queue_source(await ticket_account(client, principal, origin))


async def read_ticket_list(client, principal, origin, source, *, completed=False, search=None, page_size=PAGE_SIZE):
    rows = {}
    total = None
    for index in range(1, MAX_PAGES + 1):
        params = {
            "PageIndex": index, "PageSize": page_size, "SortBy": "id", "SortDirection": 1,
            "IsEnquiryComplete": "true" if completed else "false",
        }
        if search:
            params["SearchKey"] = search
        page = await ticket_get(client, principal, origin, source, params=params,
                                stage=f"tickets.{'completed' if completed else 'todo'}.page{index}")
        if not isinstance(page, dict):
            raise ValueError("ticket_queue_page_invalid")
        count, items = page.get("total"), page.get("items")
        if (
            type(count) is not int or not 0 <= count <= MAX_PAGES * page_size or not isinstance(items, list)
            or total is not None and count != total or page.get("pageIndex") != index
            or len(items) != min(page_size, max(0, count - len(rows)))
        ):
            raise ValueError("ticket_queue_pagination_unverified")
        total = count
        for item in items:
            number = item.get("enquiryNumber") if isinstance(item, dict) else None
            if not isinstance(number, str) or not number.strip() or number.casefold() in rows:
                raise ValueError("ticket_queue_duplicate_or_invalid_record")
            rows[number.casefold()] = item
        if len(rows) == total:
            return rows
    raise ValueError("ticket_queue_page_budget")


async def read_ticket_exact(principal, origin, number, *, with_timeline=False, transport=None):
    if not TICKET_NUMBER.fullmatch(number):
        raise ValueError("ticket_reference_invalid")
    async with httpx.AsyncClient(timeout=22, follow_redirects=False, transport=transport) as client:
        account = await ticket_account(client, principal, origin)
        source = _queue_source(account)
        views = []
        matched = None
        for complete in (False, True):
            batch = await read_ticket_list(client, principal, origin, source, completed=complete,
                                           search=number, page_size=20)
            views.append("completed" if complete else "todo")
            matched = batch.get(number.casefold())
            if matched:
                break
        receipt = {"endpoint": "GET " + BASE_PATH + source, "views": views, "matched": int(matched is not None)}
        if not matched:
            return None, [], receipt
        source_id = str(matched.get("id") or "")
        if not re.fullmatch(r"[1-9][0-9]{0,19}", source_id):
            raise ValueError("ticket_source_id_invalid")
        detail = f"/{source_id}/EnquiryInfo"
        info = await ticket_get(client, principal, origin, detail, stage="tickets.exact_detail")
        if not isinstance(info, dict) or str(info.get("enquiryNumber") or "").casefold() != number.casefold():
            raise ValueError("ticket_detail_binding_invalid")
        timeline = []
        if with_timeline:
            timeline = await ticket_get(client, principal, origin, f"/{source_id}/Timeline", stage="tickets.exact_timeline")
            if not isinstance(timeline, list) or not all(isinstance(row, dict) for row in timeline):
                raise ValueError("ticket_timeline_invalid")
        receipt["detail"] = "GET " + BASE_PATH + "/{id}/EnquiryInfo"
        receipt["correspondenceVisible"] = account.get("isCustomerHappness") is True
        if with_timeline:
            receipt["timeline"] = "GET " + BASE_PATH + "/{id}/Timeline"
        # Deadline and assignee may be exposed by the exact queue row only.
        visible = {key: val for key, val in matched.items()
                   if key in {"slaEndTime", "currentHander", "agnetname"} and val not in (None, "")}
        return {**visible, **{key: val for key, val in info.items() if val not in (None, "")}}, timeline, receipt


async def pending_ticket_sla_queue(principal, origin, *, transport=None):
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        source = await ticket_list_source(client, principal, origin)
        rows = await read_ticket_list(client, principal, origin, source)
    return list(rows.values()), "GET " + BASE_PATH + source


async def read_ticket(principal, origin, number, *, lookup, transport=None):
    if not principal.umc_token:raise PermissionError('ticket_identity_unavailable')
    counts={};populations=[]
    # Two genuinely executed scans, never a hard-coded stablePasses claim.
    for pass_number in (1,2):
        async def view(name):
            with http_stage(f'ticket_api.lookup.{name}.pass{pass_number}'):
                total,rows=await lookup(principal,origin,'customer-happiness',name,max_rows=2000)
            if total!=len(rows):raise ValueError('ticket_lookup_incomplete')
            return name,total,rows
        result=await gather_reads(view('todo'),view('completed'))
        rows=[row for _,_,batch in result for row in batch]
        counts={name:total for name,total,_ in result}
        populations.append((counts,queue_signature(rows),rows))
    if populations[0][:2]!=populations[1][:2]:
        raise ValueError('ticket_lookup_changed')
    source=bind_enquiry(populations[-1][2],number)
    audit={'source':'authenticated_team_task_queues','counts':counts,
           'stablePasses':2,'fingerprint':populations[-1][1],'matched':bool(source)}
    if source is None:return None,None,audit
    headers={'Authorization':'Bearer '+principal.umc_token,'X-Request-ID':principal.request_id}
    async with httpx.AsyncClient(timeout=15,follow_redirects=False,transport=transport)as client:
        async def get(resource):
            path=f'/api/Enquiry/Management/{source}/{resource}'
            with http_stage('ticket_api.'+resource.casefold()):
                response=await client.get(origin.rstrip('/')+path,headers=headers)
            if response.status_code in {401,403}:raise PermissionError('ticket_detail_not_authorized')
            if 300<=response.status_code<400:raise ValueError('ticket_redirect_forbidden')
            response.raise_for_status()
            if len(response.content)>2*1024*1024:raise ValueError('ticket_response_budget_exceeded')
            return unwrap(response.json())
        info,timeline=await gather_reads(get('EnquiryInfo'),get('Timeline'))
    if (not isinstance(info,dict)or str(info.get('enquiryNumber')or'').casefold()!=number.casefold()
            or not isinstance(timeline,list)or any(not isinstance(x,dict)for x in timeline)):
        raise ValueError('ticket_detail_binding_invalid')
    audit['sourceId']=source
    return info,timeline,audit


async def read_application_complaints(principal, origin, reference, *, views=(False, True), transport=None):
    """Read authorized To Do and Completed results, then bind the exact parent."""
    if not re.fullmatch(r"(?:ML|MC|FM)-[A-Z0-9]+(?:-[A-Z0-9]+)+(?:_\d+)?", reference, re.I):
        raise ValueError("ticket_application_reference_invalid")
    async with httpx.AsyncClient(timeout=22, follow_redirects=False, transport=transport) as client:
        source = await ticket_list_source(client, principal, origin)
        batches = await gather_reads(*(read_ticket_list(client, principal, origin, source,
            completed=completed, search=reference, page_size=20) for completed in views))
    matches, receipts = {}, []
    for completed, rows in zip(views, batches):
        exact = []
        for row in rows.values():
            if (str(row.get("applicationNo") or "").casefold() != reference.casefold()
                    or row.get("enquiryTypeId") != 2):
                continue
            number = row["enquiryNumber"]
            state = row.get("enquiryStatusObj")
            if not TICKET_NUMBER.fullmatch(number) or not isinstance(state, dict):
                raise ValueError("linked_complaint_identity_or_state_unverified")
            if number in matches and matches[number] != state:
                raise ValueError("linked_complaint_conflicting_states")
            matches[number] = state
            exact.append(number)
        receipts.append({"endpoint": "GET " + BASE_PATH + source, "http": 200,
                         "view": "completed" if completed else "todo",
                         "rowCount": len(rows), "exactMatches": len(exact), "complete": True})
    return tuple(matches.items()), receipts
