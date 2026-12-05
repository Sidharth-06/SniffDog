"""The triage playbook: a short checklist added to the agent's instructions for small local models.

A 4B model knows Kubernetes but wanders: it reads everything, repeats calls and answers at length. The playbook
maps each symptom to the one check that confirms it, says when to stop reading, and fixes the shape of the answer.
It is appended to the system prompt the model was trained with, never a replacement for it.

    SNIFFDOG_PLAYBOOK=auto   (default) on for local models (local:..., or an id containing "bloodhound")
    SNIFFDOG_PLAYBOOK=on     for every model
    SNIFFDOG_PLAYBOOK=off    never

This module has no imports from the rest of Sniffdog: the Kaggle eval loads it from its path.
"""

from __future__ import annotations

import os

PLAYBOOK = """
# Triage playbook (follow it in order)
Step 1. Look before you answer: k8s_get pods in the namespace, then k8s_describe the unhealthy pod. One or
two calls at a time.
Step 2. Read the signal and make the one check it calls for:
- OOMKilled or exit 137: compare the memory limit (k8s_describe the deployment) with use. Logs that grow
  steadily mean a leak; a jump under traffic means the limit is too small for the load.
- CrashLoopBackOff with exit 1: k8s_logs with previous=True. The last error lines name the cause (a missing
  environment variable, a bad config key, a dependency it cannot reach).
- ImagePullBackOff or ErrImagePull: k8s_events. A wrong tag, a missing image or registry credentials.
- Pending: k8s_events. Not enough cpu or memory, a node selector or taint no node matches, an unbound volume.
- Running but not Ready, or killed with exit 143: probe failures in k8s_events. Compare the probe's port and
  path with what the app listens on (its logs say).
- CreateContainerConfigError: a Secret or ConfigMap (or a key in one) that the pod references does not exist.
- Slow or failing requests without crashes: k8s_logs, then promql_query for latency, errors and saturation.
  Look for timeouts to a dependency, an exhausted connection pool, a full disk, x509 certificate errors, DNS.
Step 3. Stop reading once one cause explains every symptom. Never repeat a call with the same arguments.
Step 4. To fix: report_incident if there is no incident yet, plan_fixes, and run_canary only on a planned
contract. Never invent kubectl commands.

Answer in this shape, under 150 words:
Root cause: <one sentence that names the cause>
Evidence: <the exact log line, event or value>
Fix: <the planned fix, or what you recommend>
Uncertain: <what you did not confirm>
"""


def wanted(model_spec: str = "") -> bool:
    """Whether the playbook goes into this model's instructions."""
    mode = os.getenv("SNIFFDOG_PLAYBOOK", "auto").strip().lower()
    if mode in ("on", "1", "true", "yes"):
        return True
    if mode in ("off", "0", "false", "no"):
        return False
    spec = (model_spec or "").lower()
    return spec.startswith("local:") or "bloodhound" in spec
