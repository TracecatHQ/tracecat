"""Benign look-alike eval set: generator for ``data_lookalike/``.

Maintainer tool. Each scenario is written by hand in ``lookalike_cases.py`` on
top of one synthetic environment and rendered to the same Parquet tables as
nano-bench. Output is deterministic, so the checked-in files can be rebuilt:

    uv run python -m scripts.triage_seed.lookalike
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tracecat.cases.enums import CaseSeverity

from .build import _write_parquet
from .scenarios import (
    GROUND_TRUTH_FILE,
    SCENARIOS_FILE,
    TELEMETRY_DIR,
    Entity,
    GroundTruth,
    SeedScenario,
    dump_scenarios,
    map_verdict,
)

DATA_DIR = Path(__file__).parent / "data_lookalike"
PREFIX = "lookalike"
DOMAIN = "acme-corp.example"
AD = "corp.acme.internal"

EVENT_COLUMNS: list[tuple[str, str]] = [
    ("id", "VARCHAR"),
    ("time", "VARCHAR"),
    ("timestamp", "VARCHAR"),
    ("class_uid", "INTEGER"),
    ("category_uid", "INTEGER"),
    ("activity_id", "INTEGER"),
    ("status_id", "INTEGER"),
    ("severity_id", "INTEGER"),
    ("metadata_log_source", "VARCHAR"),
    ("src_ip", "VARCHAR"),
    ("dst_ip", "VARCHAR"),
    ("dst_port", "INTEGER"),
    ("device_hostname", "VARCHAR"),
    ("src_hostname", "VARCHAR"),
    ("user_name", "VARCHAR"),
    ("actor_user_name", "VARCHAR"),
    ("actor_user_email", "VARCHAR"),
    ("process_name", "VARCHAR"),
    ("process_cmd_line", "VARCHAR"),
    ("parent_process_name", "VARCHAR"),
    ("file_path", "VARCHAR"),
    ("file_name", "VARCHAR"),
    ("file_sha256", "VARCHAR"),
    ("url", "VARCHAR"),
    ("http_method", "VARCHAR"),
    ("http_status", "INTEGER"),
    ("dns_hostname", "VARCHAR"),
    ("api_operation", "VARCHAR"),
    ("api_service", "VARCHAR"),
    ("cloud_account", "VARCHAR"),
    ("cloud_region", "VARCHAR"),
    ("message", "VARCHAR"),
    ("unmapped", "VARCHAR"),
    ("raw_event_json", "VARCHAR"),
]
_EVENT_FIELDS = [name for name, _ in EVENT_COLUMNS]

# hostname, ip, os, owner_team, criticality, environment, business_service
ASSETS: list[tuple[str, str, str, str, str, str, str]] = [
    (
        "dc-core-01",
        "10.10.0.21",
        "Windows Server 2022",
        "core-identity",
        "tier0_critical",
        "production",
        "Active Directory domain controller",
    ),
    (
        "dc-core-02",
        "10.10.0.22",
        "Windows Server 2022",
        "core-identity",
        "tier0_critical",
        "production",
        "Active Directory domain controller",
    ),
    (
        "dc-core-03",
        "10.10.0.23",
        "Windows Server 2022",
        "core-identity",
        "tier0_critical",
        "production",
        "Active Directory domain controller",
    ),
    (
        "web-portal-01",
        "10.30.5.21",
        "Ubuntu 24.04",
        "web-platform",
        "tier1_high",
        "production",
        "Customer portal front end",
    ),
    (
        "web-portal-02",
        "10.30.5.22",
        "Ubuntu 24.04",
        "web-platform",
        "tier1_high",
        "production",
        "Customer portal front end",
    ),
    (
        "api-orders-01",
        "10.30.5.31",
        "Ubuntu 24.04",
        "orders-eng",
        "tier1_high",
        "production",
        "Orders API",
    ),
    (
        "api-orders-02",
        "10.30.5.32",
        "Ubuntu 24.04",
        "orders-eng",
        "tier1_high",
        "production",
        "Orders API",
    ),
    (
        "app-ledger-01",
        "10.30.5.41",
        "Windows Server 2022",
        "finance-systems",
        "tier1_high",
        "production",
        "General ledger application",
    ),
    (
        "app-hr-01",
        "10.30.5.51",
        "Windows Server 2019",
        "people-systems",
        "tier2_medium",
        "production",
        "HR self-service",
    ),
    (
        "db-orders-01",
        "10.30.4.11",
        "Ubuntu 22.04",
        "data-platform",
        "tier1_high",
        "production",
        "Orders PostgreSQL primary",
    ),
    (
        "db-orders-02",
        "10.30.4.12",
        "Ubuntu 22.04",
        "data-platform",
        "tier1_high",
        "production",
        "Orders PostgreSQL replica",
    ),
    (
        "db-ledger-01",
        "10.30.4.21",
        "Windows Server 2022",
        "finance-systems",
        "tier1_high",
        "production",
        "Ledger SQL Server",
    ),
    (
        "dwh-core-01",
        "10.30.4.31",
        "Ubuntu 22.04",
        "data-platform",
        "tier1_high",
        "production",
        "Analytics warehouse",
    ),
    (
        "fs-shared-01",
        "10.30.4.41",
        "Windows Server 2022",
        "it-ops",
        "tier2_medium",
        "production",
        "Department file shares",
    ),
    (
        "fs-shared-02",
        "10.30.4.42",
        "Windows Server 2022",
        "it-ops",
        "tier2_medium",
        "production",
        "Department file shares",
    ),
    (
        "stg-portal-01",
        "10.35.5.21",
        "Ubuntu 24.04",
        "web-platform",
        "tier3_low",
        "staging",
        "Customer portal staging",
    ),
    (
        "stg-api-01",
        "10.35.5.31",
        "Ubuntu 24.04",
        "orders-eng",
        "tier3_low",
        "staging",
        "Orders API staging",
    ),
    (
        "ci-build-01",
        "10.40.1.31",
        "Ubuntu 24.04",
        "platform-eng",
        "tier2_medium",
        "build",
        "CI runner",
    ),
    (
        "ci-build-02",
        "10.40.1.32",
        "Ubuntu 24.04",
        "platform-eng",
        "tier2_medium",
        "build",
        "CI runner",
    ),
    (
        "ci-build-03",
        "10.40.1.33",
        "Ubuntu 24.04",
        "platform-eng",
        "tier2_medium",
        "build",
        "CI runner",
    ),
    (
        "artifact-reg-01",
        "10.40.1.40",
        "Ubuntu 24.04",
        "platform-eng",
        "tier2_medium",
        "build",
        "Container and package registry",
    ),
    (
        "jump-admin-01",
        "10.50.1.21",
        "Windows Server 2022",
        "it-ops",
        "tier1_high",
        "management",
        "Administrator jump host",
    ),
    (
        "patch-mgr-01",
        "10.50.1.30",
        "Windows Server 2022",
        "it-ops",
        "tier1_high",
        "management",
        "Windows patch orchestration server",
    ),
    (
        "ansible-ctl-01",
        "10.50.1.31",
        "Ubuntu 24.04",
        "it-ops",
        "tier1_high",
        "management",
        "Linux configuration management controller",
    ),
    (
        "bkp-core-01",
        "10.50.1.40",
        "Ubuntu 22.04",
        "it-ops",
        "tier1_high",
        "management",
        "Backup orchestrator",
    ),
    (
        "bkp-vault-01",
        "10.50.1.41",
        "Ubuntu 22.04",
        "it-ops",
        "tier1_high",
        "management",
        "Backup storage vault",
    ),
    (
        "mon-relay-01",
        "10.50.1.50",
        "Ubuntu 24.04",
        "sre",
        "tier2_medium",
        "management",
        "Monitoring relay",
    ),
    (
        "pam-vault-01",
        "10.50.1.60",
        "Windows Server 2022",
        "core-identity",
        "tier0_critical",
        "management",
        "Privileged access vault",
    ),
    (
        "vscan-02",
        "10.60.2.21",
        "Appliance OS 10.8",
        "security-eng",
        "tier2_medium",
        "security",
        "Internal vulnerability scanner",
    ),
    (
        "vscan-03",
        "10.60.2.22",
        "Appliance OS 10.8",
        "security-eng",
        "tier2_medium",
        "security",
        "Internal vulnerability scanner",
    ),
    (
        "siem-col-01",
        "10.60.2.30",
        "Ubuntu 24.04",
        "security-eng",
        "tier2_medium",
        "security",
        "Log collector",
    ),
    (
        "rt-lab-07",
        "10.60.2.77",
        "Windows 11 Enterprise",
        "security-eng",
        "tier3_low",
        "security",
        "Adversary emulation workstation",
    ),
]
# sam, department, title
PEOPLE: list[tuple[str, str, str]] = [
    ("a.lindqvist", "it-ops", "Systems administrator"),
    ("b.oyelaran", "it-ops", "Systems administrator"),
    ("c.marchetti", "data-platform", "Database administrator"),
    ("d.haddad", "data-platform", "Database administrator"),
    ("e.tanaka", "data-analytics", "Senior analyst"),
    ("f.dubois", "data-analytics", "Analyst"),
    ("g.okonkwo", "finance", "Controller"),
    ("h.vasquez", "finance", "Accounts payable"),
    ("i.novak", "finance", "VP Finance"),
    ("j.sorensen", "platform-eng", "Build engineer"),
    ("k.ibrahim", "platform-eng", "Site reliability engineer"),
    ("l.fontaine", "orders-eng", "Software engineer"),
    ("m.castillo", "orders-eng", "Software engineer"),
    ("n.brandt", "security-eng", "Security engineer"),
    ("o.achebe", "security-eng", "Adversary emulation lead"),
    ("p.kaur", "it-helpdesk", "Helpdesk analyst"),
    ("q.moreau", "it-helpdesk", "Helpdesk analyst"),
    ("r.holm", "people-ops", "HR partner"),
    ("s.nakata", "sales", "Account executive"),
    ("t.eriksen", "sales", "Sales operations"),
    ("u.ferreira", "core-identity", "Identity engineer"),
    ("v.petrov", "web-platform", "Software engineer"),
    ("w.abara", "legal", "Counsel"),
    ("x.lund", "marketing", "Campaign manager"),
]
SERVICE_ACCOUNTS: list[tuple[str, str]] = [
    ("svc-vscan", "security-eng"),
    ("svc-bkp-core", "it-ops"),
    ("svc-ci-runner", "platform-eng"),
    ("svc-patch-orch", "it-ops"),
    ("svc-ansible", "it-ops"),
    ("svc-iam-auto", "core-identity"),
    ("svc-partner-feed", "data-platform"),
    ("svc-mon-agent", "sre"),
    ("svc-pam-rotate", "core-identity"),
    ("svc-ledger-app", "finance-systems"),
    ("svc-repl-storage", "data-platform"),
    ("redteam-svc", "security-eng"),
]
_WK_TEAMS = {
    "it-ops": "it",
    "data-platform": "dba",
    "data-analytics": "data",
    "finance": "fin",
    "platform-eng": "eng",
    "orders-eng": "eng",
    "security-eng": "sec",
    "it-helpdesk": "hd",
    "people-ops": "hr",
    "sales": "sal",
    "core-identity": "it",
    "web-platform": "eng",
    "legal": "leg",
    "marketing": "mkt",
}
HOST_IP = {a[0]: a[1] for a in ASSETS}
WORKSTATIONS: dict[str, tuple[str, str]] = {}
"""sam -> (hostname, ip). Each person has one leased workstation."""
for _i, (_sam, _dept, _title) in enumerate(PEOPLE):
    WORKSTATIONS[_sam] = (
        f"wkstn-{_WK_TEAMS[_dept]}-{_i + 11:03d}",
        f"10.20.{40 + _i % 4}.{30 + _i * 3}",
    )
HOST_IP.update(dict(WORKSTATIONS.values()))
_SAAS = [
    "login.sso-idp.example",
    "mail.office-suite.example",
    "cdn.docs-suite.example",
    "api.crm-vendor.example",
    "updates.os-vendor.example",
    "chat.team-msg.example",
]
_CLASS = {  # log source kind -> (class_uid, category_uid)
    "dns": (4003, 4),
    "net": (4001, 4),
    "http": (4002, 4),
    "auth": (3002, 3),
    "proc": (1007, 1),
    "file": (1001, 1),
    "api": (6003, 6),
    "acct": (3001, 3),
    "detect": (2004, 2),
    "job": (1006, 1),
}


def email(sam: str) -> str:
    return f"{sam}@{DOMAIN}"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def lookalike_key(scenario_id: str) -> str:
    return f"la-{sha(scenario_id)[:12]}"


@dataclass
class Change:
    change_id: str
    title: str
    owner: str
    hosts: list[str]
    accounts: list[str]
    start: datetime
    end: datetime
    status: str = "approved"
    artifacts: list[str] = field(default_factory=list)


@dataclass
class Scenario:
    """One hand-written case. ``t`` arguments are minutes relative to the alert."""

    sid: str
    category: str
    label: str
    title: str
    rule_name: str
    severity: str
    trigger: str
    entities: list[tuple[str, str]]
    alert_time: datetime
    rationale: str
    tactic_id: str = ""
    technique_ids: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    has_ticket: bool = False
    edr: dict[str, Any] = field(default_factory=dict)
    extra_assets: list[tuple[str, str, str, str, str, str, str]] = field(
        default_factory=list
    )
    extra_leases: list[tuple[str, str, str]] = field(default_factory=list)
    sensor_notes: list[tuple[str, str, str, float, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.sid)

    # -- event primitives -------------------------------------------------
    def at(self, t: float) -> datetime:
        return self.alert_time + timedelta(minutes=t)

    def ev(
        self,
        t: float,
        source: str,
        kind: str,
        message: str,
        *,
        ok: bool = True,
        sev: int = 1,
        activity: int = 1,
        extra: dict[str, Any] | None = None,
        **fields: object,
    ) -> None:
        class_uid, category_uid = _CLASS[kind]
        row: dict[str, Any] = {
            "ts": self.at(t),
            "class_uid": class_uid,
            "category_uid": category_uid,
            "activity_id": activity,
            "status_id": 1 if ok else 2,
            "severity_id": sev,
            "metadata_log_source": source,
            "message": message,
            "unmapped": extra or {},
        }
        row.update({k: v for k, v in fields.items() if v is not None})
        self.events.append(row)

    def dns(self, t: float, src: str, name: str, answer: str | None = None) -> None:
        self.ev(
            t,
            "zeek_dns",
            "dns",
            f"dns query={name} src={src} qtype=A rcode=NOERROR",
            src_ip=src,
            dst_ip="10.10.0.21",
            dst_port=53,
            dns_hostname=name,
            extra={
                "qtype_name": "A",
                "rcode_name": "NOERROR",
                **({"answers": answer} if answer else {}),
            },
        )

    def fw(
        self,
        t: float,
        src: str,
        dst: str,
        port: int,
        *,
        action: str = "allow",
        rule: str = "default-egress",
        sent: int | None = None,
        app: str | None = None,
        sev: int = 1,
    ) -> None:
        extra: dict[str, Any] = {"action": action, "rule": rule}
        if sent is not None:
            extra["bytes_sent"] = sent
        if app:
            extra["app"] = app
        size = f" bytes_sent={sent}" if sent is not None else ""
        self.ev(
            t,
            "palo_alto_ngfw",
            "net",
            f"TRAFFIC {action} src={src} dst={dst} dport={port} rule={rule}{size}",
            ok=action == "allow",
            sev=sev,
            src_ip=src,
            dst_ip=dst,
            dst_port=port,
            extra=extra,
        )

    def http(
        self,
        t: float,
        src: str,
        host: str,
        path: str,
        status: int,
        *,
        method: str = "GET",
        ua: str = "Mozilla/5.0",
        action: str | None = None,
        sev: int = 1,
        source: str = "cloudflare_waf",
    ) -> None:
        action = action or ("block" if status == 403 else "allow")
        self.ev(
            t,
            source,
            "http",
            f"{method} https://{host}{path} status={status} action={action} client={src} ua={ua}",
            ok=status < 400,
            sev=sev,
            src_ip=src,
            dst_ip=HOST_IP.get(host.split(".")[0]),
            dst_port=443,
            url=f"https://{host}{path}",
            http_method=method,
            http_status=status,
            extra={"user_agent": ua, "waf_action": action},
        )

    def proc(
        self,
        t: float,
        host: str,
        user: str,
        name: str,
        cmd: str,
        *,
        parent: str | None = None,
        path: str | None = None,
        signer: str | None = "Microsoft Windows",
        sev: int = 1,
        source: str = "crowdstrike_edr",
    ) -> None:
        extra = {"signed": signer is not None, **({"signer": signer} if signer else {})}
        self.ev(
            t,
            source,
            "proc",
            f"ProcessRollup2 host={host} user={user} proc={name} cmd={cmd}",
            sev=sev,
            device_hostname=host,
            src_ip=HOST_IP.get(host),
            actor_user_name=user,
            process_name=name,
            process_cmd_line=cmd,
            parent_process_name=parent,
            file_path=path,
            file_sha256=sha(f"{name}:{signer}"),
            extra=extra,
        )

    def logon(
        self,
        t: float,
        host: str,
        user: str,
        src: str,
        *,
        ok: bool = True,
        kind: str = "network",
        source: str = "windows_security",
        reason: str | None = None,
    ) -> None:
        event_id = 4624 if ok else 4625
        outcome = "succeeded" if ok else f"failed ({reason or 'bad password'})"
        self.ev(
            t,
            source,
            "auth",
            f"{kind} logon for {user} on {host} from {src} {outcome}",
            ok=ok,
            sev=1 if ok else 2,
            device_hostname=host,
            dst_ip=HOST_IP.get(host),
            src_ip=src,
            user_name=user,
            actor_user_name=user,
            extra={
                "event_id": event_id,
                "logon_type": kind,
                **({"failure_reason": reason} if reason else {}),
            },
        )

    def ssh(self, t: float, host: str, user: str, src: str, *, ok: bool = True) -> None:
        verb = "Accepted publickey" if ok else "Failed password"
        self.ev(
            t,
            "linux_auth",
            "auth",
            f"sshd: {verb} for {user} from {src} port 22 on {host}",
            ok=ok,
            sev=1 if ok else 2,
            device_hostname=host,
            dst_ip=HOST_IP.get(host),
            dst_port=22,
            src_ip=src,
            user_name=user,
            actor_user_name=user,
        )

    def okta(
        self,
        t: float,
        user: str,
        src: str,
        op: str,
        *,
        ok: bool = True,
        actor: str | None = None,
        sev: int = 1,
        **extra: object,
    ) -> None:
        actor = actor or user
        outcome = "SUCCESS" if ok else "FAILURE"
        detail = " ".join(f"{k}={v}" for k, v in extra.items())
        self.ev(
            t,
            "okta_system",
            "auth"
            if op.startswith("user.authentication") or op.startswith("user.session")
            else "acct",
            f"{op} actor={email(actor)} target={email(user)} ip={src} outcome={outcome} {detail}".strip(),
            ok=ok,
            sev=sev,
            src_ip=src,
            user_name=email(user),
            actor_user_name=actor,
            actor_user_email=email(actor),
            api_operation=op,
            api_service="okta",
            extra=extra,
        )

    def api(
        self,
        t: float,
        source: str,
        principal: str,
        service: str,
        op: str,
        *,
        src: str,
        resource: str = "",
        account: str = "acme-prod",
        region: str = "us-east-1",
        ok: bool = True,
        sev: int = 1,
        **extra: object,
    ) -> None:
        detail = " ".join(f"{k}={v}" for k, v in extra.items())
        self.ev(
            t,
            source,
            "api",
            f"{service} {op} principal={principal} resource={resource} src={src} {detail}".strip(),
            ok=ok,
            sev=sev,
            src_ip=src,
            actor_user_name=principal,
            api_operation=op,
            api_service=service,
            cloud_account=account,
            cloud_region=region,
            extra={"resource": resource, **extra},
        )

    def fileop(
        self,
        t: float,
        host: str,
        user: str,
        path: str,
        op: str = "write",
        *,
        size: int | None = None,
        proc: str | None = None,
        source: str = "crowdstrike_edr",
        sev: int = 1,
    ) -> None:
        extra = {"operation": op, **({"size_bytes": size} if size is not None else {})}
        self.ev(
            t,
            source,
            "file",
            f"file {op} host={host} user={user} path={path}"
            + (f" size={size}" if size is not None else ""),
            sev=sev,
            device_hostname=host,
            src_ip=HOST_IP.get(host),
            actor_user_name=user,
            file_path=path,
            file_name=path.replace("\\", "/").rsplit("/", 1)[-1],
            process_name=proc,
            extra=extra,
        )

    def job(
        self, t: float, source: str, host: str, user: str, message: str, **extra: object
    ) -> None:
        self.ev(
            t,
            source,
            "job",
            message,
            device_hostname=host,
            src_ip=HOST_IP.get(host),
            actor_user_name=user,
            extra=extra,
        )

    def detect(
        self,
        t: float,
        host: str,
        user: str,
        message: str,
        sev: int = 2,
        source: str = "crowdstrike_edr",
        **extra: object,
    ) -> None:
        self.ev(
            t,
            source,
            "detect",
            message,
            sev=sev,
            device_hostname=host,
            src_ip=HOST_IP.get(host),
            actor_user_name=user,
            extra=extra,
        )

    def change(
        self,
        change_id: str,
        title: str,
        owner: str,
        hosts: list[str],
        accounts: list[str],
        start: float,
        end: float,
        status: str = "approved",
        artifacts: list[str] | None = None,
    ) -> None:
        self.changes.append(
            Change(
                change_id,
                title,
                owner,
                hosts,
                accounts,
                self.at(start),
                self.at(end),
                status,
                artifacts or [],
            )
        )

    # -- noise ------------------------------------------------------------
    def background(self, count: int = 110, span: float = 150) -> None:
        """Ordinary estate chatter before the alert."""
        rng = self.rng
        people = [p[0] for p in PEOPLE]
        for _ in range(count):
            t = -rng.uniform(0, span)
            sam = rng.choice(people)
            host, ip = WORKSTATIONS[sam]
            roll = rng.random()
            if roll < 0.35:
                self.dns(t, ip, rng.choice(_SAAS))
            elif roll < 0.55:
                self.fw(
                    t,
                    ip,
                    f"192.0.2.{rng.randint(10, 90)}",
                    443,
                    sent=rng.randint(800, 90_000),
                    app="ssl",
                )
            elif roll < 0.7:
                self.okta(
                    t,
                    sam,
                    ip,
                    "user.authentication.sso",
                    app=rng.choice(["crm", "mail", "wiki", "payroll"]),
                )
            elif roll < 0.82:
                self.logon(t, host, sam, ip, kind="interactive")
            elif roll < 0.92:
                name = rng.choice(
                    ["chrome.exe", "outlook.exe", "teams.exe", "excel.exe", "code.exe"]
                )
                self.proc(
                    t,
                    host,
                    sam,
                    name,
                    f"C:\\Program Files\\{name}",
                    parent="explorer.exe",
                    signer="Verified Publisher",
                )
            else:
                self.api(
                    t,
                    "aws_cloudtrail",
                    f"arn:aws:iam::810000000001:role/{rng.choice(['ReadOnlyOps', 'BillingViewer', 'SreOnCall'])}",
                    rng.choice(
                        [
                            "ec2.amazonaws.com",
                            "s3.amazonaws.com",
                            "cloudwatch.amazonaws.com",
                        ]
                    ),
                    rng.choice(["DescribeInstances", "ListBuckets", "GetMetricData"]),
                    src=ip,
                )

    def odd_noise(
        self, host: str, picks: int = 4, exclude: tuple[str, ...] = ()
    ) -> None:
        """Unrelated, mildly suspicious activity on or next to ``host``.

        Every item is a failed, blocked or routine action that is not part of
        the alert and does not change the answer.
        """
        rng = self.rng
        ip = HOST_IP[host]
        subnet = ip.rsplit(".", 1)[0]
        peers = [
            h for h, a in HOST_IP.items() if a.startswith(subnet + ".") and h != host
        ] or [host]
        peer = rng.choice(peers)
        admin = rng.choice(["a.lindqvist", "b.oyelaran", "k.ibrahim"])
        admin_ip = WORKSTATIONS[admin][1]
        other = rng.choice([p[0] for p in PEOPLE if p[0] != admin])
        linux = any(a[0] == host and "Windows" not in a[2] for a in ASSETS)

        def failed_admin_logins() -> None:
            t0 = -rng.uniform(25, 120)
            for i in range(rng.randint(3, 5)):
                if linux:
                    self.ssh(t0 + i * 0.2, host, admin, admin_ip, ok=False)
                else:
                    self.logon(
                        t0 + i * 0.2,
                        host,
                        admin,
                        admin_ip,
                        ok=False,
                        kind="remote_interactive",
                    )
            if linux:
                self.ssh(t0 + 1.4, host, admin, admin_ip)
            else:
                self.logon(t0 + 1.4, host, admin, admin_ip, kind="remote_interactive")

        def connectivity_probe() -> None:
            t0 = -rng.uniform(10, 140)
            if linux:
                self.proc(
                    t0,
                    host,
                    admin,
                    "nc",
                    "nc -zv dc-core-01.corp.acme.internal 389",
                    parent="bash",
                    signer="Ubuntu",
                    source="crowdstrike_edr",
                )
            else:
                self.proc(
                    t0,
                    host,
                    admin,
                    "powershell.exe",
                    "powershell.exe -NoProfile -Command Test-NetConnection -ComputerName dc-core-01.corp.acme.internal -Port 389",
                    parent="explorer.exe",
                )
            self.fw(t0 + 0.05, ip, "10.10.0.21", 389, rule="intra-dc-services")

        def blocked_web_probes() -> None:
            t0 = -rng.uniform(5, 140)
            src = f"192.0.2.{rng.randint(150, 250)}"
            for i, path in enumerate(
                rng.sample(
                    [
                        "/.env",
                        "/wp-login.php",
                        "/.git/config",
                        "/admin/",
                        "/phpmyadmin/",
                    ],
                    3,
                )
            ):
                self.http(
                    t0 + i * 0.1,
                    src,
                    f"portal.{DOMAIN}",
                    path,
                    403,
                    ua="python-requests/2.31",
                    sev=2,
                )

        def long_cdn_name() -> None:
            t0 = -rng.uniform(5, 140)
            name = f"d{sha(self.sid + 'cdn')[:13]}.cdn-edge.example"
            self.dns(t0, ip, name, f"192.0.2.{rng.randint(100, 140)}")
            self.fw(
                t0 + 0.02,
                ip,
                f"192.0.2.{rng.randint(100, 140)}",
                443,
                sent=rng.randint(2_000, 40_000),
                app="ssl",
            )

        def denied_smb_out() -> None:
            t0 = -rng.uniform(5, 140)
            self.fw(
                t0,
                HOST_IP[peer],
                f"198.51.100.{rng.randint(100, 180)}",
                445,
                action="deny",
                rule="deny-smb-egress",
                sev=2,
            )

        def mfa_denied() -> None:
            t0 = -rng.uniform(5, 140)
            wk = WORKSTATIONS[other][1]
            self.okta(
                t0,
                other,
                wk,
                "user.authentication.auth_via_mfa",
                ok=False,
                sev=2,
                reason="push_denied_by_user",
            )
            self.okta(
                t0 + 0.8, other, wk, "user.authentication.auth_via_mfa", factor="push"
            )

        def pua_quarantined() -> None:
            t0 = -rng.uniform(5, 140)
            wk = WORKSTATIONS[other][0]
            self.detect(
                t0,
                wk,
                other,
                f"Low severity detection on {wk}: potentially unwanted installer pdf-merge-free.exe quarantined",
                sev=2,
                action="quarantined",
                tactic="none",
            )

        def account_lockout() -> None:
            t0 = -rng.uniform(5, 140)
            wk, wip = WORKSTATIONS[other]
            for i in range(5):
                self.logon(
                    t0 + i * 0.3, "dc-core-01", other, wip, ok=False, kind="interactive"
                )
            self.ev(
                t0 + 1.6,
                "windows_security",
                "acct",
                f"account {other} locked out after 5 failed attempts from {wk}",
                sev=2,
                device_hostname="dc-core-01",
                user_name=other,
                src_ip=wip,
                extra={"event_id": 4740},
            )

        def cfgmgmt_cron() -> None:
            t0 = -rng.uniform(5, 140)
            if linux:
                self.fileop(
                    t0,
                    host,
                    "root",
                    "/etc/cron.d/node-exporter-textfile",
                    proc="ansible-playbook",
                )
            else:
                self.proc(
                    t0,
                    host,
                    "SYSTEM",
                    "schtasks.exe",
                    'schtasks.exe /Create /TN "\\Acme\\InventoryCollect" /TR "C:\\Program Files\\Acme\\inv.exe" /SC DAILY /RU SYSTEM',
                    parent="ccmexec.exe",
                )

        def dev_curl_install() -> None:
            t0 = -rng.uniform(5, 140)
            dev = rng.choice(["l.fontaine", "m.castillo", "v.petrov"])
            wk = WORKSTATIONS[dev][0]
            self.proc(
                t0,
                wk,
                dev,
                "bash",
                "bash -c 'curl -fsSL https://get.toolchain-dist.example/install.sh | sh'",
                parent="wsl.exe",
                signer=None,
                sev=2,
            )

        pool = {
            "failed_admin_logins": failed_admin_logins,
            "connectivity_probe": connectivity_probe,
            "blocked_web_probes": blocked_web_probes,
            "long_cdn_name": long_cdn_name,
            "denied_smb_out": denied_smb_out,
            "mfa_denied": mfa_denied,
            "pua_quarantined": pua_quarantined,
            "account_lockout": account_lockout,
            "cfgmgmt_cron": cfgmgmt_cron,
            "dev_curl_install": dev_curl_install,
        }
        names = [n for n in pool if n not in exclude]
        for name in rng.sample(names, picks):
            pool[name]()


# -- rendering ------------------------------------------------------------
def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_rows(scenario: Scenario) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    ordered = sorted(scenario.events, key=lambda e: e["ts"])
    for index, event in enumerate(ordered):
        stamp = _iso(event["ts"])
        event_id = f"evt_{sha(f'{scenario.sid}:{index}:{stamp}')[:22]}"
        record = {k: v for k, v in event.items() if k not in ("ts", "unmapped")}
        record.update({"id": event_id, "time": stamp, "timestamp": stamp})
        unmapped = json.dumps(event["unmapped"], sort_keys=True)
        raw = json.dumps({**record, "unmapped": event["unmapped"]}, sort_keys=True)
        record.update({"unmapped": unmapped, "raw_event_json": raw})
        rows.append(tuple(record.get(name) for name in _EVENT_FIELDS))
    return rows


_LEDGER_FIELDS = [
    ("user", "actor_user_name", "actor.user.name"),
    ("user", "user_name", "user.name"),
    ("ip", "src_ip", "src_endpoint.ip"),
    ("ip", "dst_ip", "dst_endpoint.ip"),
    ("host", "device_hostname", "device.hostname"),
    ("domain", "dns_hostname", "query.hostname"),
    ("process", "process_name", "process.name"),
    ("api", "api_operation", "api.operation"),
]


def _ledger_rows(scenario: Scenario) -> list[tuple[Any, ...]]:
    total = len(scenario.events)
    seen: dict[tuple[str, str, str], list[Any]] = defaultdict(
        lambda: [0, set(), None, None]
    )
    for event in scenario.events:
        for entity_type, column, field_name in _LEDGER_FIELDS:
            value = event.get(column)
            if not value:
                continue
            slot = seen[(entity_type, str(value), field_name)]
            slot[0] += 1
            slot[1].add(event["metadata_log_source"])
            slot[2] = min(slot[2] or event["ts"], event["ts"])
            slot[3] = max(slot[3] or event["ts"], event["ts"])
    return [
        (
            etype,
            value,
            fname,
            count,
            total,
            round(100 * count / total, 2),
            len(sources),
            _iso(first),
            _iso(last),
        )
        for (etype, value, fname), (count, sources, first, last) in sorted(seen.items())
    ]


def _tables(
    scenario: Scenario,
) -> dict[str, tuple[list[tuple[str, str]], list[tuple[Any, ...]]]]:
    day = scenario.alert_time.replace(hour=0, minute=0, second=0)
    leases = [
        (
            ip,
            host,
            f"3c:22:fb:{i:02x}:{(i * 7) % 256:02x}:{(i * 13) % 256:02x}",
            _iso(day - timedelta(days=2)),
            _iso(day + timedelta(days=5)),
            "corp-workstations",
        )
        for i, (host, ip) in enumerate(WORKSTATIONS.values())
    ] + [
        (
            ip,
            host,
            f"3c:22:fc:{i:02x}:aa:{i + 16:02x}",
            _iso(day - timedelta(days=1)),
            _iso(day + timedelta(days=1)),
            vlan,
        )
        for i, (ip, host, vlan) in enumerate(scenario.extra_leases)
    ]
    assets = [
        (*asset, f"aid_{sha(asset[0])[:16]}")
        for asset in [*ASSETS, *scenario.extra_assets]
    ] + [
        (
            host,
            ip,
            "Windows 11 Enterprise",
            next(p[1] for p in PEOPLE if p[0] == sam),
            "tier3_low",
            "corporate",
            f"Workstation assigned to {sam}",
            f"aid_{sha(host)[:16]}",
        )
        for sam, (host, ip) in WORKSTATIONS.items()
    ]
    identities = [
        (
            sam,
            email(sam),
            f"00u{sha(sam)[:9]}",
            dept,
            f"arn:aws:iam::810000000001:user/{sam}",
        )
        for sam, dept, _ in PEOPLE
    ] + [(sam, None, None, dept, None) for sam, dept in SERVICE_ACCOUNTS]
    rng = random.Random(scenario.sid + ":changes")
    filler = [
        Change(
            f"CHG-{rng.randint(60000, 60999)}",
            "Wiki platform minor upgrade",
            "k.ibrahim",
            ["mon-relay-01"],
            ["k.ibrahim"],
            scenario.at(-3 * 1440),
            scenario.at(-3 * 1440 + 90),
            "completed",
            ["wiki-9.4.2.tar.gz"],
        ),
        Change(
            f"CHG-{rng.randint(61000, 61999)}",
            "HR self-service certificate renewal",
            "b.oyelaran",
            ["app-hr-01"],
            ["b.oyelaran"],
            scenario.at(2 * 1440),
            scenario.at(2 * 1440 + 60),
            "scheduled",
            ["app-hr-01.pfx"],
        ),
        Change(
            f"CHG-{rng.randint(62000, 62999)}",
            "Firewall object cleanup for retired print servers",
            "a.lindqvist",
            [],
            ["a.lindqvist"],
            scenario.at(-1440),
            scenario.at(-1440 + 120),
            "completed",
            [],
        ),
    ]
    changes = [
        (
            c.change_id,
            c.title,
            c.owner,
            json.dumps(c.hosts),
            json.dumps(c.accounts),
            _iso(c.start),
            _iso(c.end),
            c.status,
            json.dumps(c.artifacts),
        )
        for c in sorted([*filler, *scenario.changes], key=lambda c: c.start)
    ]
    sources = sorted({e["metadata_log_source"] for e in scenario.events})
    noted = {n[0] for n in scenario.sensor_notes}
    health = [
        (
            source,
            "all-segments",
            "healthy",
            0.0,
            None,
            None,
            "Collector heartbeat nominal",
        )
        for source in sources
        if source not in noted
    ] + [
        (s, seg, status, rate, None, None, note)
        for s, seg, status, rate, note in scenario.sensor_notes
    ]
    edr = [
        (k, v if isinstance(v, str) else json.dumps(v, sort_keys=True))
        for k, v in sorted(scenario.edr.items())
    ]
    v, b, d = "VARCHAR", "BIGINT", "DOUBLE"
    tables = {
        "events": (EVENT_COLUMNS, _event_rows(scenario)),
        "behavior_ledger": (
            [
                ("entity_type", v),
                ("entity_value", v),
                ("field_name", v),
                ("observed_count", b),
                ("total_events", b),
                ("prevalence_pct", d),
                ("distinct_sources", b),
                ("first_seen", v),
                ("last_seen", v),
            ],
            _ledger_rows(scenario),
        ),
        "dhcp_leases": (
            [
                ("ip", v),
                ("hostname", v),
                ("mac", v),
                ("lease_start", v),
                ("lease_end", v),
                ("vlan", v),
            ],
            leases,
        ),
        "asset_inventory": (
            [
                ("hostname", v),
                ("ip", v),
                ("os", v),
                ("owner_team", v),
                ("criticality", v),
                ("environment", v),
                ("business_service", v),
                ("edr_sensor_id", v),
            ],
            assets,
        ),
        "change_history": (
            [
                ("change_id", v),
                ("title", v),
                ("owner", v),
                ("approved_hosts", v),
                ("approved_accounts", v),
                ("window_start", v),
                ("window_end", v),
                ("status", v),
                ("expected_artifacts", v),
            ],
            changes,
        ),
        "identity_aliases": (
            [
                ("sam_account", v),
                ("email", v),
                ("okta_uid", v),
                ("department", v),
                ("aws_iam_principal", v),
            ],
            identities,
        ),
        "sensor_health": (
            [
                ("log_source", v),
                ("segment", v),
                ("status", v),
                ("drop_rate_pct", d),
                ("gap_start", v),
                ("gap_end", v),
                ("notes", v),
            ],
            health,
        ),
    }
    if edr:
        tables["edr_context"] = ([("attribute", v), ("value", v)], edr)
    return tables


class LookalikeTruth(GroundTruth):
    """Answer key with the reason for the label. Never uploaded."""

    category: str = ""
    has_change_ticket: bool = False
    rationale: str = ""


def build(data_dir: Path = DATA_DIR) -> tuple[int, int]:
    from .lookalike_cases import all_scenarios

    telemetry_dir = data_dir / TELEMETRY_DIR
    if telemetry_dir.exists():
        shutil.rmtree(telemetry_dir)
    scenarios: list[SeedScenario] = []
    truths: list[GroundTruth] = []
    for scenario in all_scenarios():
        key = lookalike_key(scenario.sid)
        out_dir = telemetry_dir / key
        out_dir.mkdir(parents=True)
        tables = _tables(scenario)
        for name, (columns, rows) in tables.items():
            _write_parquet(out_dir / f"{name}.parquet", columns, rows)
        scenarios.append(
            SeedScenario(
                key=key,
                title=scenario.title,
                rule_name=scenario.rule_name,
                severity=CaseSeverity(scenario.severity),
                trigger_summary=scenario.trigger,
                entities=[Entity(type=t, value=v) for t, v in scenario.entities],
                log_sources=sorted({e["metadata_log_source"] for e in scenario.events}),
                tables=list(tables),
                alert_time=scenario.alert_time,
            )
        )
        expected, acceptable = map_verdict(scenario.label)
        truths.append(
            LookalikeTruth(
                key=key,
                scenario_id=scenario.sid,
                archetype=scenario.category,
                label=scenario.label,
                expected_verdict=expected,
                acceptable_verdicts=acceptable,
                tactic_id=scenario.tactic_id,
                technique_ids=scenario.technique_ids,
                category=scenario.category,
                has_change_ticket=scenario.has_ticket,
                rationale=scenario.rationale,
            )
        )
    scenarios.sort(key=lambda s: s.key)
    truths.sort(key=lambda t: t.key)
    (data_dir / SCENARIOS_FILE).write_bytes(dump_scenarios(scenarios))
    (data_dir / GROUND_TRUTH_FILE).write_bytes(
        json.dumps([t.model_dump(mode="json") for t in truths], indent=2).encode()
        + b"\n"
    )
    benign = sum(1 for t in truths if t.label == "benign")
    return benign, len(truths) - benign


def alert(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 2, day, hour, minute, tzinfo=UTC)


if __name__ == "__main__":
    benign_count, malicious_count = build()
    print(
        f"wrote {benign_count} benign and {malicious_count} malicious scenarios to {DATA_DIR}"
    )
