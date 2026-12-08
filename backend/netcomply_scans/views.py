import base64
import binascii
import json
import uuid

from django.http import FileResponse, Http404, JsonResponse
from django.db import IntegrityError
from django.views.decorators.csrf import csrf_exempt

from .services import (
    abort_ticket_deployment,
    delete_policy_settings,
    enqueue_ticket_for_deployment,
    enqueue_ticket_rollback,
    enqueue_policy_rollback,
    create_and_release_ad_hoc_ticket,
    extract_policy_settings_from_docx,
    get_cached_executor_response,
    get_ad_hoc_ticket_status,
    clear_hcc_tables,
    latest_devices_for_frontend,
    list_hcc_cleanup_tables,
    list_deployment_queue_for_frontend,
    list_deployment_worker_heartbeats,
    list_policy_settings_for_frontend,
    lookup_policy_setting,
    list_template_requests_for_frontend,
    list_templates_for_frontend,
    list_tickets_for_frontend,
    process_next_deployment_queue_item,
    replace_policy_settings,
    replace_template_requests,
    replace_templates,
    replace_tickets,
    resolve_snapshot_file,
    run_daily_scan_import,
    run_mock_scan_import,
    set_ticket_status,
    ticket_integrity_error_details,
    TicketValidationError,
    upsert_policy_settings,
    upsert_ticket,
)


def read_json_body(request):
    if not request.body:
        return None
    return json.loads(request.body.decode("utf-8"))


class JwtAuthenticationError(ValueError):
    pass


def decode_base64url_json(value):
    try:
        padded = value + "=" * (-len(value) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error) as exc:
        raise JwtAuthenticationError("X-Auth contains a malformed JWT.") from exc


def unverified_requester_from_x_auth(request):
    """Temporary identity lookup: decodes X-Auth but does not verify the JWT."""
    token = str(request.COOKIES.get("X-Auth") or "").strip()
    if not token:
        raise JwtAuthenticationError("The X-Auth authentication cookie is missing.")

    parts = token.split(".")
    if len(parts) != 3:
        raise JwtAuthenticationError("X-Auth contains a malformed JWT.")
    _, encoded_payload, _ = parts
    claims = decode_base64url_json(encoded_payload)
    if not isinstance(claims, dict):
        raise JwtAuthenticationError("X-Auth JWT claims must be a JSON object.")

    requester = str(claims.get("sub") or "").strip()
    if not requester:
        raise JwtAuthenticationError("X-Auth JWT does not contain a usable sub claim.")
    return requester


def api_error(message, *, code, status, details=None):
    error_id = str(uuid.uuid4())
    return JsonResponse(
        {
            "success": False,
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
                "errorId": error_id,
            },
        },
        status=status,
    )


def latest_scan_devices(request):
    reachability = str(request.GET.get("reachability") or "").strip().lower()
    if reachability not in {"", "reachable", "unreachable"}:
        return JsonResponse({"detail": "reachability must be reachable or unreachable."}, status=400)
    return JsonResponse({"devices": latest_devices_for_frontend(reachability)})


@csrf_exempt
def hcc_database_cleanup(request):
    if request.method == "GET":
        return JsonResponse(list_hcc_cleanup_tables())
    if request.method == "POST":
        payload = read_json_body(request) or {}
        table_keys = payload if isinstance(payload, list) else payload.get("tables", payload.get("tableKeys", []))
        if not isinstance(table_keys, list):
            return JsonResponse({"detail": "tables must be a list of cleanup keys or table names."}, status=400)
        return JsonResponse(clear_hcc_tables(table_keys))
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def run_scan_import(request):
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    try:
        return JsonResponse({"scan": run_daily_scan_import()})
    except Exception as exc:
        return JsonResponse({"detail": f"Unable to run scan import: {exc}"}, status=500)


@csrf_exempt
def run_mock_scan_import_view(request):
    if request.method not in {"GET", "POST"}:
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    try:
        payload_path = request.GET.get("path") or None
        return JsonResponse({"scan": run_mock_scan_import(payload_path)})
    except Exception as exc:
        return JsonResponse({"detail": f"Unable to run mock scan import: {exc}"}, status=500)


def config_snapshot_download(request, filename):
    snapshot_path = resolve_snapshot_file(filename)
    if not snapshot_path:
        raise Http404("Device config snapshot not found")
    return FileResponse(
        snapshot_path.open("rb"),
        as_attachment=True,
        filename=snapshot_path.name,
        content_type="text/plain; charset=utf-8",
    )


