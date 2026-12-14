#!/usr/bin/env bash
# Install the provider plugin into one Hermes profile, with vibe_core vendored inside it.
#
#   scripts/install-plugin.sh <hermes-profile-home>      e.g. ~/.hermes/profiles/vibe-test
#
# The plugin directory gets its own copy of vibe_core (zero dependencies), so it
# works whatever interpreter the Hermes gateway runs on. The previous install is
# moved to <profile>/plugin-backups/mistral-vibe-subscription.<timestamp> (rollback =
# move it back). Backups and staging stay OUTSIDE model-providers/: Hermes loads every
# directory there as a plugin.
# Touching only that profile's plugins/model-providers directory; Hermes picks the
# new version up for new sessions.
set -euo pipefail

profile="${1:?usage: install-plugin.sh <hermes-profile-home>}"
[[ -d "$profile" ]] || { echo "not a directory: $profile" >&2; exit 1; }
repo="$(cd "$(dirname "$0")/.." && pwd)"
dest_parent="$profile/plugins/model-providers"
dest="$dest_parent/mistral-vibe-subscription"
mkdir -p "$dest_parent"

backups="$profile/plugin-backups"
mkdir -p "$backups"
chmod 700 "$backups"
stage="$(mktemp -d "$backups/.stage.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
cp -r "$repo/hermes_plugin/mistral_vibe_min/." "$stage/"
cp -r "$repo/vibe_core" "$stage/vibe_core"
find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
chmod -R go-w "$stage"
chmod 755 "$stage"

if [[ -e "$dest" ]]; then
  backup="$backups/mistral-vibe-subscription.$(date +%Y%m%d-%H%M%S)"
  mv "$dest" "$backup"
  echo "previous install kept at: $backup"
fi
mv "$stage" "$dest"
trap - EXIT
echo "installed: $dest (vibe_core vendored)"
