# msgvault (archive de messages) et relais Orbite

msgvault garde l'archive des messages (Gmail, courriel professionnel, SMS, historique des
messageries). Elle tournait sur la VM `codedev`, retirée en décembre 2026. Orbite la lit
par un relais en lecture seule.

```
orbite ──(orbite-msgvault, interne)──► orbite-relay ──(api, interne)──► msgvault ──(sortie)──► Gmail…
msgvault ──(api, interne)──► msgvault-embed
téléphone ──HTTPS──► Traefik ──(lan)──► relais-receiver ──► relais/data/inbox ──(lecture seule)──► msgvault
```

| Conteneur | Rôle | Réseaux |
|---|---|---|
| `msgvault` | archive et synchronisations, aucun port publié | `api`, `sortie` |
| `orbite-relay` | liste blanche de routes en lecture, seul à détenir la clé msgvault avec msgvault lui-même | `api`, `orbite-msgvault` (`10.203.89.2`) |
| `msgvault-embed` | calcule les vecteurs de la recherche par le sens (projet `msgvault-embed/`) | `api` |
| `relais-receiver` | reçoit les SMS, MMS, appels, enregistrements et transcriptions de l'app Relais sur `relais.battistella.ovh` | `lan` |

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
| `msgvault/relais/data/` | `10002:10002`, 750 | `inbox` (lots XML, 14 jours), `oversized`, `recordings`, `transcripts` |
| `msgvault/relais/secret/token` | `10002:10002`, 400 (dossier 500) | jeton de l'app Relais |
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

## Recherche par le sens

`msgvault-embed` calcule les vecteurs des messages avec le modèle
`intfloat/multilingual-e5-small`. msgvault l'appelle après chaque synchronisation et à chaque
recherche `--mode vector` ou `hybrid`. S'il est arrêté, les messages sont toujours archivés et
la recherche par mots-clés fonctionne ; les vecteurs manquants sont calculés plus tard.

- **Modèle figé** : révision `614241f622f53c4eeff9890bdc4f31cfecc418b3`. Un autre modèle rend
  l'index existant inutilisable et impose de tout recalculer.
- **Aucun port publié, aucun accès à Internet** : le modèle est téléchargé à l'installation dans
  `msgvault-embed/model/` (465 Mo, non versionné, non sauvegardé).
- **Mémoire** : environ 1,7 Go, plafond 2,5 Go.
- **Démarrer `msgvault` avant** : c'est lui qui crée le réseau `msgvault_api`. Arrêter
  `msgvault-embed` avant un `docker compose down` de msgvault, sinon le réseau ne peut pas être
  supprimé.

Installation :

```bash
mkdir -p /opt/docker/msgvault-embed/model/{onnx,1_Pooling} && cd /opt/docker/msgvault-embed/model
U=https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3
for f in onnx/model.onnx tokenizer.json tokenizer_config.json config.json 1_Pooling/config.json sentence_bert_config.json; do
  curl -fsSL --retry 3 -o "$f" "$U/$f"
done
sha256sum -c <<'SUMS'
ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665  onnx/model.onnx
0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39  tokenizer.json
SUMS
chmod -R a+rX .
cd .. && docker compose up -d --wait
```

Dans `msgvault/data/config.toml`, puis `docker compose restart msgvault` :

```toml
[vector.embeddings]
endpoint = "http://msgvault-embed:8080/v1"
model = "intfloat/multilingual-e5-small"
dimension = 384
```

Rattraper les messages en retard, puis vérifier :

```bash
docker exec msgvault msgvault embeddings build --yes
docker exec msgvault msgvault search "rendez-vous chez le dentiste" --mode vector -n 5
```

## Récepteur Relais

L'app Android [relais](https://github.com/Wifsimster/relais) (dépôt privé) envoie chaque nuit
les SMS, MMS et appels. msgvault les importe à 04:40 par la source `sms-relais`
(`path = "/relais-inbox"`, montage en lecture seule).

- **Image** : `localhost:5000/relais-receiver`, construite depuis le dépôt relais et poussée
  dans le registre local. Commandes dans son `deploy/README.md`.
- **Créer les dossiers et le jeton** (première installation) :

  ```bash
  cd /opt/docker/msgvault
  install -d -m 750 -o 10002 -g 10002 relais/data relais/data/{inbox,oversized,recordings,transcripts}
  install -d -m 500 -o 10002 -g 10002 relais/secret
  (umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > relais/secret/token)
  chown 10002:10002 relais/secret/token && chmod 400 relais/secret/token
  docker compose up -d --wait relais-receiver
  ```

- **Saisir le jeton dans l'app** : `sudo cat /opt/docker/msgvault/relais/secret/token`. Cinq
  jetons faux en 15 minutes bloquent l'adresse IP pendant 15 minutes.
- **Changer le jeton** : recréer le fichier, puis `docker compose restart relais-receiver`.
- **Importer sans attendre la nuit** :
  `docker exec msgvault msgvault sync-synctech-sms sms-relais`. Un fichier de moins de
  10 minutes est ignoré.
- **Surveillance** : `/health` répond 503 `stale` si le téléphone n'a rien envoyé depuis 26 h.
- Les enregistrements ne sont jamais supprimés : surveiller l'espace disque.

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
les pièces jointes, les jetons, `config.toml` et `relais/`. Ne sont pas sauvegardés, car
reconstructibles : `analytics/`, `vectors.db`, les journaux et les fichiers temporaires. La
copie de la base occupe temporairement sa propre taille dans `/var/tmp`. Tant que
`msgvault/data` n'existe pas, le script ne change pas de comportement.

Après une restauration, l'index de la recherche par le sens est à recalculer en entier :
`docker exec msgvault msgvault embeddings build --full-rebuild --yes`. Le premier calcul
(200 000 messages) avait pris un peu plus de trois heures.

Restauration : [reprise-sinistre.md](reprise-sinistre.md), §4.2 bis.