@csrf_exempt
def policy_settings(request):
    if request.method == "GET":
        lookup = str(request.GET.get("lookup") or "").strip()
        if lookup:
            return JsonResponse({"lookup": lookup_policy_setting(lookup)})
        return JsonResponse({"policySettings": list_policy_settings_for_frontend()})
    if request.method == "POST":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("policySettings", [payload])
        try:
            return JsonResponse({"policySettings": upsert_policy_settings(values)})
        except ValueError as exc:
            return JsonResponse({"detail": str(exc)}, status=400)
    if request.method == "PUT":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("policySettings", [])
        return JsonResponse({"policySettings": replace_policy_settings(values)})
    if request.method == "DELETE":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("ids", payload.get("policySettingIds", []))
        return JsonResponse({"policySettings": delete_policy_settings(values)})
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def policy_settings_extract_document(request):
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    uploaded_file = request.FILES.get("document")
    if not uploaded_file:
        return JsonResponse({"detail": "Upload a .docx file using the 'document' form field."}, status=400)
    if not uploaded_file.name.lower().endswith(".docx"):
        return JsonResponse({"detail": "Only .docx files are supported for this experimental extractor."}, status=400)
    try:
        extracted = extract_policy_settings_from_docx(uploaded_file)
    except Exception as exc:
        return JsonResponse({"detail": f"Unable to extract policy settings: {exc}"}, status=400)
    return JsonResponse({"policySettings": extracted})


@csrf_exempt
def templates(request):
    if request.method == "GET":
        return JsonResponse({"templates": list_templates_for_frontend()})
    if request.method == "PUT":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("templates", [])
        return JsonResponse({"templates": replace_templates(values)})
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def template_requests(request):
    if request.method == "GET":
        return JsonResponse({"templateRequests": list_template_requests_for_frontend()})
    if request.method == "PUT":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("templateRequests", [])
        return JsonResponse({"templateRequests": replace_template_requests(values)})
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def tickets(request):
    if request.method == "GET":
        return JsonResponse({"tickets": list_tickets_for_frontend()})
    if request.method == "POST":
        try:
            payload = read_json_body(request) or {}
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return api_error("The request body is not valid JSON.", code="INVALID_JSON", status=400, details={"reason": str(exc)})
        if not isinstance(payload, dict):
            return api_error("The ticket payload must be a JSON object.", code="INVALID_PAYLOAD", status=400)
        try:
            requester = unverified_requester_from_x_auth(request)
        except JwtAuthenticationError as exc:
            return api_error(str(exc), code="AUTHENTICATION_FAILED", status=401)
        payload = {**payload, "requestor": requester}
        field_errors = {}
        if not isinstance(payload.get("devices"), list) or not payload.get("devices"):
            field_errors["devices"] = "Select at least one device finding."
        if not str(payload.get("plannedStart") or "").strip():
            field_errors["plannedStart"] = "Choose an implementation date."
        if field_errors:
            return api_error(
                "The ticket could not be created because some fields are invalid.",
                code="TICKET_VALIDATION_FAILED",
                status=400,
                details={"fields": field_errors},
            )
        try:
            ticket = upsert_ticket(payload)
        except TicketValidationError as exc:
            return api_error(str(exc), code="INVALID_TICKET", status=400)
        except IntegrityError as exc:
            details = ticket_integrity_error_details(exc)
            return api_error(
                "The ticket could not be created because the database rejected a duplicate value.",
                code="TICKET_DUPLICATE_ENTRY",
                status=409,
                details=details,
            )
        except Exception as exc:
            return api_error("The backend could not create the ticket.", code="TICKET_CREATE_FAILED", status=500, details={"reason": str(exc)})
        return JsonResponse({"success": True, "ticket": ticket}, status=201)
    if request.method == "PATCH":
        payload = read_json_body(request) or {}
        ticket_id = str(payload.get("ticketId") or payload.get("id") or "").strip()
        status = str(payload.get("status") or "").strip()
        if not ticket_id or not status:
            return JsonResponse({"detail": "ticketId and status are required"}, status=400)
        try:
            return JsonResponse({"ticket": set_ticket_status(ticket_id, status)})
        except Exception as exc:
            return JsonResponse({"detail": f"Unable to update ticket status: {exc}"}, status=400)
    if request.method == "PUT":
        payload = read_json_body(request) or {}
        values = payload if isinstance(payload, list) else payload.get("tickets", [])
        return JsonResponse({"tickets": replace_tickets(values)})
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def deployment_queue(request):
    if request.method == "GET":
        return JsonResponse({"queue": list_deployment_queue_for_frontend(), "workerHealth": list_deployment_worker_heartbeats()})
    if request.method == "POST":
        payload = read_json_body(request) or {}
        ticket_id = str(payload.get("ticketId") or "").strip()
        cr_ticket = str(payload.get("crTicket") or payload.get("cr_ticket") or "").strip()
        actor = str(payload.get("actor") or "Current User")
        if not ticket_id:
            return JsonResponse({"detail": "ticketId is required"}, status=400)
        if not cr_ticket:
            return JsonResponse({"detail": "crTicket is required"}, status=400)
        try:
            return JsonResponse({"queueItem": enqueue_ticket_for_deployment(ticket_id, cr_ticket=cr_ticket, actor=actor)})
        except Exception as exc:
            return JsonResponse({"detail": f"Unable to queue deployment: {exc}"}, status=400)
    if request.method == "PATCH":
        payload = read_json_body(request) or {}
        ticket_id = str(payload.get("ticketId") or "").strip()
        if not ticket_id:
            return JsonResponse({"detail": "ticketId is required"}, status=400)
        try:
            return JsonResponse({"queueItem": abort_ticket_deployment(ticket_id)})
        except Exception as exc:
            return JsonResponse({"detail": f"Unable to abort deployment: {exc}"}, status=400)
    return JsonResponse({"detail": "Method not allowed"}, status=405)


