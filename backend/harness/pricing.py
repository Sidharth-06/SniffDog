"""What resources cost, so savings can be said in money.

A request is what Kubernetes reserves on a node, so it is what a cluster pays for, used or not. The rates default to
on-demand cloud prices, about $23 per vCPU-month and $3.10 per GiB-month of memory, and every figure Sniffdog shows
says it is an estimate at these rates. Set your own (e.g. what your nodes really cost after discounts):

    SNIFFDOG_PRICE_VCPU_HOUR=0.0316   SNIFFDOG_PRICE_GIB_HOUR=0.00424
"""

from __future__ import annotations

import os

HOURS_PER_MONTH = 730.0
DEFAULT_VCPU_HOUR = 0.031611
DEFAULT_GIB_HOUR = 0.004237


def rates() -> tuple[float, float, bool]:
    """(USD per vCPU-hour, USD per GiB-hour, whether these are the user's own rates)."""
    def num(name: str, default: float) -> tuple[float, bool]:
        try:
            v = float(os.environ[name])
            return (v, True) if v > 0 else (default, False)
        except (KeyError, ValueError):
            return default, False

    cpu, own_cpu = num("SNIFFDOG_PRICE_VCPU_HOUR", DEFAULT_VCPU_HOUR)
    mem, own_mem = num("SNIFFDOG_PRICE_GIB_HOUR", DEFAULT_GIB_HOUR)
    return cpu, mem, own_cpu and own_mem


def monthly(cpu_millicores: float = 0.0, memory_mib: float = 0.0) -> float:
    """USD per month for this much reserved CPU and memory."""
    cpu, mem, _ = rates()
    return (cpu_millicores / 1000 * cpu + memory_mib / 1024 * mem) * HOURS_PER_MONTH


def basis() -> str:
    """How a money figure was made, said once next to it."""
    cpu, mem, own = rates()
    where = "your rates" if own else "default on-demand rates"
    return (f"estimate at {where} (${cpu * HOURS_PER_MONTH:.0f}/vCPU-month, ${mem * HOURS_PER_MONTH:.2f}/GiB-month; "
            "set SNIFFDOG_PRICE_VCPU_HOUR and SNIFFDOG_PRICE_GIB_HOUR to your own)" if not own else f"at {where}")


def usd(x: float) -> str:
    return f"${x:,.0f}" if x >= 10 else f"${x:,.2f}"
