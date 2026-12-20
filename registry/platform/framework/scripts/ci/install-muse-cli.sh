#!/usr/bin/env bash
# Install the official Muse CLI before the review worker receives its subscription credential.
set -euo pipefail
unset OPENAI_API_KEY CODEX_API_KEY OPENAI_BASE_URL META_API_KEY MODEL_API_KEY \
  GH_TOKEN GITHUB_TOKEN MUSE_CODE_SUBSCRIPTION_KEY DOPPLER_TOKEN DOPPLER_TOKEN_PRD \
  DOPPLER_PERSONAL
export HOME="$RUNNER_TEMP/muse-home"
export MUSE_INSTALL_DIR="$RUNNER_TEMP/muse-bin"
export MUSE_NO_MODIFY_PATH=1
install -d -m 700 "$HOME" "$MUSE_INSTALL_DIR"
curl --fail --silent --show-error --location --max-time 30 --connect-timeout 10 \
  --proto '=https' --tlsv1.2 \
  -o "$RUNNER_TEMP/muse-install.sh" https://dev.meta.ai/install.sh
bash -n "$RUNNER_TEMP/muse-install.sh"
bash "$RUNNER_TEMP/muse-install.sh"
{
  echo "MUSE_INSTALL_DIR=$MUSE_INSTALL_DIR"
  echo "MUSE_NO_MODIFY_PATH=1"
} >> "$GITHUB_ENV"
echo "$MUSE_INSTALL_DIR" >> "$GITHUB_PATH"
"$MUSE_INSTALL_DIR/muse" --version
