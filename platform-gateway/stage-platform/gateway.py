from datetime import date
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

stage_host = "stg-eservices-customer.nma.gov.ae"
identity_path = "/api/User/GetUserInfo"
stage_gateway = os.environ["STAGE_UMC_GATEWAY"]
PAYMENTS = "/api/payment-center/transactions"
PAYABLE_PREVIEW = "/api/payment-center/service-applications/pay-now/validate"
REFUND_ELIGIBILITY = "/api/Refund/CheckEligibility"
VIOLATIONS = "/api/Appeal/Violations"
VIOLATION_DETAIL = VIOLATIONS + "/ByNo/{violationNo}"
LICENSE_QUERY = "/api/licenses-permits/query"
LICENSE_ACTIONS = "/api/licenses-permits/action-needed"
LICENSE_VALIDATE = "/api/licenses-permits/actions/validate"
APP_DETAIL = "/api/MyRequest/ApplicationDetail/{applicationId}"
ENQUIRY_DETAIL = re.compile(r"/api/Enquiry/([1-9][0-9]{0,18})/EnquiryInfo")
ENQUIRY_NUMBER = re.compile(r"HC-[0-9]{2}-(?:[0-9]{2}|[0-9]{4})-[0-9]{1,18}")
APP_NUMBER = re.compile(r"[A-Z]{1,8}(?:-[0-9]{1,16}){2,5}(?:_[0-9]{1,8})?")
PAYMENT_NUMBER = r"(?:[0-9]{12,24}|[A-Z]{2,12}(?:-[A-Z]{2,12}){1,3}-[0-9]{1,20})"
PAYMENT_DETAIL = re.compile(re.escape(PAYMENTS) + "/(" + PAYMENT_NUMBER + ")")
INDIVIDUAL_DOCUMENT = "/profiles/individual-identity-expiry"
ESTABLISHMENT_REVIEWS = "/profiles/establishment-review"
VIOLATION_NUMBER = re.compile(r"VN-[0-9]{4}-[0-9]{1,24}")
routes = {
    ("POST", "/applications/page"): "/api/MyRequest/ApplicationPage",
    ("POST", "/licenses-permits/query"): "/api/licenses-permits/query",
    ("GET", "/licenses/statistics"): "/api/license/statistics",
    ("GET", "/licenses-permits/action-needed"): "/api/licenses-permits/action-needed",
}
READ_QUERIES = {
    '/api/Appeal/Violations': {'pageNumber','pageSize','sortField','sortDescending','keyword','StatusId'},
    '/api/Appeal/ViolationStatuses': set(),
    '/api/Refund/Applications': {'pageIndex','pageSize','sortBy','sortDirection','applicationNumber'},
    '/api/Refund/ApplicationModel/Status': set(),
    '/api/Enquiry/List': {'PageIndex','PageSize','SortBy','SortDirection','EnquiryNumber','EnquiryType'},
    '/api/Enquiry/Status/Count': set(),
    PAYMENTS: {'pageIndex', 'pageSize', 'sortBy', 'sortDirection', 'keyWord', 'statusId', 'transactionTypeId'},
    LICENSE_ACTIONS: set(),
}
PROFILE_HANDLERS = {'/profiles/summary': 'profile_summary', '/services/eligible': 'eligible_services',
                    '/services/media-licensing/eligible': 'media_licensing_eligible_services'}

ACCOUNT_PROFILES = "/profiles/inventory"
ESTABLISHMENT_DOCUMENTS = "/profiles/establishment-documents"
ESTABLISHMENT_SOURCE = "/api/User/GetUserEstablishmentByUserProfileID"
_DOCUMENT_DATES = {"trade_license": "licenseExpiryDate", "tenancy_contract": "tenancyContractEndDate"}


def _name(*parts):
    return " ".join(" ".join(str(p).split()) for p in parts if isinstance(p, str) and p.strip())[:256]


