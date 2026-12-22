# Traefik — Proxy inverse et certificats TLS

Ce document explique le fonctionnement de Traefik, le point d'entrée unique de toute l'infrastructure. Il couvre le routage, les certificats HTTPS et les middlewares de sécurité.

## Rôle de Traefik

Traefik est le **proxy inverse** de la plateforme. Il remplit trois fonctions :

- **Router** chaque sous-domaine `*.battistella.ovh` vers le bon conteneur
- **Générer et renouveler** les certificats TLS via Let's Encrypt
- **Appliquer** des règles de sécurité HTTP (headers HSTS, XSS, etc.)

## Comment ça fonctionne

```mermaid
graph LR
    Internet((Internet)) -->|Port 80/443| USG[UniFi Security Gateway]
    USG -->|Redirection de port vers 192.168.0.237| Traefik[Traefik v3.6]
    Traefik -->|Labels Docker| Conteneurs([~65 conteneurs])
    Traefik -->|Provider fichier| Plex[Plex - host network]
    LetsEncrypt[Let's Encrypt] -.->|Certificats TLS| Traefik
    OVH[OVH DNS] -.->|Challenge DNS| LetsEncrypt
```

Traefik découvre automatiquement les services via les **labels Docker**. Chaque conteneur déclare son sous-domaine et son port. Traefik crée le routage sans configuration manuelle. Exception : Plex utilise le réseau hôte, donc son routage passe par un fichier de configuration statique.

## Points d'entrée

| Point d'entrée | Port | Rôle |
|---|---|---|
| `web` | 80 | HTTP — redirige vers HTTPS |
| `websecure` | 443 | HTTPS — point d'entrée principal |

Toutes les requêtes HTTP sont automatiquement redirigées vers HTTPS (308, même chemin).

## Redirections de port sur la passerelle

Le trafic Internet arrive sur l'IP publique de la **UniFi Security Gateway** (USG, `192.168.0.1`). Traefik ne reçoit une requête que si une redirection de port l'envoie vers l'hôte Docker. Elles se gèrent dans le contrôleur UniFi : *Settings → Routing & Firewall → Port Forwarding*.

| Nom | Port WAN | Destination | Rôle |
|---|---|---|---|
| Docker services | 443 | `192.168.0.237:443` | HTTPS vers Traefik |
| Docker services HTTP | 80 | `192.168.0.237:80` | HTTP vers Traefik, qui redirige vers HTTPS |

> **Piège** — Sans la redirection du port 80, c'est l'interface web de l'USG qui répond sur le port 80 de l'IP publique. Elle renvoie un `301` vers `https://<hôte>/index.php/<chemin>?`, une URL qui n'existe sur aucun service (`404`). Signature : en-tête `Server: Server` et absence de `Content-Length`, là où Traefik répond `308` avec le chemin intact.

