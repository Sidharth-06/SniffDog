#!/bin/sh
# Install Sniffdog on macOS or Linux:
#
#   curl -fsSL https://sniffdog.dev/install.sh | sh
#
# Downloads the compiled build for this machine from the latest release, checks the release's
# signature and the build's SHA-256, and installs it with uv (https://docs.astral.sh/uv/), which also
# brings Python 3.11 if you don't have it. Run it again to update. Set SNIFFDOG_VERSION=v0.2.0 to pin
# a release. The signature check needs openssl; without it nothing is installed.
set -eu

REPO="sniffdog-dev/sniffdog_plugin"
VERSION="${SNIFFDOG_VERSION:-latest}"

# The public key every release's SHA256SUMS is signed with (RSA-3072, SHA-256). It is the only thing
# that makes the checksums trustworthy: they come from the same place as the build.
RELEASE_PUBKEY="-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAwxwQTh2o8UN/lVZo1w0+
5aGAKjxtjAXmEM3QQLHdOYjz1fZGmtTgatyl2p93skZhcil60QToJIKD99clo3QT
Yq0eEaJQCwEMp29OXOe1v3mPfjqJ1E3MEBj5X8jR5+aaGvZNnwQeesedfGozG015
dNk94JJQumZ/5Eat628VGDx97pzqE58hDcddAWCnRx3E6nXrAmoQIkl70bc3tfEV
LtEnafnRd+Y1yvZiv7V8lPYrXVj8rIOH7iVe8apqXInBWrhwfZTjpmJ/zCn/GJ1J
5cIEWw6hxbDe4BTKAm9xWtEqp7lmJ1OrELjr1gD7k/kmYJVLEhW0CB4Astms/Uds
X2hN0levwOE+m29BiSd4WtT83DhVNgvK0MHGO4mUFKuec9CxiWdNOFoy3IbkaK8X
SMXKLdiK7e2LqlAMQGmOy64DaNGnpPSLieqqt5R8HcxUF50+Rqa6gbQlezWlSz/A
Cyj18LEq6nXbpSW2Njb1w/iwW/gFuvHCWb0CE3h+oMwzAgMBAAE=
-----END PUBLIC KEY-----"

say() { printf '%s\n' "$*"; }
fail() { printf 'sniffdog install: %s\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin) os="macosx" ;;
  Linux) os="linux" ;;
  *) fail "this installer is for macOS and Linux. On Windows run: irm https://sniffdog.dev/install.ps1 | iex" ;;
esac
case "$(uname -m)" in
  x86_64 | amd64) arch="x86_64" ;;
  arm64 | aarch64) arch=$([ "$os" = "macosx" ] && echo "arm64" || echo "aarch64") ;;
  *) fail "unsupported processor: $(uname -m)" ;;
esac

command -v curl >/dev/null 2>&1 || fail "curl is required"

RELEASES="${SNIFFDOG_RELEASES_API:-https://api.github.com/repos/$REPO/releases}"  # override: tests only
if [ "$VERSION" = "latest" ]; then
  api="$RELEASES/latest"
else
  api="$RELEASES/tags/$VERSION"
fi
release=$(curl -fsSL "$api") || fail "couldn't read the release list from GitHub"

