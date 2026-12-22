"""Shared TypedDict definitions for database row types."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, TypedDict


class ClusterRow(TypedDict):
    id: int
    name: str
    slug: str
    api_url: str
    enrollment_secret: str
    api_user: str | None
    token_id: str | None
    token_secret: str | None
    fingerprint: str | None
    registered_at: datetime | None
    created_at: datetime
    last_pve_sync_at: datetime | None
    last_pve_sync_ok: bool | None
    last_pve_sync_log: str | None
    last_pve_sync_success_at: datetime | None
    last_pve_sync_failure_started_at: datetime | None
    last_pve_sync_failure_notified_at: datetime | None
    consecutive_sync_failures: int
    qdevice: dict[str, str] | None
    report_since: date | None


class NodeRow(TypedDict):
    id: int
    cluster_id: int
    name: str
    status: str
    hw: dict[str, Any] | None


class VMRow(TypedDict):
    id: int
    cluster_id: int
    node_name: str
    vmid: int
    name: str
    backup_kind: str
    last_backup_at: datetime | None
    missing_since: datetime | None


class PBSConnectionRow(TypedDict):
    id: int
    cluster_id: int
    name: str
    api_url: str
    api_token_id: str
    api_token_secret: str
    fingerprint: str
    cert_fingerprints: list[str]
    aliases: list[str]
    namespace: str
    last_sync_at: datetime | None
    last_sync_ok: bool | None
    last_sync_log: str | None
    created_at: datetime


class RestoreTestRow(TypedDict):
    id: int
    vm_id: int
    tested_at: date
    result: str
    recovery_type: str
    duration_minutes: int
    evidence_note: str
    created_at: datetime


class RestoreRunRow(TypedDict):
    id: int
    vm_id: int
    trigger: str
    status: str
    restore_vmid: int | None
    helper_vmid: int | None
    vlan_tag: int | None
    mgmt_ip: str | None
    source_pbs: str | None
    source_datastore: str | None
    source_namespace: str | None
    snapshot_id: str | None
    target_storages: list[str]
    bytes_total: int | None
    bytes_done: int | None
    percent: int | None
    throughput_bps: int | None
    eta: datetime | None
    result: str | None
    restore_test_id: int | None
    log: str
    checks: dict[str, Any] | None
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    duration_seconds: int | None


class VMNetworkInterfaceRow(TypedDict):
    vm_id: int
    nic_index: int
    mac: str
    ip_addresses: list[str]
    prefix: int | None
    is_primary: bool
    source: str
    seen_at: datetime


class MonthlyReportRow(TypedDict):
    id: int
    report_month: date
    generated_at: datetime
    trigger_mode: str
    pdf_path: str
    json_path: str
    snapshot_json: dict[str, Any]
    files: dict[str, str] | None
    format: int
    sha256: dict[str, str] | None


class AuditLogRow(TypedDict):
    actor: str
    key: str
    old_value: str
    new_value: str
    created_at: datetime


class NotificationLogRow(TypedDict):
    id: int
    notification_type: str
    title: str
    message: str
    cluster_name: str | None
    channel: str
    created_at: datetime
