from __future__ import annotations

import json
import secrets
import re
import socket
import ssl
import time
import zipfile
from datetime import datetime, timedelta, timezone as datetime_timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.cache.backends.filebased import FileBasedCache
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import dateparse, timezone

from fem.models import Device
from fem.utils import generate_aoc_id
from approvals.models import *  # noqa: F403

from .models import (
    ComplianceScanActualConfig,
    ComplianceScanBatch,
    ComplianceScanDevice,
    ComplianceScanFinding,
    DeploymentQueueItem,
    HCCRequestRecord,
    PolicySettingRecord,
    RemediationTemplateRecord,
    TemplateRequestRecord,
)
from .arista_reversion import build_arista_reversion_plan
from .arista_config import is_arista_context


EXECUTOR_PAYLOAD_SCHEMA = "hcc-parent-request-id-v2"

EXECUTOR_RESPONSE_CACHE = FileBasedCache(
    str(Path(getattr(settings, "BASE_DIR", Path.cwd())) / "tmp" / "hcc-executor-response-cache"),
    {"TIMEOUT": None, "OPTIONS": {"MAX_ENTRIES": 10000}},
)


FALSE_STRINGS = {"false", "non-compliant", "non compliant", "failed", "fail", "no", "0"}
UNREACHABLE_POLICY_ID = "0000"
TRUE_STRINGS = {"true", "compliant", "passed", "pass", "yes", "1"}


class ExecutorCallError(RuntimeError):
    def __init__(self, message: str, *, diagnostics: dict[str, Any], request_payload: dict[str, Any]):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.request_payload = request_payload


class PolicyComplianceCheckError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        diagnostics: dict[str, Any],
        request_payload: dict[str, Any],
        response_payload: Any = None,
    ):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.request_payload = request_payload
        self.response_payload = response_payload


def safe_executor_url(value: str) -> str:
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.netloc:
        return value
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"


def safe_executor_headers(headers: dict[str, Any]) -> dict[str, Any]:
    sensitive_names = {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key", "api-key"}
    return {
        name: "[REDACTED]"
        if str(name).lower() in sensitive_names or any(fragment in str(name).lower() for fragment in ("token", "secret"))
        else value
        for name, value in headers.items()
    }


HCC_CLEANUP_TABLES = [
    {
        "key": "scan_actual_configs",
        "label": "Scan actual configs",
        "tableName": ComplianceScanActualConfig._meta.db_table,
        "model": ComplianceScanActualConfig,
        "category": "Daily scan data",
        "defaultSelected": True,
    },
    {
        "key": "scan_findings",
        "label": "Scan findings",
        "tableName": ComplianceScanFinding._meta.db_table,
        "model": ComplianceScanFinding,
        "category": "Daily scan data",
        "defaultSelected": True,
    },
    {
        "key": "scan_devices",
        "label": "Scan devices",
        "tableName": ComplianceScanDevice._meta.db_table,
        "model": ComplianceScanDevice,
        "category": "Daily scan data",
        "defaultSelected": True,
    },
    {
        "key": "scan_batches",
        "label": "Scan batches",
        "tableName": ComplianceScanBatch._meta.db_table,
        "model": ComplianceScanBatch,
        "category": "Daily scan data",
        "defaultSelected": True,
    },
    {
        "key": "deployment_queue",
        "label": "Deployment queue",
        "tableName": DeploymentQueueItem._meta.db_table,
        "model": DeploymentQueueItem,
        "category": "Runtime workflow data",
        "defaultSelected": False,
    },
    {
        "key": "hcc_requests",
        "label": "HCC requests",
        "tableName": HCCRequestRecord._meta.db_table,
        "model": HCCRequestRecord,
        "category": "Runtime workflow data",
        "defaultSelected": False,
    },
    {
        "key": "template_requests",
        "label": "Template requests",
        "tableName": TemplateRequestRecord._meta.db_table,
        "model": TemplateRequestRecord,
        "category": "Admin data",
        "defaultSelected": False,
    },
    {
        "key": "remediation_templates",
        "label": "Remediation templates",
        "tableName": RemediationTemplateRecord._meta.db_table,
        "model": RemediationTemplateRecord,
        "category": "Admin data",
        "defaultSelected": False,
    },
    {
        "key": "policy_settings",
        "label": "Policy settings",
        "tableName": PolicySettingRecord._meta.db_table,
        "model": PolicySettingRecord,
        "category": "Admin data",
        "defaultSelected": False,
    },
]


def scan_db_alias() -> str:
    return getattr(settings, "HCC_SCAN_DB_ALIAS", "default")


def api_datetime(value: datetime | None = None) -> str:
    current = value or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current, timezone.get_current_timezone())
    return current.astimezone(datetime_timezone.utc).isoformat().replace("+00:00", "Z")


def scan_tmp_dir() -> Path:
    configured_dir = getattr(settings, "HCC_SCAN_TMP_DIR", None)
    if configured_dir:
        return Path(configured_dir)
    return Path(getattr(settings, "BASE_DIR", Path.cwd())) / "tmp" / "hcc-scans"


def snapshot_dir() -> Path:
    configured_dir = getattr(settings, "HCC_CONFIG_SNAPSHOT_DIR", None)
    if configured_dir:
        return Path(configured_dir)
    return Path(getattr(settings, "BASE_DIR", Path.cwd())) / "tmp" / "hcc-config-snapshots"


def deployment_worker_heartbeat_dir() -> Path:
    configured_dir = getattr(settings, "HCC_DEPLOYMENT_WORKER_HEARTBEAT_DIR", None)
    if configured_dir:
        return Path(configured_dir)
    return Path(getattr(settings, "BASE_DIR", Path.cwd())) / "tmp" / "hcc-deployment-workers"


def safe_snapshot_filename(hostname: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "-", hostname.strip()).strip("-").lower()
    return f"{normalized or 'device'}.txt"


def find_device_snapshot(hostname: str) -> tuple[str, str] | None:
    filename = safe_snapshot_filename(hostname)
    directory = snapshot_dir()
    candidate = directory / filename
    if candidate.is_file():
        return f"/api/HCCFix/scan/config-snapshots/{filename}", filename

    if not directory.exists():
        return None

    for snapshot_file in directory.glob("*.txt"):
        if snapshot_file.name.lower() == filename.lower():
            return f"/api/HCCFix/scan/config-snapshots/{snapshot_file.name}", snapshot_file.name
    return None


def resolve_snapshot_file(filename: str) -> Path | None:
    safe_filename = Path(filename).name
    directory = snapshot_dir().resolve()
    candidate = (directory / safe_filename).resolve()
    if directory not in candidate.parents and candidate != directory:
        return None
    if candidate.is_file():
        return candidate
    return None