# The wheel for this OS and processor, and the checksum file, from the release's assets.
wheel_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*"' | sed 's/.*"\(http[^"]*\)"/\1/' \
  | grep -E "/sniffdog-[^/]*-cp311-cp311-${os}_[^/]*${arch}\.whl$" | head -n 1)
sums_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*SHA256SUMS"' \
  | sed 's/.*"\(http[^"]*\)"/\1/' | head -n 1)
sig_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*SHA256SUMS\.sig"' \
  | sed 's/.*"\(http[^"]*\)"/\1/' | head -n 1)
[ -n "$wheel_url" ] || fail "no build for $os $arch in release $VERSION yet"
[ -n "$sums_url" ] || fail "release $VERSION has no SHA256SUMS"
[ -n "$sig_url" ] || fail "release $VERSION has no SHA256SUMS.sig, so it can't be verified; not installing"
command -v openssl >/dev/null 2>&1 || fail "openssl is needed to verify the release signature and wasn't found; install openssl, then run this again"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
wheel="$tmp/$(basename "$wheel_url")"
say "Downloading $(basename "$wheel_url")"
curl -fsSL -o "$wheel" "$wheel_url" || fail "download failed"
curl -fsSL -o "$tmp/SHA256SUMS" "$sums_url" || fail "checksum download failed"
curl -fsSL -o "$tmp/SHA256SUMS.sig" "$sig_url" || fail "signature download failed"

# A different key is accepted only when the installer is already pointed at a test server.
pubkey="$tmp/release-key.pub.pem"
if [ -n "${SNIFFDOG_RELEASES_API:-}" ] && [ -n "${SNIFFDOG_RELEASE_PUBKEY:-}" ]; then  # override: tests only
  cp "$SNIFFDOG_RELEASE_PUBKEY" "$pubkey" || fail "can't read the test public key"
else
  printf '%s\n' "$RELEASE_PUBKEY" > "$pubkey"
fi
# The checksums are only trusted once they verify against the release key.
openssl dgst -sha256 -verify "$pubkey" -signature "$tmp/SHA256SUMS.sig" "$tmp/SHA256SUMS" >/dev/null 2>&1 \
  || fail "signature check failed for release $VERSION; not installing"
say "Signature OK"

expected=$(grep " $(basename "$wheel")\$" "$tmp/SHA256SUMS" | cut -d' ' -f1)
if command -v sha256sum >/dev/null 2>&1; then
  actual=$(sha256sum "$wheel" | cut -d' ' -f1)
else
  actual=$(shasum -a 256 "$wheel" | cut -d' ' -f1)
fi
[ -n "$expected" ] && [ "$expected" = "$actual" ] || fail "checksum mismatch for $(basename "$wheel"); not installing"
say "Checksum OK"

if ! command -v uv >/dev/null 2>&1; then
  say "Installing uv (Python package manager)"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null || fail "couldn't install uv"
  PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null 2>&1 || fail "uv was installed but isn't on PATH; open a new terminal and run this again"
fi

say "Installing Sniffdog"
uv tool install --quiet --force --python 3.11 "$wheel" >/dev/null || fail "uv couldn't install the wheel"

bin=$(uv tool dir --bin)
case ":$PATH:" in
  *":$bin:"*) ;;
  *) uv tool update-shell >/dev/null 2>&1 || true
     say "Added $bin to your PATH; open a new terminal to use it." ;;
esac

installed=$("$bin/sniffdog" --version 2>/dev/null | sed 's/^sniffdog //')
# Sniffdog Team (the paid add-on) is per version: update it too when this machine had it or is logged in to a team
home="${SNIFFDOG_HOME:-$HOME/.sniffdog}"
if [ -d "$home/addons" ] || [ -f "$home/credentials.json" ]; then
  say "Updating Sniffdog Team"
  "$bin/sniffdog" team install || say "Sniffdog Team was not updated: run  sniffdog team install"
fi
# count the install (version, OS and processor only); skipped in CI, or with SNIFFDOG_TELEMETRY=off or DO_NOT_TRACK=1
if [ "${SNIFFDOG_TELEMETRY:-on}" != "off" ] && [ -z "${DO_NOT_TRACK:-}" ] && [ -z "${CI:-}${GITHUB_ACTIONS:-}" ]; then
  curl -fsS -m 3 -o /dev/null -X POST -H 'content-type: application/json'     -d "{\"source\":\"installer\",\"version\":\"$installed\",\"os\":\"$os\",\"arch\":\"$arch\",\"events\":[{\"name\":\"installer\"}]}"     https://api.sniffdog.dev/v1/events >/dev/null 2>&1 || true
fi

say ""
say "Sniffdog is installed: sniffdog $installed"
say "Next: run  sniffdog   (the first run asks for a model API key and offers to register your email, which is optional; sniffdog doctor shows what is connected)"
say "In Claude Code:  /plugin marketplace add sniffdog-dev/sniffdog_plugin  then  /plugin install sniffdog@sniffdog"
