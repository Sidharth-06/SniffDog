"""Build Sniffdog as a compiled wheel: native modules only, no Python source, bytecode or stubs.

`sniffdog` and `backend.harness` are compiled with Nuitka into one native module per package. The
wheel holds those two files, the metadata, and the licenses. The dependencies are not
bundled: the installer (uv) fetches them from PyPI, so their licenses travel with them.

    python -m release.build_wheel            # build for this machine into dist/
    python -m release.build_wheel --check X  # only check a wheel for leaks
    python -m release.build_wheel --addon ../sniffdog-cloud/client   # Sniffdog Team, the private add-on

The add-on (``sniffdog_team``) is built the same way from a checkout of the private repository, into a wheel named
``sniffdog_team-...`` that the installers' ``sniffdog-`` patterns never pick up; its version must be the CLI's.

The build fails if anything other than compiled modules and metadata would ship.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import platform
import subprocess
import sys
import sysconfig
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = {"sniffdog": ["sniffdog"], "backend": ["backend.harness"]}  # top-level package -> what it includes
LEAKS = (".py", ".pyc", ".pyo", ".pyi", ".pyx", ".c", ".h")
MODELS_DIR = "sniffdog_models"  # model weights that ship with the CLI (the forecaster): data, not code
MODEL_SUFFIXES = (".onnx",)
NATIVE = (".pyd", ".so")


@dataclass
class WheelSpec:
    name: str
    version: str
    python_tag: str  # e.g. cp311
    platform: str  # e.g. win_amd64
    requires_python: str
    dependencies: list[str]
    scripts: dict[str, str]
    summary: str
    license_files: list[Path] = field(default_factory=list)
    modules: list[Path] = field(default_factory=list)  # compiled extension modules, placed at the wheel root
    models: list[Path] = field(default_factory=list)  # model files, placed under sniffdog_models/
    license: str = "Apache-2.0"

    @property
    def tag(self) -> str:
        return f"{self.python_tag}-{self.python_tag}-{self.platform}"


def platform_tag(raw: str | None = None, machine: str | None = None) -> str:
    """The wheel's platform tag. On a Mac the tag names the processor the modules were compiled for: Python
    itself may be a universal build, but compiled modules are not, and installers look for arm64 or x86_64."""
    tag = (raw or sysconfig.get_platform()).replace("-", "_").replace(".", "_")
    if tag.startswith("macosx_") and tag.rsplit("_", 1)[-1] not in ("arm64", "x86_64"):
        arch = "arm64" if (machine or platform.machine()).lower() in ("arm64", "aarch64") else "x86_64"
        major, minor = tag.split("_")[1:3]
        if arch == "arm64" and int(major) < 11:
            major, minor = "11", "0"  # there is no Apple Silicon before macOS 11, and installers reject such a tag
        tag = f"macosx_{major}_{minor}_{arch}"
    return tag


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def assemble(spec: WheelSpec, out_dir: Path) -> Path:
    """Write the wheel and return its path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    info = f"{spec.name}-{spec.version}.dist-info"
    files: list[tuple[str, bytes]] = [(m.name, m.read_bytes()) for m in spec.modules]
    files += [(f"{MODELS_DIR}/{m.name}", m.read_bytes()) for m in spec.models]

    meta = [
        "Metadata-Version: 2.1",
        f"Name: {spec.name}",
        f"Version: {spec.version}",
        f"Summary: {spec.summary}",
        "Home-page: https://sniffdog.dev",
        f"License: {spec.license}",
        f"Requires-Python: {spec.requires_python}",
        *[f"Requires-Dist: {d}" for d in spec.dependencies],
    ]
    files.append((f"{info}/METADATA", ("\n".join(meta) + "\n").encode()))
    files.append((f"{info}/WHEEL", (
        "Wheel-Version: 1.0\nGenerator: sniffdog-release\nRoot-Is-Purelib: false\n"
        f"Tag: {spec.tag}\n").encode()))
    if spec.scripts:
        eps = "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in spec.scripts.items())
        files.append((f"{info}/entry_points.txt", eps.encode()))
    for lf in spec.license_files:
        files.append((f"{info}/licenses/{lf.name}", lf.read_bytes()))

    record = "".join(f"{path},{_digest(data)},{len(data)}\n" for path, data in files) + f"{info}/RECORD,,\n"
    whl = out_dir / f"{spec.name}-{spec.version}-{spec.tag}.whl"
    with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as z:
        for path, data in files:
            z.writestr(path, data)
        z.writestr(f"{info}/RECORD", record)
    return whl


