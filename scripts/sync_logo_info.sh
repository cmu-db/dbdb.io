#!/bin/sh
# Pull the latest logo files from a remote server, then extract their info
# (hash, size, dimensions, colors, and the Ollama description/mascot).
#
# Usage: scripts/sync_logo_info.sh <remote-host> <remote-logos-dir>
#
# <remote-logos-dir> is the logos directory on the remote server. A relative
# path is resolved by rsync against the remote login's home directory, e.g.:
#   scripts/sync_logo_info.sh dbdb.io /var/www/dbdb.io/media/logos/
#
# rsync never deletes local logos that are missing on the remote server.

set -eu

if [ "$#" -ne 2 ]; then
    echo "Usage: $0 <remote-host> <remote-logos-dir>" >&2
    exit 1
fi
REMOTE_HOST="$1"
# Trailing slash: copy the directory's contents, not the directory itself
REMOTE_LOGOS="${2%/}/"

# Run from the project root so the relative paths and manage.py work from anywhere
cd "$(dirname "$0")/.."

LOCKFILE="/run/lock/sync_logo_info.lock"
exec 9>"$LOCKFILE"
flock --nonblock 9 || { echo "sync_logo_info.sh: already running, exiting." >&2; exit 1; }

mkdir -p media/logos
rsync -az --info=stats1 "${REMOTE_HOST}:${REMOTE_LOGOS}" media/logos/

uv run ./manage.py extract_logo_info --skip-errors