def profile_inventory(data):
    """Project the same account inventory used by the portal profile selector."""
    establishments = data.get("userEstablishments")
    if not isinstance(establishments, list):
        raise ValueError("invalid_account_profile_inventory")
    listing = {}
    for row in establishments:
        if not isinstance(row, dict) or not row.get("userProfileId"):
            raise ValueError("invalid_establishment_profile")
        listing[str(row["userProfileId"])] = {
            "kind": "establishment", "nameEn": _name(row.get("nameEn")), "nameAr": _name(row.get("nameAr")),
        }
    invitation = data.get("userInvitation")
    invitation = invitation if isinstance(invitation, dict) else {}
    individual_id = str(invitation.get("userProfileId") or "")
    if individual_id not in ("", "0") and individual_id not in listing:
        listing[individual_id] = {
            "kind": "individual",
            "nameEn": _name(data.get("firstName"), data.get("lastName")),
            "nameAr": _name(data.get("firstNameAr"), data.get("lastNameAr")),
        }
    return list(listing.values())


def _expiry_dates(data):
    projections = {}
    for label, key in _DOCUMENT_DATES.items():
        value = data.get(key)
        found = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:T[^\s]+)?", value.strip()) if isinstance(value, str) else None
        if found:
            try:
                expiry = date.fromisoformat(found.group(1))
            except ValueError:
                continue
            if expiry.year > 1:
                projections[label] = expiry.isoformat()
    return projections


def establishment_documents(identity, selected, token):
    owned = identity.get("userEstablishments")
    if not selected or selected == "0" or not isinstance(owned, list):
        return 403, {"detail": "Select an authorized establishment Profile"}
    matching = [row for row in owned if isinstance(row, dict) and str(row.get("userProfileId")) == selected]
    if len(matching) != 1:
        return 403, {"detail": "The selected establishment Profile is unavailable"}
    status, response = umc("GET", ESTABLISHMENT_SOURCE, token=token)
    if status != 200:
        return (status if status in (401, 403) else 502), {"detail": "Establishment document source unavailable"}
    record = response.get("data") if isinstance(response, dict) and response.get("isSuccess") is True else None
    if not isinstance(record, dict):
        raise ValueError("invalid_establishment_document_response")
    if record.get("userProfileId") is not None and str(record["userProfileId"]) != selected:
        return 403, {"detail": "The returned establishment does not match the selected Profile"}
    return 200, {"documents": _expiry_dates(record), "source": ESTABLISHMENT_SOURCE}


