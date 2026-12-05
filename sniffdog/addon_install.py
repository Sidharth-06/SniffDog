"""`sniffdog team install`: put Sniffdog Team (the paid add-on) next to this CLI.

The add-on is a compiled wheel published in the same release as the CLI, and listed in the release's signed
SHA256SUMS. This checks the signature with the release key the installers carry, checks the wheel against the list,
and unpacks it into ``~/.sniffdog/addons/<version>/``, outside the CLI's own environment, so updating the CLI never
removes it. Anything that does not check out installs nothing.
"""

from __future__ import annotations

import hashlib
import io
import platform
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

import httpx
import typer

from . import __version__
from .backends import CLIError

REPO = "sniffdog-dev/sniffdog_plugin"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases"

# The release signing key's public half: the same one install.sh and install.ps1 embed.
RELEASE_PUBKEY = b"""-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAwxwQTh2o8UN/lVZo1w0+
5aGAKjxtjAXmEM3QQLHdOYjz1fZGmtTgatyl2p93skZhcil60QToJIKD99clo3QT
Yq0eEaJQCwEMp29OXOe1v3mPfjqJ1E3MEBj5X8jR5+aaGvZNnwQeesedfGozG015
dNk94JJQumZ/5Eat628VGDx97pzqE58hDcddAWCnRx3E6nXrAmoQIkl70bc3tfEV
LtEnafnRd+Y1yvZiv7V8lPYrXVj8rIOH7iVe8apqXInBWrhwfZTjpmJ/zCn/GJ1J
5cIEWw6hxbDe4BTKAm9xWtEqp7lmJ1OrELjr1gD7k/kmYJVLEhW0CB4Astms/Uds
X2hN0levwOE+m29BiSd4WtT83DhVNgvK0MHGO4mUFKuec9CxiWdNOFoy3IbkaK8X
SMXKLdiK7e2LqlAMQGmOy64DaNGnpPSLieqqt5R8HcxUF50+Rqa6gbQlezWlSz/A
Cyj18LEq6nXbpSW2Njb1w/iwW/gFuvHCWb0CE3h+oMwzAgMBAAE=
-----END PUBLIC KEY-----
"""


def addon_dir(version: str = __version__) -> Path:
    from .addons import addons_root

    return addons_root() / version


def wheel_pattern(version: str, system: str | None = None, machine: str | None = None) -> re.Pattern:
    """The add-on wheel for this computer, as the installers name platforms (cp311, os, processor)."""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    if system == "windows":
        osn, arch = "win", "amd64"
    elif system == "darwin":
        osn, arch = "macosx", "arm64" if machine in ("arm64", "aarch64") else "x86_64"
    else:
        osn, arch = "linux", "aarch64" if machine in ("arm64", "aarch64") else "x86_64"
    return re.compile(rf"^sniffdog_team-{re.escape(version)}-cp311-cp311-{osn}_[^/]*{arch}\.whl$")


def verify_sums(sums: bytes, sig: bytes, pubkey: bytes = RELEASE_PUBKEY) -> dict[str, str]:
    """{file name: sha256} from a SHA256SUMS whose RSA-SHA256 signature checks out; CLIError otherwise."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_public_key(pubkey)
    try:
        key.verify(sig, sums, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr,call-arg]
    except InvalidSignature:
        raise CLIError("the release's SHA256SUMS is not signed with Sniffdog's release key: nothing installed") from None
    listed: dict[str, str] = {}
    for line in sums.decode("utf-8", "replace").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            listed[parts[1].lstrip("*")] = parts[0]
    return listed


def install(version: str = __version__, *, client: httpx.Client | None = None,
            pubkey: bytes = RELEASE_PUBKEY, pattern: re.Pattern | None = None) -> Path:
    """Download, check and unpack the add-on for ``version``; returns where it went. Nothing changes on failure."""
    http = client or httpx.Client(timeout=60, follow_redirects=True)
    try:
        r = http.get(f"{RELEASES_API}/tags/v{version}", headers={"Accept": "application/vnd.github+json"})
    except httpx.HTTPError as e:
        raise CLIError(f"cannot reach GitHub for release v{version}: {e}") from None
    if r.status_code != 200:
        raise CLIError(f"release v{version} not found (HTTP {r.status_code})")
    assets = {a.get("name", ""): a.get("browser_download_url", "") for a in r.json().get("assets") or []}
    pattern = pattern or wheel_pattern(version)
    name = next((n for n in sorted(assets) if pattern.match(n)), None)
    if name is None:
        raise CLIError(f"release v{version} has no Sniffdog Team build for this computer yet")
    if "SHA256SUMS" not in assets or "SHA256SUMS.sig" not in assets:
        raise CLIError(f"release v{version} has no signed SHA256SUMS: nothing installed")

    def fetch(url: str) -> bytes:
        try:
            got = http.get(url)
        except httpx.HTTPError as e:
            raise CLIError(f"download failed: {e}") from None
        if got.status_code != 200:
            raise CLIError(f"download failed: HTTP {got.status_code} for {url}")
        return got.content

    listed = verify_sums(fetch(assets["SHA256SUMS"]), fetch(assets["SHA256SUMS.sig"]), pubkey)
    wheel = fetch(assets[name])
    if listed.get(name) != hashlib.sha256(wheel).hexdigest():
        raise CLIError(f"{name} does not match the signed SHA256SUMS: nothing installed")

    dest = addon_dir(version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".install-", dir=dest.parent))
    try:
        with zipfile.ZipFile(io.BytesIO(wheel)) as z:
            for member in z.namelist():  # a wheel never writes outside its own folder
                target = (tmp / member).resolve()
                if not str(target).startswith(str(tmp.resolve())):
                    raise CLIError(f"{name} contains an unsafe path: nothing installed")
            z.extractall(tmp)
        if dest.exists():
            shutil.rmtree(dest)
        tmp.rename(dest)
    except zipfile.BadZipFile:
        raise CLIError(f"{name} is not a valid wheel: nothing installed") from None
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    for other in dest.parent.iterdir():  # earlier versions only take space
        if other.is_dir() and other != dest and not other.name.startswith("."):
            shutil.rmtree(other, ignore_errors=True)
    return dest


def install_cmd(version: Optional[str] = typer.Option(None, "--version", help="install another version (tests)")):
    """Install Sniffdog Team, the add-on for teams (signed, from the same release as this CLI)."""
    v = version or __version__
    try:
        where = install(v)
    except CLIError as e:
        print(f"error: {e}", file=sys.stderr)
        raise typer.Exit(1) from None
    print(f"Sniffdog Team {v} installed ({where}). Log in with `sniffdog login <invite>`.")