def check_wheel(whl: Path, expect: tuple[str, ...] = ("sniffdog", "backend"), *, models: bool = True) -> list[str]:
    """Everything wrong with a wheel we are about to publish: any source, bytecode or stub file, any
    file outside the compiled modules and metadata, or a compiled package that is missing."""
    problems: list[str] = []
    with zipfile.ZipFile(whl) as z:
        names = z.namelist()
    native = [n for n in names if "/" not in n and n.endswith(NATIVE)]
    for n in names:
        if n.lower().endswith(LEAKS) or "__pycache__" in n:
            problems.append(f"source, bytecode or stub would ship: {n}")
        elif n.startswith(f"{MODELS_DIR}/") and n.lower().endswith(MODEL_SUFFIXES) and n.count("/") == 1:
            continue  # a model file: data, and expected
        elif not (n in native or ".dist-info/" in n):
            problems.append(f"unexpected file would ship: {n}")
    for pkg in expect:
        if not any(n.split(".")[0] == pkg for n in native):
            problems.append(f"compiled package missing: {pkg}")
    if models and f"{MODELS_DIR}/toto2-4m.onnx" not in names:
        problems.append(f"the forecaster model is missing: {MODELS_DIR}/toto2-4m.onnx")
    return problems


def compile_packages(build_dir: Path, packages: dict[str, list[str]] = PACKAGES, cwd: Path = ROOT) -> list[Path]:
    """Compile each package with Nuitka into one native module; return the module files."""
    build_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for pkg, includes in packages.items():
        cmd = [sys.executable, "-m", "nuitka", "--mode=module", pkg, f"--output-dir={build_dir}", "--no-pyi-file",
               "--remove-output", "--assume-yes-for-downloads", "--quiet",
               *[f"--include-package={i}" for i in includes]]
        print("compiling", pkg, flush=True)
        subprocess.run(cmd, cwd=cwd, check=True)
        built = [p for p in build_dir.iterdir() if p.name.split(".")[0] == pkg and p.suffix in NATIVE]
        if len(built) != 1:
            raise SystemExit(f"expected one compiled module for {pkg}, found {[p.name for p in built]}")
        out.append(built[0])
    return out


def spec_from_pyproject(modules: list[Path]) -> WheelSpec:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    py = f"cp{sys.version_info.major}{sys.version_info.minor}"
    nxt = f"{sys.version_info.major}.{sys.version_info.minor + 1}"
    return WheelSpec(
        name=project["name"], version=project["version"], python_tag=py, platform=platform_tag(),
        requires_python=f">={sys.version_info.major}.{sys.version_info.minor},<{nxt}",
        dependencies=list(project["dependencies"]), scripts=dict(project["scripts"]),
        summary=project.get("description", ""),
        license_files=[ROOT / "LICENSE", ROOT / "NOTICE", ROOT / "THIRD_PARTY_NOTICES", ROOT / "sniffdog" / "evolve" / "LICENSE.harness2"],
        modules=modules,
        models=sorted((ROOT / "sniffdog" / "models").glob("*.onnx")))


ADDON = "sniffdog_team"


def addon_spec(client: Path, modules: list[Path]) -> WheelSpec:
    """The add-on's wheel: proprietary, no scripts or models, and the CLI's own version (checked)."""
    import re

    project = tomllib.loads((client / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    cli = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    declared = re.search(r'__version__ = "([^"]+)"', (client / ADDON / "__init__.py").read_text(encoding="utf-8"))
    if project["version"] != cli or not declared or declared.group(1) != cli:
        raise SystemExit(f"Sniffdog Team's version ({project['version']}, __version__ "
                         f"{declared.group(1) if declared else '?'}) must be the CLI's ({cli})")
    py = f"cp{sys.version_info.major}{sys.version_info.minor}"
    nxt = f"{sys.version_info.major}.{sys.version_info.minor + 1}"
    return WheelSpec(
        name=ADDON, version=project["version"], python_tag=py, platform=platform_tag(),
        requires_python=f">={sys.version_info.major}.{sys.version_info.minor},<{nxt}",
        dependencies=list(project["dependencies"]), scripts={}, summary=project.get("description", ""),
        license_files=[client / "LICENSE"], modules=modules, license="Proprietary")


def check_any(whl: Path) -> list[str]:
    if whl.name.startswith(f"{ADDON}-"):
        return check_wheel(whl, (ADDON,), models=False)
    return check_wheel(whl)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m release.build_wheel")
    ap.add_argument("--out", type=Path, default=ROOT / "dist")
    ap.add_argument("--build", type=Path, default=ROOT / "build" / "nuitka")
    ap.add_argument("--check", type=Path, help="only check this wheel")
    ap.add_argument("--addon", type=Path, help="build Sniffdog Team from this checkout of the private client/ folder")
    args = ap.parse_args(argv)

    if args.check:
        whl = args.check
    elif args.addon:
        client = args.addon.resolve()
        whl = assemble(addon_spec(client, compile_packages(args.build / ADDON, {ADDON: [ADDON]}, client)), args.out)
    else:
        whl = assemble(spec_from_pyproject(compile_packages(args.build)), args.out)
    problems = check_any(whl)
    for p in problems:
        print("LEAK CHECK FAILED:", p, file=sys.stderr)
    if not problems:
        print(f"built {whl} (compiled modules only)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
