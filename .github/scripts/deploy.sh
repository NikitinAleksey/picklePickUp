#!/usr/bin/env bash
set -euo pipefail
umask 077

commit=${1:?Pass the tested commit SHA}
if [[ ! "$commit" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
    echo "Expected a full commit SHA." >&2
    exit 1
fi

cd "$HOME/projects/picklePickUp"
exec 9> "$HOME/.pickle-pickup-deploy.lock"
if ! flock -n 9; then
    echo "Another deployment is already running." >&2
    exit 1
fi

if [[ "$(git symbolic-ref --short HEAD)" != main ]]; then
    echo "Server checkout must be on main." >&2
    exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
    echo "Server checkout has local changes; deployment stopped." >&2
    exit 1
fi

GIT_TERMINAL_PROMPT=0 git fetch origin main
if [[ "$(git rev-parse origin/main)" != "$commit" ]]; then
    echo "Skipping an outdated run: main has moved to another commit."
    exit 0
fi
git merge-base --is-ancestor HEAD "$commit"
git merge --ff-only "$commit"

test -f .env
docker compose config --quiet
docker compose build bot

old_container=$(docker compose ps --all --quiet bot)
if [[ -z "$old_container" || "$old_container" == *$'\n'* ]]; then
    echo "Expected one existing bot container; complete the first manual launch." >&2
    exit 1
fi

# Check the running container's effective path before relying on the data backup.
docker exec "$old_container" /app/.venv/bin/python -c '
import os
import sys
from pathlib import Path

data = Path(sys.argv[1]).resolve()
database = Path(os.getenv("PICKUP_DB", "data/pickup.sqlite3")).resolve()
if not database.is_relative_to(data) or not database.is_file():
    raise SystemExit("Expected the existing SQLite database under /app/data.")
' /app/data

backup_root="$HOME/backups/picklePickUp"
mkdir -p "$backup_root"
backup_dir=$(mktemp -d "$backup_root/$(date -u +%Y%m%dT%H%M%SZ)-${commit:0:12}-XXXXXX")

resume_old_bot=false
# Invoked indirectly by the EXIT trap.
# shellcheck disable=SC2329
resume_old_bot_on_failure() {
    status=$?
    if (( status != 0 )) && [[ "$resume_old_bot" == true ]]; then
        echo "Backup did not complete; restarting the previous container." >&2
        docker start "$old_container" > /dev/null || echo "Could not restart the previous container." >&2
    fi
}
trap 'resume_old_bot_on_failure' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Stop the writer before copying SQLite together with any WAL/journal files.
resume_old_bot=true
docker stop "$old_container" > /dev/null
docker cp "$old_container:/app/data/." "$backup_dir/"
echo "Data backup: $backup_dir"

# Once the new version starts it may change the schema; never roll back data automatically.
resume_old_bot=false
docker compose up --detach --no-deps --no-build --force-recreate bot
new_container=$(docker compose ps --all --quiet bot)
if [[ -z "$new_container" || "$new_container" == "$old_container" || "$new_container" == *$'\n'* ]]; then
    echo "Expected one new bot container." >&2
    exit 1
fi

check_bot_process() {
    container_state=$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "$new_container")
    if [[ "$container_state" != 'true 0' ]]; then
        echo "Bot exited or restarted; inspect its logs on the server." >&2
        exit 1
    fi
}

for (( attempt = 1; attempt <= 30; attempt++ )); do
    check_bot_process
    startup_logs=$(docker logs --tail 100 "$new_container" 2>&1)
    if grep -Fq 'Run polling for bot' <<< "$startup_logs"; then
        sleep 2
        check_bot_process
        docker compose ps
        echo "Deployed $commit; polling startup confirmed."
        exit 0
    fi
    sleep 2
done

echo "Polling startup was not confirmed within 60 seconds; inspect logs on the server." >&2
exit 1
