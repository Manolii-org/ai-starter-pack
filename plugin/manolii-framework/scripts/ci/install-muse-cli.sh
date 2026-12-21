#!/usr/bin/env bash
# Install the official Muse CLI before the worker receives its subscription credential.
#
# This is the framework's one Muse CLI installer. Every Muse worker in every
# organisation installs through it, so the trust decision below is made once.
#
# It downloads one exact Muse release binary and stops unless its sha256 equals
# the reviewed pin for this architecture. No installer or launcher script runs,
# and Meta's install.sh is never used. Keep the pin in step with every other
# workflow that installs Muse (the actions-runner-fleet Codex review fallback
# pins the same release), so every organisation runs one reviewed version.
# MUSE_NO_AUTO_UPDATE=1 stops the binary replacing itself during the run.
#
# To move to a new release: take the version and per-architecture sha256 from
# Meta's official release manifest, review the release, then update MUSE_VERSION
# and both digests here and in every synced copy, in one change.
set -euo pipefail
unset OPENAI_API_KEY CODEX_API_KEY OPENAI_BASE_URL META_API_KEY MODEL_API_KEY \
  GH_TOKEN GITHUB_TOKEN MUSE_CODE_SUBSCRIPTION_KEY DOPPLER_TOKEN DOPPLER_TOKEN_PRD \
  DOPPLER_PERSONAL CODEX_SUBSCRIPTION_AUTH_JSON LITELLM_AGENT_PROXY_KEY
MUSE_VERSION="1.4.9-R6297.1"
case "$(uname -m)" in
  x86_64)
    muse_asset="muse-x86-linux"
    muse_sha256="a228010021276e112aa8422eb56ae82c0375405701950f6529bed4c9fe8abe05"
    ;;
  aarch64|arm64)
    muse_asset="muse-aarch64-linux"
    muse_sha256="d64c61f4357b246fb46ab4f01332b36066bb4ac17541a88f520680354a32e06a"
    ;;
  *)
    echo "::error::No pinned Muse $MUSE_VERSION binary for architecture $(uname -m)" >&2
    exit 1
    ;;
esac
export HOME="$RUNNER_TEMP/muse-home"
export MUSE_INSTALL_DIR="$RUNNER_TEMP/muse-bin"
export MUSE_NO_MODIFY_PATH=1
export MUSE_NO_AUTO_UPDATE=1
install -d -m 700 "$HOME" "$MUSE_INSTALL_DIR"
download="$RUNNER_TEMP/muse.download"
curl --fail --silent --show-error --location --max-redirs 3 --max-time 180 \
  --connect-timeout 10 --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$download" \
  "https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=$MUSE_VERSION&file=$muse_asset"
actual="$(sha256sum "$download" | cut -d' ' -f1)"
if [ "$actual" != "$muse_sha256" ]; then
  rm -f "$download"
  echo "::error::Muse $MUSE_VERSION ($muse_asset) does not match its pinned sha256 (got $actual); nothing was installed" >&2
  exit 1
fi
install -m 0755 "$download" "$MUSE_INSTALL_DIR/muse"
rm -f "$download"
{
  echo "MUSE_INSTALL_DIR=$MUSE_INSTALL_DIR"
  echo "MUSE_NO_MODIFY_PATH=1"
  echo "MUSE_NO_AUTO_UPDATE=1"
} >> "$GITHUB_ENV"
echo "$MUSE_INSTALL_DIR" >> "$GITHUB_PATH"
# Version probe: the binary's first run gets a scrubbed environment and a
# throwaway home. It cannot reach the Actions command files (GITHUB_ENV,
# GITHUB_OUTPUT, GITHUB_PATH) or leave state in the home that the later,
# credential-bearing run uses.
probe_home="$RUNNER_TEMP/muse-probe-home"
rm -rf "$probe_home"
install -d -m 700 "$probe_home"
trap 'rm -rf "$probe_home"' EXIT
env -i PATH="$PATH" HOME="$probe_home" MUSE_NO_AUTO_UPDATE=1 MUSE_NO_MODIFY_PATH=1 \
  timeout 30 "$MUSE_INSTALL_DIR/muse" --version
