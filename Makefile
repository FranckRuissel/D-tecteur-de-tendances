# Raccourcis TrendPulse. Tout passe par Docker : la base n'est joignable que
# depuis le reseau compose (hote "db"). "make help" liste les commandes.
# "docker compose run worker" lance d'abord le service migrate (depends_on) :
# les tables manquantes sont creees a chaque commande.
#
#   make run                                 pipeline complet immediat (15 etapes)
#   make ingest                              toutes les sources actives, toutes les tendances
#   make ingest SOURCES=gdelt,openalex       sources choisies
#   make ingest TRENDS=food_yuzu SOURCES=gdelt
#   make ingest-full                         collecte puis tout le pipeline
#   make flatten                             aplatit les observations deja en base, sans reseau
#   make digest                              compose les editions et ecrit un apercu dans data/outbox
#   make send                                envoie les editions (dry run tant que NEWSLETTER_DRY_RUN=true)
#   make doctor                              base, worker, age du dernier run, taille des donnees, Ollama
#   make regles                              verifie et explique data/regles.toml, journal des changements
#   make rapport                             rapport en francais du dernier calcul
#   make sauvegarde                          base locale et fichiers de suivi dans sauvegardes/<date>

COMPOSE := docker compose
RUN     := $(COMPOSE) run --rm worker

INGEST_ARGS := $(if $(SOURCES),--sources $(SOURCES)) $(if $(TRENDS),--trends $(TRENDS))

.PHONY: front droits-volumes regles rapport sauvegarde help up upgrade build run ingest ingest-full flatten digest send doctor ets-calibrate purge purge-dry-run test

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-14s %s\n", $$1, $$2}'

build: ## Reconstruit les images (apres une modification du code)
	$(COMPOSE) build worker migrate api

upgrade: build ## Cree les tables manquantes avec le compte admin
	$(COMPOSE) run --rm migrate

up: upgrade ## Demarre ou redemarre toute la stack avec le code a jour
	$(COMPOSE) up -d --build

run: build ## Pipeline complet immediat (collect a digest)
	$(RUN) python run.py run $(INGEST_ARGS)

ingest: build ## Collecte + donnees brutes aplaties (SOURCES=..., TRENDS=...)
	$(RUN) python run.py ingest $(INGEST_ARGS)

ingest-full: build ## Collecte + aplatissement + tout le pipeline
	$(RUN) python run.py ingest --full $(INGEST_ARGS)

flatten: build ## Aplatit les observations deja en base (aucun appel reseau)
	$(RUN) python run.py ingest --flatten-only

digest: build ## Compose les editions de la semaine, apercu HTML dans data/outbox
	$(RUN) python run.py digest

send: build ## Envoie les editions (dry run par defaut, voir NEWSLETTER_DRY_RUN)
	$(RUN) python run.py send

doctor: ## Sante : base, worker, dernier run, taille des donnees, Ollama
	$(RUN) python run.py doctor

ets-calibrate: build ## Recalibre l'ETS par source (commande explicite, jamais automatique)
	$(RUN) python run.py ets-calibrate

purge-dry-run: ## Lignes et tailles concernees par la retention, rien n'est supprime
	$(RUN) python run.py purge --dry-run

purge: ## Purge RG37, RG38, RG48 et retention RG51 si configuree
	$(RUN) python run.py purge

test: ## Tests unitaires en local (SQLite, aucun reseau)
	.venv/bin/python -m pytest tests

regles: ## Verifie et explique le fichier de regles (RG81), ecrit le journal des changements
	$(RUN) python run.py regles

rapport: ## Rapport en francais du dernier calcul (RG82)
	$(RUN) python run.py rapport

# Base locale (service db, jamais Neon) et fichiers de suivi : decouvertes, listes d'exclusion, regles, journaux
SAUVEGARDE := sauvegardes/$(shell date +%Y%m%d-%H%M%S)
sauvegarde: ## Sauvegarde la base locale et les fichiers de suivi dans sauvegardes/<date>
	mkdir -p $(SAUVEGARDE)
	$(COMPOSE) exec -T db sh -c 'pg_dump -U "$$POSTGRES_USER" -d "$$POSTGRES_DB" -Fc' > $(SAUVEGARDE)/base_locale.dump
	tar czf $(SAUVEGARDE)/suivi.tgz data/suivi data/marques_exclues.txt data/regles.toml data/seed/radar_stoplist.txt
	@ls -l $(SAUVEGARDE)

droits-volumes: ## Une seule fois apres le passage au compte app : rend les volumes existants inscriptibles
	$(COMPOSE) run --rm --no-deps -u root worker chown -R app:app /app/data/cache /app/data/outbox

front: ## Sert le front sur http://localhost:5173/signaux.html (origine autorisee par CORS_ORIGINS)
	python3 -m http.server 5173 --bind 127.0.0.1 --directory front