@csrf_exempt
def deployment_rollback(request):
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    payload = read_json_body(request) or {}
    ticket_id = str(payload.get("ticketId") or "").strip()
    cr_ticket = str(payload.get("crTicket") or payload.get("cr_ticket") or "").strip()
    actor = str(payload.get("actor") or "Current User")
    device_id = str(payload.get("deviceId") or payload.get("device_id") or "").strip()
    hostname = str(payload.get("hostname") or "").strip()
    policy_id = str(payload.get("policyId") or payload.get("policy_id") or "").strip()
    if not ticket_id:
        return JsonResponse({"detail": "ticketId is required"}, status=400)
    if not cr_ticket:
        return JsonResponse({"detail": "crTicket is required"}, status=400)
    try:
        if policy_id and (device_id or hostname):
            return JsonResponse({"queueItem": enqueue_policy_rollback(
                ticket_id,
                device_id=device_id,
                hostname=hostname,
                policy_id=policy_id,
                cr_ticket=cr_ticket,
                actor=actor,
            )})
        return JsonResponse({"queueItem": enqueue_ticket_rollback(ticket_id, cr_ticket=cr_ticket, actor=actor)})
    except Exception as exc:
        return JsonResponse({"detail": f"Unable to queue rollback: {exc}"}, status=400)


def executor_response(request):
    if request.method != "GET":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    ticket_id = str(request.GET.get("ticketId") or "").strip()
    if not ticket_id:
        return JsonResponse({"detail": "ticketId is required"}, status=400)
    cached_result = get_cached_executor_response(ticket_id)
    if cached_result is None:
        return JsonResponse({"detail": f"No cached executor response was found for {ticket_id}."}, status=404)
    return JsonResponse(cached_result)


@csrf_exempt
def ad_hoc_executor(request):
    if request.method == "GET":
        ticket_id = str(request.GET.get("ticketId") or "").strip()
        try:
            return JsonResponse(get_ad_hoc_ticket_status(ticket_id))
        except ValueError as exc:
            return api_error(str(exc), code="AD_HOC_NOT_FOUND", status=404)
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    try:
        payload = read_json_body(request) or {}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return api_error("The request body is not valid JSON.", code="INVALID_JSON", status=400, details={"reason": str(exc)})
    if not isinstance(payload, dict):
        return api_error("The ad-hoc executor payload must be a JSON object.", code="INVALID_PAYLOAD", status=400)
    try:
        actor = unverified_requester_from_x_auth(request)
    except JwtAuthenticationError as exc:
        return api_error(str(exc), code="AUTHENTICATION_FAILED", status=401)
    commands = payload.get("commands")
    if not isinstance(commands, list):
        return api_error("commands must be a list.", code="AD_HOC_VALIDATION_FAILED", status=400)
    try:
        result = create_and_release_ad_hoc_ticket(
            device=str(payload.get("device") or ""),
            cr_number=str(payload.get("crNumber") or payload.get("cr_number") or ""),
            commands=commands,
            actor=actor,
        )
    except ValueError as exc:
        return api_error(str(exc), code="AD_HOC_VALIDATION_FAILED", status=400)
    except Exception as exc:
        return api_error("The ad-hoc executor call failed.", code="AD_HOC_EXECUTOR_FAILED", status=502, details={"reason": str(exc)})
    return JsonResponse(result)


@csrf_exempt
def deployment_queue_process_next(request):
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed"}, status=405)
    payload = read_json_body(request) or {}
    worker_id = str(payload.get("workerId") or "manual-worker")
    return JsonResponse(process_next_deployment_queue_item(worker_id=worker_id))