def umc(method, path, body=None, token=None):
    headers = {"Host": stage_host, "X-Forwarded-Host": stage_host, "X-Forwarded-Proto": "https",
               "Accept": "application/json", "Accept-Encoding": "identity"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = token
    conn = HTTPConnection(stage_gateway, timeout=12)
    try:
        conn.request(method, path, body=body, headers=headers)
        reply = conn.getresponse()
        raw = reply.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("response too large")
        return reply.status, json.loads(raw) if raw else {}
    finally:
        conn.close()

def verifies_identity(payload):
    if not isinstance(payload, dict) or not (payload.get("isSuccess") is True or payload.get("success") is True):
        return False
    data = payload.get("data")
    if not isinstance(data, dict):
        return False
    for key, value in data.items():
        if key.casefold() not in {"userid", "id"} or type(value) not in {str, int}:
            continue
        if str(value).strip() not in {"", "0"}:
            return True
    return False

def read_url(path, values):
    return path + ('?' + urlencode({k: str(v).lower() if isinstance(v,bool) else v for k,v in values.items()}) if values else '')

def registered_read(path, parameters):
    if path == VIOLATION_DETAIL:
        number = parameters.get("violationNo")
        if set(parameters) != {"violationNo"} or not isinstance(number, str) or not VIOLATION_NUMBER.fullmatch(number):
            raise ValueError("invalid violation detail reference")
        return VIOLATIONS + "/ByNo/" + number
    if PAYMENT_DETAIL.fullmatch(path):
        if parameters:
            raise ValueError('payment detail accepts no query parameters')
        return path
    if ENQUIRY_DETAIL.fullmatch(path):
        if set(parameters) != {"EnquiryNumber"} or not ENQUIRY_NUMBER.fullmatch(str(parameters["EnquiryNumber"])):
            raise ValueError("invalid enquiry reference")
        return path
    if path == APP_DETAIL:
        number, lookup_id = parameters.get("applicationNumber"), parameters.get("applicationId")
        if (set(parameters) != {"applicationNumber", "applicationId"} or not APP_NUMBER.fullmatch(str(number))
                or not re.fullmatch(r"[1-9][0-9]{0,18}", str(lookup_id))):
            raise ValueError("invalid application reference")
        return path.format(applicationId=lookup_id)
    if path in {INDIVIDUAL_DOCUMENT, ESTABLISHMENT_REVIEWS}:
        if parameters:
            raise ValueError("profile projection accepts no client parameters")
        return path
    allowed = READ_QUERIES.get(path)
    if allowed is None:
        return None
    if parameters.keys() - allowed or any(type(value) not in {str,int,bool} or len(str(value)) > 100
                                         for value in parameters.values()):
        raise ValueError('invalid Customer read parameters')
    for key, value in parameters.items():
        if key.lower() in {'pagenumber','pageindex','pagesize'} and (type(value) is not int or not 1 <= value <= 100):
            raise ValueError('invalid Customer page range')
        if key in {'StatusId', 'statusId', 'transactionTypeId'} and (type(value) is not int or value < 1):
            raise ValueError('invalid Customer status or transaction filter')
    return read_url(path, parameters)


def license_query_body(parameters):
    if parameters.keys() - {'keyword', 'keyWord', 'statuses', 'documentTypes',
                            'pageIndex', 'pageSize', 'sortBy', 'sortDirection'}:
        raise ValueError('invalid Customer license parameters')
    for key, value in parameters.items():
        if key in {'pageIndex', 'pageSize'}:
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError('invalid Customer license page')
        elif key in {'statuses', 'documentTypes'}:
            if not isinstance(value, list) or len(value) > 50 or any(
                type(item) not in {int, str} or len(str(item)) > 100 for item in value
            ):
                raise ValueError('invalid Customer license filter')
        elif key == 'sortDirection':
            if type(value) is not int or value not in {0, 1}:
                raise ValueError('invalid Customer license sort direction')
        elif type(value) is not str or len(value) > 100:
            raise ValueError('invalid Customer license search')
    return json.dumps(parameters).encode()


def record_visible(path, field, number, params, token):
    # Scope detail to the record visible in this same upstream session.
    lookup = read_url(path, params)
    status, payload = umc('GET', lookup, token=token)
    if status in {401, 403}:
        return status
    if status != 200 or not isinstance(payload, dict) or payload.get('isSuccess') is not True:
        return 502
    data = payload.get('data')
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return 502
    return 200 if any(isinstance(row, dict) and str(row.get(field)) == number for row in items) else 404


def payment_visible(number, token):
    return record_visible(PAYMENTS, "transactionNo", number, {
        "pageIndex": 1, "pageSize": 20, "sortBy": "createdOn", "sortDirection": 1, "keyWord": number,
    }, token)


def visible_application(number, application_id, token):
    status, result = umc("POST", routes[("POST", "/applications/page")],
                         json.dumps({"pageIndex": 1, "pageSize": 20, "keyword": number}).encode(), token)
    if status != 200:
        return status
    data = result.get("data") if isinstance(result, dict) and result.get("isSuccess") is True else None
    page = data.get("applicationPage") if isinstance(data, dict) else None
    rows = page.get("items") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        return 502
    return 200 if any(isinstance(row, dict) and row.get("applicationNumber") == number
                      and str(row.get("applicationId") or row.get("id")) == str(application_id) for row in rows) else 404


def validate_renewal(parameters, token):
    reference, doc_id, doc_type = (parameters.get(key) for key in ("licenseReference", "documentId", "documentType"))
    if (set(parameters) != {"licenseReference", "documentId", "documentType", "action"}
            or parameters.get("action") != "RENEW" or doc_type not in {"LICENSE", "PERMIT"}
            or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{3,39}", str(reference))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(doc_id))):
        return 400, {"detail": "Invalid licence validation parameters"}
    status, payload = umc("POST", LICENSE_QUERY, license_query_body({"pageIndex": 1, "pageSize": 20, "keyword": reference}), token)
    page = payload.get("data") if isinstance(payload, dict) and payload.get("isSuccess") is True else None
    if status != 200 or not isinstance(page, dict) or not isinstance(page.get("items"), list):
        return (status if status in {401, 403} else 502), {"detail": "Licence inventory unavailable"}
    if not any(isinstance(row, dict) and reference in {str(row.get("showLicenseNumber")), str(row.get("licensePermitNo"))}
               and str(row.get("documentId")) == doc_id and row.get("documentType") == doc_type for row in page["items"]):
        return 404, {"detail": "Licence unavailable in this Customer session"}
    return umc("POST", LICENSE_VALIDATE, json.dumps({"documentId": doc_id, "documentType": doc_type, "action": "RENEW"}).encode(), token)


def individual_document(identity, selected, token):
    invitation = identity.get("userInvitation") or {}
    if not selected or selected == '0' or str(invitation.get("userProfileId")) != selected:
        return 403, {"detail": "Select the authorized individual Profile"}
    user_id = identity.get("userId") or identity.get("userID") or identity.get("id")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(user_id or "")):
        return 403, {"detail": "Individual account could not be verified"}
    status, result = umc("GET", read_url("/api/User/GetUserIndividual", {"userId": user_id}), token=token)
    body = result.get("data") if isinstance(result, dict) and result.get("isSuccess") is True else None
    if status != 200 or not isinstance(body, dict):
        return (status if status in {401, 403} else 502), {"detail": "Identity document source unavailable"}
    dates = {key: value[:10] for key in ("passportExpiryDate", "passportIssueDate")
             if isinstance(value := body.get(key), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T[^\s]+)?", value)}
    return 200, {"isSuccess": True, "data": {"passportRecorded": bool(body.get("passportNumber") or body.get("passportCopyUrl")), **dates}}


def establishment_reviews(identity, token):
    user_id = identity.get("id") or identity.get("userId") or identity.get("userID")
    selectable = identity.get("userEstablishments")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(user_id or "")) or not isinstance(selectable, list):
        return 403, {"detail": "Establishment account could not be verified"}
    active = {str(row.get("id")) for row in selectable if isinstance(row, dict) and row.get("id")}
    profiles = []
    seen = set()
    expected = None
    for index in range(1, 31):
        path = read_url(f"/api/User/GetUserEstablishmentsList/{user_id}", {"pageIndex": index, "pageSize": 50})
        status, body = umc("GET", path, token=token)
        page = body.get("data") if isinstance(body, dict) and body.get("isSuccess") is True else None
        if status != 200 or not isinstance(page, dict):
            return (status if status in {401, 403} else 502), {"detail": "Establishment review source unavailable"}
        total, items = page.get("totalItems"), page.get("items")
        if (type(total) is not int or not 0 <= total <= 1500 or expected not in {None, total} or not isinstance(items, list)
                or len(items) + len(seen) > total or (not items and len(seen) < total)):
            raise ValueError("incomplete_establishment_list")
        expected = total
        for row in items:
            key = str(row.get("id") or "") if isinstance(row, dict) else ""
            if not key or key in seen:
                raise ValueError("invalid_account_establishment")
            seen.add(key)
            raw = row.get("status") or row.get("profileStatus") or row.get("statusCode") or row.get("statusNameEn")
            if isinstance(raw, dict):
                raw = next((raw[field] for field in ("code", "id", "nameEn", "nameAr") if type(raw.get(field)) in {int, str}), None)
            profiles.append({"kind": "establishment", "profileId": key, "selectable": key in active,
                             "nameEn": _name(row.get("nameEn")), "nameAr": _name(row.get("nameAr")),
                             "reviewStatus": raw if type(raw) in {int, str} else None})
        if len(seen) == total:
            return 200, {"isSuccess": True, "data": {"profiles": profiles}}
    raise ValueError("establishment_page_budget")


def refund_query(parameters, token):
    reference = parameters.get("referenceNumber")
    numbers = parameters.get("transactionNos")
    if (set(parameters) != {"referenceNumber", "transactionNos"}
            or not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", reference)
            or not isinstance(numbers, list) or not 1 <= len(numbers) <= 10
            or not all(isinstance(n, str) and re.fullmatch(PAYMENT_NUMBER, n) for n in numbers)
            or len(set(numbers)) != len(numbers)):
        return 400, {"detail": "Invalid Customer transaction comparison"}
    profile = str(profile_reader._token_profile_id(token) or "")
    if profile in {"", "0"}:
        return 403, {"detail": "Select a Customer profile"}
    for number in numbers:
        status = payment_visible(number, token)
        if status != 200:
            return status, {"detail": "Transaction unavailable in this Customer session"}
        status, reply = umc("GET", PAYMENTS + "/" + number, token=token)
        if status != 200:
            return status if status in {401, 403, 404} else 502, {"detail": "Transaction detail unavailable"}
        data = reply.get("data") if isinstance(reply, dict) and reply.get("isSuccess") is True else None
        record = data.get("transaction") if isinstance(data, dict) else None
        if (not isinstance(record, dict) or str(record.get("transactionNo")) != number
                or record.get("referenceNumber") != reference
                or str(record.get("profileId") or profile) != profile):
            return 404, {"detail": "Shared payment reference could not be verified"}
    return umc("POST", REFUND_ELIGIBILITY, json.dumps({"referenceNumber": reference}).encode(), token)


def load_profile_handlers():
    spec = importlib.util.spec_from_file_location('customer_profile_reads', '/app/app.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    async def staged_request(method, path, *, json=None, params=None, authorization=None, request_id=None):
        # Only these server-generated calls from the built-in, read-only
        # profile and catalogue projections can use this adapter.
        simple = {('POST',identity_path), ('GET','/api/User/GetUserIndividual'),
                  ('GET','/api/ServiceInfo/GetAllUserType'), ('POST','/api/Service/ServicePage')}
        if (method,path) not in simple and not (method == 'GET' and re.fullmatch(r'/api/User/GetUserEstablishmentsList/[0-9]+', path)):
            raise module.HTTPException(status_code=404, detail={'code':'customer_profile_source_unavailable'})
        payload = None if json is None else __import__('json').dumps(json).encode()
        status, body = umc(method, read_url(path, params or {}), payload, authorization)
        if status != 200:
            raise module.HTTPException(status_code=status if status in {401,403,404,422} else 502,
                                       detail={'code':'customer_profile_source_unavailable'})
        return body

    module._customer_request = staged_request
    return module

profile_reader = None

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        self.connection.settimeout(15)
        if self.command == "GET" and self.path == "/healthz":
            return self.reply(200, {"status": "ok", "provider": "customer-stage-umc", "portal": "customer"})
        if self.command == "GET" and self.path == "/openapi.json":
            return self.reply(200, json.loads(Path("/stage-platform/openapi.json").read_text()))
        target = routes.get((self.command, self.path))
        profile_handler = PROFILE_HANDLERS.get(self.path) if self.command == 'GET' else None
        swagger = self.command == "POST" and self.path == "/swagger/proxy"
        projected_profile = self.path if self.command == "GET" and self.path in (ACCOUNT_PROFILES, ESTABLISHMENT_DOCUMENTS) else None
        if not target and not swagger and not profile_handler and not projected_profile:
            return self.reply(404, {"detail": "operation unavailable in Customer Stage Platform Gateway"})
        token = self.headers.get("Authorization", "")
        if not re.fullmatch(r"Bearer [A-Za-z0-9._~-]{16,8192}", token, re.I):
            return self.reply(401, {"detail": "Customer session required"})
        body = None
        upstream_method = self.command
        refund_parameters = None
        renewal_parameters = None
        payable_id = None
        if self.command == "POST":
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or len(length) > 6 or int(length) > 128 * 1024:
                return self.reply(413, {"detail": "invalid Customer query size"})
            try:
                body = self.rfile.read(int(length))
                query = json.loads(body)
            except (OSError, ValueError):
                return self.reply(400, {"detail": "invalid Customer query"})
            if not isinstance(query, dict):
                return self.reply(400, {"detail": "Customer query must be an object"})
            if swagger:
                parameters = query.get("parameters")
                if not isinstance(parameters, dict):
                    return self.reply(400, {"detail": "application query parameters must be an object"})
                upstream_method, path = query.get('method'), query.get('path')
                if not isinstance(path,str):
                    return self.reply(400, {'detail':'query path must be a string'})
                if upstream_method == 'POST' and path == routes[('POST','/applications/page')]:
                    target, body = path, json.dumps(parameters).encode()
                elif upstream_method == 'POST' and path == LICENSE_QUERY:
                    try:
                        target, body = path, license_query_body(parameters)
                    except ValueError:
                        return self.reply(400, {'detail':'invalid Customer license query parameters'})
                elif upstream_method == "POST" and path == PAYABLE_PREVIEW:
                    ids = parameters.get("applicationIds")
                    if (set(parameters) != {"applicationIds"} or not isinstance(ids, list) or len(ids) != 1
                            or type(ids[0]) is not int or not 0 < ids[0] < 10**18):
                        return self.reply(400, {"detail": "Invalid Customer payment preview"})
                    payable_id = ids[0]
                    target, body = path, json.dumps(parameters).encode()
                elif upstream_method == "POST" and path == REFUND_ELIGIBILITY:
                    target, refund_parameters = path, parameters
                elif upstream_method == "POST" and path == LICENSE_VALIDATE:
                    target, renewal_parameters = path, parameters
                elif upstream_method == 'GET':
                    try:
                        target = registered_read(path, parameters)
                    except ValueError:
                        return self.reply(400, {'detail':'invalid Customer read parameters'})
                    body = None
                if not target:
                    return self.reply(404, {'detail':'operation unavailable in Customer Stage Platform Gateway'})
        try:
            status, identity = umc("POST", identity_path, b"{}", token)
            if status in {401, 403}:
                return self.reply(status, {"detail": "Customer session denied by UMC"})
            if status != 200:
                return self.reply(502, {"detail": "UMC session verification unavailable"})
            if not verifies_identity(identity):
                return self.reply(401, {"detail": "Customer session could not be verified"})
            if projected_profile == ACCOUNT_PROFILES:
                return self.reply(200, {"profiles": profile_inventory(identity["data"]), "source": identity_path})
            if projected_profile == ESTABLISHMENT_DOCUMENTS:
                result = establishment_documents(identity["data"], profile_reader._token_profile_id(token), token)
                return self.reply(*result)
            if profile_handler:
                try:
                    endpoint = getattr(profile_reader, profile_handler)
                    projection = asyncio.run(endpoint(authorization=token, x_request_id=self.headers.get('X-Request-ID')))
                    return self.reply(200, projection.model_dump(mode='json', by_alias=True))
                except profile_reader.HTTPException as exc:
                    return self.reply(exc.status_code, {'detail':exc.detail})
            if refund_parameters is not None:
                status, payload = refund_query(refund_parameters, token)
                if status >= 500 or 300 <= status < 400:
                    return self.reply(502, {"detail": "UMC Customer query unavailable"})
                return self.reply(status, payload)
            if renewal_parameters is not None:
                if str(profile_reader._token_profile_id(token) or "") in {"", "0"}:
                    return self.reply(403, {"detail": "Select a Customer profile"})
                return self.reply(*validate_renewal(renewal_parameters, token))
            if target == INDIVIDUAL_DOCUMENT:
                return self.reply(*individual_document(identity["data"], str(profile_reader._token_profile_id(token) or ""), token))
            if target == ESTABLISHMENT_REVIEWS:
                return self.reply(*establishment_reviews(identity["data"], token))
            enquiry_match = ENQUIRY_DETAIL.fullmatch(target)
            if enquiry_match or target.startswith('/api/MyRequest/ApplicationDetail/'):
                if str(profile_reader._token_profile_id(token) or "") in {"", "0"}:
                    return self.reply(403, {"detail": "Select a Customer profile"})
                if enquiry_match:
                    status = record_visible('/api/Enquiry/List', 'id', enquiry_match.group(1),
                                            {"PageIndex": 1, "PageSize": 20, "EnquiryNumber": parameters['EnquiryNumber']}, token)
                else:
                    status = visible_application(parameters['applicationNumber'], parameters['applicationId'], token)
                if status != 200:
                    return self.reply(status, {"detail": "Record unavailable in this Customer session"})
            if payable_id is not None:
                profile = str(profile_reader._token_profile_id(token) or "")
                if profile in {"", "0"}:
                    return self.reply(403, {"detail": "Select a Customer profile"})
            if target.startswith(VIOLATIONS + "/ByNo/"):
                profile = str(profile_reader._token_profile_id(token) or "")
                if profile in {"", "0"}:
                    return self.reply(403, {"detail": "Select a Customer profile"})
                number = target.rsplit("/", 1)[-1]
                status = record_visible(VIOLATIONS, "violationNo", number, {
                    "pageNumber": 1, "pageSize": 20, "keyword": number,
                }, token)
                if status != 200:
                    return self.reply(status, {"detail": "Violation unavailable in this Customer session"})
            detail = PAYMENT_DETAIL.fullmatch(target)
            if detail:
                if (status := payment_visible(detail.group(1), token)) != 200:
                    return self.reply(status, {"detail": "Transaction unavailable in this Customer session"})
            status, payload = umc(upstream_method, target, body, token)
            if status >= 500 or 300 <= status < 400:
                return self.reply(502, {"detail": "UMC Customer query unavailable"})
            if payable_id is not None and status == 200:
                data = payload.get("data") if isinstance(payload, dict) and payload.get("isSuccess") is True else None
                if (not isinstance(data, dict) or str(data.get("profileId")) != profile
                        or not isinstance(data.get("applicationIds"), list)
                        or [str(i) for i in data["applicationIds"]] != [str(payable_id)]):
                    return self.reply(404, {"detail": "Payment preview unavailable in this Customer session"})
            return self.reply(status, payload)
        except (OSError, HTTPException, ValueError):
            return self.reply(502, {"detail": "UMC Customer service unavailable"})

    do_GET = do_POST = dispatch

if __name__ == "__main__":
    if sys.argv[1:] == ["--verify-upstream"]:
        status, body = umc("POST", identity_path, b"{}")
        if status not in {200, 401, 403} or not isinstance(body, dict) or verifies_identity(body):
            raise SystemExit("CUSTOMER_PLATFORM_UPSTREAM_IDENTITY_UNEXPECTED")
        print("CUSTOMER_PLATFORM_UPSTREAM_IDENTITY_REACHABLE", status, flush=True)
    else:
        profile_reader = load_profile_handlers()
        ThreadingHTTPServer(("0.0.0.0", 8102), Handler).serve_forever()
