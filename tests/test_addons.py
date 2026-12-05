"""The open-source CLI without Sniffdog Team (sniffdog/addons.py): solo, and it says how to get Team."""

import sys

import pytest
from typer.testing import CliRunner

from sniffdog import __version__, addons, backends


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """No add-on loaded yet, this test's own home, and no sniffdog_team module left over."""
    monkeypatch.setattr(addons, "_loaded", [])
    monkeypatch.setattr(addons, "_said", set())
    monkeypatch.setattr(backends, "HOME", tmp_path)
    monkeypatch.setattr(backends, "CREDENTIALS", tmp_path / "credentials.json")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    saved = sys.modules.pop("sniffdog_team", None)
    yield tmp_path
    sys.modules.pop("sniffdog_team", None)
    if saved is not None:
        sys.modules["sniffdog_team"] = saved


def _output(result) -> str:
    try:
        return result.output + (result.stderr or "")
    except ValueError:
        return result.output


def test_no_addon_team_commands_say_how_to_get_it(fresh):
    from sniffdog.cli import app

    for args in (["team", "list"], ["login", "sdi_x"], ["team", "passkey", "add"]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1, args
        assert "sniffdog team install" in _output(result)


def test_saved_login_without_addon_is_solo(fresh, capsys):
    backends.save_credentials("https://team.test/t/t_abcdefghij", "tok", handle="admin")
    assert type(backends.get_backend()) is backends.LocalBackend
    backends.get_backend()
    err = capsys.readouterr().err
    assert err.count("Sniffdog Team is not installed") == 1


def test_version_mismatch_is_solo(fresh, monkeypatch, capsys):
    pkg = fresh / "addons" / __version__ / "sniffdog_team"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.0.1"\n', encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert addons.team() is None
    err = capsys.readouterr().err
    assert "0.0.1" in err and __version__ in err and "sniffdog team install" in err


def test_journal_stays_local_without_addon(fresh):
    from backend.harness import journal

    backends.save_credentials("https://team.test/t/t_abcdefghij", "tok", handle="admin")
    assert journal._team() is None
    assert addons.me() == "admin"  # the team handle stays on entries while the add-on is missing


# ── from the final review ─────────────────────────────────────────────────────

def test_without_the_addon_team_entries_wait_instead_of_staying_local(fresh):
    from backend.harness import journal

    backends.save_credentials("https://team.test/t/t_abcdefghij", "tok", handle="priya")
    journal.write("try.apply", "env POOL_SIZE 10 -> 40", namespace="shop", workload="checkout")
    assert journal.waiting() == 1  # sent once Sniffdog Team is back
    assert addons.me() == "priya"


def test_cli_never_points_at_removed_team_commands():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "sniffdog"
    hits = [p.name for p in root.glob("*.py") if "team init" in p.read_text(encoding="utf-8")]
    assert hits == []
