#!/usr/bin/env bash
# Install the official Muse CLI before the worker receives its subscription credential.
#
# This is the framework's one Muse CLI installer. Every Muse worker in every
# organisation installs through it, so the trust decision below is made once.
#
# The launcher is pinned: it must match MUSE_LAUNCHER_SHA256, reviewed in this
# repository, or the install stops before anything runs. Meta's install.sh is
# not used; it would run whatever launcher the server returns. The launcher
# then fetches the muse-stable binary and checks it against the sha256 in
# Meta's release manifest. MUSE_NO_AUTO_UPDATE=1 stops the launcher replacing
# itself or the binary with unreviewed code during the run.
#
# When Meta publishes a new launcher this install fails closed. To update:
# download https://api.meta.ai/muse-launcher.sh, review the diff, then set
# MUSE_LAUNCHER_SHA256 to its sha256 here and in every synced copy.
set -euo pipefail
unset OPENAI_API_KEY CODEX_API_KEY OPENAI_BASE_URL META_API_KEY MODEL_API_KEY \
  GH_TOKEN GITHUB_TOKEN MUSE_CODE_SUBSCRIPTION_KEY DOPPLER_TOKEN DOPPLER_TOKEN_PRD \
  DOPPLER_PERSONAL CODEX_SUBSCRIPTION_AUTH_JSON LITELLM_AGENT_PROXY_KEY
# launcher_version 4, reviewed 2026-12-21.
MUSE_LAUNCHER_SHA256="ffb95b823e2a71f49ce98f9ddcb7cd7c731b77615aae9f5f253819c69453079f"
MUSE_LAUNCHER_URL="https://api.meta.ai/muse-launcher.sh"
export HOME="$RUNNER_TEMP/muse-home"
export MUSE_INSTALL_DIR="$RUNNER_TEMP/muse-bin"
export MUSE_NO_MODIFY_PATH=1
export MUSE_NO_AUTO_UPDATE=1
install -d -m 700 "$HOME" "$MUSE_INSTALL_DIR"
launcher_tmp="$RUNNER_TEMP/muse-launcher.sh"
curl --fail --silent --show-error --location --max-redirs 3 --max-time 30 \
  --connect-timeout 10 --proto '=https' --proto-redir '=https' --tlsv1.2 \
  -o "$launcher_tmp" "$MUSE_LAUNCHER_URL"
actual="$(sha256sum "$launcher_tmp" | cut -d' ' -f1)"
if [ "$actual" != "$MUSE_LAUNCHER_SHA256" ]; then
  echo "::error::Muse launcher changed upstream (sha256 $actual); review it and update MUSE_LAUNCHER_SHA256 in scripts/ci/install-muse-cli.sh" >&2
  exit 1
fi
bash -n "$launcher_tmp"
install -m 0755 "$launcher_tmp" "$MUSE_INSTALL_DIR/muse"
rm -f "$launcher_tmp"
MUSE_LAUNCHER_INSTALL=1 timeout 300 "$MUSE_INSTALL_DIR/muse"
{
  echo "MUSE_INSTALL_DIR=$MUSE_INSTALL_DIR"
  echo "MUSE_NO_MODIFY_PATH=1"
  echo "MUSE_NO_AUTO_UPDATE=1"
} >> "$GITHUB_ENV"
echo "$MUSE_INSTALL_DIR" >> "$GITHUB_PATH"
timeout 30 "$MUSE_INSTALL_DIR/muse" --version
