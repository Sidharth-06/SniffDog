"""Serve wheels as a GitHub-style release on localhost, to test the installers before publishing.

    python release/fake_release.py dist 8765 keys &
    SNIFFDOG_RELEASES_API=http://127.0.0.1:8765/releases \
    SNIFFDOG_RELEASE_PUBKEY=keys/test-pubkey.pem sh sniffdog-landing/public/install.sh

Serves /releases/latest (the release JSON the installers read), the wheels, SHA256SUMS, and
SHA256SUMS.sig. The signature comes from a throwaway key pair made at startup in the keys directory
(a new temp directory if none is given), never in dist and never committed. The installers only accept
that key's public half through their test-only overrides, which the keys directory carries:
test-pubkey.pem (for install.sh) and test-pubkey.modulus (base64, for install.ps1).
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _openssl(*args: str) -> str:
    if not shutil.which("openssl"):
        raise SystemExit("openssl is needed to sign the test release")
    done = subprocess.run(["openssl", *args], check=True, capture_output=True, text=True)
    return done.stdout


def make_test_key(keys: Path) -> Path:
    """Make a throwaway RSA-3072 key pair in `keys`; return the private key's path."""
    keys.mkdir(parents=True, exist_ok=True)
    private = keys / "test-key.pem"
    public = keys / "test-pubkey.pem"
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(private))
    _openssl("rsa", "-in", str(private), "-pubout", "-out", str(public))
    return private


def public_modulus_b64(public_pem: Path) -> str:
    """The modulus of a PEM public key as base64 of its big-endian bytes, as install.ps1 embeds it."""
    line = _openssl("rsa", "-pubin", "-in", str(public_pem), "-noout", "-modulus").strip()
    digits = line.split("=", 1)[1]
    raw = bytes.fromhex(digits.zfill(len(digits) + len(digits) % 2)).lstrip(b"\0")
    return base64.b64encode(raw).decode("ascii")


def sign(private: Path, target: Path) -> Path:
    """Sign `target` the way the release does: RSA PKCS#1 v1.5 with SHA-256, detached and binary."""
    sig = target.with_name(target.name + ".sig")
    _openssl("dgst", "-sha256", "-sign", str(private), "-out", str(sig), str(target))
    return sig


def prepare(dist: Path, port: int, keys: Path) -> None:
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        raise SystemExit(f"no wheels in {dist}")
    private = make_test_key(keys)
    (keys / "test-pubkey.modulus").write_text(public_modulus_b64(keys / "test-pubkey.pem"), encoding="ascii")
    sums = "".join(f"{hashlib.sha256(w.read_bytes()).hexdigest()}  {w.name}\n" for w in wheels)
    (dist / "SHA256SUMS").write_bytes(sums.encode("utf-8"))
    sign(private, dist / "SHA256SUMS")
    base = f"http://127.0.0.1:{port}"
    assets = [{"name": p.name, "browser_download_url": f"{base}/{p.name}"}
              for p in [*wheels, dist / "SHA256SUMS", dist / "SHA256SUMS.sig"]]
    releases = dist / "releases"
    releases.mkdir(exist_ok=True)
    (releases / "latest").write_text(json.dumps({"tag_name": "v0.0.0-test", "assets": assets}, indent=1),
                                     encoding="utf-8")


class Handler(SimpleHTTPRequestHandler):
    def guess_type(self, path):  # the release JSON is served as JSON, like GitHub's API
        return "application/json" if "/releases/" in str(path).replace("\\", "/") else super().guess_type(path)


def main() -> None:
    dist, port = Path(sys.argv[1]).resolve(), int(sys.argv[2])
    keys = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else Path(tempfile.mkdtemp(prefix="sniffdog-testkey-"))
    prepare(dist, port, keys)
    handler = partial(Handler, directory=str(dist))
    print(f"serving {dist} on {port}", flush=True)
    print(f"test public key: {keys / 'test-pubkey.pem'}", flush=True)
    print(f"test public key modulus (base64): {(keys / 'test-pubkey.modulus').read_text(encoding='ascii')}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()


if __name__ == "__main__":
    main()
