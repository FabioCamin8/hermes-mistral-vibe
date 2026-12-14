#!/usr/bin/env bash
# Make Mistral Vibe available to every user on this host (run on the Hermes host as root).
# Installs a pinned, root-owned copy in /opt/mistral-vibe and links the entry points into
# /usr/local/bin. It does NOT touch root's existing install and does NOT copy credentials:
# each user (e.g. `hermes`) signs in once with the device-code flow.
set -euo pipefail

VERSION="${VIBE_VERSION:-3.2.1}"
PREFIX="/opt/mistral-vibe"
TARGET_USER="${TARGET_USER:-hermes}"

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
id "$TARGET_USER" >/dev/null 2>&1 || { echo "user $TARGET_USER not found" >&2; exit 1; }

if command -v uv >/dev/null 2>&1; then
  uv venv --python ">=3.11" "$PREFIX"
  uv pip install --python "$PREFIX/bin/python" "mistral-vibe==$VERSION"
else
  python3 -m venv "$PREFIX"
  "$PREFIX/bin/pip" install --quiet "mistral-vibe==$VERSION"
fi
chown -R root:root "$PREFIX"
chmod -R go-w "$PREFIX"

for bin in vibe vibe-acp vibe-app-server; do
  ln -sfn "$PREFIX/bin/$bin" "/usr/local/bin/$bin"
done

echo "== installed:"; /usr/local/bin/vibe --version || true

# Show which token store the hermes user will get (keyring backend present? else file store).
sudo -u "$TARGET_USER" -H "$PREFIX/bin/python" -c \
  'import keyring; print("keyring backend for user:", type(keyring.get_keyring()).__name__)' || true

cat <<EOF

Next (interactive, once):
  sudo -iu $TARGET_USER env VIBE_CLI_OIDC_FLOW=device vibe --setup
    -> open the printed URL on any device, approve with the Mistral account that owns the subscription
  sudo -iu $TARGET_USER ls -la ~$TARGET_USER/.vibe     # expect drwx------ ; token file -rw-------

If the keyring backend above is not 'fail'/'null' and the hermes service has no unlocked
D-Bus session, force the file store for that user (shell + service env):
  VIBE_TOKEN_STORE=file
Do NOT set MISTRAL_API_KEY anywhere for this user.
EOF
