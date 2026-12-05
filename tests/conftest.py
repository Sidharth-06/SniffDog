"""Pytest path setup for local package imports, and a quiet environment for every test."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _no_reporting(monkeypatch):
    """Tests never report usage to sniffdog.dev, and never stop at the first-run registration prompt."""
    monkeypatch.setenv("SNIFFDOG_TELEMETRY_URL", "")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    monkeypatch.delenv("SNIFFDOG_EMAIL", raising=False)
    # the test runner has no terminal: approvals are allowed here on purpose (tests of the rule remove this)
    monkeypatch.setenv("SNIFFDOG_UNATTENDED_APPROVE", "1")
    monkeypatch.delenv("SNIFFDOG_CLONE", raising=False)
    from sniffdog import telemetry

    monkeypatch.setattr(telemetry, "registered", lambda: True)


@pytest.fixture(autouse=True)
def _private_learning(monkeypatch, tmp_path):
    """What Sniffdog learns from tests stays in the test's own folder, and nothing learns in the background."""
    from sniffdog.evolve import config as evolve_config

    monkeypatch.setattr(evolve_config, "ROOT", tmp_path / "evolve")
    monkeypatch.setattr(evolve_config, "HARNESS_DIR", tmp_path / "harness")
    monkeypatch.setenv("SNIFFDOG_LEARN_BACKGROUND", "off")



@pytest.fixture(autouse=True)
def _private_records(monkeypatch, tmp_path):
    """Tool-call records and the proactive policy of tests stay in the test's own folder."""
    from sniffdog import attention, toolcheck

    monkeypatch.setattr(toolcheck, "_path", lambda: tmp_path / "toolcheck.json")
    monkeypatch.setattr(attention, "HOME", tmp_path)
    attention._SAID.clear()
