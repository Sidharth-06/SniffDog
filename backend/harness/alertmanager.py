"""Prometheus Alertmanager → Sniffdog incidents.

Point an Alertmanager webhook receiver at ``POST /api/integrations/alertmanager``::

    receivers:
      - name: sniffdog
        webhook_configs:
          - url: http://sniffdog:8000/api/integrations/alertmanager
            send_resolved: true
            http_config: {authorization: {credentials: <SNIFFDOG_API_KEY>}}

Each *firing* alert that maps to a known failure type and a concrete Kubernetes workload becomes
one incident, with a stable id per (fingerprint, startsAt), so Alertmanager's repeat notifications
never re-plan the same incident. Alerts are never guessed into a failure type: unknown alert names
are skipped and reported unless the rule carries a ``sniffdog_failure_type`` label.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .prometheus import k8s_entity_id

# kube-prometheus-stack / common community rule names -> Sniffdog failure types
ALERT_FAILURE_TYPES: dict[str, str] = {
    "KubePodCrashLooping": "crash",
    "KubeContainerOOMKilled": "oom",
    "ContainerOOMKilled": "oom",
    "KubePodOOMKilled": "oom",
    "ContainerMemoryNearLimit": "oom",
    "CPUThrottlingHigh": "cpu_throttling",
    "KubePersistentVolumeFillingUp": "disk_full",
    "HighErrorRate": "crash",
    "HighRequestLatency": "latency_spike",
    "HighLatency": "latency_spike",
    "KafkaConsumerLagHigh": "queue_backlog",
    "RabbitmqQueueBacklog": "queue_backlog",
    "X509CertificateExpiringSoon": "ssl_expiry",
    "SSLCertExpiringSoon": "ssl_expiry",
    "CoreDNSErrorsHigh": "dns_failure",
}

# the metric each failure type is judged on, and which way "bad" points (Sniffdog metric names)
FAILURE_METRIC: dict[str, tuple[str, str, str]] = {
    "oom": ("memory_usage", "up", "Memory usage"),
    "crash": ("restart_count", "up", "Container restarts"),
    "cpu_throttling": ("cpu_throttled_pct", "up", "CPU throttling"),
    "disk_full": ("disk_usage", "up", "Disk usage"),
    "latency_spike": ("p99_latency", "up", "p99 latency"),
    "queue_backlog": ("queue_lag", "up", "Queue lag"),
    "ssl_expiry": ("cert_days_remaining", "down", "Certificate days remaining"),
    "dns_failure": ("dns_errors", "up", "DNS errors"),
}

_DNS1123 = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
# <deployment>-<replicaset hash>-<pod suffix>, as the Deployment controller names pods
_DEPLOYMENT_POD = re.compile(r"^(?P<dep>[a-z0-9]([-a-z0-9]*[a-z0-9])?)-[bcdfghjklmnpqrstvwxz2456789]{6,10}-[a-z0-9]{5}$")


@dataclass
class Skipped:
    alertname: str
    reason: str


@dataclass
class Translation:
    incidents: list[dict] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)  # incident ids whose alert resolved
    skipped: list[Skipped] = field(default_factory=list)


def workload_of(labels: dict) -> str | None:
    """The Deployment an alert is about, or None when it is not a Deployment-managed workload."""
    dep = (labels.get("deployment") or "").strip().lower()
    if _DNS1123.match(dep):
        return dep
    m = _DEPLOYMENT_POD.match((labels.get("pod") or "").strip().lower())
    return m.group("dep") if m else None


def _epoch(ts: str | None) -> int:
    if not ts:
        return 0
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def incident_id(alert: dict) -> str:
    return f"am-{alert.get('fingerprint') or 'nofp'}-{_epoch(alert.get('startsAt'))}"


def translate(payload: dict, *, current_value=None) -> Translation:
    """Turn an Alertmanager webhook payload (version 4) into Sniffdog incidents.

    ``current_value(entity_id, metric) -> float | None`` may supply the live reading at intake.
    """
    out = Translation()
    common = payload.get("commonLabels") or {}
    for alert in payload.get("alerts") or []:
        labels = {**common, **(alert.get("labels") or {})}
        annotations = alert.get("annotations") or {}
        name = labels.get("alertname", "")
        if alert.get("status") == "resolved":
            out.resolved.append(incident_id(alert))
            continue
        failure = (labels.get("sniffdog_failure_type") or ALERT_FAILURE_TYPES.get(name) or "").strip()
        if not failure:
            out.skipped.append(Skipped(name, "no failure-type mapping (add a sniffdog_failure_type label)"))
            continue
        ns = (labels.get("namespace") or "").strip().lower()
        dep = workload_of(labels)
        if not _DNS1123.match(ns) or not dep:
            out.skipped.append(Skipped(name, "alert does not identify a Deployment (namespace + deployment/pod)"))
            continue
        metric, direction, pretty = FAILURE_METRIC.get(failure, (labels.get("sniffdog_metric", ""), "up", ""))
        entity = k8s_entity_id(ns, dep)
        rc = {"metric": pretty or metric, "metric_key": metric, "direction": direction}
        if current_value is not None and metric:
            rc["currentValue"] = current_value(entity, metric)
        out.incidents.append({
            "id": incident_id(alert),
            "source": "alertmanager",
            "entity_id": entity,
            "entity_name": dep,
            "entity_type": "service",
            "deployment": dep,
            "namespace": ns,
            "failure_type": failure,
            "failure_label": name,
            "severity": "critical" if labels.get("severity") == "critical" else "warning",
            "confidence": 1.0,  # observed by a rule, not predicted
            "time_to_failure": 0,
            "explanation": annotations.get("description") or annotations.get("summary") or name,
            "root_cause_attribution": [rc],
            "ml_insights": {"causal_chains": []},
            "alert": {"labels": labels, "annotations": annotations, "startsAt": alert.get("startsAt"),
                      "generatorURL": alert.get("generatorURL"), "fingerprint": alert.get("fingerprint")},
        })
    return out
