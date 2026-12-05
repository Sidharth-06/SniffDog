"""Settings for the harness-evolution method, taken from Sniffdog's own configuration.

Harness² read these from environment variables and a .env file and pointed them at Vertex, OpenCode and Codex.
In Sniffdog the improver is the user's own model chain, rollouts are Sniffdog's own agent replaying recorded
incidents, and everything lives under SNIFFDOG_HOME.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..backends import HOME

ROOT = Path(os.getenv("SNIFFDOG_EVOLVE_DIR", HOME / "evolve"))
HARNESS_DIR = HOME / "harness"  # the adopted harness the agent loads (versions under HARNESS_DIR/.versions)

# the improver channel: Sniffdog's own agent loop with file tools, on the user's configured model
CHANNELS = ("sniffdog",)
DEFAULT_PROPOSER_CHANNEL = "sniffdog"
IMPROVER_MODEL = os.getenv("SNIFFDOG_IMPROVER_MODEL", "")  # "" = the strongest model in the user's chain
PROPOSER_MODEL_BY_CHANNEL = {"sniffdog": IMPROVER_MODEL}

PHASE_WIDTH = 2  # candidates proposed per phase (general and incident-specific)
TRANSPORT_ATTEMPTS = 2
PROPOSER_CONCURRENCY = 1  # one improver session at a time: it runs in the background next to the user's work

# a day's background spend, as a share of the user's configured budget (budget_usd)
DAILY_SHARE = float(os.getenv("SNIFFDOG_EVOLVE_SHARE", "0.10"))
