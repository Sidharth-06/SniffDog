"""Process-wide harness wiring from environment variables.

Environment:
    SNIFFDOG_DATABASE_URL       one Postgres for everything on a team server (postgresql://...); unset = SQLite files
    SNIFFDOG_MEMORY_DB          fix memory + workspace: SQLite path or Postgres URL (runs/fix_memory.sqlite3)
    SNIFFDOG_CHECKPOINT_DB      LangGraph checkpoints (durable approvals + crash recovery)
                                                                (runs/harness_checkpoints.sqlite3)
    SNIFFDOG_HARNESS_EXECUTOR   auto | k8s | simulated | none   (auto: real cluster if reachable, else none)
    SNIFFDOG_K8S_NAMESPACE      namespace workloads live in     (default)
    SNIFFDOG_AUTONOMY_MAX       suggest | canary_auto           (suggest)
    SNIFFDOG_MEMORY_COUNT_SIMULATED  count simulated runs as evidence (false)
    SNIFFDOG_MEMORY_COUNT_HUMAN      count operator-attested recoveries as evidence (true)
    SNIFFDOG_MODEL_URL / _NAME / _API_KEY   fine-tuned model endpoint (unset = model proposer off)
    SNIFFDOG_PROMETHEUS_URL     verify k8s/<ns>/<deployment> entities on live Prometheus (unset = store only)
    SNIFFDOG_PROMETHEUS_TOKEN   bearer token for Prometheus, if it needs one
    SNIFFDOG_PROM_QUERIES       JSON file of {metric: PromQL template} overriding/adding to the defaults
    SNIFFDOG_CAUSAL_CANARY      on | off: verify splittable fixes with treatment/control arms first (on)
    SNIFFDOG_CAUSAL_REPLICAS    pods per canary arm (1)
    SNIFFDOG_GITOPS_CONFIG      GitOps mapping (default .sniffdog/gitops.yaml): confirmed fixes become PRs
    SNIFFDOG_GITHUB_TOKEN       open the PRs on GitHub (else the branch is pushed for a human to open)
    SNIFFDOG_ARGOCD             auto | off: pause Argo CD self-heal while a fix is promoted (auto)
"""

from __future__ import annotations

import logging
import os

from .causal import CausalConfig
from .collab import Workspace
from .db import database_url
from .gitops import hook_from_env
from .executors import K8sDeploymentExecutor, SimulatedExecutor
from .loop import FixHarness
from .memory import FixMemory
from .metrics import StoreMetricSource
from .model import OpenAICompatModel
from .policy import AutonomyPolicy, Policy
from .prometheus import find_prometheus, PrometheusMetricSource, RoutingMetricSource
from .proposers import MemoryProposer, ModelProposer, RunbookProposer

logger = logging.getLogger(__name__)

_harness: FixHarness | None = None
_config: dict = {}


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def configure_harness(*, store, k8s_executor=None, runbook_definitions: list[dict] | None = None) -> None:
    """Register process dependencies; the harness itself is built lazily on first use."""
    global _harness
    _config.update(store=store, k8s_executor=k8s_executor, runbooks=runbook_definitions or [])
    _harness = None


def build_harness() -> FixHarness:
    store = _config.get("store")
    if store is None:
        raise RuntimeError("configure_harness() must be called before get_harness()")

    memory = FixMemory(
        database_url("SNIFFDOG_MEMORY_DB", "runs/fix_memory.sqlite3"),
        count_simulated=_truthy("SNIFFDOG_MEMORY_COUNT_SIMULATED"),
        count_human=os.getenv("SNIFFDOG_MEMORY_COUNT_HUMAN", "true").strip().lower() in ("1", "true", "yes"),
    )

    proposers = [MemoryProposer(), RunbookProposer(_config.get("runbooks", []))]
    model = OpenAICompatModel.from_env()
    if model is not None:
        proposers.append(ModelProposer(model))
        logger.info("harness: model proposer enabled (%s)", model.name)

    mode = os.getenv("SNIFFDOG_HARNESS_EXECUTOR", "auto").strip().lower()
    k8s = _config.get("k8s_executor")
    executor = None
    if mode in ("auto", "k8s") and k8s is not None and getattr(k8s, "apps_v1", None) is not None:
        executor = K8sDeploymentExecutor(k8s.apps_v1, getattr(k8s, "core_v1", None))
    elif mode == "simulated":
        executor = SimulatedExecutor()
    elif mode == "k8s":
        logger.warning("SNIFFDOG_HARNESS_EXECUTOR=k8s but no cluster is reachable; harness is plan-only")
    if executor is None:
        logger.info("harness: no executor (plan-only); set SNIFFDOG_HARNESS_EXECUTOR to enable execution")

    metrics = StoreMetricSource(store)
    prom = PrometheusMetricSource.from_env()
    api = getattr(getattr(k8s, "apps_v1", None), "api_client", None) if isinstance(executor, K8sDeploymentExecutor) else None
    if prom is None and getattr(api, "configuration", None) is not None:
        found = find_prometheus(api)  # nobody set a URL: use the Prometheus service in the cluster
        if found is not None:
            prom = found.source()
            logger.info("harness: found Prometheus at %s", found.label)
    if prom is not None:
        metrics = RoutingMetricSource(prom, metrics)
        logger.info("harness: verifying Kubernetes entities against Prometheus")

    harness = FixHarness(
        memory,
        proposers,
        metrics,
        executor,
        policy=Policy(),
        autonomy=AutonomyPolicy.from_env(),
        namespace=os.getenv("SNIFFDOG_K8S_NAMESPACE", "default"),
        checkpoint_path=database_url("SNIFFDOG_CHECKPOINT_DB", "runs/harness_checkpoints.sqlite3"),
        runbooks=_config.get("runbooks", []),
        causal=_causal_config(),
    )
    if executor is not None:
        gitops = hook_from_env(memory, executor, receipt_fn=lambda cid: get_workspace().issue_receipt(cid))
        if gitops is not None:
            harness.hooks.append(gitops)
            logger.info("harness: confirmed fixes open GitOps PRs on %s", gitops.config.repo)
    return harness


def _causal_config() -> CausalConfig | None:
    if os.getenv("SNIFFDOG_CAUSAL_CANARY", "on").strip().lower() in ("0", "off", "false", "no"):
        return None
    return CausalConfig(replicas=max(1, int(os.getenv("SNIFFDOG_CAUSAL_REPLICAS", "1"))))


_workspace: Workspace | None = None


def get_workspace() -> Workspace:
    """The team workspace over the harness's fix memory; it issues receipts on every verdict."""
    global _workspace
    harness = get_harness()
    if _workspace is None or _workspace.memory is not harness.memory:
        _workspace = Workspace(harness.memory)
        harness.subscribe(_workspace.on_harness_event)
    return _workspace


def get_harness() -> FixHarness:
    global _harness
    if _harness is None:
        _harness = build_harness()
    return _harness
