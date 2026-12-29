# msgvault (archive de messages) et relais Orbite

msgvault garde l'archive des messages (Gmail, courriel professionnel, SMS, historique des
messageries). Elle tournait sur la VM `codedev`, retirée en décembre 2026. Orbite la lit
par un relais en lecture seule.

```
orbite ──(orbite-msgvault, interne)──► orbite-relay ──(api, interne)──► msgvault ──(sortie)──► Gmail…
```

| Conteneur | Rôle | Réseaux |
|---|---|---|
| `msgvault` | archive et synchronisations, aucun port publié | `api`, `sortie` |
| `orbite-relay` | liste blanche de routes en lecture, seul à détenir la clé msgvault avec msgvault lui-même | `api`, `orbite-msgvault` (`10.203.89.2`) |

- Orbite n'est sur aucun réseau commun avec msgvault : il ne peut joindre que le relais.
- `api` et `orbite-msgvault` sont internes : le relais n'a pas d'accès à Internet.
- **Démarrer `msgvault` avant `orbite`** : c'est ce projet qui crée le réseau
  `orbite-msgvault`. S'il manque, `docker compose up -d` d'Orbite échoue, y compris pendant
  son déploiement automatique.
- Ni msgvault ni le relais n'ont d'étiquette Watchtower. L'image msgvault est épinglée : une
  montée de version peut migrer la base et changer l'API lue par Orbite.

## Fichiers sur la VM (non versionnés)

| Chemin | Propriétaire, droits | Contenu |
|---|---|---|
| `msgvault/data/` | `10001:1001`, 700 | base, pièces jointes, jetons des comptes, `config.toml` |
| `msgvault/relay/msgvault-api-key` | `65532:65532`, 400 (dossier 500) | copie de `server.api_key` |
| `msgvault/.env` | `root:root`, 600 | variables ci-dessous |

| Variable | Valeur |
|---|---|
| `ORBITE_IMAGE_TAG` | version d'Orbite qui contient le relais, par exemple `vX.Y.Z` |
| `RELAY_TOKEN_SHA256` | SHA-256 du `MSGVAULT_RELAY_TOKEN` d'Orbite |
| `MAILSYNC_IDENTIFIER`, `MAILSYNC_SOURCE_TYPE` | ceux de la source déjà présente dans la base, sinon l'import crée un doublon |

`config.toml` doit contenir ceci, car la version 0.20.0 ne lit pas ces réglages dans
l'environnement :

```toml
[server]
bind_addr = "0.0.0.0"
api_port = 8780
api_key = "…"
```

Tout chemin en `/root/.msgvault` devient `/data`.

## Installation depuis l'archive de codedev

À faire avec l'accord explicite de Damien. L'original reste sur le disque de codedev
jusqu'au test de restauration.

1. Contrôler la copie, puis la mettre en place :

   ```bash
   cd /home/deploy/msgvault-archive
   sqlite3 msgvault.db 'PRAGMA quick_check; SELECT count(*) FROM messages;'
   sqlite3 msgvault.db 'SELECT id, source_type, identifier FROM sources;'
   install -d -m 755 /opt/docker/msgvault
   mv /home/deploy/msgvault-archive /opt/docker/msgvault/data
   ```

2. Dans `data/config.toml` : appliquer le bloc `[server]` ci-dessus, corriger les chemins,
   et passer **toutes** les synchronisations à `enabled = false`, Beeper compris.
