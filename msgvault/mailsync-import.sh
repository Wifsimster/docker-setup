#!/bin/bash
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

setting() { sed -n "s/^$1=//p" .env | tail -1; }

IDENTIFIER="$(setting MAILSYNC_IDENTIFIER)"
SOURCE_TYPE="$(setting MAILSYNC_SOURCE_TYPE)"
: "${IDENTIFIER:?set MAILSYNC_IDENTIFIER in .env}"
: "${SOURCE_TYPE:?set MAILSYNC_SOURCE_TYPE in .env}"

docker exec msgvault msgvault import-maildir /mailsync/Maildir \
    --identifier "${IDENTIFIER}" \
    --source-type "${SOURCE_TYPE}"

touch /srv/mailsync-state/last-pickup
