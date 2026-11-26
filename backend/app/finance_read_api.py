"""Exact-reference Finance reads, bounded to the authenticated collection.

The source may ignore a keyword filter. Collect and verify every page, then
match references locally. Only payment fields survive the projection. No
applicant account/contact data, dynamic URL or write operation is accepted.
"""
import hashlib,json,re
from datetime import datetime
from decimal import Decimal, InvalidOperation
import httpx
from .ticket_read_api import unwrap,gather_reads
from .turn_http_timing import http_stage

PAGE_SIZE=100
MAX_ROWS=2000
FIELDS=('transactionNo','referenceNumber','amount','currency','statusObj','status',
        'transactionTypeObj','transactionType')

def candidate(task, identities):
    return bool(task and task.readOnly and task.needsLiveData
                and task.requestKind=='business_read' and not task.requestBoundaries
                and 1<=len(identities)<=5 and not task.filters and not task.rowConditions
                and not task.timeField and task.timeRange in {'','current'}
                and not task.requestedOrdering and task.outputLimit is None
                and not task.groupBy and not task.requestedMeasures)

def project(row):
    if not isinstance(row,dict):raise ValueError('finance_row_invalid')
    number=row.get('transactionNo');reference=row.get('referenceNumber')
    if (not isinstance(number,str)or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}',number)
            or not isinstance(reference,str)or len(reference)>120):
        raise ValueError('finance_identity_invalid')
    result={key:row[key]for key in FIELDS if key in row}
    for key in ('statusObj','transactionTypeObj'):
        if isinstance(result.get(key),dict):
            result[key]={k:v for k,v in result[key].items()if k in {'name','nameEn','nameAr','code'}and isinstance(v,(str,type(None)))}
    return result

