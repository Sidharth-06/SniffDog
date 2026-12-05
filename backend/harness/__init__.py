"""Sniffdog fix harness: falsifiable fixes, outcome-aware memory, earned autonomy.

Names are loaded when first used. Reading the fix memory (``sniffdog fixes``, the tracker, receipts)
needs none of the model or graph libraries, and importing them costs seconds on every command.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_HOME = {
    "contract": ("AbortCondition", "Action", "ActionKind", "Comparator", "Evidence", "Expectation", "FixContract",
                 "ModelProposal", "ModelProposalSet", "Outcome", "model_output_schema"),
    "executors": ("K8sDeploymentExecutor", "SimulatedExecutor"),
    "loop": ("FixHarness", "HarnessError", "NoExecutor", "NotRunnable", "Plan", "RunReport"),
    "memory": ("FixMemory", "RecalledFix"),
    "metrics": ("StoreMetricSource",),
    "model": ("LangChainModel", "ModelRequest", "OpenAICompatModel"),
    "policy": ("AutonomyPolicy", "Policy"),
    "proposers": ("MemoryProposer", "ModelProposer", "Proposal", "RunbookProposer"),
    "signature": ("IncidentSignature", "similarity"),
}
_WHERE = {name: module for module, names in _HOME.items() for name in names}

__all__ = sorted(_WHERE)


def __getattr__(name: str):
    module = _WHERE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f".{module}", __name__), name)
    globals()[name] = value  # next time it is a plain attribute
    return value


def __dir__():
    return sorted({*globals(), *_WHERE})


if TYPE_CHECKING:  # for editors and type checkers; nothing here runs
    from .contract import (  # noqa: F401
        AbortCondition,
        Action,
        ActionKind,
        Comparator,
        Evidence,
        Expectation,
        FixContract,
        ModelProposal,
        ModelProposalSet,
        Outcome,
        model_output_schema,
    )
    from .executors import K8sDeploymentExecutor, SimulatedExecutor  # noqa: F401
    from .loop import FixHarness, HarnessError, NoExecutor, NotRunnable, Plan, RunReport  # noqa: F401
    from .memory import FixMemory, RecalledFix  # noqa: F401
    from .metrics import StoreMetricSource  # noqa: F401
    from .model import LangChainModel, ModelRequest, OpenAICompatModel  # noqa: F401
    from .policy import AutonomyPolicy, Policy  # noqa: F401
    from .proposers import MemoryProposer, ModelProposer, Proposal, RunbookProposer  # noqa: F401
    from .signature import IncidentSignature, similarity  # noqa: F401