Vérification depuis le réseau local (le NAT en épingle de l'USG applique les mêmes redirections) :

```bash
curl -sI http://pro.battistella.ovh/ondes/confidentialite
# Attendu : 308, Location: https://pro.battistella.ovh/ondes/confidentialite
```

## Certificats TLS

Les certificats sont obtenus via **Let's Encrypt** avec le **challenge DNS OVH** :

- Le challenge DNS ne nécessite pas d'ouvrir le port 80 pour la validation
- Les certificats couvrent chaque sous-domaine individuellement
- Le renouvellement est automatique
- Les certificats sont stockés dans `traefik/acme/letsencrypt.json`

> **Détail technique**

Les variables OVH nécessaires sont dans le fichier `.env` de Traefik :
- `OVH_APPLICATION_KEY`
- `OVH_APPLICATION_SECRET`
- `OVH_CONSUMER_KEY`
- `OVH_ENDPOINT`

## Labels Docker

Chaque service déclare son routage via des labels. Le nom du routeur doit être **cohérent** dans tous les labels :

```yaml
labels:
  - "traefik.enable=true"
  - "traefik.http.routers.ROUTEUR.entrypoints=websecure"
  - "traefik.http.routers.ROUTEUR.rule=Host(`sous-domaine.battistella.ovh`)"
  - "traefik.http.services.ROUTEUR.loadBalancer.server.port=PORT"
```

## Provider fichier

Pour les services qui n'utilisent pas le réseau Docker `lan` (comme Plex en mode hôte), le routage se fait via des fichiers YAML dans `traefik/config/`.

Le fichier `traefik/config/plex.yml` définit le routage vers Plex sur le port 32400 de l'hôte.

## Middlewares de sécurité

Traefik applique des **headers de sécurité** sur le dashboard :

| Header | Fonction |
|---|---|
| **HSTS** | Force HTTPS pendant 1 an avec sous-domaines |
| **X-XSS-Protection** | Protection contre les attaques XSS |
| **X-Content-Type-Options** | Empêche le sniffing de type MIME |

## ForwardAuth — Authentification

Certaines applications n'ont pas d'authentification intégrée (ex. Homepage). Elles sont protégées par un middleware **forwardAuth** qui délègue la vérification de session à [Tinyauth](../tinyauth/compose.yml).

```mermaid
sequenceDiagram
    participant U as 📱 Navigateur
    participant T as 🔀 Traefik
    participant TA as 🔐 Tinyauth
    participant S as 🏠 Service (Homepage)
    U->>T: GET homepage.battistella.ovh
    T->>TA: forwardAuth http://tinyauth:3000/api/auth/traefik
    TA-->>T: 307 → tinyauth.battistella.ovh/login
    T-->>U: 307 (redirection)
    U->>TA: Formulaire login (HTML + TOTP)
    TA-->>U: Cookie de session `.battistella.ovh`
    U->>T: GET homepage.battistella.ovh (avec cookie)
    T->>TA: forwardAuth (cookie)
    TA-->>T: 200 OK
    T->>S: Requête proxy
    S-->>U: Réponse
```

Le cookie est scopé sur `.battistella.ovh`, ce qui permet de réutiliser la même session pour d'autres services protégés par le même middleware. Tinyauth détecte les navigateurs via l'en-tête `User-Agent` et renvoie un 307 vers `/login` ; les clients non-navigateur reçoivent un 401 avec l'en-tête `x-tinyauth-location`.

**Services actuellement protégés :**

| Service | Middleware |
|---|---|
| Homepage | `tinyauth@docker` |
| Orbite | `orbite-auth@docker` (même endpoint Tinyauth + `authResponseHeaders=Remote-User` ; l'app n'accepte que les utilisateurs de `ORBITE_ALLOWED_USERS`) |

**Déclaration du middleware** (labels du conteneur `tinyauth`) :

```yaml
- "traefik.http.middlewares.tinyauth.forwardauth.address=http://tinyauth:3000/api/auth/traefik"
```

**Utilisation sur un service** :

```yaml
- "traefik.http.routers.<service>.middlewares=tinyauth@docker"
```

**Bypass LAN pour codedev (Jarvis)** : la VM `codedev` (192.168.0.102) accède sans login Tinyauth à **Actual Budget** et **Paperless** uniquement, via `TINYAUTH_APPS_<APP>_IP_BYPASS` dans [tinyauth/compose.yml](../tinyauth/compose.yml) (ID d'app = sous-domaine). Ces deux services gardent leur propre authentification (mot de passe Actual, jeton Paperless). Les autres services, et toutes les interfaces d'administration, restent derrière Tinyauth. Pour que Tinyauth voie l'IP LAN et non celle de la box (hairpin NAT), codedev épingle `actual` et `paperless` sur `192.168.0.237` dans son `/etc/hosts`. Ajouter un service = une variable côté Tinyauth (puis redémarrage) + une entrée dans ce `/etc/hosts`, avec une raison.

> 🎯 Tinyauth est une **solution intermédiaire**. Une migration vers **Authelia SSO** est prévue pour centraliser l'authentification sur l'ensemble des services internes avec WebAuthn, ACLs par service et session unique — voir [#30](https://github.com/Wifsimster/docker-setup/issues/30).

## Timeouts étendus

Les timeouts de lecture et écriture sont configurés à **600 secondes**. Cela permet l'upload de fichiers volumineux, notamment les vidéos vers Immich.

## Tableau de bord

Le dashboard Traefik est accessible sur `proxy.battistella.ovh`. Il offre une vue d'ensemble de tous les routeurs, services et middlewares actifs.

L'API est aussi servie sur `http://traefik:8080/api` pour le widget Homepage, derrière un mot de passe :

- `TRAEFIK_API_USERS` dans `traefik/.env`, au format `htpasswd -nB`, entre apostrophes pour que Compose n'interprète pas les `$`
- `HOMEPAGE_VAR_TRAEFIK_USER` et `HOMEPAGE_VAR_TRAEFIK_PASSWORD` dans `homepage/.env`

## Logs

Traefik journalise en format JSON :

- **Logs d'accès** : requêtes avec codes d'erreur 400-599 uniquement
- **Logs applicatifs** : niveau WARN minimum
- Stockés dans `traefik/logs/`
