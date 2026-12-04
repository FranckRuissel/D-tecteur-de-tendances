# TrendPulse
**TrendPulse tells Givaudan who to call, why now, and what to say.**

Outil de veille pour les commerciaux. Produit principal : une newsletter hebdomadaire des tendances émergentes par domaine (Food & Beverage, Fragrance, Beauty) et une newsletter générale, envoyées selon le profil de chaque abonné. Le cœur reste la détection des tendances, avec une veille évolutive : une tendance change de statut dans le temps (signal isolé, confirmé, installé, en déclin). Les clients potentiels et le moment ne forment plus qu'une petite section en bas de chaque édition. Chaque utilisateur peut déposer le fichier de ses propres clients. Hébergement : le Mac de l'équipe avec Docker Compose, lancement automatique et manuel.

Projet groupe 20, Givaudan AI Challenge, sujet 3 (HETIC), rôle Data. Le référentiel métier reste les deux PDF de l'équipe (fiche de scoring et champs à collecter). Priorités : maintenabilité et honnêteté des données.

## Intégration front : tout ce qu'il faut

> 🔒 Aucune clé d'API n'est écrite dans ce dépôt (RG36). Chaque développeur reçoit sa propre clé, créée par `python run.py create-key` et transmise hors du dépôt. `<VOTRE_CLE_API>` ci-dessous est une valeur factice.

### Accès