async def read_exact(principal,origin,identities,*,include_lifecycle=False,transport=None):
    if not principal.umc_token:raise PermissionError('finance_identity_unavailable')
    if (not 1<=len(identities)<=5 or len(set(identities))!=len(identities)
            or any(not re.fullmatch(r'[A-Za-z]{2,3}-\d+(?:-\d+)+',x)for x in identities)):
        raise ValueError('finance_requested_reference_invalid')
    headers={'Authorization':'Bearer '+principal.umc_token,'X-Request-ID':principal.request_id}
    receipts=[]
    async with httpx.AsyncClient(timeout=12,follow_redirects=False,transport=transport)as client:
        async def get(path,params,stage):
            with http_stage(stage):response=await client.get(origin.rstrip('/')+path,params=params,headers=headers)
            if response.status_code in {401,403}:raise PermissionError('finance_read_denied')
            if 300<=response.status_code<400:raise ValueError('finance_redirect_forbidden')
            response.raise_for_status()
            if len(response.content)>2*1024*1024:raise ValueError('finance_response_budget')
            return unwrap(response.json())
        async def scan(pass_no):
            rows=[];total=None;index=1
            while total is None or len(rows)<total:
                page=await get('/api/admin/finance/transactions',{'pageIndex':index,'pageSize':PAGE_SIZE},f'finance_api.pass{pass_no}.page{index}')
                if not isinstance(page,dict):raise ValueError('finance_page_invalid')
                batch=page.get('items');count=page.get('totalCount')
                if (not isinstance(batch,list)or type(count)is not int or not 0<=count<=MAX_ROWS
                        or page.get('pageIndex')!=index or page.get('pageSize')!=PAGE_SIZE
                        or total is not None and total!=count
                        or len(batch)!=min(PAGE_SIZE,max(0,count-(index-1)*PAGE_SIZE))):
                    raise ValueError('finance_population_incomplete')
                total=count;rows.extend(project(row)for row in batch)
                receipts.append({'pass':pass_no,'pageIndex':index,'rows':len(batch),'total':total})
                index+=1
            numbers=[row['transactionNo']for row in rows]
            if len(numbers)!=len(set(numbers)):raise ValueError('finance_duplicate_transaction')
            return sorted(rows,key=lambda row:row['transactionNo'])
        first=await scan(1);second=await scan(2)
        if first!=second:raise ValueError('finance_population_changed')
        found={identity:tuple(row for row in second if row['referenceNumber'].casefold()==identity.casefold())for identity in identities}
        details={}
        if include_lifecycle:
            async def detail(identity,row):
                number=row['transactionNo'];value=await get('/api/admin/finance/transactions/'+number,None,'finance_api.transaction_detail')
                transaction=value.get('transaction')if isinstance(value,dict)else None
                linked=value.get('applicationItems')if isinstance(value,dict)else None
                if not isinstance(transaction,dict)or transaction.get('transactionNo')!=number or not isinstance(linked,list):
                    raise ValueError('finance_detail_binding_invalid')
                matches=[v for v in linked if isinstance(v,dict)and str(v.get('applicationNumber')or'').casefold()==identity.casefold()]
                if len(matches)==1:
                    details[number]={'directFinanceDetail':{'applicationItems':[{'applicationNumber':identity,'applicationStatusObj':matches[0].get('applicationStatusObj')}]}}
            # At most two dependent details are in flight; failures remain
            # explicit rather than silently inventing an application state.
            pending=[(identity,row)for identity,rows in found.items()for row in rows]
            for index in range(0,len(pending),2):
                await gather_reads(*(detail(identity,row)for identity,row in pending[index:index+2]))
    fingerprint=hashlib.sha256(json.dumps(second,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return found,details,{'stablePasses':2,'fingerprint':fingerprint,'total':len(second),'pages':receipts,'exactReferences':list(identities)}


FINANCE_NUMBER = re.compile(r"\b(?:RFD-\d{12,25}-\d+|\d{16,25})\b", re.I)
APPLICATION_REVIEW_PAGES = {
    1: "/licensing/team-management",
    2: "/content/team-management",
}


def _fee_money(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("finance_fee_amount_invalid")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("finance_fee_amount_invalid") from exc
    if not amount.is_finite() or abs(amount) >= Decimal("1e12"):
        raise ValueError("finance_fee_amount_invalid")
    return amount


async def read_application_fee_lines(principal, origin, application_number, *, can_read, transport=None):
    """Follow the portal's linked application route, then project its fee snapshot."""
    if not principal.umc_token:
        raise PermissionError("finance_missing_identity")
    headers = {"Authorization": "Bearer " + principal.umc_token, "X-Request-ID": principal.request_id}
    async with httpx.AsyncClient(timeout=6, follow_redirects=False, transport=transport) as client:
        async def get(path, stage, params=None):
            with http_stage(stage):
                response = await client.get(origin.rstrip("/") + path, headers=headers, params=params)
            if response.status_code in (401, 403, 404):
                return None
            response.raise_for_status()
            if len(response.content) > 2 * 1024 * 1024:
                raise ValueError("finance_response_budget")
            return unwrap(response.json())

        review = await get("/api/Enquiry/Management/Application/Task", "finance_api.review_route",
                           {"applicationNo": application_number})
        if not isinstance(review, dict) or review.get("applicationNumber") != application_number:
            return None
        page = APPLICATION_REVIEW_PAGES.get(review.get("departmentId"))
        application_id = review.get("applicationId")
        if not page or not can_read(page) or type(application_id) is not int or application_id <= 0 or not review.get("taskId"):
            return None
        snapshot = await get(f"/api/admin/application/{application_id}", "finance_api.application_fees")
        if not isinstance(snapshot, dict) or snapshot.get("applicationId") != application_id:
            return None

    raw_quote = json.loads(snapshot.get("feeQuoteRawResponseJson") or "null")
    quote = raw_quote.get("data") if isinstance(raw_quote, dict) else None
    if not isinstance(quote, dict):
        quote = {}
    rows = quote.get("breakdown") or json.loads(snapshot.get("feeBreakdownJson") or "null")
    currency = quote.get("currency") or snapshot.get("currencyCode")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50 or not re.fullmatch(r"[A-Z]{3}", str(currency)):
        return None
    lines = []
    for row in rows:
        if not isinstance(row, dict) or row.get("currency") not in (None, "", currency):
            return None
        name = row.get("chargeName") or row.get("chargeNameAr")
        if not isinstance(name, str) or not name.strip():
            return None
        lines.append((name, row.get("chargeNameAr"), _fee_money(row.get("amount"))))
    total = _fee_money(quote.get("totalAmount", snapshot.get("amount")))
    if sum(value for _, _, value in lines) != total:
        return None
    return lines, total, currency


async def read_transaction_number(principal, origin, number, *, include_currency=True, transport=None):
    """Read the same transaction detail endpoint as the authenticated Finance page."""
    if not FINANCE_NUMBER.fullmatch(number):
        raise ValueError("finance_transaction_number_invalid")
    if not principal.umc_token:
        raise PermissionError("finance_missing_identity")
    headers = {"Authorization": "Bearer " + principal.umc_token, "X-Request-ID": principal.request_id}
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        with http_stage("finance_api.exact_transaction"):
            response = await client.get(origin.rstrip("/") + "/api/admin/finance/transactions/" + number, headers=headers)
        if response.status_code in (401, 403):
            raise PermissionError("finance_read_denied")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if len(response.content) > 2 * 1024 * 1024:
            raise ValueError("finance_response_budget")
        detail = unwrap(response.json())
        row = (detail.get("transaction") or detail.get("paymentTransactionInfo")) if isinstance(detail, dict) else None
        if not isinstance(row, dict) or str(row.get("transactionNo") or "").casefold() != number.casefold():
            raise ValueError("finance_transaction_binding")
        record = project({**row, "referenceNumber": str(row.get("referenceNumber") or "")})
        receipts = [{"endpoint": "GET /api/admin/finance/transactions/{transactionNo}", "http": 200}]
        currency = record.get("currency") or row.get("currencyCode") or detail.get("currency")
        if include_currency and not currency:
            # The detail DTO can omit currency. Match the same transaction in
            # the caller-authorized list on the connection that read the detail.
            path = "/api/admin/finance/transactions"
            try:
                with http_stage("finance_api.transaction_currency"):
                    response = await client.get(origin.rstrip("/") + path, headers=headers,
                        params={"KeyWord": number, "PageIndex": 1, "PageSize": 20},
                        timeout=httpx.Timeout(12.0, read=27.0))
                if response.status_code == 200 and len(response.content) <= 2 * 1024 * 1024:
                    data = unwrap(response.json())
                    items = data.get("items") if isinstance(data, dict) else None
                    matched = [v for v in (items or []) if isinstance(v, dict)
                               and str(v.get("transactionNo") or "").casefold() == number.casefold()]
                    if len(matched) == 1:
                        currency = matched[0].get("currency")
                    receipts.append({"endpoint": "GET " + path, "http": 200, "exactMatches": len(matched)})
            except (httpx.HTTPError, ValueError, TypeError):
                pass
        if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
            record["currency"] = currency
        else:
            record.pop("currency", None)
        record["readReceipts"] = receipts
    record["paymentDescription"] = str(row.get("description") or "").strip()[:180]
    for field in ("createdOn", "completedAt"):
        value = row.get(field)
        if isinstance(value, str) and len(value) <= 40:
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            record[field] = value
    linked = detail.get("applicationItems") or detail.get("applicationDatas") or []
    if not isinstance(linked, list):
        raise ValueError("finance_linked_application_shape")
    record["applicationNumbers"] = tuple(dict.fromkeys(
        item["applicationNumber"] for item in linked
        if isinstance(item, dict) and re.fullmatch(r"[A-Z]{2}-\d+(?:-\d+)+", str(item.get("applicationNumber") or ""))
    ))
    states = {}
    for reference in record["applicationNumbers"]:
        items = [item for item in linked if isinstance(item, dict) and item.get("applicationNumber") == reference]
        if len(items) == 1 and isinstance(items[0].get("applicationStatusObj"), dict):
            states[reference] = {
                key: text.strip() for key, text in items[0]["applicationStatusObj"].items()
                if key in {"name", "nameEn", "nameAr"} and isinstance(text, str) and 0 < len(text.strip()) <= 100
            }
    record["applicationStatuses"] = states
    return record


async def read_refund_overview(principal, origin, *, transport=None):
    """Read the Finance Refunds view, with no alternate-module fallback."""
    if not principal.umc_token:
        raise PermissionError("finance_refund_identity_unavailable")
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, transport=transport) as client:
        with http_stage("finance_api.refund_list"):
            response = await client.get(origin.rstrip("/") + "/api/admin/payments/refunds",
                params={"pageIndex": 1, "pageSize": 20},
                headers={"Authorization": "Bearer " + principal.umc_token, "X-Request-ID": principal.request_id})
    if response.status_code in {401, 403}:
        raise PermissionError("finance_refund_read_denied")
    response.raise_for_status()
    if len(response.content) > 2 * 1024 * 1024:
        raise ValueError("finance_refund_response_budget")
    data = unwrap(response.json())
    if not isinstance(data, dict):
        raise ValueError("finance_refund_page_invalid")
    count, rows = data.get("totalCount", data.get("total")), data.get("items")
    if (type(count) is not int or count < 0 or not isinstance(rows, list)
            or len(rows) > count or count and not rows or any(not isinstance(row, dict) for row in rows)):
        raise ValueError("finance_refund_page_unverified")
    return count, tuple({key: row[key] for key in ("refundNo", "refundNumber", "applicationNo",
                 "transactionNo", "status", "statusObj", "amount", "currency") if key in row}
                        for row in rows)
