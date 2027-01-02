#!/bin/bash
set -euo pipefail

ENV_FILE="/root/.borg-photos.env"
WEBHOOK_FILE="/root/.borg-discord-webhook"
LOG_PREFIX="[borg-check $(date '+%Y-%m-%d %H:%M')]"
log() { echo "${LOG_PREFIX} $*"; }

notify() {
    local colour="$1" title="$2" msg="$3" url=""
    [ "${colour}" = 3066993 ] && return 0
    local h; h="$(TZ=Europe/Paris date +%-H)"
    { [ "${h}" -ge 23 ] || [ "${h}" -lt 8 ]; } && return 0
    [ -r "${WEBHOOK_FILE}" ] && url="$(cat "${WEBHOOK_FILE}" 2>/dev/null)"
    [ -z "${url}" ] && return 0
    local payload
    payload="$(python3 -c 'import json,sys;print(json.dumps({"embeds":[{"title":sys.argv[1],"description":sys.argv[2],"color":int(sys.argv[3]),"footer":{"text":"borg-check.sh"}}]}))' \
        "${title}" "${msg}" "${colour}" 2>/dev/null)" || return 0
    curl -s -m 15 --retry 2 -o /dev/null -H "Content-Type: application/json" -d "${payload}" "${url}" || true
}

# shellcheck source=/dev/null
source "${ENV_FILE}"
export BORG_REPO BORG_PASSPHRASE
export BORG_RSH="${BORG_RSH:-ssh -i /root/.ssh/hetzner_borg -p 23 -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=10}"
export BORG_REMOTE_PATH="${BORG_REMOTE_PATH:-borg-1.2}"

OUT="$(mktemp)"
trap 'rm -f "${OUT}"' EXIT

log "Starting repository check..."
RC=0
borg check --show-rc --lock-wait 3600 2>&1 | tee "${OUT}" || RC="${PIPESTATUS[0]}"

if [ "${RC}" -eq 0 ]; then
    COUNT="$(borg list --short 2>/dev/null | wc -l)"
    log "Check PASSED (${COUNT} archives)."
    notify 3066993 "🟢 Borg check — OK" "Dépôt Hetzner sain, **${COUNT}** archives."
    exit 0
fi

# borg 1.2 : rc 1 = contrôle terminé, anomalies trouvées ; rc 2 = contrôle
# interrompu. Une anomalie déjà affichée prime sur une coupure survenue après.
# backup-watch.sh relit le mot entre parenthèses après FAILED.
LOG_HINT="Log : \`/var/log/state-backup.log\`"
if [ "${RC}" -eq 1 ] || grep -qE 'errors found|problems found\.|[Ii]ntegrity ?[Ee]rror' <(grep -v 'no problems found' "${OUT}"); then
    log "[ERROR] Check FAILED (damage), rc ${RC}."
    notify 15158332 "🔴 Borg check — DÉPÔT ENDOMMAGÉ" \
        "Le contrôle a trouvé des anomalies dans le dépôt Hetzner. Lire le log avant tout \`--repair\`."$'\n'"${LOG_HINT}"
elif grep -qE 'Connection closed by remote host|Broken pipe|Connection (reset|refused|timed out)|Timeout, server|Could not resolve hostname|No route to host|Network is unreachable' "${OUT}"; then
    log "[ERROR] Check FAILED (connection), rc ${RC}."
    notify 15105570 "🟠 Borg check — CONNEXION COUPÉE" \
        "Connexion à Hetzner perdue : le contrôle n'est pas allé au bout, l'intégrité reste à vérifier. À relancer."$'\n'"${LOG_HINT}"
else
    log "[ERROR] Check FAILED (incomplete), rc ${RC}."
    notify 15158332 "🔴 Borg check — NON TERMINÉ" \
        "Le contrôle s'est arrêté sur une erreur (code ${RC}), l'intégrité reste à vérifier."$'\n'"${LOG_HINT}"
fi
exit 1