| Élément | Valeur |
|---|---|
| URL publique (ngrok) | `https://morally-poker-pout.ngrok-free.dev` (mise à jour 2026-11-12, change si ngrok redémarre) |
| URL locale (même machine) | `http://localhost:8000` |
| Doc interactive Swagger | `<URL>/docs` (schémas complets de chaque route) |
| Schéma OpenAPI (génération de client) | `<URL>/openapi.json` |
| Clé d'API | `<VOTRE_CLE_API>` : clé personnelle, demandée à l'admin (voir [Sécurité et RGPD](#sécurité-et-rgpd)) |

### En-têtes à envoyer sur chaque requête

```http
X-API-Key: <VOTRE_CLE_API>
ngrok-skip-browser-warning: 1
Content-Type: application/json        # pour les POST
```

- Sans `X-API-Key` valide, l'API répond **401**. Seule `GET /api/health` est publique.
- Une clé `commercial` ne voit que ses clients (**403** hors périmètre). Une clé `lecture` ne peut rien écrire (**403** sur `POST /api/feedback`, `/api/agent/*`, `/api/runs`).
- `ngrok-skip-browser-warning` évite la page d'avertissement HTML que ngrok renvoie sinon à la place du JSON.
- CORS est ouvert (`allow_origins=["*"]`) : appels directs depuis le navigateur OK.

### Test rapide

```bash
export TP_URL=https://morally-poker-pout.ngrok-free.dev
export TP_KEY=<VOTRE_CLE_API>

curl "$TP_URL/api/health" -H "ngrok-skip-browser-warning: 1"
curl "$TP_URL/api/dashboard" -H "X-API-Key: $TP_KEY" -H "ngrok-skip-browser-warning: 1"
```

```js
// Exemple fetch côté front
const API_URL = import.meta.env.VITE_API_URL;   // URL ngrok
const API_KEY = import.meta.env.VITE_API_KEY;

async function api(path, options = {}) {
  const res = await fetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      "X-API-Key": API_KEY,
      "ngrok-skip-browser-warning": "1",
      "Content-Type": "application/json",
      ...options.headers,
    },
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

const dashboard = await api("/api/dashboard");
const reco = await api("/api/recommendations/CLI-FB-01?market=FR");
```

### Identifiants disponibles

Tendances (`trend_id`) :

| trend_id | Libellé | Secteur |
|---|---|---|
| `food_yuzu` | Yuzu | food_beverage |
| `food_matcha` | Matcha | food_beverage |
| `food_hojicha` | Hojicha | food_beverage |
| `food_dubai_chocolate` | Dubai Chocolate | food_beverage |
| `beauty_centella` | Centella asiatica (cica) | beauty |
| `beauty_rice` | Rice extract (riz) | beauty |
| `beauty_snail_mucin` | Snail mucin | beauty |
| `fragrance_yuzu_note` | Note olfactive yuzu | fragrance |

Clients de démo (`client_id`, tous `client_data_source = simule`, à afficher comme tels) : `CLI-FB-01`, `CLI-FB-02` (food_beverage), `CLI-BE-01`, `CLI-BE-02` (beauty), `CLI-FR-01`, `CLI-FR-02` (fragrance).

Marchés (`market`, ISO 2 lettres) : `FR`, `US`, `GB`, `DE`, `JP`, `KR`.

### Écrans → routes

| Écran | Route |
|---|---|
| Dashboard (KPI, top 5, alertes, état des sources) | `GET /api/dashboard` |
| Liste des tendances | `GET /api/trends` |
| Fiche tendance (historique, signaux, fenêtre de tir) | `GET /api/trends/{trend_id}` |
| Explication du score (contribution par critère, ETS par source et statut) | `GET /api/trend/{trend_id}/explain` |
| Alertes | `GET /api/alerts` |
| Clients | `GET /api/clients` |
| Matches tendance × client | `GET /api/matches` |
| Recommandations d'un client | `GET /api/recommendations/{client_id}?market=FR&limit=5` |
| Pitch commercial (réutilisé s'il existe, `?refresh=true` pour régénérer) | `GET /api/pitch/{trend_id}/{client_id}` |
| Brief exportable | `GET /api/brief/{match_id}?format=json` ou `format=markdown` |
| Chat agent | `POST /api/agent/chat` |
| Simulation what-if | `POST /api/whatif` |
| Retour commercial | `POST /api/feedback` |
| Projection statistique (RG45, plus de 501) | `GET /api/predict/{trend_id}?market=FR` |
| Nouveaux sujets du radar (RG44) | `GET /api/candidates`, `PATCH /api/candidates/{id}` (admin) |
| Abonnement à la newsletter (RG48) | `POST /api/subscriptions`, `GET` et `PUT /api/subscriptions/me` |
| Aperçu d'une édition (RG47) | `GET /api/newsletters/preview?sector=&subscription_id=` |
| Envoi des éditions (admin) | `POST /api/newsletters/send?dry_run=true` |
| Lancer / suivre un run | `POST /api/runs` (`kind` : full, daily, digest), `GET /api/runs/{id}` |

### Corps des POSTa

```jsonc
// POST /api/agent/chat
{ "session_id": "front-123", "message": "Pourquoi le yuzu monte en France ?",
  "context": { "trend_id": "food_yuzu", "client_id": "CLI-FB-01", "market": "FR" } }
// réponse : { answer, origin, tools_used, evidence_ids, warnings, ... }

// POST /api/agent/synthesis   (kind : trend_brief | client_brief | weekly_digest | dashboard_summary)
{ "kind": "trend_brief", "trend_id": "food_yuzu", "market": "FR" }

// POST /api/whatif   (rien n'est enregistré)
{ "trend_id": "food_yuzu", "client_id": "CLI-FB-01", "market": "US", "innovation_cycle_months": 12 }

// POST /api/feedback   (status : contacted | won | lost)
{ "match_id": 1, "status": "contacted", "note": "Appel prévu jeudi" }

// POST /api/runs   (tous les champs optionnels, {} = pipeline complet)
{ "kind": "full", "trend_ids": ["food_yuzu"] }
// puis GET /api/runs/{id} jusqu'à status = SUCCESS ou FAILED

// POST /api/subscriptions   (double opt-in : un email de confirmation est envoyé)
{ "email": "prenom.nom@exemple.org", "first_name": "Prénom", "sectors": ["food_beverage", "general"],
  "markets": ["europe"], "client_scope": "all", "blocks": ["tendances", "opportunites_clients", "inspiration"],
  "frequency": "weekly", "consent": true }
```

### À savoir pour l'affichage
- **Valeur absente ≠ 0.** Un score ou un signal `null` / « indisponible » doit s'afficher comme « non disponible », jamais comme 0.
- Les textes générés portent `origin` (`llm` ou `template`). Afficher les `warnings` renvoyés par l'agent.
- Les données simulées (clients de démo, échantillon fragrance) doivent rester étiquetées comme telles à l'écran.
- `latest_score` est `null` tant qu'aucun run n'a abouti. Un premier run a été lancé le 2026-11-12. Si le dashboard est vide, relancer `POST /api/runs` avec `{}`.
- Aucun taux de précision n'est fourni par l'API : ne pas en afficher.


### Côté backend : lancer l'API et le tunnel
```bash
docker compose up -d                   # db, api, worker (le .env est déjà généré)
curl localhost:8000/api/health         # doit renvoyer "status": "ok"
ngrok http 8000                        # copier l'URL "Forwarding" dans le tableau Accès ci-dessus
```

- L'URL ngrok gratuite **change à chaque redémarrage** de ngrok : la renvoyer au dev à chaque fois (ou réserver un domaine statique gratuit sur le dashboard ngrok puis `ngrok http --url=<domaine> 8000`).
- Le Mac doit rester allumé, Docker et ngrok lancés, pour que l'URL réponde.
- Sur le Wi-Fi de l'école, ngrok n'a pas réussi à se connecter (accès à `crl.ngrok-agent.com` coupé) : lancer le tunnel depuis un autre réseau, un partage de connexion par exemple.

## Démarrage rapide

### Avec Docker (recommandé)

```bash
cp .env.example .env        # puis remplacer API_KEY, POSTGRES_PASSWORD, APP_DB_PASSWORD, AGENT_DB_PASSWORD
docker compose up --build   # db, migrate (db-upgrade, compte admin), puis api et worker (compte applicatif)
docker compose exec api python run.py create-key --label "Prénom Nom" --role commercial --clients CLI-FB-01
```

Le service `migrate` lance `db-upgrade` avec le compte administrateur, à chaque `up` : tables, colonnes, vues, rôles `trendpulse_app` et `agent_ro`. Il est idempotent. API et worker démarrent ensuite avec le compte applicatif. Pour une base existante créée avant RG36 : ajouter `ADMIN_DATABASE_URL` et `APP_DB_PASSWORD` dans `.env`, faire pointer `DATABASE_URL` sur `trendpulse_app` (voir `.env.example`), puis `docker compose up -d`.

- API : http://localhost:8000, documentation interactive sur http://localhost:8000/docs
- Toutes les routes sauf `/api/health` exigent l'en-tête `X-API-Key`
- Le service worker lance `python run.py worker`, qui exécute les runs, embarque le scheduler, écrit un battement chaque minute et rattrape au démarrage un run ou une édition manqués

Lancer une collecte :

```bash
curl -X POST http://localhost:8000/api/runs -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" -d '{}'
curl http://localhost:8000/api/runs/1 -H "X-API-Key: $API_KEY"
```

Exposer pour la démo : `ngrok http 8000` (la clé API reste obligatoire).

### En local sans Docker (SQLite)

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export API_KEY=une-cle-locale
python run.py seed                       # référentiels et calendrier
python run.py run --trends food_yuzu     # un run immédiat (python pipeline.py reste possible)
uvicorn api:app --reload                 # API
python run.py worker                     # worker et scheduler
```

### Commandes `run.py`

| Commande | Rôle |
|---|---|
| `python run.py worker` | Worker de runs, scheduler embarqué (service Docker) |
| `python run.py scheduler` | Scheduler seul |
| `python run.py seed` | Référentiels, jours fériés (bibliothèque holidays), événements sourcés |
| `python run.py run [--sources] [--trends]` | Pipeline complet immédiat, les 15 étapes (`make run`) |
| `python run.py ingest [--sources] [--trends] [--full \| --flatten-only]` | Collecte et données brutes (ex `ingest.py`, `make ingest`) |
| `python run.py discover` | RG57 à RG62 : découverte de ce qui monte, candidats, score de buzz, promotion et scores des seuls termes promus |
| `python run.py digest` | Compose les éditions de la semaine et écrit un aperçu dans `data/outbox` (`make digest`) |
| `python run.py send [--no-dry-run]` | Envoie les éditions, dry run par défaut (`make send`) |
| `python run.py ets-calibrate` | RG42 : calibration explicite de l'ETS par source, jamais automatique |
| `python run.py backtest` | Backtest v1 avec matrice de confusion, résultats dans `backtest_results` |
| `python run.py backtest --compare v1 v2` | Classe et score v1 contre v2 pour yuzu (FR), Dubai Chocolate, K-beauty |
| `python run.py backtest --ets` | RG42 : comparateur `ets_adaptive` face à `ets_intensity`, jamais utilisé pour classer |
| `python run.py db-upgrade` | Idempotent : ajoute tables, colonnes (`ADD COLUMN IF NOT EXISTS`), vues de l'agent. Ne supprime jamais rien |
| `python run.py create-key --label --role [--clients]` | RG36 : clé personnelle (`admin`, `commercial`, `lecture`). Affichée une seule fois |
| `python run.py revoke-key --id` | RG36 : révoque une clé (401 ensuite) |
| `python run.py purge [--dry-run]` | RG37, RG38, RG48 et RG51 : purge immédiate, ou simulation par table (`make purge-dry-run`) |
| `python run.py doctor` | RG50 : base, worker, âge du dernier run, taille des données, Ollama (`make doctor`) |
| `python run.py regles` | RG81 : vérifie et explique `data/regles.toml`, indique d'où vient chaque valeur (code, fichier, variable), écrit les changements dans `data/suivi/journal_regles.jsonl` (`make regles`) |
| `python run.py rapport` | RG82 : rapport en français du dernier calcul. Il est aussi écrit après chaque calcul dans `data/suivi/rapports/` (`make rapport`) |
| `python run.py export` | RG80 : export CSV des 4 étapes (`collecte`, `normalisation`, `candidats`, `scores`) dans `data/suivi/exports/<date>/`, aussi par `GET /api/exports/{etape}.csv` |

### Ingestion et données brutes (EDA)

Chaque run enchaîne `collect` puis `flatten`. Le payload brut reste dans `source_observations.raw_payload`. `flatten` le recopie dans `raw_points` au format long : une ligne par point, avec `observation_id`, `run_id`, `trend_id`, `source_name`, `market`, `series`, `date`, `metric`, `value` et `attrs`. Aucun traitement n'est appliqué : pas de remise à l'échelle, pas d'agrégation par semaine, pas de filtrage de dates, pas de dédoublonnage entre runs. Une valeur absente reste `NULL`. Les observations en échec ne produisent aucun point : la qualité de collecte se lit directement dans `source_observations`.

| Commande | Rôle |
|---|---|
| `make ingest` | Collecte toutes les sources actives pour toutes les tendances, puis `raw_points`. Aucun score |
| `make ingest SOURCES=gdelt,openalex TRENDS=yuzu` | Collecte limitée à certaines sources ou tendances |
| `make ingest-full` | Collecte, puis tout le pipeline (scores, alertes, recommandations) |
| `make flatten` | Aplatit les observations déjà en base, sans appel réseau (idempotent) |
| `make up` | Redémarre la stack avec le code à jour, pour que le worker planifié aplatisse aussi |

Sans `make`, utiliser `docker compose run --rm worker python run.py ingest [--sources ...] [--trends ...] [--full | --flatten-only]`.

`raw_points` est aussi l'entrée de l'ETS par source (RG42), jamais `weekly_signals`.

### LLM local (optionnel)

```bash
ollama serve
ollama pull qwen2.5:1.5b          # LLM_MODEL (pitch, synthèse, action suggérée)
ollama pull qwen2.5:7b            # AGENT_LLM_MODEL=qwen2.5:7b (agent, à renseigner dans .env)
```

Dans Docker, l'API joint Ollama sur l'hôte via `OLLAMA_HOST=http://host.docker.internal:11434` (`extra_hosts: host-gateway` est configuré pour Linux). `LLM_ENABLED=false` force les templates. Sans Ollama, tout fonctionne : chaque texte porte `origin = template`.

**Cache LLM.** Les réponses d'Ollama sont gardées en mémoire dans le processus de l'API (24 h, 500 entrées). La clé couvre le modèle, le prompt système et le prompt : une donnée qui change donne un nouveau texte. Une réponse en cache repasse toujours par la validation (Pydantic, RG18), et un échec n'est jamais mis en cache. `/api/pitch` réutilise le pitch LLM déjà enregistré pour le match (`?refresh=true` pour régénérer). Ollama garde le modèle chargé 30 min (`LLM_KEEP_ALIVE`). Réglages : `LLM_CACHE_ENABLED`, `LLM_CACHE_TTL_SECONDS`, `LLM_CACHE_MAX_ITEMS`. Statistiques dans `/api/health` (`llm.cache`). Le cache se vide au redémarrage de l'API.

## Laboratoire de test (`lab/`)

`lab/trendpulse_lab.py` refait pas à pas le calcul du score (persistance v3, régularité, poids, classe) et l'avis ML en observation (RG56), avec pandas et numpy seulement. `lab/trendpulse_lab.ipynb` le déroule cellule par cellule, avec graphiques et exercices.
Lancer `python lab/trendpulse_lab.py` : les tests rapides affichent OK ou ECHEC. Source des séries : démonstration (défaut), CSV, ou la base en lecture seule si `DATABASE_URL` est défini.
Outil de test hors application : jamais importé par elle, il ne modifie ni `analytics.py`, ni `scoring.py`, ni `config.py`.
La désaisonnalisation y est simplifiée (l'application utilise STL), donc de petits écarts avec l'application sont normaux (tolérance 5 points).
Le ML ne change jamais le score ni la classe et n'est pas envoyé au site (RG20).

## Tests

```bash
pytest                       # aucun réseau, aucun Ollama
DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/test pytest -m integration
```

190 tests collectés : 185 offline, plus 5 tests d'intégration PostgreSQL ignorés sans `DATABASE_URL` PostgreSQL. **Attention : les tests d'intégration vident la base indiquée.** Utiliser une base dédiée (`trendpulse_test`) avec le compte administrateur, jamais la base de production.

- `test_collect.py` : pipeline complet sur fixtures, pannes simulées (429, timeout, 403, 500, réponse non JSON), append-only, nouvelles sources (clé absente donne « indisponible », import CSV invalide rejeté, `source_type_count` à 5 puis 6 avec un CSV client), calendrier
- `test_scoring.py` : règles v1 (renormalisation, pénalité, seuils, Opportunity, confiance RG12, fenêtre en intervalle), algorithmes v2 (saisonnalité, pic viral, croissance régulière, série courte, bootstrap, DTW, propagation), comparaison v1 contre v2, projection et challenger
- `test_api.py` : routes, clé API, rôles et périmètre client (RG36), purge (RG37), journal d'accès (RG38), rôle PostgreSQL applicatif sans DDL (intégration), worker, db-upgrade, recommandations, explain, agent (chiffre inventé, outil inconnu, injection dans un titre), import client, feedback, what-if, brief, découverte, webhook, intégration PostgreSQL
- `conftest.py` : fixtures pytest et fausses réponses des sources (données de test générées par formule)

## Sécurité et RGPD

### RG36 Accès

- **Aucun secret dans le dépôt.** Les clés, mots de passe et URL de base vivent dans `.env` (non versionné, `.gitignore` et `.dockerignore`). README et docs ne contiennent que des valeurs factices.
- **Clés personnelles.** Table `api_keys` (`label`, `role`, `client_ids`, `key_hash`, `created_at`, `revoked_at`, `last_used_at`). Seul le hash SHA-256 est stocké, la clé n'est affichée qu'une fois par `run.py create-key`. Comparaison en temps constant. `API_KEY` de `.env` reste la clé admin d'amorçage, à garder pour l'administration.

| Rôle | Lecture | Écriture | Périmètre client |
|---|---|---|---|
| `admin` | tout | tout, dont `POST /api/runs`, `/api/newsletters/send` et `PATCH /api/candidates/{id}` | tous |
| `commercial` | tendances + ses clients | feedback, chat, synthèse, import de son fichier client (RG49) | `client_ids` et clients qu'il a importés, **403** hors périmètre, listes filtrées |
| `lecture` | tout (ou `client_ids` si renseigné) | **aucune** (403). `/api/whatif` reste permis : rien n'est enregistré. Un pitch généré n'est pas stocké | tous |

- **L'agent suit le périmètre.** Un outil appelé sur un client hors périmètre est refusé, et les lignes des autres clients sont retirées des sorties (`agent.scope_to_clients`). La mémoire du chat est cloisonnée par clé : un `session_id` ne donne jamais accès à l'historique d'une autre clé.
- **Comptes PostgreSQL séparés.**

| Compte | Utilisé par | Droits |
|---|---|---|
| `trendpulse` (`POSTGRES_USER`) | service `migrate` seulement (`db-upgrade`) | administrateur, propriétaire des tables |
| `trendpulse_app` | API, worker | `SELECT, INSERT, UPDATE, DELETE`. Ni `CREATE`, ni `DROP`, ni `ALTER`, ni `TRUNCATE`, ni `CREATE ROLE` (testé sur PostgreSQL 16) |
| `agent_ro` | agent LLM | `SELECT` sur les vues `agent_v_*` seulement |

Les conteneurs `api` et `worker` reçoivent `DB_AUTO_MIGRATE=false` et aucun secret administrateur (`ADMIN_DATABASE_URL`, `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, `AGENT_DB_PASSWORD` vidés dans le compose).

### RG37 Conservation

- `RETENTION_DAYS_TEXT = 90` (**A VALIDER** avec le DPO). Un job quotidien (`daily_purge`, 3 h UTC) supprime les `chat_messages` plus anciens et met à NULL `feedback.note` plus ancienne. Le statut du feedback (`contacted`, `won`, `lost`) est conservé.
- **Exception documentée à RG14 (append-only).** RG14 protège la traçabilité des signaux et des scores, qui ne sont jamais purgés. Les textes libres saisis par les utilisateurs peuvent contenir des données personnelles : leur durée de conservation est limitée (minimisation RGPD).
- Les champs `message` du chat et `note` du feedback portent dans l'OpenAPI la description « Ne saisissez pas de donnée personnelle ».

### RG38 Journal d'accès

- Table `access_log` : `ts`, `key_id` (0 = clé d'amorçage, NULL = aucune clé valide), `route` (gabarit, ex. `/api/recommendations/{client_id}`), `method`, `status`, `client_id`. **Jamais le corps de la requête ni le texte du chat.**
- Les refus (401, 403) sont journalisés. `ACCESS_LOG_RETENTION_DAYS = 365` (**A VALIDER**), purgé par le même job.

### Reste à faire (hors code)

- Désigner le DPO de référence côté Givaudan et faire valider les durées marquées A VALIDER.
- Tenir le registre des traitements (chat, feedback, journal d'accès, référentiel client) et une AIPD légère si des données client réelles sont importées.
- Changer `API_KEY` si l'ancienne clé de dev a circulé, puis distribuer des clés personnelles.

## Architecture

Structure plate : 10 fichiers Python à la racine, 4 fichiers de tests dans `tests/`. Le moins de fichiers possible : on regroupe par cohésion, pas par taille. Les noms d'étapes du pipeline ne changent pas, quel que soit le fichier qui les contient.

| Fichier | Rôle | Règles |
|---|---|---|
| `config.py` | Constantes, poids, seuils, liste `PARAMS_A_VALIDER`, texte de consentement | toutes |
| `models.py` | Tables SQLAlchemy et schémas Pydantic, vues de l'agent, migrations (`upgrade_db`) | RG01 RG03 RG14 RG17 |
| `collect.py` | Collecteurs, registre, normalisation vers `weekly_signals`, aplatissement vers `raw_points` (ex `ingest.py`), scraping encadré, robots.txt, quotas | RG01 RG05 RG16 RG21 RG52 RG53 |
| `pipeline.py` | Orchestration des 15 étapes, worker et scheduler, rattrapage au démarrage, santé, notifications, what-if, brief | RG14 RG32 RG43 RG44 RG50 |
| `scoring.py` | Durability v1 et v2, statuts évolutifs, Client Fit, timing, Opportunity, confiance, alertes, paniers | RG04 à RG13, RG24, RG25, RG29, RG33, RG35, RG43 |
| `analytics.py` | Séries, désaisonnalisation, ETS par source, prévision, radar, idées génétiques (section isolée, sans import de `scoring.py`) | RG23b à RG27, RG42, RG44, RG45, RG46 |
| `agent.py` | Pitch, synthèse, action suggérée, phrase d'idée, agent en lecture seule, contrôle RG18 | RG15 RG17 RG18 RG34 |
| `newsletter.py` | Composition des éditions, abonnements, import du fichier client, envoi et désinscription | RG47 RG48 RG49 |
| `api.py` | API FastAPI | RG30 RG31 |
| `run.py` | Commandes : worker, seed, run, ingest, digest, send, ets-calibrate, backtest, purge, doctor | RG02 RG08 RG10 RG16 RG50 RG51 |

Dossiers : `tests/` (`conftest.py`, `test_collect.py`, `test_scoring.py`, `test_newsletter.py`, `test_api.py`), `data/seed/` (référentiels), `data/import/` (fichiers clients, jamais versionnés), `data/cache/`, `data/outbox/` (emails en dry run, jamais versionnés), `docs/`.

## Sources de données

| Source | Type (RG03) | Secteurs | Statut | Remarque |
|---|---|---|---|---|
| Google Trends (pytrends) | social | tous | gratuit, **fragile** | Non officiel. Ancre fixe par lot, cache 24 h, terme sous résolution 20 redemandé seul |
| GDELT DOC 2.0 | presse_generale | tous | gratuit | `TimelineVolRaw` et `TimelineTone` vérifiés en direct le 2026-11-12. Une requête toutes les 10 s. Erreurs renvoyées en texte avec un code 200, traitées comme « réponse non JSON » |
| OpenAlex | recherche_academique | food, beauty | gratuit **avec clé** `OPENALEX_API_KEY` | Sans clé : « indisponible ». Comptage mensuel ramené au premier lundi du mois, `granularity = mensuelle`. OpenAlex ne regroupe pas par date : une requête par mois et par alias |
| Presse professionnelle RSS | presse_professionnelle | tous | gratuit, **désactivé par flux** | 10 flux vérifiés accessibles le 2026-11-12 dans `data/seed/rss_feeds.json`, tous `enabled=false` en attendant la vérification des conditions. Seuls titre tronqué, lien et date sont stockés |
| Open Food Facts | lancement_produit | food | gratuit | `created_t` est un proxy du lancement. Proxy de distribution `distribution_breadth` (pays et magasins) |
| Open Beauty Facts | lancement_produit | beauty, fragrance | gratuit, **couverture partielle** | Fragrance filtrée sur `en:perfumes` (455 produits au 2026-11-12) |
| Import CSV client | retail_ecommerce | tous | fichier fourni par le client | `data/import/*.csv`, lignes invalides rejetées avec un rapport. Jamais versionné |
| Wikipedia Pageviews | hors diversité | tous | gratuit, API officielle | Persistance et famille `reference`, exclue du comptage des confirmations. Sans `PROJECT_URL`, limite de 10 requêtes par minute |
| fragrance_seed | lancement_produit | fragrance | **simulé** | Échantillon saisi à la main |
| YouTube Data API v3 (RG53) | social | tous | gratuit **avec clé** `YOUTUBE_API_KEY`, quota | Une recherche par semaine close, tendance et marché. On lit seulement `pageInfo.totalResults` (métrique `videos_published`, **estimation**). Budget `YOUTUBE_DAILY_UNITS=10000`, arrêt à 90 pour cent (statut `quota`). Pas d'historique au-delà de 8 semaines (A VALIDER). Sans clé : « indisponible » |
| Pinterest Trends API v5 (RG53) | social | tous | gratuit **avec jeton** `PINTEREST_ACCESS_TOKEN` | Mots-clés en tendance par région. La série temporelle, si fournie, alimente l'ETS. Sinon les croissances servent seulement au radar et à la confirmation. Secours par scraping de la page publique désactivé par défaut |
| TikTok Creative Center (RG53) | social | tous | **scraping RG52, désactivé par défaut** | Hashtags en tendance par pays, secteur et période. `hashtag_rank`, `new_to_top100`, `data_origin = proxy`. Radar et confirmation seulement, jamais d'ETS. Navigateur, jeton signé ou captcha exigé : statut `bloquee` |

### RG52 scraping de pages publiques (remplace RG22)

Le scraping de pages publiques est autorisé par l'équipe sous conditions. Chaque source déclare `access_mode` (`api` ou `scraping`). Une source en scraping ne tourne que si son nom figure dans `SCRAPING_ENABLED_SOURCES` (`.env`, vide par défaut). Conditions communes :

- pages publiques sans connexion, aucun cookie de session ni compte (requête sans session)
- `robots.txt` lu et respecté avant toute page, sinon statut `bloquee`
- pause d'au moins 10 s entre requêtes, User-Agent générique du projet
- aucune donnée personnelle (ni pseudo, ni auteur), seulement des comptes et des rangs, jamais le texte des contenus
- aucun contournement : ni proxy rotatif, ni résolution de captcha, ni navigateur headless
- un 403, un 429 ou un captcha met la source en statut `bloquee` pour le run, sans nouvel essai
- tout passe par `_http_get` et le principe RG16 (une source en panne ne bloque pas les autres)

Règles communes à toutes les sources (RG21) : User-Agent générique, sans e-mail personnel (`PROJECT_URL` optionnel). Chaque source a sa pause, son backoff et `safe_collect`. Une clé absente ou une source en échec donne « indisponible », « error », « bloquee » ou « quota », jamais zéro. Une requête réussie qui renvoie zéro est une vraie valeur observée. Chaque observation porte `data_origin` (`reel`, `estime`, `proxy`, `simule`) dans `raw_payload` et dans `raw_points.attrs`. Aucune collecte sur un site marchand.

- **Familles de confirmation (RG53, `CONFIRMATION_FAMILY`, A VALIDER)**, distinctes des types RG03 qui restent pour la diversité de la Durability : recherche (google_trends), reference (wikipedia_pageviews, exclue du comptage), presse (gdelt, rss_trade_press), science (openalex), produits (open_food_facts, open_beauty_facts), social_video (youtube, tiktok_creative_center), social_visuel (pinterest_trends), ventes (csv_import).
- **Google Trends** passe par une interface de backend (`GOOGLE_TRENDS_BACKEND`). `pytrends` est le backend par défaut. Le backend `api` lève un `NotImplementedError` documenté tant que la documentation officielle n'est pas disponible.
- **Google Trends est mappé sur `social`** pour la diversité RG03.
- **Ton GDELT.** Le champ `tone_mean` porte le libellé « ton de la presse ». Ce n'est pas un avis de consommateurs, et il n'entre dans aucun score.
- **Flux RSS.** Un flux ne liste que ses derniers articles (2 à 10 jours). La normalisation fusionne les collectes successives et compte une semaine seulement si un flux l'a couverte entièrement.
- **Fragrance reste faible.** La couverture est faible : la recommandation l'indique et la confiance reste basse, sans compensation.

## Données réelles, simulées et estimées

| Donnée | Nature | Où le voir |
|---|---|---|
| Signaux Google Trends, GDELT, OpenAlex, RSS, Wikipedia, Open Food Facts, Open Beauty Facts | **réelles** | `sector_data.data_origin = reel` |
| Lancements et distribution Open Food Facts et Open Beauty Facts | réelles, avec **proxys** | `sector_data.proxy = true`, `distribution_breadth` |
| Ventes importées par un client | **réelles** (fournies par le client) | `source_name = csv:<source>`, `retail_ecommerce` |
| Clients importés par `/api/clients/import` | **réels** | `client_data_source = reel` |
| Clients de démonstration | **simulés** | `client_data_source = simule`, libellé distinct sur chaque match et recommandation |
| Échantillon fragrance | **simulées** | `data_origin = simule` |
| Vidéos YouTube publiées par semaine | **estimées** par YouTube | `data_origin = estime` |
| Rangs de hashtags TikTok | **proxy** | `data_origin = proxy` |
| Profil des tendances (prix, cibles, claims) | **estimées** | `profile.estimated = true` |
| Jours fériés | réels, bibliothèque holidays (RG23a) | `calendar_events.kind = jour_ferie` |
| Black Friday | calculé par règle : lendemain du quatrième jeudi de novembre (US, FR, GB, DE) | `calendar_events.kind = commercial` |
| Événements mobiles (Ramadan, Nouvel An chinois, fête des mères) | **TODO** | `data/seed/events.csv` (lignes sans `trend_id`), aucune date chargée tant qu'elle n'est pas sourcée |
| Événements connus d'une tendance (RG06) | réels, sourcés | `data/seed/events.csv` (lignes avec `trend_id`) |
| Seuils et paramètres marqués A VALIDER | **estimés** | `config.py`, à valider avec les Product Owners |

## Cas comparables (`data/seed/comparable_cases.csv`)

Recherche faite le 2026-11-12. Un cas n'est `verified = true` que si ses deux dates ont été lues dans une source, au moins au mois.

| Cas | Premier signal | Mainstream | Délai | Statut |
|---|---|---|---|---|
| Oat milk US (Oatly) | 2017-01, Sprudge | 2021-03-02, FoodNavigator | 50,0 mois | vérifié |
| Impossible Burger US | 2016-07-27, FoodNavigator | 2019-08-08, CBS News | 36,4 mois | vérifié |
| Dubai Chocolate AE vers DE | 2023-12-19, non vérifié | 2024-11, The National (Lindt) | | non vérifié : sources contradictoires |
| Hard seltzer, cushion compact, BB cream | année seule | | | non vérifié |
| Matcha, yuzu, mucine d'escargot, oud, note yuzu | | | | à documenter |

Avec 2 cas vérifiés en food et 0 ailleurs, ni la fenêtre RG10 ni les analogues DTW (RG26, `MIN_ANALOGS = 3`) ne sont calculés. L'API affiche « Données comparables insuffisantes » ou « non disponible ».

## Règles de scoring

### v1 (fiche de l'équipe)

- **Durability (RG04)** : persistance 30, régularité 20, diversité 20, diffusion 15, adoption précoce 10. Somme pondérée divisée par les poids disponibles, puis pénalité RG06 (5 ou 15).
- **Donnée indisponible n'est pas zéro (RG05).**
- **Opportunity (RG11)** : 0,45 Durability + 0,40 Fit + 0,15 Timing.
- **Confidence (RG12)** : poids `config.CONFIDENCE_WEIGHTS`.
- **Alerte (RG13)** : Durability >= 60, Fit >= 65, Opportunity >= 70, Confidence >= 70.
- **Append-only (RG14)** : semaines closes seulement, aucune mise à jour, chaque score référence `run_id`, `scoring_version` et `observation_ids`.

### v2 (phase C, `scoring_version = "v2"`, utilisée en aval)

Mêmes poids et même renormalisation que la fiche. La v1 reste calculée et stockée pour comparaison.

- **RG23a** : calendrier (`calendar_events`). Les semaines du calendrier ne peuvent pas être un pic organique.
- **RG23b** : décomposition STL si la série fait au moins 104 semaines **et** si une saisonnalité est détectée : autocorrélation à 52 semaines >= 0,5 (A VALIDER), calculée sur la série détendancée (droite de Theil-Sen retirée). Une tendance linéaire sans saison ne déclenche donc pas STL. Moins de 104 semaines : `seasonality_unknown`.
- **RG24** : persistance = part des 26 dernières semaines au-dessus de (médiane de base + 1 MAD). Régularité = tau de Kendall (scipy) et pente de Theil-Sen, moins la dispersion des résidus. Rétention = semaines +4 à +12 après le pic divisées par le pic. Pénalité linéaire de 5 à 15 si le pic est isolé (z robuste > 3) et la rétention < 0,6. Début de tendance par CUSUM. Flags `short_history` et `peak_recent`.
- **RG25** : bootstrap par blocs de 8 semaines (200 tirages, graine fixe), `score_low` et `score_high` aux percentiles 10 et 90, `class_uncertain` si l'intervalle chevauche un seuil.
- **RG26** : analogues DTW (fenêtre 12) contre `case_series`, l'historique Google Trends des cas vérifiés.
- **RG27** : séquence observée des types de sources, affichage seulement, aucune causalité.
- **RG29** : confiance v2 sur 8 composantes (dont précision de l'intervalle), moins 5 points par flag `seasonality_unknown` ou `short_history`.

### Recommandations (phase D)

- **RG33** : « à proposer » si les 4 conditions RG13 sont remplies. « À surveiller » si une seule manque avec un écart < 10 points. « Écartées » pour les tendances populaires refusées (hausse récente dans le top 20 pour cent), avec la raison. Limites 5, 5 et 3 par client et par marché.
- **RG34** : chaque justification porte un `evidence_id` existant. Le LLM rédige seulement `suggested_action`, qui parle d'exploration commerciale, sans promesse.
- **RG35** : `counter_evidence` est calculé en code et n'est jamais vide.
- `change_vs_last_run` : nouveau, monte, stable, baisse ou sorti.

### Agent (phase E)

- **RG17** : lecture seule. Le rôle PostgreSQL `agent_ro` n'a que `SELECT` sur les vues `agent_v_*` (vérifié sur PostgreSQL 16 : lecture des tables et écriture refusées). Aucun SQL n'est généré par le LLM.
- **RG18** : tout chiffre d'une réponse doit figurer dans les sorties d'outils (hors titres externes), et tout `evidence_id` doit exister. Sinon, repli sur le template. Champs `origin`, `tools_used`, `evidence_ids`, `warnings`.
- 18 outils, dont `get_trend_status`, `get_forecast`, `list_candidates` et `get_ideas` (vues `agent_v_status`, `agent_v_status_history`, `agent_v_forecasts`, `agent_v_candidates`, `agent_v_ideas`, rôle `agent_ro`). Aucune vue sur `subscriptions`, les emails, `newsletter_deliveries` ni `import_batches`. Choix d'outil validé par Pydantic, routeur par mots-clés en secours, mémoire de 6 échanges. Mentions obligatoires : classe incertaine, saisonnalité inconnue, historique court, données non disponibles, ton de la presse, projection statistique, idée exploratoire.

### ETS par source (RG42, d'après l'exemple ETS V3 de l'équipe)

- **Entrée** : `raw_points`, la série la plus fine de chaque source, jamais `weekly_signals`. Chaque source garde son unité, aucune fusion de données brutes. Google Trends : `interest_rescaled` si présent, sinon `interest_raw`, avec l'étiquette de la métrique. Désaisonnalisation STL (RG23b) quand elle s'applique, sinon flag `seasonality_unknown`.
- **Fenêtre glissante** recalculée chaque semaine : 14 jours pour les sources quotidiennes (Wikipedia, GDELT, RSS), 4 points pour les autres (A VALIDER). Les références historiques excluent toujours la fenêtre évaluée.
- **Indicateurs** sur P = moyenne de la fenêtre : G croissance, A accélération, R part des points au-dessus du quantile 75 pour cent de l'historique, Z rupture sur les moyennes des fenêtres passées, I intensité sur les points historiques, V vitesse (frontière de fenêtre incluse), C concentration. eps = 1 pour cent de la médiane historique (A VALIDER).
- **Normalisation** X* = tanh(k x max(0, X)), k = arctanh(0,9) / Q90(X+) par source. Indicateur de buzz `bz` = 0,4 I* + 0,5 V* + 0,1 C (jamais nommé B).
- **ETS_source** = 100 x (w1 G* + w2 A* + w3 R + w4 Z* + w5 bz). Poids CRITIC figés par `run.py ets-calibrate` dans `ets_calibrations`, jamais recalculés automatiquement. Sans calibration ou sous 8 fenêtres : poids par défaut 0,25, 0,15, 0,30, 0,20, 0,10 (A VALIDER) et flag `calibration_par_defaut`.
- **Moins de 8 fenêtres d'historique** : `ets` NULL et statut `historique_insuffisant`, jamais 0.
- **Comparateur** : `ets_adaptive` (gamma = 6, A VALIDER) seulement dans `run.py backtest --ets`. Aucun algorithme génétique de calibration ni agrégation adaptative pour le classement.
- Table `ets_scores` append-only. `GET /api/trend/{id}/explain` donne la contribution de chaque indicateur par source, leur somme égale l'ETS de la source (RG31).

### Confirmation et statuts évolutifs (RG43)

- `ets_intensity` = médiane des ETS des sources disponibles hors famille `reference`.
- `confirmation` = nombre de familles dont l'ETS atteint `ETS_CONFIRM_MIN = 50` (A VALIDER). TikTok (hashtag dans le top 100) et Pinterest sans série temporelle (croissance mensuelle d'au moins 25 pour cent, A VALIDER) confirment leur famille sans ETS.
- Statuts : `historique_insuffisant`, `signal_isole` (une seule famille), `confirme` (deux familles ou plus), `installe` (confirmé depuis au moins 4 semaines et Durability v2 d'au moins 60), `en_declin` (intensité en baisse sur 3 fenêtres consécutives et rétention après pic sous 0,6), et `sous_seuil` quand aucune famille n'atteint le seuil. Seuils A VALIDER.
- Un signal élevé non confirmé n'est jamais pénalisé : il garde son ETS et reçoit `signal_isole` (signal précurseur).
- Tables `trend_status` (état courant par tendance et marché, ZZ = portée globale) et `trend_status_history` (append-only). Newsletters classées par statut puis par intensité décroissante, statut toujours affiché.

### Radar de nouveaux sujets (RG44, remplace RG28)

- Étape `discover` après `normalize`. Générateurs : requêtes montantes Google Trends (catégories 71, 44, 242, à vérifier), croissance du nombre de produits par ingrédient, label et catégorie dans Open Food Facts et Open Beauty Facts (26 semaines contre les 26 précédentes), mots-clés en croissance Pinterest, hashtags `new_to_top100` TikTok si la source est activée.
- Termes normalisés (minuscules, accents et # retirés, pluriel simple), exclusion par `data/seed/radar_stoplist.txt`, dédoublonnage contre les tendances et entre candidats. Secteur venu de la source, sinon `a_classer`.
- `trend_candidates` : `candidat`, `suivi`, `publie`, `rejete`. Au plus 20 candidats suivis (A VALIDER), chacun comme une tendance `cand_<id>` aux termes de recherche génériques, à partir du run suivant. Passage automatique à `suivi` avec au moins 8 fenêtres d'historique et 2 familles confirmantes. `PATCH /api/candidates/{id}` (admin) approuve ou rejette.
- Un candidat est scoré par exactement les mêmes calculs que les tendances. Il n'apparaît dans une newsletter qu'au statut `suivi` ou plus, avec la mention « nouveau sujet ». Il n'est proposé à aucun client tant qu'il n'est pas publié.

### Essai local en une commande

`./lancer_local.sh` démarre la base, l'API, le worker et le front (http://localhost:5173/signaux.html) sans lire `.env`. Ollama doit tourner sur la machine. Jetons facultatifs : les exporter dans le terminal avant de lancer (`PINTEREST_ACCESS_TOKEN`, `YOUTUBE_API_KEY`, `OPENALEX_API_KEY`).

### Découverte de ce qui monte (RG57 à RG69)

Les sources sont le point de départ : le code leur demande ce qui monte maintenant. **RG64** : la liste fixe de `data/seed/trends.json` est coupée par défaut (`WATCHLIST_ENABLED=false`). Elle n'est ni chargée, ni collectée, ni affichée, et rien n'est supprimé en base. Avec `true`, elle redevient la liste de surveillance (`origine_suivi = surveillance`). `fragrance_seed` est une donnée **simulée** de cette liste et ne participe pas à la découverte. Le radar RG44 reste hebdomadaire.

- **RG57 collecte** (`trending.py`) : une fonction par source, même sortie (terme, source, marché, rang, valeur, ratio, date, référence), cache d'un jour. Sources dans l'ordre de priorité : pages Wikipedia les plus vues (en, fr, de) à au moins 3 fois leur moyenne des 30 jours précédents, flux RSS de la page Trending now de Google par marché, ingrédients en hausse parmi les produits récents d'Open Food Facts et Open Beauty Facts (au moins `DISCOVERY_MIN_MENTIONS` produits et 1,5 fois la part observée dans des ajouts plus anciens), Pinterest avec jeton, requêtes Google en hausse à partir de graines précises. Presse, OpenAlex et YouTube sont reportés. Source en panne, sans clé ou refusant l'accès (429, délai croissant puis arrêt) : « indisponible », jamais zéro, le run continue.
- **RG58 normalisation** : exclusion des requêtes de lieu, de service et d'alerte, du sport, de la politique et des termes de `radar_stoplist.txt`. Variantes regroupées par embeddings `nomic-embed-text` (seuil 0,78), repli sur la ressemblance de chaînes si Ollama est indisponible, indiqué dans le journal. Secteur (food_beverage, fragrance, beauty) donné par la source, sinon par le lexique, sinon par les embeddings (seuil 0,68 et plus proche d'un secteur que d'un thème exclu). Sans secteur, le terme est rejeté. Les recherches du jour Google, sans description, exigent un mot du lexique. Une page dont la description désigne une personne, une œuvre, une organisation ou un lieu n'est jamais classée. Aucun LLM génératif.
- **RG59 score de buzz** de 0 à 100 : moyenne pondérée des seules composantes disponibles.

| Composante | Poids | Valeur entre 0 et 1 |
|---|---|---|
| sources distinctes | 0,50 | min(n, 3) / 3. Les deux flux Google comptent pour une source, les deux Open Facts aussi |
| meilleur rang | 0,20 | 1 au rang 1, 0 à partir du rang 51 |
| vitesse | 0,20 | (ratio - 1) / 4, borné. Ratio = valeur du jour contre moyenne récente |
| nouveauté | 0,10 | 1 si absent des mentions de J-90 à J-7. Inconnue tant que le journal a moins de 14 jours |

Sans rang ni ratio, le score vaut `null`, jamais 0. Fenêtre des mentions : 14 jours.

- **RG60 enregistrement et promotion** : `trend_candidates` (terme, secteur, première et dernière observation, nombre de sources, score, statut) et `trend_mentions`, en ajout seulement. Promotion si le score dépasse `DISCOVERY_PROMOTE_MIN` (60), au plus `DISCOVERY_MAX_NEW_PER_RUN` (5) par run : statut `suivi`, tendance `cand_<id>` d'origine `decouverte`, historique chargé (Wikipedia depuis juillet 2015 pour les pages trouvées, Google Trends en hebdomadaire). La publication reste décidée par un administrateur. Candidat non promu après 8 semaines : `rejete`. Rien n'est supprimé.
- **RG65 rôle des sources** : seuls les produits Open Facts et les requêtes Google en hausse (Pinterest compris) créent des candidats. Wikipedia et les recherches du jour de Google confirment un candidat existant. Une promotion exige, en plus du score, un signal produit ou recherche et une autre famille de source (Open Food Facts et Open Beauty Facts forment une seule famille, les deux flux Google aussi). Les requêtes en hausse sont espacées de `DISCOVERY_GOOGLE_PAUSE_SECONDS` (60) entre deux graines. Les tendances déjà promues ne sont pas rétrogradées.
- **RG66 ingrédients de base** : les termes de `data/seed/ingredients_exclus.json` (fichier modifiable) ne deviennent jamais candidats. Comparaison sur le terme entier, plus deux motifs pour les codes d'additifs et de colorants.
- **RG67 marques** : un ingrédient Open Facts doit être cité par des produits récents d'au moins `DISCOVERY_FACTS_MIN_BRANDS` (3) marques différentes, en plus des seuils existants.
- **RG68 historique** : l'historique Wikipedia des tendances promues reste chargé pendant la découverte. L'historique Google Trends, ralenti par les 429, passe par un calcul séparé (`kind=historique`).
- **RG69 calcul interrompu** : à l'arrêt du worker, le calcul en cours passe en échec. Après un arrêt brutal, il est libéré au bout de `RUN_STALE_MINUTES` (180) sans autre redémarrage.
- **RG61 nature** : `buzz` si la série montre un pic concentré (pénalité de pic isolé ou pic récent) et une durabilité sous le seuil émergent (60), sinon `tendance`, `null` sans durabilité. Une tendance découverte observée depuis moins de `DISCOVERY_MIN_WEEKS_FOR_VALIDATED` semaines (8) reste au maximum émergente. Aucun seuil ni score existant ne change.
- **RG62 exécution** : étape `discover` dans le run quotidien et via `python run.py discover`. Les termes promus sont scorés tout de suite (ETS, durabilité, statut), sans attendre le dimanche. Journal dans `runs.source_status._trending` : termes par source, candidats, promotions, sources indisponibles ou partielles, mode de regroupement. Le digest du lundi ajoute « Nouvelles tendances et buzz détectés », sans chiffre rédigé.
- **RG63 API** : `GET /api/v1/decouvertes` (lecture seule) et champs facultatifs `origine_suivi`, `nature`, `detectee_le` sur les tendances, filtre `?origine=decouverte`.

Migration : `python run.py db-upgrade` avec le compte administrateur (RG36). Idempotente, les tendances existantes passent en `surveillance`.

Limites connues : pytrends n'est pas une API officielle et répond souvent 429. Le format et l'adresse du flux Google ne sont pas spécifiés par Google. La recherche v2 d'Open Facts est annoncée comme dépréciée. La référence de comparaison est faite de produits ajoutés quelques jours à quelques semaines plus tôt (pages 6 à 8), car Open Beauty Facts refuse les pages lointaines. Les titres Wikipedia en japonais et coréen ne sont pas traités. Le classement par secteur peut écarter de vrais termes. Les seuils sont à valider après relecture des premières découvertes.

### Prévision (RG45, remplace RG19)

- Série par tendance et marché : source primaire selon `FORECAST_PRIMARY_SOURCES` (google_trends, puis wikipedia_pageviews, puis gdelt), désaisonnalisée si applicable. La source utilisée est toujours indiquée.
- Lissage exponentiel amorti (statsmodels), horizons 4, 8, 13 et 26 semaines, intervalle P10 à P90 par bootstrap des résidus, niveau attendu relatif au niveau actuel, direction (hausse, plateau, déclin) d'après l'intervalle à 13 semaines.
- Pic : ajustement logistique (scipy) sur la phase de croissance, plateau et dates en fourchettes, jamais une date unique. `non_estimable` sans convergence, sous 12 semaines de croissance ou si la borne haute du plateau dépasse 3 fois le niveau actuel (A VALIDER). Aucun chiffre de pic dans ce cas.
- Durée : « part des scénarios simulés » au-dessus du niveau de base historique plus 1 MAD, jamais une probabilité calibrée.
- Fiabilité : backtest à origine glissante (horizons 4 et 13) contre la baseline naïve saisonnière, par MASE, sur toutes les séries du run. `haute`, `moyenne`, `faible` ou `non_fiable` (seuils A VALIDER). Les newsletters n'affichent que le libellé.
- Table `forecasts` append-only, mention obligatoire « projection statistique ». Une projection ne déclenche jamais d'alerte. L'extra ML (scikit-learn, ruptures) et le challenger ont été retirés.

### Idées génétiques créatives (RG46)

- Idées exploratoires (combinaisons) qui élargissent l'horizon des commerciaux. L'algorithme ne détecte pas les tendances, ne calibre aucun poids ni seuil (RG20), ne produit aucun score officiel ni alerte.
- Catalogue `data/seed/components.json` (ingrédients, notes, formats, claims neutres par secteur) complété par les tendances et candidats suivis. Claims réglementés ou de santé et marques exclus.
- Individu (composant A, composant B optionnel, format, claim optionnel, secteur, marché). Fitness pondérée par `FITNESS_WEIGHTS` (A VALIDER) : durabilité moyenne des composants, nouveauté de la paire, cohérence, adéquation au secteur. Population 60, 40 générations, tournoi, croisement uniforme, mutation 0,15, élitisme 2, partage de fitness. Graine dérivée de la semaine ISO et du secteur.
- Top 5 par secteur et idées croisées (`cross`) dans `creative_ideas`, avec la mention « idée exploratoire non validée par les données ». Le LLM reformule en une phrase, sous contrôle RG18.

### Newsletters, abonnements et fichier client (RG47, RG48, RG49)

- Quatre éditions par semaine ISO : `food_beverage`, `fragrance`, `beauty`, `general`. Ordre : tendance de la semaine, jusqu'à 3 tendances émergentes, changements depuis la dernière édition, une idée inspirante d'un autre secteur, en petit les clients potentiels et le moment (3 au plus), sources et niveau de confiance, lien `DASHBOARD_URL`.
- Fiche tendance : nom, statut en texte, intensité de 0 à 100, familles confirmantes, classe Durability et confiance, phrase de projection avec fiabilité, deux preuves (source et date), signal contraire jamais vide.
- Aucune section de remplissage. Sans section de tendance, l'édition est marquée `vide` et n'est jamais envoyée. Clients simulés étiquetés « clients de démonstration (simulés) », montrés seulement avec `NEWSLETTER_DEMO_CLIENTS=true`.
- Personnalisation par abonné : marchés (France, Europe, Amérique du Nord, Asie-Pacifique), blocs, clients. Aucune adresse email dans le contenu d'une édition ni dans les logs.
- HTML 600 px, CSS en ligne, sans JavaScript, sans image externe, sans pixel de suivi, avec alternative texte. `NEWSLETTER_DRY_RUN=true` par défaut : le HTML est écrit dans `data/outbox/`. En-tête `List-Unsubscribe` et lien de désinscription en un clic.
- Abonnements : double opt-in, jetons à usage unique stockés en hash, texte de consentement versionné, ligne purgée 30 jours après la désinscription (A VALIDER).
- Fichier client : rattaché à la clé appelante (`clients.owner_key_id`), un commercial ne voit que ses clients importés (403 sinon). UTF-8, 5 Mo et 5000 lignes au plus, colonnes dans `data/import/format_attendu.csv.exemple`, rejet ligne par ligne, valeurs commençant par = + - ou @ refusées. Le fichier brut n'est pas conservé. Table `import_batches`.

## API

| Méthode | Route | Description |
|---|---|---|
| GET | `/api/health` | État de la base, du LLM et des sources, battement du worker, âge du dernier run, dernière édition (public) |
| GET | `/api/dashboard` | KPI, top 5, alertes, sources du dernier run |
| GET | `/api/trends`, `/api/trends/{id}` | Tendances, historique v2, signaux, fenêtre de tir |
| GET | `/api/trend/{id}/explain` | RG31 : contribution de chaque critère, somme des points égale au score, indicateurs v2, flags, intervalle, analogues, ETS par source et statut (RG42, RG43) |
| GET | `/api/matches` | Matches, avec le libellé `client_data_source` |
| GET | `/api/alerts`, `/api/clients` | Alertes RG13, clients |
| GET | `/api/pitch/{trend_id}/{client_id}` | Who to call, why now, what to say |
| GET | `/api/recommendations/{client_id}?market=&limit=` | Paniers à proposer, à surveiller, écartées, sorties |
| GET | `/api/recommendations/{client_id}/history` | Historique append-only |
| POST | `/api/agent/chat` | `session_id`, `message`, contexte `trend_id`, `client_id`, `market` |
| POST | `/api/agent/synthesis` | `trend_brief`, `client_brief`, `weekly_digest`, `dashboard_summary` (stockées dans `narratives`) |
| GET | `/api/predict/{trend_id}?market=` | RG45 : dernière projection stockée, sinon calcul à la volée. Jamais d'alerte |
| POST | `/api/clients/import?kind=clients` | RG49 : clients de la clé appelante, JSON (liste) ou CSV (`text/csv`) |
| POST | `/api/clients/import?kind=sales&client_id=` | Ventes client vers `data/import` (lues par `csv_import`) |
| GET | `/api/trackrecord` | « rétro-test sur N cas », sans taux de précision |
| POST | `/api/feedback` | RG20 : `contacted`, `won`, `lost`. Jamais utilisé pour modifier les poids |
| POST | `/api/whatif` | Fit, timing et opportunité recalculés, rien n'est persisté |
| GET | `/api/brief/{match_id}?format=json\|markdown` | Export du brief |
| GET | `/api/candidates`, PATCH `/api/candidates/{id}` | RG44 : radar, approbation ou rejet par un admin |
| POST | `/api/subscriptions` | RG48 : abonnement, email de confirmation (outbox en dry run) |
| GET | `/api/subscriptions/confirm/{token}`, `/api/subscriptions/unsubscribe/{token}` | Sans clé d'API, jetons à usage unique |
| GET, PUT | `/api/subscriptions/me` | Abonnement de la clé appelante |
| GET, DELETE | `/api/subscriptions`, `/api/subscriptions/{id}` | Admin seulement |
| POST | `/api/newsletters/send?dry_run=true` | Admin : envoi des éditions de la semaine |
| GET | `/api/newsletters/preview?sector=&subscription_id=` | Aperçu HTML d'une édition |
| POST | `/api/runs`, GET `/api/runs/{id}` | File de runs, `kind` : full, daily, digest |

## Exécution

- `POST /api/runs` crée un run `QUEUED`. Le worker le réserve (`FOR UPDATE SKIP LOCKED` et verrou consultatif PostgreSQL), puis le passe en `SUCCESS` ou `FAILED`.
- Pipeline final (RG50), dans cet ordre : `collect`, `flatten`, `normalize`, `discover`, `score_ets`, `score_durability`, `status`, `forecast`, `score_timing`, `match_clients`, `alert`, `recommend`, `ideate`, `narrate`, `digest`. L'étape `digest` compose les éditions, l'envoi est séparé.
- Planification (heures UTC dans `config.SCHEDULE`) : collecte quotidienne des sources rapides à 5 h, run complet le dimanche à 22 h, composition des éditions le lundi à 6 h, envoi le lundi à 7 h, digest webhook le lundi à 7 h, purge chaque jour à 3 h, battement du worker chaque minute dans `system_state`.
- Rattrapage au démarrage du worker : si le dernier run SUCCESS a plus de 26 heures (A VALIDER), un run est créé. Un lundi après 6 h, si l'édition de la semaine ISO courante n'existe pas, elle est composée.
- Lancement manuel : `make run`, `make digest`, `make send`, `POST /api/runs` avec `kind`, `POST /api/newsletters/send` (admin), `GET /api/newsletters/preview`.
- **Webhook (RG32)** : `WEBHOOK_URL` optionnel, JSON compatible Slack, `WEBHOOK_DRY_RUN=true` par défaut. Seules les alertes RG13 et le digest hebdomadaire sont envoyés. Chaque envoi ou simulation est journalisé dans `notifications`.
- La panne d'une source ne bloque pas les autres. Son état est tracé dans `runs.source_status`.

## Hébergement sur Mac (RG50)

La stack tourne sur le Mac de l'équipe avec Docker Compose. `db`, `api` et `worker` portent `restart: unless-stopped` : ils repartent seuls après un redémarrage de Docker Desktop.

```bash
# 1. Docker Desktop au démarrage de session : Réglages Docker Desktop, General, cocher
#    "Start Docker Desktop when you sign in to your computer", ou en ligne de commande :
osascript -e 'tell application "System Events" to make login item at end with properties {path:"/Applications/Docker.app", hidden:true}'

# 2. Démarrer la stack (une fois, ensuite restart: unless-stopped suffit)
make up

# 3. Empêcher la veille pendant la collecte du dimanche soir et la composition du lundi matin
caffeinate -dims -w "$(pgrep -f 'Docker Desktop' | head -1)" &
#    ou réglage d'énergie permanent sur secteur : pas de veille système
sudo pmset -c sleep 0

# 4. Vérifier
make doctor                  # base, battement du worker, âge du dernier run, taille des données, Ollama
curl localhost:8000/api/health

# 5. Seulement si le front l'exige
ngrok http 8000
```

Si le Mac était éteint au moment d'un run planifié, le worker le rattrape au démarrage (dernier run réussi de plus de 26 heures, édition du lundi manquante).

## Rétention des données brutes (RG51)

`source_observations.raw_payload` et `raw_points` grossissent vite : chaque run recopie les réponses complètes des sources et chaque point quotidien. La stratégie finale sera décidée plus tard. Les durées `RETENTION_RAW_PAYLOAD_DAYS`, `RETENTION_RAW_POINTS_DAYS` et `RETENTION_OUTBOX_DAYS` valent `None` (désactivé, A VALIDER).

```bash
make purge-dry-run           # par table : lignes concernées et taille (pg_total_relation_size), rien n'est supprimé
```

`weekly_signals`, `ets_scores`, `trend_scores`, `trend_status_history` et `forecasts` ne sont jamais purgées (RG14).

## Tables héritées

Fonctions retirées lors du nettoyage, leurs tables et colonnes restent dans `upgrade_db` (RG14) et ne sont plus écrites :

| Table ou colonne | Ancienne fonction | État |
|---|---|---|
| `source_observations` et `weekly_signals` avec `source_name = reddit` | collecteur Reddit (retiré) | lignes historiques conservées, plus aucune écriture |
| `raw_points` avec `source_name = reddit` | aplatissement Reddit (retiré) | idem |
| `trend_candidates` avec `status = à valider` et `grouping = ngrammes` | découverte RG28 (remplacée par RG44) | lignes historiques conservées, les nouvelles lignes portent `grouping = radar` |
| `backtest_results.features` | entrée du challenger (retiré avec l'extra ML) | toujours écrite par `run.py backtest`, plus lue par l'API |

## Migration Airflow

Chaque step de `pipeline.STEPS` lit et écrit en base à partir d'un `run` et devient une `@task` de même nom. Les collecteurs retournent un dict JSON-sérialisable et n'écrivent jamais en base.

## Backtest

```bash
python run.py backtest
python run.py backtest --compare v1 v2
```

`data/validation_cases.csv` ne contient que les cas cités par l'équipe. Seul Dubai Chocolate a une date (2023-12). yuzu (FR) et K-beauty sont listés pour la comparaison mais restent sans `as_of_date`. Les séries sont arrêtées à `as_of_date`, sans fuite temporelle.

Ces résultats vérifient la cohérence du score sur un très petit échantillon. **Aucun taux de précision n'est affiché nulle part.**

## À faire par l'équipe

- Compléter `as_of_date` (et le label de K-beauty) dans `data/validation_cases.csv`
- Documenter des cas comparables : au moins 3 vérifiés par secteur pour la fenêtre RG10 et les analogues RG26
- Trancher la date de la vidéo virale Dubai Chocolate (`data/seed/events.csv`)
- Sourcer les dates des événements mobiles dans `data/seed/events.csv`
- Vérifier les conditions de chaque flux RSS avant de passer `enabled` à `true`
- Obtenir une clé OpenAlex au nom du projet (`OPENALEX_API_KEY`)
- Valider avec les Product Owners les paramètres A VALIDER, dont ceux des phases C et D et la liste `config.PARAMS_A_VALIDER` (RG42 à RG53)
- Obtenir `YOUTUBE_API_KEY` et `PINTEREST_ACCESS_TOKEN` au nom du projet, vérifier l'`industry_id` TikTok par secteur avant d'activer le scraping
- Lancer `make ets-calibrate` une fois au moins 8 fenêtres d'historique disponibles par source
- Compléter `data/seed/radar_stoplist.txt` (marques) et `data/seed/components.json`
- Confirmer la tendance fragrance « note yuzu » et les trois actifs beauty
- Vérifier les catégories Google Trends 44 (beauty) et 242 (fragrance)
