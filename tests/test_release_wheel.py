"""The compiled wheel: only native modules ship, never source, bytecode or stubs."""

import base64
import hashlib
import zipfile

import pytest

from release.build_wheel import WheelSpec, assemble, check_wheel, platform_tag


def _spec(tmp_path, *names):
    files = []
    for n in names:
        p = tmp_path / n
        p.write_bytes(b"\x00native " + n.encode())
        files.append(p)
    model = tmp_path / "toto2-4m.onnx"  # the forecaster ships with every wheel
    model.write_bytes(b"onnx")
    return WheelSpec(name="sniffdog", version="0.2.0", python_tag="cp311", platform="win_amd64",
                     requires_python=">=3.11,<3.12", dependencies=["httpx>=0.25.0", "rich>=15"],
                     scripts={"sniffdog": "sniffdog.cli:main", "sniffdog-guard": "sniffdog.guard:main"},
                     summary="Fixes that prove they work.", license_files=[], modules=files, models=[model])


def test_assemble_writes_a_valid_wheel(tmp_path):
    whl = assemble(_spec(tmp_path, "sniffdog.cp311-win_amd64.pyd", "backend.cp311-win_amd64.pyd"), tmp_path / "out")
    assert whl.name == "sniffdog-0.2.0-cp311-cp311-win_amd64.whl"
    with zipfile.ZipFile(whl) as z:
        names = set(z.namelist())
        assert {"sniffdog.cp311-win_amd64.pyd", "backend.cp311-win_amd64.pyd"} <= names
        info = "sniffdog-0.2.0.dist-info/"
        wheel = z.read(info + "WHEEL").decode()
        assert "Root-Is-Purelib: false" in wheel and "Tag: cp311-cp311-win_amd64" in wheel
        meta = z.read(info + "METADATA").decode()
        assert "Requires-Dist: httpx>=0.25.0" in meta and "Requires-Python: >=3.11,<3.12" in meta
        assert "sniffdog-guard = sniffdog.guard:main" in z.read(info + "entry_points.txt").decode()
        record = z.read(info + "RECORD").decode().splitlines()
        for line in record:
            path, digest, size = line.rsplit(",", 2)
            if path.endswith("RECORD"):
                assert digest == "" and size == ""
                continue
            data = z.read(path)
            expect = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            assert digest == f"sha256={expect}" and int(size) == len(data)
    assert check_wheel(whl) == []


@pytest.mark.parametrize("leak", ["sniffdog/cli.py", "backend/harness/loop.pyc", "sniffdog.pyi",
                                  "sniffdog/__pycache__/agent.cpython-311.pyc", "backend/harness/x.py"])
def test_check_wheel_rejects_any_source_bytecode_or_stub(tmp_path, leak):
    whl = assemble(_spec(tmp_path, "sniffdog.cp311-win_amd64.pyd"), tmp_path / "out")
    with zipfile.ZipFile(whl, "a") as z:
        z.writestr(leak, "print('secret')")
    problems = check_wheel(whl)
    assert problems and leak in problems[0]


def test_check_wheel_needs_both_compiled_packages(tmp_path):
    whl = assemble(_spec(tmp_path, "sniffdog.cp311-win_amd64.pyd"), tmp_path / "out")
    assert any("backend" in p for p in check_wheel(whl, expect=("sniffdog", "backend")))


@pytest.mark.parametrize("raw,tag", [("win-amd64", "win_amd64"), ("macosx-14.0-arm64", "macosx_14_0_arm64"),
                                     ("linux-x86_64", "linux_x86_64"), ("linux-aarch64", "linux_aarch64")])
def test_platform_tag(raw, tag):
    assert platform_tag(raw) == tag


@pytest.mark.parametrize("raw,machine,tag", [
    ("macosx-10.9-universal2", "arm64", "macosx_11_0_arm64"),  # Apple Silicon starts at macOS 11
    ("macosx-10.9-universal2", "x86_64", "macosx_10_9_x86_64"),
    ("macosx-11.0-universal2", "arm64", "macosx_11_0_arm64"),
    ("macosx-14.0-arm64", "arm64", "macosx_14_0_arm64"),
    ("linux-x86_64", "x86_64", "linux_x86_64"),
])
def test_a_mac_build_is_labelled_for_the_processor_it_was_compiled_for(raw, machine, tag):
    """Python on a Mac may itself be universal, but the compiled modules run on one processor only: a build
    labelled universal2 is never found by an installer looking for arm64 or x86_64."""
    assert platform_tag(raw, machine) == tag