3. Créer les secrets sans les afficher :

   ```bash
   cd /opt/docker/msgvault && umask 077
   cp -p /opt/docker/orbite/.env /root/orbite.env.avant-msgvault
   sed -i "s/^MSGVAULT_RELAY_TOKEN=.*/MSGVAULT_RELAY_TOKEN=$(openssl rand -hex 32)/; s#^MSGVAULT_RELAY_URL=.*#MSGVAULT_RELAY_URL=http://10.203.89.2:8787#" /opt/docker/orbite/.env
   H=$(sed -n 's/^MSGVAULT_RELAY_TOKEN=//p' /opt/docker/orbite/.env | tr -d '\n' | sha256sum | cut -d' ' -f1)
   printf 'ORBITE_IMAGE_TAG=vX.Y.Z\nRELAY_TOKEN_SHA256=%s\nMAILSYNC_IDENTIFIER=\nMAILSYNC_SOURCE_TYPE=\n' "$H" > .env
   mkdir -p relay
   awk -F'"' '/^\[/{s=($0=="[server]")} s && /^[[:space:]]*api_key[[:space:]]*=/{print $2}' data/config.toml > relay/msgvault-api-key
   test -s relay/msgvault-api-key && echo "clé copiée"
   chown -R 10001:1001 data && chmod 700 data
   chown -R 65532:65532 relay && chmod 500 relay && chmod 400 relay/msgvault-api-key
   ```

   `/opt/docker/orbite/.env` doit garder ses droits : l'utilisateur `deploy` le lit pendant
   les déploiements. Remplir ensuite `ORBITE_IMAGE_TAG` et les deux variables `MAILSYNC_*`.
4. Démarrer msgvault, puis Orbite :

   ```bash
   cd /opt/docker/msgvault && docker compose up -d --wait
   cd /opt/docker/orbite && docker compose up -d --wait
   docker logs orbite --since 5m 2>&1 | grep msgvault_refresh
   ```

   Attendu : `msgvault_refresh`, et aucun `msgvault_refresh_failed`.
5. Réactiver les synchronisations **une par une** dans `config.toml`, avec
   `docker compose restart msgvault` et une lecture des journaux après chacune.
6. Lancer une fois `mailsync-import.sh`. Le nombre de messages ajoutés doit rester faible :
   un ajout massif signale un mauvais `MAILSYNC_IDENTIFIER` ou `MAILSYNC_SOURCE_TYPE`.
   Ajouter ensuite au crontab de root :

   ```
   10 * * * * /usr/bin/flock -n /var/lock/msgvault-mailsync.lock /opt/docker/msgvault/mailsync-import.sh >> /var/log/msgvault-mailsync.log 2>&1
   ```

   Le script ne met à jour `/srv/mailsync-state/last-pickup`, surveillé par
   `mailsync/watch.sh`, que si l'import réussit.

Beeper n'est pas repris : il exige Beeper Desktop sur la même machine. L'historique
WhatsApp, Discord et LinkedIn reste lisible, mais n'avance plus.

## Exploitation

```bash
docker exec msgvault msgvault stats
docker logs orbite-relay --since 10m
```

- **Changer le jeton du relais** : reprendre l'étape 3 pour `MSGVAULT_RELAY_TOKEN` et
  `RELAY_TOKEN_SHA256`, puis `docker compose up -d` dans `msgvault` et dans `orbite`.
- **Mettre à jour le relais** : le déploiement automatique d'Orbite ne le touche pas.
  Changer `ORBITE_IMAGE_TAG` dans `msgvault/.env`, puis
  `docker compose pull relais && docker compose up -d relais`.
- **Mettre à jour msgvault** : sauvegarder, puis changer la version et le digest par une PR.
  Vérifier d'abord le contrat lu par Orbite. En v0.29.0, `last_at` n'est plus garanti alors
  qu'Orbite l'exige.

## Sauvegarde

`state-backup.sh` copie la base (`sqlite3 .backup` puis `quick_check`) et envoie hors site
les pièces jointes, les jetons et `config.toml`. Ne sont pas sauvegardés, car
reconstructibles : `analytics/`, `vectors.db`, les journaux et les fichiers temporaires. La
copie de la base occupe temporairement sa propre taille dans `/var/tmp`. Tant que
`msgvault/data` n'existe pas, le script ne change pas de comportement.

Restauration : [reprise-sinistre.md](reprise-sinistre.md), §4.2 bis.