def pick(obj: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
    lowered = {str(key).lower(): value for key, value in obj.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value not in (None, ""):
            return value
    return default


def normalize_policy_id(value: Any) -> str:
    if isinstance(value, str):
        text = value.strip()
        match = re.search(r"([A-Za-z]{1,8})[-_\s]?(\d{1,4})", text)
        if match:
            return f"{match.group(1).upper()}{int(match.group(2)):03d}"
        return text.upper()
    return str(value).strip().upper()


def looks_like_policy_id(value: Any) -> bool:
    text = str(value).strip()
    return text == UNREACHABLE_POLICY_ID or bool(re.match(r"^[A-Za-z]{1,8}[-_\s]?\d{1,4}$", text))


def is_non_compliant(device: dict[str, Any]) -> bool:
    value = pick(device, "complyStatus", "complianceStatus", "isCompliant", "compliant", "status", default=None)
    if isinstance(value, bool):
        return value is False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in FALSE_STRINGS:
            return True
        if normalized in TRUE_STRINGS:
            return False
    return False


def payload_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        string_values = collect_payload_strings(value)
        if string_values:
            return "\n".join(string_values)
        return "\n".join(str(item) for item in value if item not in (None, ""))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def collect_payload_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        strings: list[str] = []
        for item in value:
            strings.extend(collect_payload_strings(item))
        return strings
    return []


def iter_payload_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        return
    if isinstance(value, list):
        for item in value:
            yield from iter_payload_dicts(item)


def normalize_keyed_payload(raw_value: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in iter_payload_dicts(raw_value):
        if isinstance(item, dict):
            keyed_policy_rows = [
                {"policy_id": normalize_policy_id(policy_id), "payload": payload_text(payload), "raw": {policy_id: payload}}
                for policy_id, payload in item.items()
                if looks_like_policy_id(policy_id)
            ]
            if keyed_policy_rows:
                rows.extend(keyed_policy_rows)
                continue

            policy_id = normalize_policy_id(pick(item, "id", "policy", "policyId", "policyNumber", "settingNumber", "identifier"))
            payload = pick(item, "payload", "expectedValue", "agreedSetting", "settingPayload", "expected", "rule", "description", "actualConfig", "config", default="")
            if policy_id:
                rows.append({"policy_id": policy_id, "payload": payload_text(payload), "raw": item})
    return rows


def scan_finding_rows(device: dict[str, Any]) -> list[dict[str, Any]]:
    return dedupe_policy_rows(normalize_keyed_payload(
        pick(device, "findings", "policies", "violations", "exceptions", default=[]),
    ))


def is_device_unreachable(device: dict[str, Any]) -> bool:
    return any(
        normalize_policy_id(finding.get("policy_id")) == UNREACHABLE_POLICY_ID
        for finding in scan_finding_rows(device)
    )


def dedupe_policy_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        policy_id = normalize_policy_id(row.get("policy_id"))
        if not policy_id:
            continue
        payload = str(row.get("payload") or "").strip()
        existing = grouped.setdefault(policy_id, {"policy_id": policy_id, "payloads": [], "raw_items": []})
        if payload and payload not in existing["payloads"]:
            existing["payloads"].append(payload)
        raw = row.get("raw")
        if raw not in existing["raw_items"]:
            existing["raw_items"].append(raw)

    deduped = []
    for item in grouped.values():
        raw_items = item["raw_items"]
        deduped.append({
            "policy_id": item["policy_id"],
            "payload": "\n\n".join(item["payloads"]),
            "raw": raw_items[0] if len(raw_items) == 1 else {"items": raw_items},
        })
    return deduped


def write_latest_payload(payload: list[dict[str, Any]], tmp_dir: Path, consumed_at: datetime | None = None) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)

    consumed_at = consumed_at or timezone.now()
    output_path = tmp_dir / "latest_compliance_scan.json"
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    (tmp_dir / "latest_consumed.json").write_text(
        json.dumps({"consumedAt": api_datetime(consumed_at), "payloadPath": str(output_path)}, indent=2),
        encoding="utf-8",
    )
    return output_path


def coerce_scan_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("devices"), list):
        return [item for item in payload["devices"] if isinstance(item, dict)]
    raise ValueError("Expected scan API response to be a JSON array of device scan objects")


def fetch_external_scan_payload() -> list[dict[str, Any]]:
    api_url = getattr(settings, "HCC_SCAN_API_URL", "")
    if not api_url:
        raise ValueError("HCC_SCAN_API_URL is not configured")

    method = str(getattr(settings, "HCC_SCAN_API_METHOD", "GET")).upper()
    request_payload = getattr(settings, "HCC_SCAN_API_PAYLOAD", None)
    timeout = int(getattr(settings, "HCC_SCAN_API_TIMEOUT", 60))
    headers = {
        "Accept": "application/json",
        **getattr(settings, "HCC_SCAN_API_HEADERS", {}),
    }
    token = getattr(settings, "HCC_SCAN_API_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = None
    if method != "GET" and request_payload is not None:
        data = json.dumps(request_payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    ssl_context = None
    if not bool(getattr(settings, "HCC_SCAN_API_VERIFY_SSL", True)):
        ssl_context = ssl._create_unverified_context()

    request = Request(api_url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout, context=ssl_context) as response:
            response_body = response.read().decode("utf-8-sig")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Scan API returned HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Unable to reach scan API: {exc.reason}") from exc

    return coerce_scan_payload(json.loads(response_body))


def run_daily_scan_import() -> dict[str, Any]:
    payload = fetch_external_scan_payload()
    latest_path = write_latest_payload(payload, scan_tmp_dir())
    batch = import_scan_payload(
        payload,
        latest_path,
        source=str(getattr(settings, "HCC_SCAN_SOURCE", "external-api")),
    )
    return {
        "batchId": batch.id,
        "source": batch.source,
        "payloadPath": str(latest_path),
        "deviceCount": batch.device_count,
        "nonCompliantDeviceCount": batch.non_compliant_device_count,
        "consumedAt": api_datetime(batch.consumed_at),
        "databaseAlias": scan_db_alias(),
    }


def default_mock_scan_payload_path() -> Path:
    return scan_tmp_dir() / "mock_scan_payload.json"


def import_scan_file(payload_path: Path | str, source: str = "file-import", consumed_at: datetime | None = None) -> dict[str, Any]:
    source_path = Path(payload_path)
    if not source_path.exists():
        raise FileNotFoundError(f"{source_path} does not exist")

    payload = coerce_scan_payload(json.loads(source_path.read_text(encoding="utf-8-sig")))
    consumed_at = consumed_at or timezone.now()
    latest_path = write_latest_payload(payload, scan_tmp_dir(), consumed_at=consumed_at)
    batch = import_scan_payload(payload, latest_path, source=source, consumed_at=consumed_at)
    return {
        "batchId": batch.id,
        "source": batch.source,
        "sourcePath": str(source_path),
        "payloadPath": str(latest_path),
        "deviceCount": batch.device_count,
        "nonCompliantDeviceCount": batch.non_compliant_device_count,
        "consumedAt": api_datetime(batch.consumed_at),
        "databaseAlias": scan_db_alias(),
    }


def run_mock_scan_import(payload_path: Path | str | None = None) -> dict[str, Any]:
    return import_scan_file(payload_path or default_mock_scan_payload_path(), source="mock-file")


def import_scan_payload(payload: list[dict[str, Any]], raw_payload_path: Path | str, source: str = "external-api", consumed_at: datetime | None = None) -> ComplianceScanBatch:
    consumed_at = consumed_at or timezone.now()
    db_alias = scan_db_alias()
    batch = ComplianceScanBatch.objects.using(db_alias).create(
        source=source,
        consumed_at=consumed_at,
        raw_payload_path=str(raw_payload_path),
        device_count=len(payload),
        non_compliant_device_count=sum(
            1
            for item in payload
            if isinstance(item, dict) and is_non_compliant(item) and not is_device_unreachable(item)
        ),
    )
    policy_settings = {
        normalize_policy_id(value): policy_setting_payload(record)
        for record in PolicySettingRecord.objects.using(db_alias).all()
        for value in (record.setting_number, (record.payload or {}).get("id"), (record.payload or {}).get("settingNumber"))
        if value
    }

    for raw_device in payload:
        if not isinstance(raw_device, dict):
            continue

        unreachable = is_device_unreachable(raw_device)
        if not unreachable and not is_non_compliant(raw_device):
            continue

        hostname = str(pick(raw_device, "hostname", "hostName", "device", "deviceName", "name")).strip()
        hardware_type = str(pick(raw_device, "hardwareType", "deviceType", "type", "platform")).strip()
        management_ip = str(pick(raw_device, "managementIp", "managementIP", "mgmtIp", "mgmtIP", "ipAddress", "ip")).strip()
        site = str(pick(raw_device, "site", "location", "siteCode")).strip()
        if not (hostname and hardware_type and management_ip and site):
            continue

        device = ComplianceScanDevice.objects.using(db_alias).create(
            batch=batch,
            hostname=hostname,
            hardware_type=hardware_type,
            management_ip=management_ip,
            site=site,
            role=str(pick(raw_device, "role", default="")),
            comply_status=False,
            raw_payload=raw_device,
        )

        # Policy 0000 is a scanner connectivity signal, not a remediable policy.
        # It overrides all other findings because the device could not be checked.
        findings = [] if unreachable else scan_finding_rows(raw_device)
        for finding in findings:
            policy_setting = policy_settings.get(normalize_policy_id(finding["policy_id"]), {})
            ComplianceScanFinding.objects.using(db_alias).create(
                device=device,
                policy_id=finding["policy_id"],
                policy_title=str(policy_setting.get("title") or ""),
                policy_type=str(policy_setting.get("standard") or ""),
                policy_description=str(policy_setting.get("description") or ""),
                expected_config=str(policy_setting.get("settingPayload") or finding["payload"]),
                finding_payload=finding["payload"],
                raw_payload=finding["raw"],
            )

        configs = [] if unreachable else dedupe_policy_rows(normalize_keyed_payload(pick(raw_device, "actualConfig", "actualConfigs", "configSnapshot", "runningConfig", "rawConfig", "configuration", default=[])))
        for config in configs:
            ComplianceScanActualConfig.objects.using(db_alias).create(
                device=device,
                policy_id=config["policy_id"],
                current_config=config["payload"],
                config_payload=config["payload"],
                raw_payload=config["raw"],
            )

    return batch


def cleanup_duplicate_scan_policy_rows(dry_run: bool = True) -> dict[str, Any]:
    db_alias = scan_db_alias()
    summary: dict[str, Any] = {"databaseAlias": db_alias, "dryRun": dry_run, "findingRowsDeleted": 0, "actualConfigRowsDeleted": 0}

    for model, deleted_key, payload_field in (
        (ComplianceScanFinding, "findingRowsDeleted", "finding_payload"),
        (ComplianceScanActualConfig, "actualConfigRowsDeleted", "config_payload"),
    ):
        seen: dict[tuple[Any, str, str], int] = {}
        duplicate_ids: list[int] = []
        rows = model.objects.using(db_alias).order_by("device_id", "policy_id", "id").values("id", "device_id", "policy_id", payload_field, "raw_payload")
        for row in rows:
            key = (
                row["device_id"],
                normalize_policy_id(row["policy_id"]),
                str(row.get(payload_field) or "").strip(),
            )
            if key in seen:
                duplicate_ids.append(row["id"])
            else:
                seen[key] = row["id"]

        summary[deleted_key] = len(duplicate_ids)
        if duplicate_ids and not dry_run:
            model.objects.using(db_alias).filter(id__in=duplicate_ids).delete()

    return summary


def list_hcc_cleanup_tables() -> dict[str, Any]:
    db_alias = scan_db_alias()
    tables = []
    for table in HCC_CLEANUP_TABLES:
        row_count = table["model"].objects.using(db_alias).count()
        tables.append({
            "key": table["key"],
            "label": table["label"],
            "tableName": table["tableName"],
            "category": table["category"],
            "defaultSelected": table["defaultSelected"],
            "rowCount": row_count,
        })
    return {"databaseAlias": db_alias, "tables": tables}


def clear_hcc_tables(table_keys: list[str]) -> dict[str, Any]:
    db_alias = scan_db_alias()
    requested = {str(key).strip() for key in table_keys if str(key).strip()}
    allowed_by_key = {table["key"]: table for table in HCC_CLEANUP_TABLES}
    allowed_by_name = {table["tableName"]: table for table in HCC_CLEANUP_TABLES}
    selected = []
    invalid = []

    for key in requested:
        table = allowed_by_key.get(key) or allowed_by_name.get(key)
        if table:
            selected.append(table["key"])
        else:
            invalid.append(key)

    selected_keys = set(selected)
    cleared = []
    with transaction.atomic(using=db_alias):
        for table in HCC_CLEANUP_TABLES:
            if table["key"] not in selected_keys:
                continue
            queryset = table["model"].objects.using(db_alias).all()
            before_count = queryset.count()
            deleted_count, _ = queryset.delete()
            after_count = table["model"].objects.using(db_alias).count()
            cleared.append({
                "key": table["key"],
                "label": table["label"],
                "tableName": table["tableName"],
                "beforeCount": before_count,
                "deletedCount": deleted_count,
                "afterCount": after_count,
            })

    return {
        "databaseAlias": db_alias,
        "requested": list(requested),
        "invalid": invalid,
        "cleared": cleared,
        "tables": list_hcc_cleanup_tables()["tables"],
    }


ACTIVE_REMEDIATION_STATUSES = {"PENDING", "PENDINGAPPROVAL", "APPROVED", "QUEUED", "INPROGRESS", "PROCESSING"}


def request_status_is_active(record: HCCRequestRecord) -> bool:
    payload = record.payload if isinstance(record.payload, dict) else {}
    status = payload.get("status") or record.status
    return re.sub(r"[^A-Z0-9]", "", str(status or "").upper()) in ACTIVE_REMEDIATION_STATUSES


def active_remediation_reservations(records: list[HCCRequestRecord] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    source_records = records if records is not None else list(
        HCCRequestRecord.objects.using(scan_db_alias()).order_by("-updated_at", "-id")
    )
    reservations: dict[tuple[str, str], dict[str, Any]] = {}
    for record in source_records:
        if not request_status_is_active(record):
            continue
        payload = record.payload if isinstance(record.payload, dict) else {}
        devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
        for device in devices:
            if not isinstance(device, dict):
                continue
            hostname = str(device.get("hostname") or "").strip()
            findings = device.get("findings") if isinstance(device.get("findings"), list) else []
            for finding in findings:
                if not isinstance(finding, dict):
                    continue
                policy_id = normalize_policy_id(finding.get("id") or finding.get("policyId") or finding.get("templateKey"))
                if not hostname or not policy_id:
                    continue
                reservations.setdefault((hostname.lower(), policy_id), {
                    "ticketId": record.request_id,
                    "plannedStart": str(payload.get("plannedStart") or record.implementation_date or ""),
                    "status": str(payload.get("status") or record.status or ""),
                })
    return reservations


def latest_devices_for_frontend(reachability: str = "") -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    if not ComplianceScanBatch.objects.using(db_alias).exists():
        return []

    devices: list[dict[str, Any]] = []
    seen_hostnames: set[str] = set()
    policy_settings: dict[str, dict[str, Any]] = {}
    active_reservations = active_remediation_reservations()
    for record in PolicySettingRecord.objects.using(db_alias).order_by("id"):
        payload = policy_setting_payload(record)
        for value in (payload.get("id"), payload.get("settingNumber")):
            normalized = normalize_policy_id(value)
            if normalized:
                policy_settings[normalized] = payload

    device_rows = ComplianceScanDevice.objects.using(db_alias).select_related("batch").prefetch_related("findings", "actual_configs").order_by("-batch__consumed_at", "-id")
    for device in device_rows:
        hostname_key = device.hostname.strip().lower()
        if hostname_key in seen_hostnames:
            continue
        seen_hostnames.add(hostname_key)

        unreachable = is_device_unreachable(device.raw_payload or {})
        if reachability == "reachable" and unreachable:
            continue
        if reachability == "unreachable" and not unreachable:
            continue
        config_by_policy = {normalize_policy_id(config.policy_id): config.config_payload for config in device.actual_configs.all()}
        snapshot = find_device_snapshot(device.hostname)
        config_snapshot_path, config_snapshot_filename = snapshot if snapshot else ("", "")
        findings = []
        for finding in ([] if unreachable else device.findings.all()):
            policy_id = normalize_policy_id(finding.policy_id)
            policy_setting = policy_settings.get(policy_id, {})
            title = policy_setting.get("title") or finding.policy_title or finding.policy_id
            description = policy_setting.get("description") or finding.policy_description or policy_setting.get("standard") or ""
            expected_value = policy_setting.get("settingPayload") or finding.expected_config or finding.finding_payload
            current_value = config_by_policy.get(policy_id, "")
            rollback_plan = build_arista_reversion_plan(policy_id, current_value)
            findings.append({
                "id": policy_id,
                "templateKey": policy_id,
                "policyVariantId": policy_setting.get("id") or policy_id,
                "title": title,
                "standard": policy_setting.get("standard") or finding.policy_type or "Imported compliance scan",
                "description": description,
                "reason": "",
                "currentValue": current_value,
                "expectedValue": expected_value,
                "detectedAt": api_datetime(device.batch.consumed_at),
                "rollbackPlan": rollback_plan,
                "activeTicket": active_reservations.get((device.hostname.strip().lower(), policy_id)),
            })

        devices.append({
            "id": f"{device.hostname.lower().replace(' ', '-')}-{device.id}",
            "hostname": device.hostname,
            "role": device.role or "switch",
            "hardwareType": device.hardware_type,
            "managementIp": device.management_ip,
            "site": device.site,
            "lastScanned": api_datetime(device.batch.consumed_at),
            "complianceStatus": "Device Unreachable" if unreachable else "Non-Compliant",
            "configSnapshotPath": config_snapshot_path,
            "configSnapshotFilename": config_snapshot_filename,
            "findings": findings,
        })
    return devices


def policy_setting_payload(record: PolicySettingRecord) -> dict[str, Any]:
    payload = record.payload or {}
    return {
        **payload,
        "id": payload.get("id") or record.setting_number,
        "settingNumber": payload.get("settingNumber") or record.setting_number,
        "title": payload.get("title") or record.title,
        "settingPayload": payload.get("settingPayload") or record.setting_payload,
        "standard": payload.get("standard") or record.standard,
        "description": payload.get("description") or record.description,
        "updatedBy": payload.get("updatedBy") or record.updated_by,
        "createdAt": payload.get("createdAt") or api_datetime(record.created_at),
        "updatedAt": payload.get("updatedAt") or api_datetime(record.updated_at),
    }


def policy_setting_fields(payload: dict[str, Any]) -> dict[str, Any]:
    setting_number = str(payload.get("id") or payload.get("settingNumber") or "").strip()
    base_setting_number = str(payload.get("settingNumber") or setting_number).strip()
    return {
        "setting_number": setting_number,
        "title": str(payload.get("title") or setting_number),
        "setting_payload": str(payload.get("settingPayload") or ""),
        "standard": str(payload.get("standard") or ""),
        "description": str(payload.get("description") or ""),
        "updated_by": str(payload.get("updatedBy") or ""),
        "payload": {**payload, "id": setting_number, "settingNumber": base_setting_number},
    }


def list_policy_settings_for_frontend() -> list[dict[str, Any]]:
    return [policy_setting_payload(record) for record in PolicySettingRecord.objects.using(scan_db_alias()).order_by("setting_number", "id")]


def lookup_policy_setting(setting_number: str) -> dict[str, Any]:
    base_id = normalize_policy_id(setting_number)
    records = [
        record
        for record in PolicySettingRecord.objects.using(scan_db_alias()).order_by("id")
        if normalize_policy_id((record.payload or {}).get("settingNumber") or record.setting_number) == base_id
    ]
    variants = [policy_setting_payload(record) for record in records]
    next_variant = max((int(variant.get("variantNumber") or 1) for variant in variants), default=0) + 1
    variant_ids = {variant.get("id") for variant in variants} | {base_id}
    related_templates = [
        template_payload(record)
        for record in RemediationTemplateRecord.objects.using(scan_db_alias()).order_by("id")
        if record.policy_setting_id in variant_ids or normalize_policy_id(record.policy_setting_id) == base_id
    ]
    return {
        "settingNumber": base_id,
        "exists": bool(variants),
        "currentPolicy": variants[-1] if variants else None,
        "variants": variants,
        "templates": related_templates,
        "nextVariant": next_variant,
    }


def replace_policy_settings(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    PolicySettingRecord.objects.using(db_alias).all().delete()
    PolicySettingRecord.objects.using(db_alias).bulk_create([PolicySettingRecord(**policy_setting_fields(payload)) for payload in payloads if str(payload.get("id") or payload.get("settingNumber") or "").strip()])
    return list_policy_settings_for_frontend()


def upsert_policy_settings(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        for payload in payloads:
            base_id = normalize_policy_id(payload.get("settingNumber") or payload.get("id"))
            if not base_id:
                continue
            lookup = lookup_policy_setting(base_id)
            variants = lookup["variants"]
            expected_config = str(payload.get("settingPayload") or "").strip()
            if any(str(variant.get("settingPayload") or "").strip() == expected_config for variant in variants):
                raise ValueError(f"{base_id} already has a variant with the same expected configuration.")
            if variants and payload.get("confirmNewVariant") is not True:
                raise ValueError(f"Confirm that onboarding {base_id} creates a new policy variant.")

            variant_number = int(lookup["nextVariant"])
            variant_id = base_id if variant_number == 1 else f"{base_id}-V{variant_number}"
            variant_payload = {
                **payload,
                "id": variant_id,
                "settingNumber": base_id,
                "variantNumber": variant_number,
                "supersedesPolicyId": variants[-1].get("id") if variants else "",
            }
            PolicySettingRecord.objects.using(db_alias).create(**policy_setting_fields(variant_payload))
            proposed_template = payload.get("proposedTemplate")
            if not isinstance(proposed_template, dict):
                raise ValueError(f"A proposed fix template is required when onboarding {base_id}.")
            hardware_types = proposed_template.get("hardwareTypes")
            commands = proposed_template.get("implementationCommands")
            check_commands = proposed_template.get("prePostCheckCommands")
            if not isinstance(hardware_types, list) or not any(str(value).strip() for value in hardware_types):
                raise ValueError(f"Select at least one hardware type for the {base_id} proposed fix.")
            if not isinstance(commands, list) or not any(str(value).strip() for value in commands):
                raise ValueError(f"Add at least one implementation command for the {base_id} proposed fix.")
            if not isinstance(check_commands, list) or not any(str(value).strip() for value in check_commands):
                raise ValueError(f"Add at least one pre/post-check command for the {base_id} proposed fix.")

            template_key = f"{variant_id}-fix-{secrets.token_hex(4)}"
            template_data = {
                "key": template_key,
                "policySettingId": variant_id,
                "findingName": str(proposed_template.get("findingName") or payload.get("title") or base_id),
                "agreedSetting": expected_config,
                "standard": str(payload.get("standard") or ""),
                "hardwareTypes": [str(value).strip() for value in hardware_types if str(value).strip()],
                "implementationCommands": [str(value).strip() for value in commands if str(value).strip()],
                "prePostCheckCommands": [str(value).strip() for value in check_commands if str(value).strip()],
                "failureBehaviour": str(proposed_template.get("failureBehaviour") or "Stop and escalate to the network SME."),
                "approvalStatus": "Pending Approval",
            }
            RemediationTemplateRecord.objects.using(db_alias).create(**template_fields(template_data, template_key))
            request_id = f"FTR-{secrets.token_hex(4).upper()}"
            request_data = {
                "id": request_id,
                "templateKey": template_key,
                "findingName": template_data["findingName"],
                "hardwareType": ", ".join(template_data["hardwareTypes"]),
                "policySettingTitle": f"{variant_id} - {variant_payload.get('title') or base_id}",
                "requestor": str(payload.get("updatedBy") or "Developer"),
                "submitterComment": str(proposed_template.get("submitterComment") or "Policy onboarding with proposed remediation."),
                "status": "Pending Approval",
                "submittedAt": api_datetime(timezone.now()),
            }
            TemplateRequestRecord.objects.using(db_alias).create(**template_request_fields(request_data, request_id))
    return list_policy_settings_for_frontend()


def delete_policy_settings(setting_ids: list[str]) -> list[dict[str, Any]]:
    base_ids = {normalize_policy_id(setting_id) for setting_id in setting_ids if normalize_policy_id(setting_id)}
    db_alias = scan_db_alias()
    if base_ids:
        with transaction.atomic(using=db_alias):
            policies = list(PolicySettingRecord.objects.using(db_alias).all())
            policy_ids = {
                record.setting_number
                for record in policies
                if normalize_policy_id((record.payload or {}).get("settingNumber") or record.setting_number) in base_ids
            }
            templates = list(RemediationTemplateRecord.objects.using(db_alias).all())
            template_keys = {
                record.template_key
                for record in templates
                if record.policy_setting_id in policy_ids or normalize_policy_id(record.policy_setting_id) in base_ids
            }
            if template_keys:
                TemplateRequestRecord.objects.using(db_alias).filter(template_key__in=template_keys).delete()
                RemediationTemplateRecord.objects.using(db_alias).filter(template_key__in=template_keys).delete()
            if policy_ids:
                PolicySettingRecord.objects.using(db_alias).filter(setting_number__in=policy_ids).delete()
    return list_policy_settings_for_frontend()


def derive_policy_type(title: str, expected_config: str) -> str:
    text = f"{title} {expected_config}".lower()
    if re.search(r"password|secret|credential|username", text):
        return "Password Policy"
    if re.search(r"telnet|http|https|service|port|daemon", text):
        return "Unused / Insecure Services"
    if re.search(r"tacacs|aaa|authentication|authorization|accounting", text):
        return "Authentication Services"
    if "snmp" in text:
        return "SNMP"
    if re.search(r"syslog|logging|log ", text):
        return "Logging"
    if re.search(r"ntp|time", text):
        return "Time Synchronization"
    if "banner" in text:
        return "Banner"
    if re.search(r"acl|access-list|access group|access-group|control-plane", text):
        return "Access Control"
    if re.search(r"ospf|vrf|routing|route", text):
        return "Routing"
    return "General Policy"


def extract_policy_settings_from_docx(file_obj: Any) -> list[dict[str, Any]]:
    with zipfile.ZipFile(file_obj) as docx_file:
        document_xml = docx_file.read("word/document.xml")

    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    root = ElementTree.fromstring(document_xml)
    lines: list[str] = []
    for paragraph in root.findall(".//w:p", namespace):
        text = "".join(node.text or "" for node in paragraph.findall(".//w:t", namespace)).strip()
        if text:
            lines.append(re.sub(r"\s+", " ", text))

    policies: list[dict[str, Any]] = []
    policy_pattern = re.compile(r"\b([A-Za-z]{1,5})[-_\s]?(\d{1,4})\b")
    for index, line in enumerate(lines):
        match = policy_pattern.search(line)
        if not match:
            continue
        setting_number = f"{match.group(1).upper()}{int(match.group(2)):03d}"
        title = line.replace(match.group(0), "").strip(" :-") or setting_number
        context_lines = lines[index + 1:index + 5]
        expected_lines = [item for item in context_lines if re.search(r"must|exist|configured|disabled|enabled|below line", item, re.IGNORECASE)]
        expected_config = "\n".join(expected_lines) or "\n".join(context_lines[:2])
        policies.append({
            "id": setting_number,
            "settingNumber": setting_number,
            "title": title,
            "settingPayload": expected_config,
            "standard": derive_policy_type(title, expected_config),
            "description": "",
            "createdAt": api_datetime(timezone.now()),
        })

    deduped: dict[str, dict[str, Any]] = {}
    for policy in policies:
        deduped[policy["id"]] = policy
    return list(deduped.values())


def template_payload(record: RemediationTemplateRecord) -> dict[str, Any]:
    payload = record.payload or {}
    return {
        **payload,
        "key": payload.get("key") or record.template_key,
        "policySettingId": payload.get("policySettingId") or record.policy_setting_id,
        "findingName": payload.get("findingName") or record.finding_name,
        "agreedSetting": payload.get("agreedSetting") or record.agreed_setting,
        "standard": payload.get("standard") or record.standard,
        "hardwareTypes": payload.get("hardwareTypes") or record.hardware_types,
        "implementationCommands": payload.get("implementationCommands") or record.implementation_commands,
        "prePostCheckCommands": payload.get("prePostCheckCommands") if isinstance(payload.get("prePostCheckCommands"), list) else [],
        "failureBehaviour": payload.get("failureBehaviour") or record.failure_behaviour,
        "approvalStatus": payload.get("approvalStatus") or record.approval_status,
        "updatedAt": payload.get("updatedAt") or api_datetime(record.updated_at),
    }


def template_fields(payload: dict[str, Any], fallback_key: str) -> dict[str, Any]:
    template_key = str(payload.get("key") or fallback_key)
    return {
        "template_key": template_key,
        "policy_setting_id": str(payload.get("policySettingId") or ""),
        "finding_name": str(payload.get("findingName") or ""),
        "agreed_setting": str(payload.get("agreedSetting") or ""),
        "standard": str(payload.get("standard") or ""),
        "hardware_types": payload.get("hardwareTypes") if isinstance(payload.get("hardwareTypes"), list) else [],
        "implementation_commands": payload.get("implementationCommands") if isinstance(payload.get("implementationCommands"), list) else [],
        "failure_behaviour": str(payload.get("failureBehaviour") or ""),
        "approval_status": str(payload.get("approvalStatus") or "Pending Approval"),
        "payload": {**payload, "key": template_key},
    }


def list_templates_for_frontend() -> list[dict[str, Any]]:
    return [template_payload(record) for record in RemediationTemplateRecord.objects.using(scan_db_alias()).order_by("-updated_at", "-id")]


def replace_templates(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    RemediationTemplateRecord.objects.using(db_alias).all().delete()
    RemediationTemplateRecord.objects.using(db_alias).bulk_create([
        RemediationTemplateRecord(**template_fields(payload, f"template-{index}"))
        for index, payload in enumerate(payloads, start=1)
    ])
    return list_templates_for_frontend()


def template_request_payload(record: TemplateRequestRecord) -> dict[str, Any]:
    payload = record.payload or {}
    return {
        **payload,
        "id": payload.get("id") or record.request_id,
        "templateKey": payload.get("templateKey") or record.template_key,
        "findingName": payload.get("findingName") or record.finding_name,
        "hardwareType": payload.get("hardwareType") or record.hardware_type,
        "policySettingTitle": payload.get("policySettingTitle") or record.policy_setting_title,
        "requestor": payload.get("requestor") or record.requestor,
        "submitterComment": payload.get("submitterComment") or record.submitter_comment,
        "status": payload.get("status") or record.status,
        "reviewer": payload.get("reviewer") or record.reviewer,
        "reviewNote": payload.get("reviewNote") or record.review_note,
        "submittedAt": payload.get("submittedAt") or api_datetime(record.created_at),
    }


def template_request_fields(payload: dict[str, Any], fallback_id: str) -> dict[str, Any]:
    request_id = str(payload.get("id") or fallback_id)
    return {
        "request_id": request_id,
        "template_key": str(payload.get("templateKey") or ""),
        "finding_name": str(payload.get("findingName") or ""),
        "hardware_type": str(payload.get("hardwareType") or ""),
        "policy_setting_title": str(payload.get("policySettingTitle") or ""),
        "requestor": str(payload.get("requestor") or ""),
        "submitter_comment": str(payload.get("submitterComment") or ""),
        "status": str(payload.get("status") or "Pending Approval"),
        "reviewer": str(payload.get("reviewer") or ""),
        "review_note": str(payload.get("reviewNote") or ""),
        "payload": {**payload, "id": request_id},
    }


def list_template_requests_for_frontend() -> list[dict[str, Any]]:
    return [template_request_payload(record) for record in TemplateRequestRecord.objects.using(scan_db_alias()).order_by("-updated_at", "-id")]


def replace_template_requests(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    TemplateRequestRecord.objects.using(db_alias).all().delete()
    TemplateRequestRecord.objects.using(db_alias).bulk_create([
        TemplateRequestRecord(**template_request_fields(payload, f"request-{index}"))
        for index, payload in enumerate(payloads, start=1)
    ])
    return list_template_requests_for_frontend()


def hcc_request_payload(record: HCCRequestRecord) -> dict[str, Any]:
    payload = record.payload or {}
    implementation_time = getattr(record, "implementation_time", None)
    cr_ticket = str(getattr(record, "cr_ticket", "") or "").strip()
    return {
        **payload,
        "id": payload.get("id") or record.request_id,
        "crNumber": payload.get("crNumber") or cr_ticket or record.external_change_id,
        "requestor": payload.get("requestor") or record.requestor,
        "requestorRole": payload.get("requestorRole") or record.requestor_role,
        "plannedStart": payload.get("plannedStart") or format_implementation_time(implementation_time) or record.implementation_date,
        "plannedEnd": payload.get("plannedEnd") or "",
        "status": payload.get("status") or record.status,
        "implementationPlan": payload.get("implementationPlan") or record.implementation_plan,
        "backoutPlan": payload.get("backoutPlan") or record.backout_plan,
        "createdAt": payload.get("createdAt") or api_datetime(record.created_at),
    }


def inherited_request_id(record: HCCRequestRecord, *, required: bool = False) -> Any:
    cr_values = {
        str(value).strip()
        for value in (
            getattr(record, "cr_ticket", None),
            getattr(record, "external_change_id", None),
        )
        if value is not None and str(value).strip()
    }

    def valid_identifier(value: Any) -> bool:
        normalized = str(value).strip() if value is not None else ""
        return bool(normalized) and normalized not in cr_values

    # HCCRequestRecord uses Django multi-table inheritance in the portal. Read
    # the identifier from the concrete parent Request first so the shared HCC
    # request_id and the CR number can never be mistaken for the executor ID.
    for parent_link in record._meta.parents.values():
        if parent_link is None:
            continue
        try:
            parent_instance = getattr(record, parent_link.name, None)
        except Exception:
            parent_instance = None
        for field_name in ("id", "aoc_id"):
            parent_id = getattr(parent_instance, field_name, None)
            if valid_identifier(parent_id):
                return parent_id
    # This fallback supports deployments where the inherited fields are
    # exposed directly on the child instance rather than through request_ptr.
    for field_name in ("id", "aoc_id"):
        direct_id = getattr(record, field_name, None)
        if valid_identifier(direct_id):
            return direct_id
    if required:
        raise RuntimeError(
            f"HCC request row {record.request_id} cannot be queued because its parent Request id/aoc_id is empty or equals the CR number."
        )
    return None


def grouped_hcc_request_payload(records: list[HCCRequestRecord]) -> dict[str, Any]:
    if not records:
        raise ValueError("At least one HCC request row is required.")
    grouped_payload = hcc_request_payload(records[0])
    grouped_devices: list[dict[str, Any]] = []
    for record in records:
        row_payload = hcc_request_payload(record)
        row_devices = row_payload.get("devices") if isinstance(row_payload.get("devices"), list) else []
        parent_request_id = inherited_request_id(record)
        grouped_devices.extend(
            {**device, "parentRequestId": parent_request_id}
            for device in row_devices
            if isinstance(device, dict)
        )
    grouped = {
        **grouped_payload,
        "id": records[0].request_id,
        "devices": grouped_devices,
        "rollback": ticket_rollback_metadata(records[0].request_id, grouped_devices),
    }
    return attach_ticket_execution_evidence(grouped)


def queue_execution_mode(item: DeploymentQueueItem) -> str:
    return str((item.execution_plan or {}).get("executionMode") or "normal")


def queue_device_matches(device: dict[str, Any], *, device_id: Any = "", hostname: Any = "", management_ip: Any = "") -> bool:
    expected = {str(value).strip().lower() for value in (device_id, hostname, management_ip) if str(value or "").strip()}
    actual = {
        str(value).strip().lower()
        for value in (device.get("id"), device.get("deviceId"), device.get("parentRequestId"), device.get("hostname"), device.get("managementIp"))
        if str(value or "").strip()
    }
    return bool(expected.intersection(actual))


def queue_finding_matches(finding: dict[str, Any], policy_id: Any) -> bool:
    expected = normalize_policy_id(policy_id)
    return expected in {
        normalize_policy_id(finding.get("policyId")),
        normalize_policy_id(finding.get("policyUuid")),
        normalize_policy_id(finding.get("sourcePolicyId")),
        normalize_policy_id(finding.get("id")),
        normalize_policy_id(finding.get("templateKey")),
    }


def attach_ticket_execution_evidence(ticket: dict[str, Any]) -> dict[str, Any]:
    ticket_id = str(ticket.get("id") or "").strip()
    if not ticket_id:
        return ticket
    queue_items = list(
        DeploymentQueueItem.objects.using(scan_db_alias()).filter(ticket_id=ticket_id).order_by("-id")
    )
    normal_run = next(
        (item for item in queue_items if queue_execution_mode(item) not in {"manual-rollback", "policy-rollback", "developer-ad-hoc"}),
        None,
    )
    policy_rollbacks = [item for item in queue_items if queue_execution_mode(item) == "policy-rollback"]
    normal_devices = ((normal_run.execution_plan or {}).get("devices") or []) if normal_run else []

    enriched_devices: list[dict[str, Any]] = []
    for ticket_device in ticket.get("devices") or []:
        normal_device = next((device for device in normal_devices if queue_device_matches(
            device,
            device_id=ticket_device.get("parentRequestId") or ticket_device.get("deviceId") or ticket_device.get("id"),
            hostname=ticket_device.get("hostname"),
            management_ip=ticket_device.get("managementIp"),
        )), None)
        enriched_findings: list[dict[str, Any]] = []
        for ticket_finding in ticket_device.get("findings") or []:
            policy_id = normalize_policy_id(ticket_finding.get("id") or ticket_finding.get("templateKey"))
            executed_finding = next(
                (finding for finding in ((normal_device or {}).get("findings") or []) if queue_finding_matches(finding, policy_id)),
                None,
            )
            rollback_item = next((item for item in policy_rollbacks if any(
                queue_device_matches(
                    rollback_device,
                    device_id=ticket_device.get("parentRequestId") or ticket_device.get("deviceId") or ticket_device.get("id"),
                    hostname=ticket_device.get("hostname"),
                    management_ip=ticket_device.get("managementIp"),
                ) and any(queue_finding_matches(finding, policy_id) for finding in rollback_device.get("findings") or [])
                for rollback_device in (item.execution_plan or {}).get("devices") or []
            )), None)
            runtime_plan = (executed_finding or {}).get("runtimeRollbackPlan")
            rollback_commands = runtime_plan.get("commands") if isinstance(runtime_plan, dict) else []
            execution_status = str((executed_finding or {}).get("status") or "")
            rollback_available = bool(
                (executed_finding or {}).get("implementationAttempted")
                and execution_status in {"Executed", "Reversion Required"}
                and any(str(command).strip() for command in (rollback_commands or []))
                and rollback_item is None
            )
            if rollback_item is None:
                rollback_status = "Available" if rollback_available else "Unavailable"
                rollback_reason = "Live rollback commands are ready for this policy." if rollback_available else "This policy has no completed implementation with captured live rollback commands."
                rollback_queue_id = ""
            elif rollback_item.status in {"Queued", "Waiting", "Processing"}:
                rollback_status = "Queued"
                rollback_reason = f"Rollback is queued as {rollback_item.queue_id}."
                rollback_queue_id = rollback_item.queue_id
            elif rollback_item.status == "Complete":
                rollback_status = "Completed"
                rollback_reason = f"Rollback completed under {rollback_item.queue_id}."
                rollback_queue_id = rollback_item.queue_id
            else:
                rollback_status = "Failed"
                rollback_reason = rollback_item.last_error or f"Rollback {rollback_item.queue_id} did not complete."
                rollback_queue_id = rollback_item.queue_id
            enriched_findings.append({
                **ticket_finding,
                "executionStatus": execution_status,
                "executionReason": str((executed_finding or {}).get("reason") or ""),
                "implementationAttempted": bool((executed_finding or {}).get("implementationAttempted")),
                "runtimeRollbackPlan": runtime_plan,
                "rollbackCapturedAt": str((executed_finding or {}).get("rollbackCapturedAt") or ""),
                "policyRollback": {
                    "available": rollback_available,
                    "status": rollback_status,
                    "reason": rollback_reason,
                    "queueId": rollback_queue_id,
                },
            })
        enriched_devices.append({**ticket_device, "findings": enriched_findings})
    return {**ticket, "devices": enriched_devices}


def parse_implementation_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        parsed = dateparse.parse_datetime(text) or dateparse.parse_date(text)
        if parsed and not isinstance(parsed, datetime):
            parsed = datetime.combine(parsed, datetime.min.time())
        if not parsed:
            for pattern in ("%d %b %Y, %H:%M", "%d %b %Y, %I:%M %p", "%b %d, %Y, %H:%M", "%b %d, %Y, %I:%M %p", "%b %d, %Y %I:%M %p"):
                try:
                    parsed = datetime.strptime(text, pattern)
                    break
                except ValueError:
                    continue
    if not parsed:
        parsed = timezone.now()
    use_tz = bool(getattr(settings, "USE_TZ", False))
    if use_tz and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    elif not use_tz and timezone.is_aware(parsed):
        parsed = timezone.make_naive(parsed, timezone.get_default_timezone())
    return parsed


def format_implementation_time(value: Any) -> str:
    if not isinstance(value, datetime):
        return ""
    return api_datetime(value)


def get_current_datetime() -> datetime:
    if bool(getattr(settings, "USE_TZ", False)):
        return timezone.now()
    return datetime.now()


BASE_REQUEST_STATUS_MAP = {
    "PENDING": "PENDING",
    "PENDINGAPPROVAL": "PENDING",
    "APPROVED": "APPROVED",
    "QUEUED": "APPROVED",
    "REJECTED": "REJECTED",
    "INPROGRESS": "INPROGRESS",
    "PROCESSING": "INPROGRESS",
    "COMPLETE": "COMPLETED",
    "COMPLETED": "COMPLETED",
    "PARTIALLYCOMPLETE": "COMPLETED",
    "SKIPPED": "COMPLETED",
    "ROLLBACKCOMPLATED": "ROLLBACKCOMPLATED",
    "ROLLBACKCOMPLETED": "ROLLBACKCOMPLATED",
    "ROLLBACKFAILED": "ROLLBACKFAILED",
    "CANCELLED": "CANCELLED",
    "FAILED": "FAILED",
}


def base_request_status(status: Any) -> str:
    normalized = re.sub(r"[^A-Z0-9]", "", str(status or "PENDING").upper())
    try:
        return BASE_REQUEST_STATUS_MAP[normalized]
    except KeyError as exc:
        raise ValueError(f"Unsupported Base Request status: {status}") from exc


def hcc_request_fields(payload: dict[str, Any], fallback_id: str) -> dict[str, Any]:
    request_id = str(payload.get("id") or fallback_id)
    devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
    finding_count = sum(len(device.get("findings", [])) for device in devices if isinstance(device, dict))
    model_field_names = {field.name for field in HCCRequestRecord._meta.get_fields()}
    generated_id = generate_aoc_id("HCCFix")
    fields = {
        "id": generated_id,
        "aoc_id": generated_id,
        "request_id": request_id,
        "external_change_id": str(payload.get("crNumber") or ""),
        "requestor": str(payload.get("requestor") or ""),
        "requestor_role": str(payload.get("requestorRole") or ""),
        "implementation_date": str(payload.get("plannedStart") or ""),
        "status": base_request_status(payload.get("status") or "PENDING"),
        "device_count": len(devices),
        "finding_count": finding_count,
        "implementation_plan": str(payload.get("implementationPlan") or ""),
        "backout_plan": str(payload.get("backoutPlan") or ""),
        "payload": {**payload, "id": request_id},
    }
    if "created_at" in model_field_names:
        fields["created_at"] = get_current_datetime()
    approval_field_name = next((name for name in ("approvals_required", "required_approvals") if name in model_field_names), None)
    if approval_field_name:
        fields[approval_field_name] = RequiredApprovals.objects.get(workflow__name="HCCFix")  # noqa: F405
    if any(field.name == "implementation_time" for field in HCCRequestRecord._meta.fields):
        fields["implementation_time"] = parse_implementation_time(payload.get("implementationTime") or payload.get("plannedStart"))
    if "automation_provider" in model_field_names:
        fields["automation_provider"] = "nornir"
    if "device" in model_field_names:
        hostname = str((devices[0] if devices and isinstance(devices[0], dict) else {}).get("hostname") or "").strip()
        if not hostname:
            raise ValueError("A device hostname is required to populate the inherited Request.device field.")
        fields["device"] = Device.objects.get(hostname=hostname)
    return fields


def list_tickets_for_frontend() -> list[dict[str, Any]]:
    grouped_records: dict[str, list[HCCRequestRecord]] = {}
    for record in HCCRequestRecord.objects.using(scan_db_alias()).order_by("-updated_at", "-id"):
        grouped_records.setdefault(record.request_id, []).append(record)
    return [grouped_hcc_request_payload(records) for records in grouped_records.values()]


class TicketValidationError(ValueError):
    pass


def ticket_integrity_error_details(error: Exception) -> dict[str, Any]:
    database_code = error.args[0] if error.args and isinstance(error.args[0], int) else None
    database_message = str(error.args[1] if len(error.args) > 1 else error)
    duplicate_match = re.search(r"Duplicate entry '(.+)' for key '([^']+)'", database_message, re.IGNORECASE)
    duplicate_value = duplicate_match.group(1) if duplicate_match else ""
    constraint = duplicate_match.group(2) if duplicate_match else ""
    model_field = ""

    if constraint.upper() == "PRIMARY" or constraint.upper().endswith(".PRIMARY"):
        model_field = HCCRequestRecord._meta.pk.name
    elif constraint:
        normalized_constraint = constraint.rsplit(".", 1)[-1]
        model_field = next(
            (
                field.name
                for field in HCCRequestRecord._meta.fields
                if field.name == normalized_constraint or field.column == normalized_constraint
            ),
            normalized_constraint,
        )

    detail_parts = ["The database rejected a duplicate value"]
    if duplicate_value:
        detail_parts.append(f"'{duplicate_value}'")
    if model_field:
        detail_parts.append(f"for field '{model_field}'")
    if constraint:
        detail_parts.append(f"using constraint '{constraint}'")
    detail_parts.append(f"in table '{HCCRequestRecord._meta.db_table}'.")

    return {
        "reason": " ".join(detail_parts),
        "databaseCode": database_code,
        "databaseMessage": database_message,
        "table": HCCRequestRecord._meta.db_table,
        "field": model_field,
        "constraint": constraint,
        "duplicateValue": duplicate_value,
    }


def generate_ticket_id() -> str:
    """Return a human-readable ID; uniqueness is enforced again by the database."""
    current_time = timezone.now()
    if timezone.is_aware(current_time):
        current_time = timezone.localtime(current_time)
    date_part = current_time.strftime("%Y%m%d")
    return f"TKT-{date_part}-{secrets.token_hex(3).upper()}"


def replace_tickets(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        HCCRequestRecord.objects.using(db_alias).all().delete()
        for index, payload in enumerate(payloads, start=1):
            request_id = str(payload.get("id") or f"request-{index}")
            devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
            for device in devices:
                row_payload = {**payload, "id": request_id, "devices": [device]}
                HCCRequestRecord.objects.using(db_alias).create(**hcc_request_fields(row_payload, request_id))
    return list_tickets_for_frontend()


def enrich_ticket_reversion_plans(payload: dict[str, Any]) -> dict[str, Any]:
    devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
    enriched_devices: list[dict[str, Any]] = []
    plan_sections: list[str] = []
    for raw_device in devices:
        if not isinstance(raw_device, dict):
            continue
        hostname = str(raw_device.get("hostname") or "Unknown device")
        findings = raw_device.get("findings") if isinstance(raw_device.get("findings"), list) else []
        enriched_findings: list[dict[str, Any]] = []
        for raw_finding in findings:
            if not isinstance(raw_finding, dict):
                continue
            policy_id = normalize_policy_id(raw_finding.get("id") or raw_finding.get("policyId") or raw_finding.get("templateKey"))
            rollback_plan = build_arista_reversion_plan(policy_id, raw_finding.get("currentValue"))
            enriched_finding = {**raw_finding, "rollbackPlan": rollback_plan}
            enriched_findings.append(enriched_finding)
            if rollback_plan and rollback_plan.get("available"):
                commands = "\n".join(f"  {index}. {command}" for index, command in enumerate(rollback_plan.get("commands") or [], start=1))
                plan_sections.append(f"{hostname} / {policy_id}: {rollback_plan.get('title')}\n{commands}")
        enriched_devices.append({**raw_device, "findings": enriched_findings})
    return {
        **payload,
        "devices": enriched_devices,
        "backoutPlan": "\n\n".join(plan_sections) or str(payload.get("backoutPlan") or ""),
    }


def active_ticket_conflicts(payload: dict[str, Any], records: list[HCCRequestRecord]) -> list[dict[str, Any]]:
    reservations = active_remediation_reservations(records)
    conflicts: list[dict[str, Any]] = []
    devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
    for device in devices:
        if not isinstance(device, dict):
            continue
        hostname = str(device.get("hostname") or "").strip()
        findings = device.get("findings") if isinstance(device.get("findings"), list) else []
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            policy_id = normalize_policy_id(finding.get("id") or finding.get("policyId") or finding.get("templateKey"))
            reservation = reservations.get((hostname.lower(), policy_id))
            if reservation:
                conflicts.append({"hostname": hostname, "policyId": policy_id, **reservation})
    return conflicts


def upsert_ticket(payload: dict[str, Any]) -> dict[str, Any]:
    # POST callers do not own request IDs. Generate one here so every client uses
    # the same source of truth and cannot accidentally overwrite another request.
    if str(payload.get("id") or "").strip():
        raise TicketValidationError("Ticket id is generated by the backend and must not be submitted")
    request_id = generate_ticket_id()
    while HCCRequestRecord.objects.using(scan_db_alias()).filter(request_id=request_id).exists():
        request_id = generate_ticket_id()
    devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
    if not devices:
        raise TicketValidationError("Select at least one device finding.")
    # HCCFix requests do not have a separate ticket approval stage. Creation
    # places the request in the releasable state; Release still requires a CR.
    payload = {**payload, "status": "Approved"}
    payload = enrich_ticket_reversion_plans(payload)
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        hostnames = {
            str(device.get("hostname") or "").strip()
            for device in payload["devices"]
            if isinstance(device, dict) and str(device.get("hostname") or "").strip()
        }
        # Serialize ticket creation per scanned device, including when the HCC
        # request table is initially empty and therefore has no row to lock.
        list(
            ComplianceScanDevice.objects.using(db_alias)
            .select_for_update()
            .filter(hostname__in=hostnames)
            .values_list("id", flat=True)
        )
        locked_records = list(HCCRequestRecord.objects.using(db_alias).select_for_update().all())
        conflicts = active_ticket_conflicts(payload, locked_records)
        if conflicts:
            conflict = conflicts[0]
            planned_start = f" for {conflict['plannedStart']}" if conflict.get("plannedStart") else ""
            raise TicketValidationError(
                f"{conflict['policyId']} on {conflict['hostname']} is already scheduled{planned_start} under ticket {conflict['ticketId']}."
            )
        for device in devices:
            enriched_device = next(
                (candidate for candidate in payload["devices"] if candidate.get("hostname") == device.get("hostname")),
                device,
            )
            row_payload = {**payload, "id": request_id, "devices": [enriched_device]}
            HCCRequestRecord.objects.using(db_alias).create(**hcc_request_fields(row_payload, request_id))
    records = list(HCCRequestRecord.objects.using(db_alias).filter(request_id=request_id).order_by("id"))
    return grouped_hcc_request_payload(records)


def set_ticket_status(ticket_id: str, status: str) -> dict[str, Any]:
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        records = list(HCCRequestRecord.objects.using(db_alias).select_for_update().filter(request_id=ticket_id).order_by("id"))
        if not records:
            raise ValueError(f"Request {ticket_id} was not found")
        for record in records:
            record.status = base_request_status(status)
            record.payload = {**record.payload, "status": status}
            record.save(using=db_alias)
        if str(status).strip().lower() == "cancelled":
            DeploymentQueueItem.objects.using(db_alias).filter(
                ticket_id=ticket_id,
                status__in=["Queued", "Waiting", "Processing"],
            ).update(status="Aborted", completed_at=timezone.now(), last_error="Aborted by user.")
    return grouped_hcc_request_payload(records)


def abort_ticket_deployment(ticket_id: str) -> dict[str, Any] | None:
    set_ticket_status(ticket_id, "Cancelled")
    item = (
        DeploymentQueueItem.objects.using(scan_db_alias())
        .filter(ticket_id=ticket_id)
        .order_by("-queued_at", "-id")
        .first()
    )
    return serialize_deployment_queue_item(item) if item else None


def update_hcc_request_payload_status(request_id: str, payload: dict[str, Any], status: str) -> None:
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        records = list(HCCRequestRecord.objects.using(db_alias).select_for_update().filter(request_id=request_id))
        for record in records:
            record.status = base_request_status(status)
            record.payload = {**record.payload, "status": status}
            record.save(using=db_alias)


def serialize_deployment_queue_item(item: DeploymentQueueItem) -> dict[str, Any]:
    device_count = len(item.execution_plan.get("devices", [])) if isinstance(item.execution_plan, dict) else 0
    policy_count = sum(
        len(device.get("findings", []))
        for device in item.execution_plan.get("devices", [])
        if isinstance(device, dict)
    ) if isinstance(item.execution_plan, dict) else 0
    executor_response = None
    if item.result_payload:
        try:
            executor_response = get_cached_executor_response(item.ticket_id)
        except Exception as exc:
            # Queue history must remain readable even when an older record does
            # not contain enough parent-request data to reconstruct its payload.
            executor_response = {
                "ticketId": item.ticket_id,
                "capturedAt": api_datetime(item.completed_at or item.started_at or item.queued_at),
                "crNumber": str(item.ticket_payload.get("cr_ticket") or item.ticket_payload.get("crNumber") or ""),
                "requestPayload": None,
                "response": item.result_payload,
                "retrievalError": str(exc),
            }
    return {
        "queueId": item.queue_id,
        "ticketId": item.ticket_id,
        "status": item.status,
        "priority": item.priority,
        "queuedBy": item.ticket_payload.get("queuedBy", ""),
        "deviceCount": device_count,
        "policyCount": policy_count,
        "queuedAt": api_datetime(item.queued_at),
        "availableAt": api_datetime(item.available_at),
        "lockedAt": api_datetime(item.locked_at) if item.locked_at else "",
        "lockedBy": item.locked_by,
        "startedAt": api_datetime(item.started_at) if item.started_at else "",
        "completedAt": api_datetime(item.completed_at) if item.completed_at else "",
        "nextExecutionAt": api_datetime(item.available_at) if item.status == "Waiting" else "",
        "attemptCount": item.attempt_count,
        "lastError": item.last_error,
        "ticket": item.ticket_payload,
        "executionPlan": item.execution_plan,
        "result": item.result_payload,
        "executorResponse": executor_response,
    }


def list_deployment_queue_for_frontend() -> list[dict[str, Any]]:
    status_order = {"Processing": 0, "Waiting": 1, "Queued": 2, "Failed": 3, "Aborted": 3, "Skipped": 3, "Complete": 3}
    items = [
        serialize_deployment_queue_item(item)
        for item in DeploymentQueueItem.objects.using(scan_db_alias()).order_by("priority", "queued_at", "id")[:200]
    ]
    return sorted(items, key=lambda item: (status_order.get(str(item.get("status")), 3), item.get("priority", 100), item.get("queuedAt", "")))


def list_deployment_worker_heartbeats() -> list[dict[str, Any]]:
    workers_by_id: dict[str, dict[str, Any]] = {}
    activity_items = list(
        DeploymentQueueItem.objects.using(scan_db_alias())
        .exclude(locked_by="")
        .order_by("-updated_at", "-id")[:500]
    )
    processed_counts: dict[str, int] = {}
    for item in activity_items:
        worker_id = str(item.locked_by or "").strip()
        if not worker_id:
            continue
        processed_counts[worker_id] = processed_counts.get(worker_id, 0) + 1
        if worker_id in workers_by_id:
            continue
        last_seen = item.completed_at or item.started_at or item.locked_at or item.updated_at
        if item.status == "Processing":
            worker_status = "Processing"
            detail = f"Processing {item.queue_id}."
        elif item.status == "Failed":
            worker_status = "Error"
            detail = item.last_error or f"Last deployment {item.queue_id} failed."
        else:
            worker_status = "Idle"
            detail = f"Last deployment {item.queue_id} finished with status {item.status}."
        workers_by_id[worker_id] = {
            "workerId": worker_id,
            "status": worker_status,
            "lastSeenAt": api_datetime(last_seen),
            "detail": detail,
            "processedCount": 0,
            "lastQueueId": item.queue_id,
        }

    for worker_id, processed_count in processed_counts.items():
        workers_by_id[worker_id]["processedCount"] = processed_count

    directory = deployment_worker_heartbeat_dir()
    if directory.exists():
        for heartbeat_file in directory.glob("*.json"):
            try:
                payload = json.loads(heartbeat_file.read_text(encoding="utf-8"))
            except Exception:
                payload = {"workerId": heartbeat_file.stem, "status": "Unreadable", "lastSeenAt": ""}
            worker_id = str(payload.get("workerId") or heartbeat_file.stem)
            database_worker = workers_by_id.get(worker_id, {})
            workers_by_id[worker_id] = {
                "workerId": worker_id,
                "status": str(payload.get("status") or database_worker.get("status") or "Unknown"),
                "lastSeenAt": str(payload.get("lastSeenAt") or database_worker.get("lastSeenAt") or ""),
                "detail": str(payload.get("detail") or database_worker.get("detail") or ""),
                "processedCount": max(int(payload.get("processedCount") or 0), int(database_worker.get("processedCount") or 0)),
                "lastQueueId": str(payload.get("lastQueueId") or database_worker.get("lastQueueId") or ""),
            }
    return sorted(workers_by_id.values(), key=lambda worker: worker.get("workerId", ""))


def _runtime_rollback_findings(queue_item: DeploymentQueueItem | None) -> list[tuple[dict[str, Any], dict[str, Any], list[str]]]:
    if queue_item is None:
        return []
    rows: list[tuple[dict[str, Any], dict[str, Any], list[str]]] = []
    for device in (queue_item.execution_plan or {}).get("devices") or []:
        for finding in device.get("findings") or []:
            rollback_plan = finding.get("runtimeRollbackPlan") if isinstance(finding, dict) else None
            commands = rollback_plan.get("commands") if isinstance(rollback_plan, dict) else []
            clean_commands = [str(command).strip() for command in (commands or []) if str(command).strip()]
            if finding.get("implementationAttempted") and clean_commands:
                rows.append((device, finding, clean_commands))
    return rows


def ticket_rollback_metadata(ticket_id: str, devices: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    queue_items = list(
        DeploymentQueueItem.objects.using(scan_db_alias())
        .filter(ticket_id=ticket_id)
        .order_by("-completed_at", "-id")
    )
    rollback_active = next(
        (
            item for item in queue_items
            if (item.execution_plan or {}).get("executionMode") == "manual-rollback"
            and item.status in {"Queued", "Waiting", "Processing"}
        ),
        None,
    )
    rollback_completed = next(
        (
            item for item in queue_items
            if (item.execution_plan or {}).get("executionMode") == "manual-rollback"
            and item.status == "Complete"
            and item.completed_at is not None
        ),
        None,
    )
    normal_run = next(
        (
            item for item in queue_items
            if (item.execution_plan or {}).get("executionMode") != "manual-rollback"
            and item.completed_at is not None
            and bool(_runtime_rollback_findings(item))
        ),
        None,
    )
    rollback_commands = [command for _device, _finding, commands in _runtime_rollback_findings(normal_run) for command in commands]
    if normal_run is None:
        return {"available": False, "reason": "Rollback becomes available after implementation has executed.", "commandCount": len(rollback_commands)}
    expires_at = normal_run.completed_at + timedelta(hours=24)
    expired = timezone.now() > expires_at
    if rollback_completed:
        reason = f"Rollback was completed by {rollback_completed.queue_id}."
    elif rollback_active:
        reason = f"Rollback is already queued as {rollback_active.queue_id}."
    elif not rollback_commands:
        reason = "No saved rollback commands are available for this request."
    elif expired:
        reason = "The 24-hour rollback window has expired."
    else:
        reason = "Rollback is available for 24 hours after implementation completed."
    return {
        "available": not rollback_completed and not rollback_active and bool(rollback_commands) and not expired,
        "reason": reason,
        "executedAt": api_datetime(normal_run.completed_at),
        "expiresAt": api_datetime(expires_at),
        "commandCount": len(rollback_commands),
        "queueId": rollback_active.queue_id if rollback_active else "",
    }


def enqueue_ticket_rollback(ticket_id: str, cr_ticket: str, actor: str = "Current User") -> dict[str, Any]:
    db_alias = scan_db_alias()
    cr_ticket = str(cr_ticket or "").strip()
    if not cr_ticket:
        raise ValueError("CR number is required before initiating rollback.")
    with transaction.atomic(using=db_alias):
        records = list(
            HCCRequestRecord.objects.using(db_alias).select_for_update()
            .filter(request_id=ticket_id).order_by("id")
        )
        if not records:
            raise ValueError(f"Request {ticket_id} was not found")
        try:
            HCCRequestRecord._meta.get_field("cr_ticket")
        except FieldDoesNotExist as exc:
            raise RuntimeError("HCCRequestRecord must inherit the Request.cr_ticket field before rollback can be queued.") from exc
        grouped = grouped_hcc_request_payload(records)
        eligibility = ticket_rollback_metadata(ticket_id, grouped.get("devices") or [])
        if not eligibility.get("available"):
            raise ValueError(str(eligibility.get("reason") or "Rollback is not available."))

        normal_run = next(
            item for item in DeploymentQueueItem.objects.using(db_alias).filter(ticket_id=ticket_id).order_by("-completed_at", "-id")
            if (item.execution_plan or {}).get("executionMode") != "manual-rollback" and _runtime_rollback_findings(item)
        )
        rollback_by_device: dict[str, dict[str, Any]] = {}
        for device, finding, commands in _runtime_rollback_findings(normal_run):
            device_key = str(device.get("hostname") or device.get("managementIp") or device.get("id"))
            rollback_device = rollback_by_device.setdefault(device_key, {
                "id": device.get("id"),
                "hostname": device.get("hostname"),
                "managementIp": device.get("managementIp"),
                "hardwareType": device.get("hardwareType"),
                "findings": [],
            })
            rollback_device["findings"].append({
                "policyId": normalize_policy_id(finding.get("policyId") or finding.get("policyUuid")),
                "title": f"Rollback {finding.get('title') or finding.get('policyId') or 'policy'}",
                "status": "Pending Execution",
                "reason": "Manual rollback requested within the 24-hour window using the live pre-change state.",
                "implementationCommands": commands,
                "prePostCheckCommands": [],
            })
        rollback_devices = list(rollback_by_device.values())
        if not rollback_devices:
            raise ValueError("No saved rollback commands are available for this request.")

        now = timezone.now()
        for record in records:
            inherited_request_id(record, required=True)
            setattr(record, "cr_ticket", cr_ticket)
            record.status = base_request_status("In Progress")
            record.payload = {**record.payload, "crNumber": cr_ticket, "cr_ticket": cr_ticket, "status": "In Progress"}
            record.save(using=db_alias)
        ticket_payload = {
            **grouped,
            "crNumber": cr_ticket,
            "cr_ticket": cr_ticket,
            "status": "In Progress",
            "queuedBy": actor,
            "executionMode": "manual-rollback",
            "rollback": {
                **eligibility,
                "available": False,
                "reason": "Rollback has been queued.",
            },
        }
        execution_plan = {
            "ticketId": ticket_id,
            "cr_ticket": cr_ticket,
            "executionMode": "manual-rollback",
            "devices": rollback_devices,
        }
        item = DeploymentQueueItem.objects.using(db_alias).create(
            queue_id=f"RBQ-{now.strftime('%Y%m%d%H%M%S')}-{ticket_id}",
            ticket_id=ticket_id,
            ticket_payload=ticket_payload,
            execution_plan=execution_plan,
            status="Queued",
            queued_at=now,
            available_at=now,
        )
        item.ticket_payload["rollback"]["queueId"] = item.queue_id
        item.ticket_payload["rollback"]["reason"] = f"Rollback is queued as {item.queue_id}."
        item.save(using=db_alias, update_fields=["ticket_payload", "updated_at"])
        return serialize_deployment_queue_item(item)


def enqueue_policy_rollback(
    ticket_id: str,
    *,
    device_id: str = "",
    hostname: str = "",
    policy_id: str,
    cr_ticket: str,
    actor: str = "Current User",
) -> dict[str, Any]:
    db_alias = scan_db_alias()
    cr_ticket = str(cr_ticket or "").strip()
    policy_id = normalize_policy_id(policy_id)
    if not cr_ticket:
        raise ValueError("CR number is required before initiating rollback.")
    if not policy_id:
        raise ValueError("Policy ID is required before initiating rollback.")
    if not str(device_id or hostname).strip():
        raise ValueError("Device ID or hostname is required before initiating rollback.")

    with transaction.atomic(using=db_alias):
        records = list(
            HCCRequestRecord.objects.using(db_alias).select_for_update()
            .filter(request_id=ticket_id).order_by("id")
        )
        if not records:
            raise ValueError(f"Request {ticket_id} was not found")
        queue_items = list(
            DeploymentQueueItem.objects.using(db_alias).select_for_update()
            .filter(ticket_id=ticket_id).order_by("-id")
        )
        existing = next((item for item in queue_items if queue_execution_mode(item) == "policy-rollback" and any(
            queue_device_matches(device, device_id=device_id, hostname=hostname)
            and any(queue_finding_matches(finding, policy_id) for finding in device.get("findings") or [])
            for device in (item.execution_plan or {}).get("devices") or []
        )), None)
        if existing is not None:
            raise ValueError(f"Rollback for {hostname or device_id} / {policy_id} already exists as {existing.queue_id} with status {existing.status}.")

        normal_run = next((item for item in queue_items if queue_execution_mode(item) not in {"manual-rollback", "policy-rollback", "developer-ad-hoc"}), None)
        if normal_run is None:
            raise ValueError("No completed deployment evidence is available for this request.")
        source_device = next((device for device in (normal_run.execution_plan or {}).get("devices") or [] if queue_device_matches(
            device, device_id=device_id, hostname=hostname
        )), None)
        if source_device is None:
            raise ValueError(f"No deployment evidence was found for device {hostname or device_id}.")
        source_finding = next((finding for finding in source_device.get("findings") or [] if queue_finding_matches(finding, policy_id)), None)
        if source_finding is None:
            raise ValueError(f"No deployment evidence was found for policy {policy_id} on {hostname or device_id}.")
        rollback_plan = source_finding.get("runtimeRollbackPlan") if isinstance(source_finding, dict) else None
        commands = rollback_plan.get("commands") if isinstance(rollback_plan, dict) else []
        commands = [str(command).strip() for command in (commands or []) if str(command).strip()]
        if not source_finding.get("implementationAttempted") or source_finding.get("status") not in {"Executed", "Reversion Required"}:
            raise ValueError("This policy was not implemented, so it cannot be rolled back.")
        if not commands:
            raise ValueError("No live rollback commands were captured for this policy.")

        matching_record = next((record for record in records if str(inherited_request_id(record) or "") == str(source_device.get("id") or "")), records[0])
        inherited_request_id(matching_record, required=True)
        if hasattr(matching_record, "cr_ticket"):
            setattr(matching_record, "cr_ticket", cr_ticket)
        matching_record.payload = {**matching_record.payload, "crNumber": cr_ticket, "cr_ticket": cr_ticket}
        matching_record.save(using=db_alias)

        grouped = grouped_hcc_request_payload(records)
        now = timezone.now()
        rollback_finding = {
            "policyId": policy_id,
            "sourcePolicyId": policy_id,
            "title": f"Rollback {source_finding.get('title') or policy_id}",
            "status": "Pending Execution",
            "reason": "Per-policy rollback requested using the live configuration captured immediately before implementation.",
            "implementationCommands": commands,
            "prePostCheckCommands": [],
            "runtimeRollbackPlan": rollback_plan,
        }
        rollback_device = {
            "id": source_device.get("id"),
            "deviceId": device_id,
            "hostname": source_device.get("hostname") or hostname,
            "managementIp": source_device.get("managementIp"),
            "hardwareType": source_device.get("hardwareType"),
            "findings": [rollback_finding],
        }
        execution_plan = {
            "ticketId": ticket_id,
            "cr_ticket": cr_ticket,
            "executionMode": "policy-rollback",
            "sourceQueueId": normal_run.queue_id,
            "devices": [rollback_device],
        }
        item = DeploymentQueueItem.objects.using(db_alias).create(
            queue_id=f"PRBQ-{now.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}",
            ticket_id=ticket_id,
            ticket_payload={**grouped, "crNumber": cr_ticket, "cr_ticket": cr_ticket, "queuedBy": actor, "executionMode": "policy-rollback"},
            execution_plan=execution_plan,
            status="Queued",
            queued_at=now,
            available_at=now,
        )
        return serialize_deployment_queue_item(item)


def enqueue_ticket_for_deployment(ticket_id: str, cr_ticket: str, actor: str = "Current User") -> dict[str, Any]:
    db_alias = scan_db_alias()
    cr_ticket = str(cr_ticket or "").strip()
    if not cr_ticket:
        raise ValueError("CR number is required before releasing a request.")

    with transaction.atomic(using=db_alias):
        hcc_requests = list(
            HCCRequestRecord.objects.using(db_alias)
            .select_for_update()
            .filter(request_id=ticket_id)
            .order_by("id")
        )
        if not hcc_requests:
            raise ValueError(f"Request {ticket_id} was not found")
        try:
            HCCRequestRecord._meta.get_field("cr_ticket")
        except FieldDoesNotExist as exc:
            raise RuntimeError("HCCRequestRecord must inherit the Request.cr_ticket field before deployment can be queued.") from exc

        existing = DeploymentQueueItem.objects.using(db_alias).filter(ticket_id=ticket_id, status__in=["Queued", "Waiting", "Processing"]).order_by("-queued_at").first()
        if existing:
            return serialize_deployment_queue_item(existing)

        for hcc_request in hcc_requests:
            inherited_request_id(hcc_request, required=True)
            setattr(hcc_request, "cr_ticket", cr_ticket)
            hcc_request.status = base_request_status("Queued")
            hcc_request.payload = {
                **hcc_request.payload,
                "crNumber": cr_ticket,
                "cr_ticket": cr_ticket,
                "status": "Queued",
            }
            hcc_request.save(using=db_alias)

        now = timezone.now()
        queue_id = f"DQ-{now.strftime('%Y%m%d%H%M%S')}-{ticket_id}"
        ticket_payload = {
            **grouped_hcc_request_payload(hcc_requests),
            "crNumber": cr_ticket,
            "cr_ticket": cr_ticket,
            "status": "Queued",
            "queuedBy": actor,
        }
        execution_plan = build_deployment_execution_plan(ticket_payload)
        item = DeploymentQueueItem.objects.using(db_alias).create(
            queue_id=queue_id,
            ticket_id=ticket_id,
            ticket_payload=ticket_payload,
            execution_plan=execution_plan,
            status="Queued",
            queued_at=now,
            available_at=now,
        )
        return serialize_deployment_queue_item(item)


def find_latest_device_for_ticket(ticket_device: dict[str, Any], latest_devices: list[dict[str, Any]]) -> dict[str, Any] | None:
    device_id = str(ticket_device.get("deviceId") or "").strip()
    hostname = str(ticket_device.get("hostname") or "").strip().lower()
    return next(
        (
            device for device in latest_devices
            if str(device.get("id") or "") == device_id or str(device.get("hostname") or "").strip().lower() == hostname
        ),
        None,
    )


def list_approved_templates() -> list[dict[str, Any]]:
    return [
        record.payload
        for record in RemediationTemplateRecord.objects.using(scan_db_alias()).all()
        if record.payload.get("approvalStatus") == "Approved"
    ]


def template_matches_queue_finding(template: dict[str, Any], ticket_device: dict[str, Any], finding: dict[str, Any]) -> bool:
    hardware_type = str(ticket_device.get("hardwareType") or "")
    if hardware_type not in template.get("hardwareTypes", []):
        return False
    policy_variant_id = str(finding.get("policyVariantId") or "").strip()
    if policy_variant_id:
        return str(template.get("policySettingId") or "").strip() == policy_variant_id
    finding_refs = {
        normalize_policy_id(finding.get("id")),
        normalize_policy_id(finding.get("templateKey")),
    }
    template_refs = {
        normalize_policy_id(template.get("key")),
        normalize_policy_id(template.get("policySettingId")),
    }
    return bool(finding_refs.intersection(template_refs))


def resolve_queue_template(ticket_device: dict[str, Any], finding: dict[str, Any], templates: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((template for template in templates if template_matches_queue_finding(template, ticket_device, finding)), None)


def build_deployment_execution_plan(ticket_payload: dict[str, Any]) -> dict[str, Any]:
    latest_devices = latest_devices_for_frontend()
    templates = list_approved_templates()
    planned_devices: list[dict[str, Any]] = []
    is_ad_hoc = ticket_payload.get("executionMode") == "developer-ad-hoc"

    for ticket_device in ticket_payload.get("devices", []):
        latest_device = find_latest_device_for_ticket(ticket_device, latest_devices)
        latest_findings_by_ref = {
            normalize_policy_id(ref): finding
            for finding in (latest_device.get("findings", []) if latest_device else [])
            for ref in (finding.get("id"), finding.get("templateKey"))
            if ref
        }
        latest_finding_refs = {
            normalize_policy_id(ref)
            for finding in (latest_device.get("findings", []) if latest_device else [])
            for ref in (finding.get("id"), finding.get("templateKey"))
            if ref
        }
        planned_findings: list[dict[str, Any]] = []
        for finding in ticket_device.get("findings", []):
            finding_ref = normalize_policy_id(finding.get("id") or finding.get("templateKey"))
            template = None if is_ad_hoc else resolve_queue_template(ticket_device, finding, templates)
            commands = finding.get("implementationCommands", []) if is_ad_hoc else (template.get("implementationCommands", []) if template else [])
            latest_finding = latest_findings_by_ref.get(finding_ref)
            ticket_scan_config = finding.get("currentValue")
            latest_scan_config = latest_finding.get("currentValue") if latest_finding else None
            if is_ad_hoc and commands:
                status = "Pending Execution"
                reason = "Approved ad-hoc commands are ready for the normal deployment worker."
            elif is_ad_hoc:
                status = "Skipped"
                reason = "No ad-hoc implementation commands were supplied."
            elif not latest_device:
                status = "Skipped"
                reason = "Device is not present in the latest non-compliance scan."
            elif finding_ref not in latest_finding_refs:
                status = "Skipped"
                reason = "Policy is no longer detected as non-compliant in the latest scan."
            elif not commands:
                status = "Skipped"
                reason = "No approved executable template is available for this policy and hardware type."
            else:
                status = "Pending Execution"
                reason = "Policy is still non-compliant and commands are ready for the executor."
            planned_findings.append({
                "policyId": finding_ref,
                "policyUuid": re.sub(r"-V\d+$", "", str(finding.get("policyVariantId") or (template or {}).get("policySettingId") or finding_ref), flags=re.IGNORECASE),
                "title": finding.get("title") or finding_ref,
                "status": status,
                "reason": reason,
                "implementationCommands": commands,
                "prePostCheckCommands": template.get("prePostCheckCommands", []) if template else [],
                "ticketScanConfig": ticket_scan_config,
                "latestScanConfig": latest_scan_config,
            })
        planned_devices.append({
            "id": ticket_device.get("parentRequestId"),
            "hostname": ticket_device.get("hostname"),
            "managementIp": ticket_device.get("managementIp"),
            "hardwareType": ticket_device.get("hardwareType"),
            "findings": planned_findings,
        })

    return {
        "ticketId": ticket_payload.get("id"),
        "cr_ticket": ticket_payload.get("cr_ticket") or ticket_payload.get("crNumber"),
        "executionMode": ticket_payload.get("executionMode") or "normal",
        "devices": planned_devices,
    }


def build_executor_device_payload(device: dict[str, Any], *, request_id: Any = None, cr_ticket: str = "") -> dict[str, Any] | None:
    commands = [
        command
        for finding in device.get("findings", [])
        if finding.get("status") == "Pending Execution"
        for command in finding.get("implementationCommands", [])
        if str(command).strip()
    ]
    if not commands:
        return None
    if request_id is None or not str(request_id).strip():
        raise RuntimeError(
            f"Deployment for {device.get('hostname') or device.get('managementIp') or 'unknown device'} cannot run because both Base Request aoc_id and id are empty."
        )
    return {
        "id": request_id,
        "cr_number": cr_ticket,
        "device": device.get("hostname") or device.get("managementIp"),
        "workflow_tasks": [
            {
                "command": commands,
                "type": "config",
                "description": "HCC remediation implementation commands",
            }
        ],
    }


def build_executor_check_payload(
    device: dict[str, Any],
    finding: dict[str, Any],
    *,
    request_id: Any,
    cr_ticket: str,
    stage: str,
) -> dict[str, Any] | None:
    commands = [str(command).strip() for command in finding.get("prePostCheckCommands", []) if str(command).strip()]
    if not commands:
        return None
    if request_id is None or not str(request_id).strip():
        raise RuntimeError(f"{stage.title()}-check cannot run because the parent Request id is empty.")
    return {
        "id": request_id,
        "cr_number": cr_ticket,
        "device": device.get("hostname") or device.get("managementIp"),
        "workflow_tasks": [{
            "command": commands,
            "type": "config",
            "description": f"HCC remediation {stage}-check configuration capture",
        }],
    }


def executor_captured_config(result: dict[str, Any]) -> str:
    task_results = result.get("task_results") if isinstance(result.get("task_results"), list) else []
    if not task_results:
        task_results = [
            task
            for device_result in (result.get("device_results") or [])
            if isinstance(device_result, dict)
            for task in (device_result.get("task_results") or [])
            if isinstance(task, dict)
        ]
    outputs = [
        payload_text(pick(task, "output", "stdout", "result", "response", default="")).strip()
        for task in task_results
        if isinstance(task, dict)
    ]
    captured = "\n".join(output for output in outputs if output)
    if not captured:
        raise RuntimeError("The executor completed the check command but returned no configuration output.")
    return captured


def call_policy_compliance_check(*, policy_uuid: str, hostname: str, config: str, stage: str) -> dict[str, Any]:
    started_at = time.perf_counter()
    simulate = bool(getattr(
        settings,
        "HCC_POLICY_CHECK_SIMULATE",
        getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True),
    ))
    request_payload = {
        "policy_uuid": str(policy_uuid or "").strip(),
        "hostname": str(hostname or "").strip(),
        "config": config,
    }
    diagnostics: dict[str, Any] = {
        "stage": stage,
        "startedAt": api_datetime(timezone.now()),
        "simulated": simulate,
        "requestPayload": request_payload,
        "stages": [],
    }

    def trace(checkpoint: str, status: str, detail: str, **values: Any) -> None:
        diagnostics["stages"].append({
            "stage": checkpoint,
            "status": status,
            "detail": detail,
            "elapsedMs": round((time.perf_counter() - started_at) * 1000, 2),
            **values,
        })

    def fail(message: str, *, response_payload: Any = None) -> None:
        raise PolicyComplianceCheckError(
            message,
            diagnostics=diagnostics,
            request_payload=request_payload,
            response_payload=response_payload,
        )

    if not request_payload["policy_uuid"]:
        trace("payload_validation", "failed", "policy_uuid is empty.")
        fail(f"{stage.title()}-check cannot run because policy_uuid is empty.")
    if not request_payload["hostname"]:
        trace("payload_validation", "failed", "hostname is empty.")
        fail(f"{stage.title()}-check cannot run because hostname is empty.")
    trace("payload_validation", "complete", "Compliance-check payload is valid.", configBytes=len(config.encode("utf-8")))
    if simulate:
        comply = stage == "post"
        response_payload = {
            "Comply": comply,
            "Reason": f"Simulated {stage}-check returned Comply={str(comply).lower()}.",
        }
        trace("simulation", "complete", "Compliance-check response was simulated.")
        return {
            "stage": stage,
            "simulated": True,
            "comply": comply,
            "reason": response_payload["Reason"],
            "requestPayload": request_payload,
            "responsePayload": response_payload,
            "diagnostics": diagnostics,
        }

    api_url = str(getattr(settings, "HCC_POLICY_CHECK_API_URL", "")).strip()
    if not api_url:
        trace("configuration", "failed", "HCC_POLICY_CHECK_API_URL is empty.")
        fail("HCC_POLICY_CHECK_API_URL is not configured.")
    timeout = int(getattr(settings, "HCC_POLICY_CHECK_API_TIMEOUT", 60))
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        **getattr(settings, "HCC_SCAN_API_HEADERS", {}),
        **getattr(settings, "HCC_POLICY_CHECK_API_HEADERS", {}),
    }
    diagnostics.update({
        "url": safe_executor_url(api_url),
        "method": "POST",
        "headers": safe_executor_headers(headers),
        "timeoutSeconds": timeout,
    })
    trace("configuration", "complete", "Compliance-check endpoint and headers were loaded.")
    body = json.dumps(request_payload).encode("utf-8")
    request = Request(api_url, data=body, headers=headers, method="POST")
    context = None
    if not bool(getattr(settings, "HCC_POLICY_CHECK_API_VERIFY_SSL", True)):
        context = ssl._create_unverified_context()
    trace("request_prepared", "complete", "Compliance-check POST request was prepared.", requestBytes=len(body))
    try:
        with urlopen(request, timeout=timeout, context=context) as response:
            http_status = response.status
            response_body = response.read().decode("utf-8", errors="replace")
            response_headers = dict(response.headers.items())
        diagnostics["httpStatus"] = http_status
        diagnostics["responseHeaders"] = safe_executor_headers(response_headers)
        diagnostics["rawResponseBody"] = response_body
        trace("http_response", "complete", "Compliance-check API returned an HTTP response.", httpStatus=http_status, responseBytes=len(response_body.encode("utf-8")))
    except HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        diagnostics["httpStatus"] = exc.code
        diagnostics["rawResponseBody"] = response_body
        trace("http_response", "failed", "Compliance-check API returned an HTTP error.", httpStatus=exc.code)
        fail(f"{stage.title()}-check API returned HTTP {exc.code}: {response_body}", response_payload=response_body)
    except (URLError, OSError) as exc:
        trace("connection", "failed", f"Compliance-check API connection failed: {exc}")
        fail(f"{stage.title()}-check API connection failed: {exc}")

    try:
        response_payload = json.loads(response_body) if response_body else {}
    except json.JSONDecodeError as exc:
        trace("response_parsing", "failed", "Compliance-check API returned invalid JSON.")
        fail(f"{stage.title()}-check API returned invalid JSON: {response_body}", response_payload=response_body)
    diagnostics["responsePayload"] = response_payload
    trace("response_parsing", "complete", "Compliance-check response JSON was parsed.")
    if not isinstance(response_payload, dict):
        trace("response_validation", "failed", "Response JSON is not an object.")
        fail(f"{stage.title()}-check API response must be a JSON object.", response_payload=response_payload)
    comply = response_payload.get(
        "Comply",
        response_payload.get("comply", response_payload.get("comply_status")),
    )
    if not isinstance(comply, bool):
        trace("response_validation", "failed", "Response does not contain a boolean comply value.", receivedType=type(comply).__name__)
        fail(f"{stage.title()}-check API response must contain boolean 'Comply'.", response_payload=response_payload)
    trace("response_validation", "complete", "Compliance-check response contains a boolean comply value.", comply=comply)
    return {
        "stage": stage,
        "simulated": False,
        "httpStatus": http_status,
        "comply": comply,
        "reason": str(response_payload.get("Reason", response_payload.get("reason")) or ""),
        "requestPayload": request_payload,
        "responsePayload": response_payload,
        "diagnostics": diagnostics,
    }


def simulated_executor_response(payload: dict[str, Any]) -> dict[str, Any]:
    workflow_tasks = payload.get("workflow_tasks", [])
    return {
        "executorPayloadSchema": EXECUTOR_PAYLOAD_SCHEMA,
        "requestPayload": payload,
        "success": True,
        "execution_time": 0,
        "task_count": len(workflow_tasks),
        "successful_tasks": len(workflow_tasks),
        "failed_tasks": 0,
        "task_results": [
            {
                "success": True,
                "type": task.get("type"),
                "description": task.get("description"),
                "command": task.get("command"),
                "output": "Simulated successfully; no commands were sent to a device.",
            }
            for task in workflow_tasks
        ],
        "device_info": {"device": payload.get("device"), "simulated": True},
    }


def call_deployment_executor_for_device(payload: dict[str, Any]) -> dict[str, Any]:
    started_at = time.perf_counter()
    diagnostics: dict[str, Any] = {
        "startedAt": api_datetime(timezone.now()),
        "stages": [],
    }

    def trace(stage: str, status: str, detail: str, **values: Any) -> None:
        diagnostics["stages"].append({
            "stage": stage,
            "status": status,
            "detail": detail,
            "elapsedMs": round((time.perf_counter() - started_at) * 1000, 2),
            **values,
        })

    request_id = payload.get("id")
    cr_number = str(payload.get("cr_number") or "").strip()
    if request_id is None or not str(request_id).strip():
        trace("payload_validation", "failed", "Parent Request ID is empty.")
        raise ExecutorCallError(
            "Executor payload was rejected because parent Request id is empty.",
            diagnostics=diagnostics,
            request_payload=payload,
        )
    if cr_number and str(request_id).strip() == cr_number:
        trace("payload_validation", "failed", "Parent Request ID equals the CR number.")
        raise ExecutorCallError(
            "Executor payload was rejected because parent Request id equals the CR number.",
            diagnostics=diagnostics,
            request_payload=payload,
        )
    # Rebuild the public contract at the final boundary. This prevents legacy
    # internal fields such as aoc_id from leaking into either simulation or the
    # real executor request.
    payload = {
        "id": request_id,
        "cr_number": cr_number,
        "device": payload.get("device"),
        "workflow_tasks": payload.get("workflow_tasks", []),
    }
    trace(
        "payload_validation",
        "complete",
        "Executor payload passed boundary validation.",
        requestId=str(request_id),
        crNumber=cr_number,
        device=str(payload.get("device") or ""),
        taskCount=len(payload.get("workflow_tasks", [])),
    )
    simulate = bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True))
    timeout_seconds = getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_TIMEOUT", 60)
    if simulate:
        trace("executor_mode", "complete", "Simulation is enabled; no network request was sent.")
        response = simulated_executor_response(payload)
        return {**response, "diagnostics": diagnostics}

    executor_url = str(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_URL", "")).strip()
    if not executor_url:
        trace("executor_configuration", "failed", "HCC_DEPLOYMENT_EXECUTOR_URL is empty.")
        raise ExecutorCallError(
            "HCC_DEPLOYMENT_EXECUTOR_URL is not configured.",
            diagnostics=diagnostics,
            request_payload=payload,
        )

    parsed_url = urlsplit(executor_url)
    diagnostics.update({
        "method": "POST",
        "executorUrl": safe_executor_url(executor_url),
        "timeoutSeconds": timeout_seconds,
        "simulated": False,
    })
    trace("executor_configuration", "complete", "Executor URL and timeout were loaded.")
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        trace("url_validation", "failed", "Executor URL must contain an HTTP(S) scheme and hostname.")
        raise ExecutorCallError(
            "HCC_DEPLOYMENT_EXECUTOR_URL is not a valid HTTP(S) URL.",
            diagnostics=diagnostics,
            request_payload=payload,
        )
    try:
        endpoint_port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    except ValueError as exc:
        trace("url_validation", "failed", str(exc), exceptionType=type(exc).__name__)
        raise ExecutorCallError(
            f"HCC_DEPLOYMENT_EXECUTOR_URL contains an invalid port: {exc}",
            diagnostics=diagnostics,
            request_payload=payload,
        ) from exc
    trace(
        "url_validation",
        "complete",
        "Executor URL structure is valid.",
        scheme=parsed_url.scheme,
        hostname=parsed_url.hostname,
        port=endpoint_port,
        path=parsed_url.path or "/",
    )

    try:
        address_rows = socket.getaddrinfo(
            parsed_url.hostname,
            endpoint_port,
            type=socket.SOCK_STREAM,
        )
        addresses = sorted({str(row[4][0]) for row in address_rows if row[4]})
        trace("dns_resolution", "complete", "Executor hostname resolved.", addresses=addresses)
    except Exception as exc:
        trace("dns_resolution", "failed", str(exc), exceptionType=type(exc).__name__)
        raise ExecutorCallError(
            f"Executor hostname resolution failed: {exc}",
            diagnostics=diagnostics,
            request_payload=payload,
        ) from exc

    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    headers.update(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_HEADERS", {}))
    trace(
        "request_preparation",
        "complete",
        "JSON POST request was prepared.",
        bodyBytes=len(body),
        headers=safe_executor_headers(headers),
    )
    request = Request(executor_url, data=body, headers=headers, method="POST")
    trace("connection", "started", "Opening the connection and waiting for an HTTP response.")
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            http_status = response.status
            response_headers = dict(response.headers.items())
            trace("http_response", "complete", "Executor returned HTTP response headers.", httpStatus=http_status)
            response_body = response.read().decode("utf-8", errors="replace")
            trace("response_body", "complete", "Executor response body was read.", responseBytes=len(response_body.encode("utf-8")))
    except HTTPError as exc:
        http_status = exc.code
        response_headers = dict(exc.headers.items()) if exc.headers else {}
        trace("http_response", "failed", "Executor returned an HTTP error response.", httpStatus=http_status)
        response_body = exc.read().decode("utf-8", errors="replace")
        trace("response_body", "complete", "Executor error response body was read.", responseBytes=len(response_body.encode("utf-8")))
    except Exception as exc:
        trace(
            "connection",
            "failed",
            str(exc) or "The remote endpoint closed the connection without a response.",
            exceptionType=type(exc).__name__,
        )
        diagnostics["finishedAt"] = api_datetime(timezone.now())
        diagnostics["durationMs"] = round((time.perf_counter() - started_at) * 1000, 2)
        raise ExecutorCallError(
            f"Executor connection failed during POST: {type(exc).__name__}: {exc}",
            diagnostics=diagnostics,
            request_payload=payload,
        ) from exc

    try:
        response_payload = json.loads(response_body) if response_body else None
        trace("response_parsing", "complete", "Executor response body was parsed as JSON." if response_body else "Executor returned an empty body.")
    except json.JSONDecodeError as exc:
        response_payload = None
        trace("response_parsing", "failed", f"Response body is not valid JSON: {exc}")
    success = response_payload.get("success") is True if isinstance(response_payload, dict) else 200 <= http_status < 300
    trace("success_evaluation", "complete" if success else "failed", f"Executor success evaluated to {success}.")
    diagnostics["finishedAt"] = api_datetime(timezone.now())
    diagnostics["durationMs"] = round((time.perf_counter() - started_at) * 1000, 2)
    return {
        "executorPayloadSchema": EXECUTOR_PAYLOAD_SCHEMA,
        "executorUrl": executor_url,
        "requestPayload": payload,
        "httpStatus": http_status,
        "responseHeaders": safe_executor_headers(response_headers),
        "rawResponseBody": response_body,
        "responsePayload": response_payload,
        "success": success,
        "task_results": response_payload.get("task_results", []) if isinstance(response_payload, dict) else [],
        "diagnostics": diagnostics,
    }


def create_and_release_ad_hoc_ticket(
    *,
    device: str,
    cr_number: str,
    commands: list[Any],
    actor: str,
) -> dict[str, Any]:
    """Create, approve, and release a real HCC request for developer-console commands."""
    device = str(device or "").strip()
    cr_number = str(cr_number or "").strip()
    clean_commands = [str(command).strip() for command in commands if str(command).strip()]
    if not device:
        raise ValueError("Select a device.")
    if not cr_number:
        raise ValueError("Enter a CR number before executing ad-hoc commands.")
    if not clean_commands:
        raise ValueError("Add at least one command.")

    latest_batch = ComplianceScanBatch.objects.using(scan_db_alias()).order_by("-consumed_at", "-id").first()
    matched_device = None
    if latest_batch is not None:
        matched_device = (
            ComplianceScanDevice.objects.using(scan_db_alias())
            .filter(batch=latest_batch)
            .filter(Q(hostname__iexact=device) | Q(management_ip__iexact=device))
            .first()
        )
    if matched_device is None:
        raise ValueError("The selected device is not present in the latest imported scan.")

    ad_hoc_finding_id = f"ADHOC-{secrets.token_hex(4).upper()}"
    ticket_payload = {
        "crNumber": "",
        "requestor": actor,
        "requestorRole": "Network Engineer",
        "devices": [{
            "deviceId": str(matched_device.id),
            "hostname": matched_device.hostname,
            "role": matched_device.role,
            "hardwareType": matched_device.hardware_type,
            "managementIp": matched_device.management_ip,
            "findings": [{
                "id": ad_hoc_finding_id,
                "templateKey": ad_hoc_finding_id,
                "title": "Developer console ad-hoc configuration",
                "standard": "Developer Test",
                "reason": "Explicit ad-hoc command execution from the Developer Console.",
                "currentValue": "Not applicable",
                "expectedValue": "Commands supplied by the developer",
                "detectedAt": api_datetime(timezone.now()),
                "implementationCommands": clean_commands,
            }],
        }],
        "plannedStart": api_datetime(timezone.now()),
        "plannedEnd": "",
        "status": "Pending Approval",
        "implementationPlan": "\n".join(clean_commands),
        "backoutPlan": "Developer-managed test change; no automated rollback configured.",
        "createdAt": api_datetime(timezone.now()),
        "executionMode": "developer-ad-hoc",
    }
    with transaction.atomic(using=scan_db_alias()):
        ticket = upsert_ticket(ticket_payload)
        ticket = set_ticket_status(str(ticket["id"]), "Approved")
        queue_item = enqueue_ticket_for_deployment(str(ticket["id"]), cr_ticket=cr_number, actor=actor)
    execution_plan = queue_item.get("executionPlan") if isinstance(queue_item.get("executionPlan"), dict) else {}
    planned_payloads = [
        payload
        for planned_device in execution_plan.get("devices", [])
        if (
            payload := build_executor_device_payload(
                planned_device,
                request_id=planned_device.get("id"),
                cr_ticket=cr_number,
            )
        ) is not None
    ]
    return {
        "ticketId": ticket["id"],
        "queueId": queue_item.get("queueId"),
        "status": queue_item.get("status") or "Queued",
        "crNumber": cr_number,
        "executedBy": actor,
        "simulated": bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True)),
        "requestPayload": planned_payloads[0] if len(planned_payloads) == 1 else planned_payloads,
        "ticket": ticket,
        "queueItem": queue_item,
    }


def get_ad_hoc_ticket_status(ticket_id: str) -> dict[str, Any]:
    ticket_id = str(ticket_id or "").strip()
    if not ticket_id:
        raise ValueError("ticketId is required.")
    record = (
        HCCRequestRecord.objects.using(scan_db_alias())
        .filter(request_id=ticket_id)
        .order_by("id")
        .first()
    )
    if record is None or (record.payload or {}).get("executionMode") != "developer-ad-hoc":
        raise ValueError(f"Ad-hoc request {ticket_id} was not found.")
    queue_item = (
        DeploymentQueueItem.objects.using(scan_db_alias())
        .filter(ticket_id=ticket_id)
        .order_by("-queued_at", "-id")
        .first()
    )
    if queue_item is None:
        raise ValueError(f"Ad-hoc request {ticket_id} has no deployment queue item.")
    serialized_queue = serialize_deployment_queue_item(queue_item)
    terminal = queue_item.status in {"Complete", "Skipped", "Failed", "Aborted"}
    return {
        "ticketId": ticket_id,
        "queueId": queue_item.queue_id,
        "status": queue_item.status,
        "queueItem": serialized_queue,
        "result": get_cached_executor_response(ticket_id) if terminal else None,
    }


def call_deployment_executor(plan: dict[str, Any]) -> dict[str, Any]:
    device_payloads = [
        payload
        for device in plan.get("devices", [])
        if (payload := build_executor_device_payload(device, request_id=device.get("id"), cr_ticket=str(plan.get("cr_ticket") or ""))) is not None
    ]
    device_results = [call_deployment_executor_for_device(payload) for payload in device_payloads]
    if len(device_results) == 1:
        return {
            **device_results[0],
            "device_results": device_results,
            "simulated": bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True)),
        }
    return {
        "success": all(result.get("success") is True for result in device_results),
        "execution_time": [result.get("execution_time") for result in device_results],
        "task_count": sum(int(result.get("task_count") or 0) for result in device_results),
        "successful_tasks": sum(int(result.get("successful_tasks") or 0) for result in device_results),
        "failed_tasks": sum(int(result.get("failed_tasks") or 0) for result in device_results),
        "task_results": [task for result in device_results for task in (result.get("task_results") or [])],
        "device_info": [result.get("device_info") for result in device_results],
        "device_results": device_results,
        "simulated": bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True)),
    }


def validate_executor_result(result: dict[str, Any]) -> None:
    if result.get("success") is True:
        return
    failed_results = [task for task in result.get("task_results", []) if task.get("success") is not True]
    failure_detail = next(
        (
            task.get("error") or task.get("stderr") or task.get("output") or task.get("description")
            for task in failed_results
        ),
        None,
    )
    raise ExecutorCallError(
        str(failure_detail or "Deployment executor returned success=false."),
        diagnostics=result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {},
        request_payload=result.get("requestPayload") if isinstance(result.get("requestPayload"), dict) else {},
    )


def executor_response_cache_key(ticket_id: str) -> str:
    return f"hcc-executor-response:{ticket_id}"


def cache_executor_response(ticket_id: str, result: dict[str, Any]) -> dict[str, Any]:
    device_results = result.get("device_results") or []
    request_payloads = [
        device_result.get("requestPayload")
        for device_result in device_results
        if device_result.get("requestPayload") is not None
    ]
    request_payload = result.get("requestPayload")
    if request_payload is None and request_payloads:
        request_payload = request_payloads[0] if len(request_payloads) == 1 else request_payloads
    if isinstance(request_payload, dict):
        cr_number = request_payload.get("cr_number")
    elif isinstance(request_payload, list):
        cr_number = next((payload.get("cr_number") for payload in request_payload if isinstance(payload, dict) and payload.get("cr_number")), None)
    else:
        cr_number = None
    cached_result = {
        "ticketId": ticket_id,
        "capturedAt": api_datetime(timezone.now()),
        "crNumber": cr_number,
        "requestPayload": request_payload,
        "response": result,
    }
    EXECUTOR_RESPONSE_CACHE.set(executor_response_cache_key(ticket_id), cached_result, timeout=None)
    return cached_result


def get_cached_executor_response(ticket_id: str) -> dict[str, Any] | None:
    cached_result = EXECUTOR_RESPONSE_CACHE.get(executor_response_cache_key(ticket_id))
    if isinstance(cached_result, dict) and cached_result.get("requestPayload") is not None and cached_result.get("crNumber"):
        return cached_result

    queue_item = (
        DeploymentQueueItem.objects.using(scan_db_alias())
        .filter(ticket_id=ticket_id)
        .order_by("-completed_at", "-id")
        .first()
    )
    if queue_item is None:
        return cached_result

    result = queue_item.result_payload if isinstance(queue_item.result_payload, dict) else {}
    device_results = result.get("device_results") or []
    request_payloads = [
        device_result.get("requestPayload")
        for device_result in device_results
        if isinstance(device_result, dict) and device_result.get("requestPayload") is not None
    ]
    request_payload = result.get("requestPayload")
    if request_payload is None and request_payloads:
        request_payload = request_payloads[0] if len(request_payloads) == 1 else request_payloads
    if request_payload is None and isinstance(queue_item.execution_plan, dict):
        planned_payloads = [
            payload
            for device in queue_item.execution_plan.get("devices", [])
            if (
                payload := build_executor_device_payload(
                    device,
                    request_id=device.get("id"),
                    cr_ticket=str(queue_item.execution_plan.get("cr_ticket") or ""),
                )
            ) is not None
        ]
        if planned_payloads:
            request_payload = planned_payloads[0] if len(planned_payloads) == 1 else planned_payloads

    cr_number = str(queue_item.ticket_payload.get("cr_ticket") or queue_item.ticket_payload.get("crNumber") or "").strip()
    planned_devices = queue_item.execution_plan.get("devices", []) if isinstance(queue_item.execution_plan, dict) else []
    request_ids_by_device = {
        str(device.get("hostname") or device.get("managementIp") or ""): device.get("id")
        for device in planned_devices
        if isinstance(device, dict)
    }
    if isinstance(request_payload, dict):
        request_payload = {
            **request_payload,
            "id": request_payload.get("id") or request_ids_by_device.get(str(request_payload.get("device") or "")),
            "cr_number": request_payload.get("cr_number") or cr_number,
        }
    elif isinstance(request_payload, list):
        request_payload = [
            {
                **payload,
                "id": payload.get("id") or request_ids_by_device.get(str(payload.get("device") or "")),
                "cr_number": payload.get("cr_number") or cr_number,
            }
            if isinstance(payload, dict)
            else payload
            for payload in request_payload
        ]

    return {
        "ticketId": ticket_id,
        "capturedAt": api_datetime(queue_item.completed_at or queue_item.started_at or queue_item.queued_at),
        "crNumber": cr_number,
        "requestPayload": request_payload,
        "response": result,
    }


def claim_next_deployment_queue_item(worker_id: str) -> DeploymentQueueItem | None:
    db_alias = scan_db_alias()
    with transaction.atomic(using=db_alias):
        queryset = DeploymentQueueItem.objects.using(db_alias).select_for_update(skip_locked=True).filter(
            status__in=["Queued", "Waiting"],
            available_at__lte=timezone.now(),
        ).order_by("priority", "queued_at", "id")
        item = queryset.first()
        if not item:
            return None
        item.status = "Processing"
        item.locked_by = worker_id
        item.locked_at = timezone.now()
        if item.started_at is None:
            item.started_at = timezone.now()
        item.attempt_count += 1
        item.save(using=db_alias)
        if queue_execution_mode(item) != "policy-rollback":
            update_hcc_request_payload_status(item.ticket_id, item.ticket_payload, "In Progress")
        return item


def process_next_deployment_queue_item(worker_id: str = "netcomply-worker") -> dict[str, Any]:
    db_alias = scan_db_alias()
    item = claim_next_deployment_queue_item(worker_id)
    if not item:
        return {"claimed": False, "detail": "No queued deployment item is available."}

    try:
        plan = item.execution_plan or build_deployment_execution_plan(item.ticket_payload)
        execution_mode = str(plan.get("executionMode") or "normal")
        is_manual_rollback = execution_mode == "manual-rollback"
        is_policy_rollback = execution_mode == "policy-rollback"
        all_findings = [finding for device in plan["devices"] for finding in device["findings"]]
        next_step = next(
            (
                (device, finding)
                for device in plan["devices"]
                for finding in device["findings"]
                if finding.get("status") == "Pending Execution"
            ),
            None,
        )
        if next_step is None:
            item.status = "Skipped" if all_findings and all(finding.get("status") == "Skipped" for finding in all_findings) else "Complete"
            item.completed_at = timezone.now()
            item.execution_plan = plan
            item.save(using=db_alias)
            if not is_policy_rollback:
                final_status = "Rollback Completed" if is_manual_rollback else ("Complete" if item.status == "Complete" else "Skipped")
                update_hcc_request_payload_status(item.ticket_id, item.ticket_payload, final_status)
            return {"claimed": True, "queueItem": serialize_deployment_queue_item(item)}

        device, finding = next_step
        step_plan = {
            "ticketId": plan.get("ticketId"),
            "cr_ticket": plan.get("cr_ticket"),
            "devices": [{**device, "findings": [finding]}],
        }
        executor_results: list[dict[str, Any]] = []
        pre_check: dict[str, Any] | None = None
        post_check: dict[str, Any] | None = None
        step_result: dict[str, Any] | None = None
        reversion_required = False
        check_payload = None
        if execution_mode not in {"developer-ad-hoc", "manual-rollback", "policy-rollback"}:
            check_payload = build_executor_check_payload(
                device,
                finding,
                request_id=device.get("id"),
                cr_ticket=str(plan.get("cr_ticket") or ""),
                stage="pre",
            )

        if check_payload is not None:
            pre_executor_result = call_deployment_executor_for_device(check_payload)
            validate_executor_result(pre_executor_result)
            executor_results.append(pre_executor_result)
            pre_config = executor_captured_config(pre_executor_result)
            policy_id = normalize_policy_id(finding.get("policyId") or finding.get("policyUuid"))
            runtime_rollback_plan = None
            if is_arista_context(device.get("hardwareType"), policy_id):
                runtime_rollback_plan = build_arista_reversion_plan(policy_id, pre_config)
            finding["runtimeRollbackPlan"] = runtime_rollback_plan
            finding["rollbackCapturedAt"] = api_datetime(timezone.now())
            item.execution_plan = plan
            item.save(using=db_alias, update_fields=["execution_plan", "updated_at"])
            pre_check = {
                "executor": pre_executor_result,
                "runtimeRollbackPlan": runtime_rollback_plan,
                "assessment": call_policy_compliance_check(
                    policy_uuid=str(finding.get("policyUuid") or finding.get("policyId") or ""),
                    hostname=str(device.get("hostname") or device.get("managementIp") or ""),
                    config=pre_config,
                    stage="pre",
                ),
            }

        if pre_check is not None and (pre_check.get("assessment") or {}).get("comply") is True:
            finding["status"] = "Skipped"
            finding["reason"] = (pre_check.get("assessment") or {}).get("reason") or "Pre-check confirmed the policy is already compliant."
        else:
            finding["implementationAttempted"] = True
            item.execution_plan = plan
            item.save(using=db_alias, update_fields=["execution_plan", "updated_at"])
            step_result = call_deployment_executor(step_plan)
            validate_executor_result(step_result)
            executor_results.extend(step_result.get("device_results") or [step_result])

            if check_payload is not None:
                post_payload = build_executor_check_payload(
                    device,
                    finding,
                    request_id=device.get("id"),
                    cr_ticket=str(plan.get("cr_ticket") or ""),
                    stage="post",
                )
                if post_payload is not None:
                    post_executor_result = call_deployment_executor_for_device(post_payload)
                    validate_executor_result(post_executor_result)
                    executor_results.append(post_executor_result)
                    post_config = executor_captured_config(post_executor_result)
                    post_check = {
                        "executor": post_executor_result,
                        "assessment": call_policy_compliance_check(
                            policy_uuid=str(finding.get("policyUuid") or finding.get("policyId") or ""),
                            hostname=str(device.get("hostname") or device.get("managementIp") or ""),
                            config=post_config,
                            stage="post",
                        ),
                    }
                    reversion_required = post_check["assessment"].get("comply") is not True

            if reversion_required:
                finding["status"] = "Reversion Required"
                finding["reason"] = post_check["assessment"].get("reason") or "Post-check remains non-compliant; manual reversion is required."
            else:
                finding["status"] = "Executed"
                finding["reason"] = (
                    post_check["assessment"].get("reason")
                    if post_check is not None
                    else "Execution completed successfully."
                ) or "Post-check confirmed compliance."

        prior_result = item.result_payload if isinstance(item.result_payload, dict) else {}
        steps = [*(prior_result.get("steps") or []), {
            "device": device.get("hostname") or device.get("managementIp"),
            "policyId": finding.get("policyId"),
            "completedAt": api_datetime(timezone.now()),
            "result": step_result,
            "preCheck": pre_check,
            "postCheck": post_check,
            "reversionRequired": reversion_required,
            "status": finding.get("status"),
            "reason": finding.get("reason"),
            "executorResults": executor_results,
        }]
        device_results = [
            device_result
            for step in steps
            for device_result in (step.get("executorResults") or ((step.get("result") or {}).get("device_results") or []))
        ]
        aggregate_result = {
            "success": not reversion_required,
            "steps": steps,
            "device_results": device_results,
            "reversionRequired": reversion_required,
            "simulated": bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True)),
        }
        cache_executor_response(item.ticket_id, aggregate_result)

        item.refresh_from_db(using=db_alias)
        if item.status == "Aborted":
            item.result_payload = aggregate_result
            item.execution_plan = plan
            item.save(using=db_alias, update_fields=["result_payload", "execution_plan", "updated_at"])
            return {"claimed": True, "queueItem": serialize_deployment_queue_item(item)}

        remaining = any(
            queued_finding.get("status") == "Pending Execution"
            for queued_device in plan["devices"]
            for queued_finding in queued_device["findings"]
        )
        item.execution_plan = plan
        item.result_payload = aggregate_result
        item.last_error = ""
        if reversion_required:
            item.status = "Failed"
            item.completed_at = timezone.now()
            item.last_error = finding.get("reason") or "Post-check failed; manual reversion is required."
            if not is_policy_rollback:
                update_hcc_request_payload_status(item.ticket_id, item.ticket_payload, "Failed")
        elif remaining:
            delay_seconds = max(0, int(getattr(settings, "HCC_DEPLOYMENT_STEP_DELAY_SECONDS", 600)))
            item.status = "Waiting"
            item.available_at = timezone.now() + timedelta(seconds=delay_seconds)
            item.completed_at = None
            if not is_policy_rollback:
                update_hcc_request_payload_status(item.ticket_id, item.ticket_payload, "In Progress")
        else:
            final_findings = [queued_finding for queued_device in plan["devices"] for queued_finding in queued_device["findings"]]
            item.status = "Skipped" if final_findings and all(queued_finding.get("status") == "Skipped" for queued_finding in final_findings) else "Complete"
            item.completed_at = timezone.now()
            if not is_policy_rollback:
                update_hcc_request_payload_status(item.ticket_id, item.ticket_payload, "Rollback Completed" if is_manual_rollback else item.status)
        item.save(using=db_alias)
        return {"claimed": True, "queueItem": serialize_deployment_queue_item(item)}
    except Exception as exc:
        failure_result = {
            "success": False,
            "error": str(exc),
            "exceptionType": type(exc).__name__,
            "requestPayload": getattr(exc, "request_payload", None),
            "responsePayload": getattr(exc, "response_payload", None),
            "diagnostics": getattr(exc, "diagnostics", None),
            "simulated": bool(getattr(settings, "HCC_DEPLOYMENT_EXECUTOR_SIMULATE", True)),
        }
        item.status = "Failed"
        item.last_error = str(exc)
        item.result_payload = failure_result
        if "plan" in locals():
            item.execution_plan = plan
        item.completed_at = timezone.now()
        item.save(using=db_alias)
        cache_executor_response(item.ticket_id, failure_result)
        failed_mode = str((item.execution_plan or {}).get("executionMode") or "normal")
        if failed_mode != "policy-rollback":
            update_hcc_request_payload_status(
                item.ticket_id,
                item.ticket_payload,
                "Rollback Failed" if failed_mode == "manual-rollback" else "Failed",
            )
        return {"claimed": True, "queueItem": serialize_deployment_queue_item(item)}
