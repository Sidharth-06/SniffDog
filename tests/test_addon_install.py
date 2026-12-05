"""`sniffdog team install` (sniffdog/addon_install.py): only a wheel listed in a correctly signed SHA256SUMS goes in."""

import hashlib
import io
import re
import zipfile
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sniffdog import addon_install, backends
from sniffdog.backends import CLIError

V = "9.9.9"
WHEEL = f"sniffdog_team-{V}-cp311-cp311-win_amd64.whl"
PATTERN = re.compile(rf"^sniffdog_team-{re.escape(V)}-cp311-cp311-win_[^/]*amd64\.whl$")
ROOT = Path(__file__).resolve().parent.parent


def _wheel() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("sniffdog_team.pyd", b"compiled")
        z.writestr(f"sniffdog_team-{V}.dist-info/METADATA", "Name: sniffdog_team\n")
    return buf.getvalue()


def _key():
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return k, pub


def _release(wheel: bytes, listed: bytes, signer) -> httpx.Client:
    sums = f"{hashlib.sha256(listed).hexdigest()}  {WHEEL}\n".encode()
    sig = signer.sign(sums, padding.PKCS1v15(), hashes.SHA256())
    files = {WHEEL: wheel, "SHA256SUMS": sums, "SHA256SUMS.sig": sig}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/releases/tags/v{V}"):
            return httpx.Response(200, json={"assets": [{"name": n, "browser_download_url": f"https://dl.test/{n}"}
                                                        for n in files]})
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=files[name]) if name in files else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "HOME", tmp_path)
    return tmp_path


def test_install_from_signed_release(home):
    key, pub = _key()
    w = _wheel()
    dest = addon_install.install(V, client=_release(w, w, key), pubkey=pub, pattern=PATTERN)
    assert dest == home / "addons" / V
    assert (dest / "sniffdog_team.pyd").read_bytes() == b"compiled"


def test_tampered_wheel_installs_nothing(home):
    key, pub = _key()
    w = _wheel()
    with pytest.raises(CLIError, match="does not match the signed SHA256SUMS"):
        addon_install.install(V, client=_release(w + b"x", w, key), pubkey=pub, pattern=PATTERN)
    assert not (home / "addons" / V).exists()


def test_bad_signature_installs_nothing(home):
    _, pub = _key()
    other, _ = _key()
    w = _wheel()
    with pytest.raises(CLIError, match="not signed with Sniffdog's release key"):
        addon_install.install(V, client=_release(w, w, other), pubkey=pub, pattern=PATTERN)
    assert not (home / "addons" / V).exists()


def test_installer_patterns_skip_addon_wheel():
    sh = (ROOT / "sniffdog-landing/public/install.sh").read_text(encoding="utf-8")
    ps = (ROOT / "sniffdog-landing/public/install.ps1").read_text(encoding="utf-8")
    sh_pat = re.search(r'grep -E "(/sniffdog-[^"]+)"', sh).group(1).replace("${os}", "linux").replace("${arch}", "x86_64")
    ps_pat = re.search(r"-match '(\^sniffdog-[^']+)'", ps).group(1)
    for addon in ("sniffdog_team-0.2.3-cp311-cp311-linux_x86_64.whl", "sniffdog_team-0.2.3-cp311-cp311-win_amd64.whl"):
        assert not re.search(sh_pat, "/" + addon) and not re.search(ps_pat, addon)
    assert re.search(sh_pat, "/sniffdog-0.2.3-cp311-cp311-linux_x86_64.whl")
    assert re.search(ps_pat, "sniffdog-0.2.3-cp311-cp311-win_amd64.whl")
    assert addon_install.wheel_pattern("0.2.3", "Windows", "AMD64").match("sniffdog_team-0.2.3-cp311-cp311-win_amd64.whl")
    assert _release_key_is_the_installers(sh)


def _release_key_is_the_installers(sh: str) -> bool:
    """The add-on installer trusts exactly the key the shell installer embeds."""
    pem = re.search(r'RELEASE_PUBKEY="(-----BEGIN PUBLIC KEY-----.+?-----END PUBLIC KEY-----)"', sh, re.S).group(1)
    return pem.strip() == addon_install.RELEASE_PUBKEY.decode().strip()
