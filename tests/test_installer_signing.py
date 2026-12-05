"""The installers verify the release signature: the keys they embed agree, and the fake release signs."""

import base64
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from release import fake_release

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "sniffdog-landing" / "public" / "install.sh"
INSTALL_PS1 = ROOT / "sniffdog-landing" / "public" / "install.ps1"
RELEASE_YML = ROOT / ".github" / "workflows" / "release.yml"
needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is not installed")


def _der(data: bytes, pos: int = 0):
    """One DER element at `pos`: (tag, content, position after it)."""
    tag, first = data[pos], data[pos + 1]
    pos += 2
    if first & 0x80:
        count = first & 0x7F
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    else:
        length = first
    return tag, data[pos:pos + length], pos + length


def _rsa_parts(pem: str) -> tuple[bytes, bytes]:
    """Modulus and exponent (big-endian, no leading zero) of a PEM SubjectPublicKeyInfo RSA key."""
    der = base64.b64decode("".join(line for line in pem.splitlines() if not line.startswith("-----")))
    _, spki, _ = _der(der)
    _, _, after_algorithm = _der(spki)
    _, bits, _ = _der(spki, after_algorithm)
    _, rsa_key, _ = _der(bits[1:])  # the bit string starts with its unused-bits byte
    _, modulus, after_modulus = _der(rsa_key)
    _, exponent, _ = _der(rsa_key, after_modulus)
    return modulus.lstrip(b"\0"), exponent.lstrip(b"\0")


def _embedded_pem() -> str:
    found = re.search(r'RELEASE_PUBKEY="(-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----)"',
                      INSTALL_SH.read_text(encoding="utf-8"), re.S)
    assert found, "install.sh has no embedded release public key"
    return found.group(1)


def test_both_installers_embed_the_same_release_key():
    modulus, exponent = _rsa_parts(_embedded_pem())
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    assert len(modulus) * 8 == 3072
    assert f'$ReleaseKeyModulus = "{base64.b64encode(modulus).decode()}"' in ps1
    assert f'$ReleaseKeyExponent = "{base64.b64encode(exponent).decode()}"' in ps1


def test_the_test_key_override_needs_the_test_server_override():
    sh = INSTALL_SH.read_text(encoding="utf-8")
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    assert re.search(r'\[ -n "\$\{SNIFFDOG_RELEASES_API:-\}" \] && \[ -n "\$\{SNIFFDOG_RELEASE_PUBKEY:-\}" \]', sh)
    assert "$env:SNIFFDOG_RELEASES_API -and $env:SNIFFDOG_RELEASE_PUBKEY_MODULUS" in ps1


def test_the_workflow_signs_and_publishes_the_signature():
    yml = RELEASE_YML.read_text(encoding="utf-8")
    assert "RELEASE_SIGNING_KEY" in yml
    assert "dist/SHA256SUMS dist/SHA256SUMS.sig" in yml


@needs_openssl
def test_fake_release_signs_its_checksums(tmp_path):
    dist, keys = tmp_path / "dist", tmp_path / "keys"
    dist.mkdir()
    (dist / "sniffdog-0.0.0-cp311-cp311-linux_x86_64.whl").write_bytes(b"wheel")
    fake_release.prepare(dist, 8765, keys)
    verify = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(keys / "test-pubkey.pem"),
                             "-signature", str(dist / "SHA256SUMS.sig"), str(dist / "SHA256SUMS")],
                            capture_output=True, text=True)
    assert verify.returncode == 0, verify.stderr
    (dist / "SHA256SUMS").write_bytes((dist / "SHA256SUMS").read_bytes() + b"# tampered\n")
    tampered = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(keys / "test-pubkey.pem"),
                               "-signature", str(dist / "SHA256SUMS.sig"), str(dist / "SHA256SUMS")],
                              capture_output=True, text=True)
    assert tampered.returncode != 0
    assert '"SHA256SUMS.sig"' in (dist / "releases" / "latest").read_text(encoding="utf-8")
    modulus, _ = _rsa_parts((keys / "test-pubkey.pem").read_text(encoding="ascii"))
    assert (keys / "test-pubkey.modulus").read_text(encoding="ascii") == base64.b64encode(modulus).decode()
