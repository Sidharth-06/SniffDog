"""A FixHarness for one process (the CLI), built from the environment without the web app.

The CLI runs approved canaries in its own process: the executor is the current kubeconfig's
cluster when reachable (``SNIFFDOG_HARNESS_EXECUTOR=auto|k8s``), the simulated one for demos,
or none (plan-only). Per-arm and before/after telemetry come from Prometheus: the URL in
``SNIFFDOG_PROMETHEUS_URL`` when set, otherwise the Prometheus service found in the cluster and read
through the API server. Without either nothing is measurable and runs are held, never guessed.

The harness remembers what it is connected to (``cluster``, ``metrics_label``) so that commands can
say "no kubeconfig found" instead of failing later with something vaguer.
"""

from __future__ import annotations

import logging
import os

from .collab import Workspace
from .default_runbooks import DEFAULT_RUNBOOKS
from .executors import K8sDeploymentExecutor, SimulatedExecutor
from .gitops import hook_from_env
from .loop import FixHarness
from .memory import FixMemory
from .model import OpenAICompatModel
from .prometheus import find_prometheus
from .proposers import MemoryProposer, ModelProposer, RunbookProposer
from .runtime import _causal_config

logger = logging.getLogger(__name__)


class NoMetrics:
    """No telemetry configured: every read is 'no data', so contracts are held rather than guessed."""

    async def read(self, entity_id: str, metric: str):
        return None

    def list_metrics(self, entity_id: str) -> list[str]:
        return []


def _kubernetes_executor():
    """(executor, api client, status): the executor is None when no cluster answers, and the status says why."""
    from . import kube

    status = kube.cluster_status(fresh=False)
    if not status.ok:
        logger.info("no reachable cluster for the CLI executor: %s", status.problem)
        return None, None, status
    try:
        from kubernetes import client

        api = kube.api_client()
        return K8sDeploymentExecutor(client.AppsV1Api(api), client.CoreV1Api(api)), api, status
    except Exception as exc:  # noqa: BLE001 - e.g. the kubernetes package is missing
        problem, fix = kube.explain(exc, context=status.context, server=status.server)
        return None, None, kube.ClusterStatus(False, context=status.context, server=status.server,
                                              problem=problem, fix=fix)


def _configured_prometheus() -> bool:
    return bool(os.getenv("SNIFFDOG_PROMETHEUS_URL") or os.getenv("PII_PROMETHEUS_URL"))


def build_local_harness(memory: FixMemory, checkpoint_path: str | None = None) -> FixHarness:
    mode = os.getenv("SNIFFDOG_HARNESS_EXECUTOR", "auto").strip().lower()
    executor, api, cluster = None, None, None
    if mode == "simulated":
        executor = SimulatedExecutor()
    elif mode in ("auto", "k8s"):
        executor, api, cluster = _kubernetes_executor()
    # a configured URL is used as it is; the cluster is only searched when one is connected
    prometheus = find_prometheus(api) if (api is not None or _configured_prometheus()) else None
    proposers = [MemoryProposer(), RunbookProposer(DEFAULT_RUNBOOKS)]
    model = OpenAICompatModel.from_env()
    if model is not None:
        proposers.append(ModelProposer(model))
    harness = FixHarness(
        memory, proposers, prometheus.source() if prometheus else NoMetrics(), executor,
        namespace=os.getenv("SNIFFDOG_K8S_NAMESPACE", "default"),
        checkpoint_path=checkpoint_path,
        runbooks=DEFAULT_RUNBOOKS,
        causal=_causal_config(),
    )
    harness.cluster = cluster  # None when no cluster was asked for (simulated or plan-only)
    harness.metrics_label = prometheus.label if prometheus else ""
    if executor is not None:
        gitops = hook_from_env(memory, executor, receipt_fn=Workspace(memory).issue_receipt)
        if gitops is not None:
            harness.hooks.append(gitops)
    return harness
