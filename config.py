"""
Configuration centrale de TrendPulse.

Toutes les constantes metier sont ici. Les valeurs marquees "A VALIDER" sont
des choix par defaut proposes par l'equipe Data, a confirmer avec les Product
Owners ou calibrer (python run.py backtest). Les modules lisent config.X au moment de l'appel pour que les
tests puissent modifier une valeur.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SEED_DIR = DATA_DIR / "seed"


def _env_bool(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name, default):
    value = os.getenv(name)
    if not value:
        return list(default)
    return [v.strip() for v in value.split(",") if v.strip()]


# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///" + str(DATA_DIR / "trendpulse.db"))

# RG36 : roles PostgreSQL separes. DATABASE_URL est le compte applicatif (API,
# worker) : DML seulement, ni DDL ni CREATE ROLE. ADMIN_DATABASE_URL sert
# uniquement a db-upgrade (tables, vues, roles). Vide : DATABASE_URL (SQLite, dev).
ADMIN_DATABASE_URL = os.getenv("ADMIN_DATABASE_URL", "")
APP_DB_USER = os.getenv("APP_DB_USER", "trendpulse_app")
APP_DB_PASSWORD = os.getenv("APP_DB_PASSWORD", "")
# false pour l'API et le worker sous Docker : aucun create_all au demarrage,
# le schema est pose par le service migrate (db-upgrade, compte administrateur)
DB_AUTO_MIGRATE = _env_bool("DB_AUTO_MIGRATE", True)

# Aucun secret en dur. Sans API_KEY, les routes protegees refusent tout.
# RG36 : API_KEY est la cle administrateur d'amorcage. Les autres cles sont dans
# la table api_keys (hachees SHA-256), creees par python run.py create-key.
API_KEY = os.getenv("API_KEY", "")
API_ROLES = ("admin", "commercial", "lecture")
# RG21 : User-Agent generique du projet, sans e-mail personnel. PROJECT_URL est
# l'adresse publique du projet (depot ou page), jamais une adresse personnelle.
PROJECT_URL = os.getenv("PROJECT_URL", "")


def user_agent():
    """User-Agent generique des sources publiques (RG21)."""
    contact = ", +" + PROJECT_URL if PROJECT_URL else ""
    return "TrendPulse/1.0 (projet etudiant HETIC, Givaudan AI Challenge" + contact + ")"


SCORING_VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# Sources (RG16)
# ---------------------------------------------------------------------------

# Les sources a cle (OpenAlex, YouTube, Pinterest) repondent "indisponible" tant
# que la cle est absente, jamais zero (RG05).
DEFAULT_ENABLED_SOURCES = [
    "google_trends",
    "wikipedia_pageviews",
    "gdelt",
    "open_food_facts",
    "open_beauty_facts",
    # RG57 : donnees SIMULEES, gardees pour la liste de surveillance seulement
    "fragrance_seed",
    "openalex",
    "rss_trade_press",
    "csv_import",
    "youtube",
    "pinterest_trends",
    "tiktok_creative_center",
]
ENABLED_SOURCES = _env_list("ENABLED_SOURCES", DEFAULT_ENABLED_SOURCES)

# Marches suivis (RG01). ZZ = code ISO reserve "inconnu" pour les sources sans pays.
MARKETS = _env_list("MARKETS", ["FR", "US", "GB", "DE", "JP", "KR"])
GLOBAL_MARKET = "ZZ"

# Profondeur de collecte
COLLECT_LOOKBACK_WEEKS = 104

HTTP = {
    "timeout_seconds": 20,
    "retries": 3,
    "backoff_seconds": 2,
    "max_retry_after_seconds": 60,
}

GOOGLE_TRENDS = {
    "hl": "en-US",
    "tz": 360,
    # Categories Google Trends par secteur. 71 = Food & Drink.
    # 44 et 242 sont a verifier dans l'interface Google Trends (A VALIDER).
    "category_by_sector": {"food_beverage": 71, "beauty": 44, "fragrance": 242},
    # Mot-cle d'ancrage fixe ajoute a chaque lot (A VALIDER)
    "anchor_by_sector": {"food_beverage": "coffee", "beauty": "moisturizer", "fragrance": "perfume"},
    "anchor_reference": 100.0,
    # Sous ce maximum brut face a l'ancre, le terme est redemande seul (A VALIDER)
    "min_raw_resolution": 20,
    "max_terms_per_batch": 4,
    # Une requete par minute au maximum vers Google Trends (A VALIDER). Les tests la mettent a zero.
    "pause_seconds": float(os.getenv("GOOGLE_TRENDS_PAUSE_SECONDS", "60")),
    "cache_dir": str(DATA_DIR / "cache" / "google_trends"),
    "cache_ttl_hours": 24,
}

WIKI_PAGEVIEWS = {
    "url": "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article",
    # Projet de langue vers marche. Les langues multi-pays vont en ZZ.
    "project_market": {"ja.wikipedia": "JP", "ko.wikipedia": "KR", "fr.wikipedia": "FR", "de.wikipedia": "DE"},
    "pause_seconds": 1,
}

OPEN_FOOD_FACTS = {
    "search_url": "https://world.openfoodfacts.org/cgi/search.pl",
    "page_size": 50,
    "max_pages": 2,
    "pause_seconds": 1,
}

OPEN_BEAUTY_FACTS = {
    "search_url": "https://world.openbeautyfacts.org/cgi/search.pl",
    "page_size": 50,
    "max_pages": 2,
    "pause_seconds": 1,
    # Filtre de categorie par secteur. en:perfumes verifie le 2026-11-12 (455 produits)
    "category_by_sector": {"fragrance": "en:perfumes"},
}

# B1 OpenAlex (recherche_academique). Cle lue dans l'environnement.
OPENALEX = {
    "url": "https://api.openalex.org/works",
    "api_key": os.getenv("OPENALEX_API_KEY", ""),
    # Desactive pour Fragrance (consigne equipe)
    "sectors": ["food_beverage", "beauty"],
    "lookback_months": 24,
    "pause_seconds": 1,
}

# B4 GDELT DOC 2.0 (presse_generale). Une requete toutes les 5 secondes au plus.
# TimelineVolRaw et TimelineTone verifies en direct le 2026-11-12 (resolution jour).
GDELT = {
    "url": "https://api.gdeltproject.org/api/v2/doc/doc",
    "volume_mode": "TimelineVolRaw",
    "tone_mode": "TimelineTone",
    "tone_enabled": True,
    # 6 secondes ont encore donne un 429 en direct le 2026-11-12, d'ou 10
    "pause_seconds": 10,
}
# Libelle impose pour le ton GDELT : jamais un avis de consommateurs, jamais dans un score
TONE_LABEL = "ton de la presse"

# ---------------------------------------------------------------------------
# RG52 scraping de pages publiques (remplace RG22) et RG53 nouvelles sources
# ---------------------------------------------------------------------------

# Une source en mode scraping ne tourne que si son nom figure ici (.env, vide par defaut).
SCRAPING_ENABLED_SOURCES = _env_list("SCRAPING_ENABLED_SOURCES", [])
SCRAPING = {
    # Pause minimale entre deux requetes d'une source en scraping (A VALIDER, au moins 10 s)
    "min_pause_seconds": 10,
    # Indices de captcha dans une page : la source passe en statut bloquee
    "captcha_markers": ["captcha", "verify you are human", "are you a robot", "cf-challenge"],
}

# RG53 YouTube Data API v3 (search.list : 100 unites par appel)
YOUTUBE = {
    "url": "https://www.googleapis.com/youtube/v3/search",
    "api_key": os.getenv("YOUTUBE_API_KEY", ""),
    "daily_units": int(os.getenv("YOUTUBE_DAILY_UNITS", "10000")),
    "search_cost_units": 100,
    # Arret a 90 pour cent du budget quotidien (statut quota)
    "stop_ratio": 0.9,
    "pause_seconds": 1,
}
# Pas de remontee d'historique au-dela de ce nombre de semaines closes (A VALIDER)
YOUTUBE_BACKFILL_WEEKS = 8

# RG53 Pinterest API v5 trending keywords. Le secours par scraping reste desactive par defaut.
PINTEREST = {
    "url": "https://api.pinterest.com/v5/trends/keywords/{region}/top/{trend_type}",
    "access_token": os.getenv("PINTEREST_ACCESS_TOKEN", ""),
    "trend_type": "growing",
    "limit": 50,
    # Endpoint JSON appele par la page publique, utilise seulement en secours (scraping)
    "public_url": "https://trends.pinterest.com/",
    "pause_seconds": 1,
}

# RG53 TikTok Creative Center, page publique des hashtags en tendance. Scraping, desactive par defaut.
# Radar et confirmation seulement, jamais d'ETS.
TIKTOK_CREATIVE_CENTER = {
    "base_url": "https://ads.tiktok.com",
    "list_path": "/creative_radar_api/v1/popular_trend/hashtag/list",
    "period_days": 7,
    "limit": 100,
    # Secteur TikTok (industry_id) par secteur TrendPulse (A VALIDER dans l'interface publique)
    "industry_by_sector": {"food_beverage": "", "beauty": "", "fragrance": ""},
}

# RG53 Google Trends : interface de backend. pytrends est garde, le backend api attend la doc officielle.
GOOGLE_TRENDS_BACKEND = os.getenv("GOOGLE_TRENDS_BACKEND", "pytrends")

# B3 Presse professionnelle RSS. Chaque flux est enabled=false tant que l'equipe
# n'a pas verifie ses conditions d'utilisation.
RSS_FEEDS_PATH = str(SEED_DIR / "rss_feeds.json")
RSS = {"pause_seconds": 2, "title_max_chars": 200}

# B5 Import CSV client (retail_ecommerce), aucune collecte sur sites marchands
CSV_IMPORT_DIR = str(DATA_DIR / "import")

# RG23a Calendrier et evenements connus : un seul fichier data/seed/events.csv.
# Ligne avec trend_id : evenement connu d'une tendance (RG06). Sans trend_id :
# evenement calendaire mobile (Ramadan...). Les jours feries viennent de holidays.
EVENTS_PATH = str(SEED_DIR / "events.csv")
CALENDAR = {"years_back": 3, "years_forward": 1, "holidays_source_url": "https://pypi.org/project/holidays/"}
# RG23a Black Friday calcule par regle (lendemain du quatrieme jeudi de novembre)
BLACK_FRIDAY_MARKETS = ["US", "FR", "GB", "DE"]

# Proxy marque referente : produit distribue dans au moins N pays (A VALIDER)
REFERENCE_BRAND_MIN_COUNTRIES = 3

# Pays Open Food Facts et Open Beauty Facts vers code ISO
FACTS_COUNTRY_TO_ISO = {
    "france": "FR", "united-states": "US", "united-kingdom": "GB", "germany": "DE",
    "japan": "JP", "south-korea": "KR", "spain": "ES", "italy": "IT", "belgium": "BE",
    "switzerland": "CH", "canada": "CA", "netherlands": "NL", "australia": "AU",
    "mexico": "MX", "united-arab-emirates": "AE", "austria": "AT", "portugal": "PT",
}

FRAGRANCE_SEED_PATH = str(SEED_DIR / "fragrance_seed.json")

# ---------------------------------------------------------------------------
# RG03 Diversite
# ---------------------------------------------------------------------------

DIVERSITY_SOURCE_TYPES = [
    "social", "presse_generale", "presse_professionnelle", "recherche_academique", "brevet",
    "lancement_produit", "retail_ecommerce", "salon_professionnel", "institutionnel_reglementaire",
]
# Sources dont les marches sont de vrais pays (diffusion RG04). Les imports CSV
# client (retail_ecommerce) sont aussi geolocalises.
GEO_SOURCES = ["google_trends", "open_food_facts", "open_beauty_facts", "fragrance_seed"]
# Sources continues utilisees pour la persistance et la regularite
PERSISTENCE_SOURCES = ["google_trends", "wikipedia_pageviews"]

# ---------------------------------------------------------------------------
# RG04 Trend Durability Score
# ---------------------------------------------------------------------------

# Ancien jeu de poids (somme 95), conserve en commentaire :
# DURABILITY_WEIGHTS = {"persistance": 30, "regularite": 20, "diversite": 20, "diffusion": 15, "adoption_precoce": 10}
# Nouveau jeu (A VALIDER). Somme 95 : tous les diviseurs lisent sum(DURABILITY_WEIGHTS.values()).
DURABILITY_WEIGHTS = {
    "persistance": 25,
    "regularite": 20,
    "diversite": 20,
    "diffusion": 15,
    "adoption_precoce": 15,
}
WEIGHTS = DURABILITY_WEIGHTS  # alias : meme objet, une seule source de verite

DURABILITY = {
    "window_weeks": 52,
    # Une semaine compte si l'activite normalisee (0 a 100) depasse ce seuil (A VALIDER)
    "persistence_threshold": 25.0,
    "persistence_target_weeks": 26,
    "regularity_min_weeks": 12,
    "regularity_max_weeks": 36,
    # Pente relative (% par semaine) donnant la note maximale (A VALIDER)
    "regularity_slope_scale_pct": 2.0,
    "volatility_factor": 0.5,
    "volatility_max_penalty": 0.5,
    "diversity_target_types": 4,
    "diffusion_target_markets": 5,
    "diffusion_target_categories": 5,
    "early_adoption_types": ["recherche_academique", "brevet"],
    "reference_brand_tiers": ["reference", "reference_proxy"],
}

DURABILITY_CLASSES = [
    (90, "Accelerating Trend"),
    (75, "Validated Trend"),
    (60, "Emerging Trend"),
    (40, "Weak Signal"),
    (0, "Noise/Buzz"),
]

# ---------------------------------------------------------------------------
# RG06 Penalite evenementielle
# ---------------------------------------------------------------------------

EVENT_PENALTY = {
    "spike_k": 3.0,
    "retention_weeks": 4,
    "retention_max": 0.3,
    "event_match_days": 21,
    "min_weeks": 8,
    "with_known_event": 15,
    "without_known_event": 5,
}

# ---------------------------------------------------------------------------
# Phase C algorithmes v2 (RG23b a RG29). Valeurs par defaut proposees,
# A VALIDER avec les Product Owners. Les poids de la fiche ne changent pas.
# ---------------------------------------------------------------------------

SCORING_VERSION_V2 = "v2"
# Version utilisee par timing, matching, alertes et recommandations. La v1 reste
# calculee et stockee pour comparaison (RG14, append-only).
SCORING_PRIMARY = SCORING_VERSION_V2

SEASONAL_PERIOD = 52
MIN_WEEKS_SEASONAL = 104
# RG23b : STL n'est appliquee que si la saisonnalite est detectee : autocorrelation a
# 52 semaines de la serie detendancee (droite de Theil-Sen retiree) >= ce seuil. Avec seulement deux cycles,
# STL attribuerait sinon le bruit et les pics a la saison (A VALIDER).
SEASONAL_ACF_MIN = 0.5
# RG23b, RG45 : au-dela de ce pourcentage de semaines manquantes dans le calendrier hebdomadaire complet,
# aucune correction saisonniere et flag seasonality_unknown. En dessous, les trous sont interpoles
# lineairement pour estimer la saison seulement, jamais ecrits comme donnees (A VALIDER).
SEASONAL_MAX_GAP_PCT = 20
# Plancher de la MAD dans le seuil de persistance, en points sur 0 a 100 (A VALIDER)
PERSISTENCE_MAD_FLOOR = 1.0
# RG24 persistence_v3 (tous A VALIDER avec les Product Owners)
# Ratio mediane recente / mediane de base : en dessous de ZERO la note niveau vaut 0, au dessus de FULL elle vaut 100.
PERSISTENCE_RATIO_ZERO = 0.3  # A VALIDER
PERSISTENCE_RATIO_FULL = 1.3  # A VALIDER
# Poids de la note niveau et de la part de semaines au dessus du seuil dans la valeur de persistance
PERSISTENCE_W_LEVEL = 0.6  # A VALIDER
PERSISTENCE_W_SHARE = 0.4  # A VALIDER
# Plancher du denominateur du ratio (mediane de base), en points sur 0 a 100 : evite toute division par zero
PERSISTENCE_LEVEL_FLOOR = PERSISTENCE_MAD_FLOOR  # A VALIDER
# Comparaison a la meme periode un an avant a partir de ce nombre de semaines d'historique
PERSISTENCE_YOY_MIN_WEEKS = 78  # A VALIDER
PEAK_Z = 3.0
RETENTION_LOW = 0.35
RETENTION_MID = 0.6
BOOTSTRAP_N = 200
BLOCK_LEN = 8
BOOTSTRAP_SEED = 20261112
DTW_WINDOW = 12
MIN_ANALOGS = 3

V2 = {
    "window_weeks": 52,
    "base_weeks": 26,
    "recent_weeks": 26,
    # Retention : semaines +4 a +12 apres le pic
    "retention_from": 4,
    "retention_to": 12,
    # CUSUM maison : seuils en ecarts robustes (A VALIDER)
    "cusum_k": 0.5,
    "cusum_h": 4.0,
    # Lag maximal de la correlation decalee (RG27)
    "max_lag_weeks": 12,
    "top_analogs": 3,
}

# RG29 Confidence v2 (somme 100). A VALIDER.
CONFIDENCE_V2_WEIGHTS = {
    "types_sources": 20,
    "profondeur": 15,
    "fraicheur": 10,
    "couverture_marche": 10,
    "analogues": 10,
    "source_client": 10,
    "criteres_calculables": 15,
    "precision_intervalle": 10,
}
# Points retires si la saisonnalite est inconnue ou l'historique court (A VALIDER)
CONFIDENCE_V2_FLAG_PENALTY = {"seasonality_unknown": 5, "short_history": 5}

# ---------------------------------------------------------------------------
# RG07 Client Fit Score
# ---------------------------------------------------------------------------

FIT_WEIGHTS = {
    "alignement_marque": 25,
    "cible": 20,
    "portefeuille": 20,
    "marche": 15,
    "potentiel": 10,
    "capacite_agir": 10,
}
FIT_LEVELS = [(80, "Priority"), (65, "Strong"), (50, "Potential"), (0, "Low")]

PRICE_TIERS = ["mass", "masstige", "premium", "luxury"]
ACCOUNT_SIZE_VALUES = {"small": 0.25, "medium": 0.5, "large": 0.75, "key": 1.0}
RELATIONSHIP_VALUES = {"key_account": 1.0, "active": 1.0, "prospect": 0.5, "dormant": 0.2}
NEXT_LAUNCH_HORIZON_MONTHS = 18

# ---------------------------------------------------------------------------
# RG09 Market Timing Score
# ---------------------------------------------------------------------------

TIMING_WEIGHTS = {"maturite": 40, "croissance_locale": 30, "concurrence": 20, "cycle_client": 10}

# Points par stade de maturite (A VALIDER)
MATURITY_POINTS = {"emergent": 1.0, "croissance": 0.75, "signal_faible": 0.5, "maturite": 0.25, "declin": 0.0}

TIMING = {
    "growth_weeks": 13,
    "min_weeks": 8,
    "emergent_growth_min": 30.0,
    "emergent_max_launches": 5,
    "croissance_growth_min": 10.0,
    "maturite_growth_min": -10.0,
    "growth_floor_pct": -20.0,
    "growth_cap_pct": 50.0,
    "competition_saturation": 20,
}

# ---------------------------------------------------------------------------
# RG10 Fenetre de tir
# ---------------------------------------------------------------------------

ANALOG = {"min_cases": 3, "high_confidence_cases": 6}
INSUFFICIENT_ANALOGS_MESSAGE = "Données comparables insuffisantes"

# ---------------------------------------------------------------------------
# RG11 Opportunity
# ---------------------------------------------------------------------------

OPPORTUNITY_WEIGHTS = {"durability": 0.45, "fit": 0.40, "timing": 0.15}
OPPORTUNITY_LEVELS = [(85, "High Priority"), (70, "Recommended"), (55, "Watchlist"), (0, "Low Priority")]

# ---------------------------------------------------------------------------
# RG12 Confidence Score (formule proposee, A VALIDER)
# ---------------------------------------------------------------------------

CONFIDENCE_WEIGHTS = {
    "types_sources": 20,
    "profondeur": 15,
    "fraicheur": 10,
    "couverture_marche": 10,
    "cas_comparables": 10,
    "source_client": 10,
    "criteres_calculables": 25,
}
CONFIDENCE = {
    "types_target": 4,
    "depth_target_weeks": 36,
    "fresh_full_days": 7,
    "fresh_zero_days": 60,
    "cases_target": 5,
    "client_source_values": {"reel": 1.0, "simule": 0.6, "absent": 0.0},
}

# ---------------------------------------------------------------------------
# RG13 Alertes
# ---------------------------------------------------------------------------

ALERT_THRESHOLDS = {"durability": 60, "fit": 65, "opportunity": 70, "confidence": 70}
LOW_CONFIDENCE_MESSAGE = "Opportunité détectée, preuves insuffisantes avant contact client."

# ---------------------------------------------------------------------------
# Phase D recommandations (RG33 a RG35). Valeurs proposees, A VALIDER.
# ---------------------------------------------------------------------------

# Libelles des 4 conditions RG13
CONDITION_LABELS = {"durability": "Durability", "fit": "Client Fit", "opportunity": "Opportunity",
                    "confidence": "Confidence"}
# "a surveiller" : une seule condition manque, avec un ecart inferieur a cette marge (points)
SURVEILLER_MARGIN = 10
# "ecartees" : hausse recente du signal dans le top N pour cent des tendances du run
POPULAR_TOP_PCT = 20
# Limites par client et par marche
RECO_LIMITS = {"a_proposer": 5, "a_surveiller": 5, "ecartees": 3}
# Variation d'opportunite (points) en dessous de laquelle une recommandation est "stable"
CHANGE_TOLERANCE = 2.0
# Fragrance : couverture faible sous ce nombre de types de sources actifs
FRAGRANCE_MIN_SOURCE_TYPES = 2
NO_COUNTER_EVIDENCE = "aucun signal contraire détecté sur les vérifications effectuées"

# ---------------------------------------------------------------------------
# RG15 LLM local
# ---------------------------------------------------------------------------

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:1.5b")
LLM_ENABLED = _env_bool("LLM_ENABLED", True)
LLM_TIMEOUT = int(os.getenv("LLM_TIMEOUT", "60"))
LLM_EXTERNAL_TEXT_MAX_CHARS = 280
# Garde le modele charge en memoire Ollama entre deux appels (evite le rechargement a froid)
LLM_KEEP_ALIVE = os.getenv("LLM_KEEP_ALIVE", "30m")
# Cache memoire des reponses brutes du LLM, par processus. La cle couvre modele,
# prompt systeme et prompt : une donnee qui change (nouveau run, autre preuve)
# donne un autre prompt, donc une nouvelle generation. La sortie en cache repasse
# toujours par la validation (Pydantic, RG18).
LLM_CACHE_ENABLED = _env_bool("LLM_CACHE_ENABLED", True)
LLM_CACHE_TTL_SECONDS = int(os.getenv("LLM_CACHE_TTL_SECONDS", "86400"))
LLM_CACHE_MAX_ITEMS = int(os.getenv("LLM_CACHE_MAX_ITEMS", "500"))

# RG17 agent en lecture seule. Modele separe. AGENT_DATABASE_URL pointe vers le
# role PostgreSQL agent_ro (SELECT sur les vues agent_v_*). Vide : meme base,
# mais l'agent ne lit toujours que les vues, par des requetes ecrites en code.
AGENT_LLM_MODEL = os.getenv("AGENT_LLM_MODEL", os.getenv("LLM_MODEL", "qwen2.5:1.5b"))
AGENT_DATABASE_URL = os.getenv("AGENT_DATABASE_URL", "")
AGENT_DB_PASSWORD = os.getenv("AGENT_DB_PASSWORD", "")
AGENT_MEMORY_EXCHANGES = 6
AGENT_MAX_ROWS = 20
LLM_MAX_EVIDENCE = 12
NARRATE_MAX_ITEMS = 10

# ---------------------------------------------------------------------------
# Phase G fonctionnalites commerciales (RG20, RG30, RG32)
# ---------------------------------------------------------------------------

# RG32 webhook compatible Slack. dry_run par defaut : rien n'est envoye, tout est journalise.
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
WEBHOOK_DRY_RUN = _env_bool("WEBHOOK_DRY_RUN", True)

# ---------------------------------------------------------------------------
# RG42 ETS par source (Emerging Trend Score, exemple ETS V3 de l'equipe)
# ---------------------------------------------------------------------------

ETS_VERSION = "ets-v3"
# Fenetre glissante recalculee chaque semaine (A VALIDER)
ETS_WINDOW_DAYS = 14
# Sources hebdomadaires : fenetres de ETS_WINDOW_POINTS_WEEKLY semaines calendaires (et non de N points).
# Une fenetre de moins de ETS_WINDOW_MIN_POINTS_WEEKLY points est ignoree (A VALIDER).
ETS_WINDOW_POINTS_WEEKLY = 4
ETS_WINDOW_MIN_POINTS_WEEKLY = 3
# Fenetres d'historique minimales avant tout ETS (sinon NULL et historique_insuffisant)
ETS_MIN_WINDOWS = 8
# eps = ETS_EPS_PCT pour cent de la mediane historique (A VALIDER)
ETS_EPS_PCT = 1.0
# k = arctanh(ETS_TANH_TARGET) / Q90(X+) : la valeur Q90 donne X* = 0,9
ETS_TANH_TARGET = 0.9
ETS_TANH_QUANTILE = 90
ETS_R_QUANTILE = 75
# Indicateur de buzz bz (jamais B) = 0,4 I* + 0,5 V* + 0,1 C
ETS_BZ_WEIGHTS = {"I": 0.4, "V": 0.5, "C": 0.1}
# Poids par defaut tant que la calibration CRITIC a moins de ETS_MIN_WINDOWS fenetres (A VALIDER)
ETS_DEFAULT_WEIGHTS = {"G": 0.25, "A": 0.15, "R": 0.30, "Z": 0.20, "bz": 0.10}
# Comparateur ets_adaptive (run.py backtest uniquement, jamais pour le classement) (A VALIDER)
ETS_ADAPTIVE_GAMMA = 6.0
# Sources a granularite quotidienne : fenetre de ETS_WINDOW_DAYS jours. Les autres : fenetres de points.
ETS_DAILY_SOURCES = ["wikipedia_pageviews", "gdelt", "rss_trade_press"]
# Sources jamais utilisees pour l'ETS (radar et confirmation seulement, RG53)
ETS_EXCLUDED_SOURCES = ["tiktok_creative_center"]

# ---------------------------------------------------------------------------
# RG43 confirmation et statuts evolutifs
# ---------------------------------------------------------------------------

# Familles de confirmation (A VALIDER), distinctes des types RG03 qui restent pour la diversite.
# La famille reference est exclue du comptage et de ets_intensity.
CONFIRMATION_FAMILY = {
    "google_trends": "recherche",
    "wikipedia_pageviews": "reference",
    "gdelt": "presse",
    "rss_trade_press": "presse",
    "openalex": "science",
    "open_food_facts": "produits",
    "open_beauty_facts": "produits",
    "youtube": "social_video",
    "tiktok_creative_center": "social_video",
    "pinterest_trends": "social_visuel",
    "csv_import": "ventes",
}
EXCLUDED_FAMILIES = ["reference"]
# Confirmation par une source sans ETS (radar et confirmation seulement, A VALIDER) :
# TikTok confirme social_video si un hashtag de la tendance est dans le top 100,
# Pinterest sans serie temporelle confirme social_visuel au-dela de cette croissance mensuelle.
PINTEREST_CONFIRM_MIN_GROWTH_PCT = 25.0
# Seuils des statuts (A VALIDER)
ETS_CONFIRM_MIN = 50.0
STATUS_INSTALLED_WEEKS = 4
STATUS_INSTALLED_DURABILITY_MIN = 60.0
STATUS_DECLINE_WINDOWS = 3
STATUS_DECLINE_RETENTION_MAX = 0.6
# Ordre d'affichage dans les newsletters, puis ets_intensity decroissante (A VALIDER)
STATUS_RANK = ["confirme", "signal_isole", "installe", "en_declin", "sous_seuil", "historique_insuffisant"]
STATUS_LABELS = {
    "sous_seuil": "sous le seuil de confirmation",
    "historique_insuffisant": "historique insuffisant",
    "signal_isole": "signal isolé (précurseur, une seule famille de sources)",
    "confirme": "confirmé par plusieurs familles de sources",
    "installe": "installé",
    "en_declin": "en déclin",
}

# ---------------------------------------------------------------------------
# RG44 radar de candidats (remplace RG28)
# ---------------------------------------------------------------------------

# RG71 : l'ancien radar (RADAR_MAX_TRACKED, RADAR_FACTS_*, RADAR_NEW_MIN_RECENT) est fusionne dans la decouverte,
# la limite de suivi est DISCOVERY_MAX_TRACKED_PER_NIGHT
RADAR_STOPLIST_PATH = str(SEED_DIR / "radar_stoplist.txt")
RADAR_MIN_FAMILIES = 2
RADAR_UNCLASSIFIED = "a_classer"
# Prefixe des tendances creees pour suivre un candidat (memes calculs que les tendances, RG44)
CANDIDATE_TREND_PREFIX = "cand_"

# ---------------------------------------------------------------------------
# RG45 prevision (remplace RG19). Mention obligatoire "projection statistique".
# ---------------------------------------------------------------------------

FORECAST_LABEL = "projection statistique"
FORECAST_PRIMARY_SOURCES = ["google_trends", "wikipedia_pageviews", "gdelt"]
FORECAST_HORIZONS = [4, 8, 13, 26]
FORECAST_MIN_WEEKS = 26
FORECAST_BOOTSTRAP_N = 200
FORECAST_SEED = 20261201
FORECAST_PERCENTILES = (10, 90)
# Horizon utilise pour la direction et la duree
FORECAST_DIRECTION_HORIZON = 13
# Portees calculees : None = global (ZZ) et chaque marche qui a une serie. Limiter sur un Mac lent.
FORECAST_MARKET_SCOPES = None
PEAK_MIN_GROWTH_WEEKS = 12
# Borne haute du plateau au-dela de laquelle le pic est non estimable (A VALIDER)
PEAK_MAX_RATIO = 3.0
# Backtest a origine glissante, baseline naive saisonniere, MASE (A VALIDER)
FORECAST_BACKTEST_HORIZONS = [4, 13]
FORECAST_BACKTEST_MAX_ORIGINS = 12
FORECAST_RELIABILITY = {"haute_mase": 0.8, "coverage_min": 0.70, "coverage_max": 0.90, "moyenne_mase": 1.0}
FORECAST_RELIABILITY_LABELS = {"haute": "fiabilité haute", "moyenne": "fiabilité moyenne", "faible": "fiabilité faible",
                               "non_fiable": "non fiable", "non_disponible": "fiabilité non mesurable"}

# ---------------------------------------------------------------------------
# RG46 idees genetiques creatives. Exploratoires : aucun score officiel,
# aucune alerte, aucun poids ni seuil calibre (RG20).
# ---------------------------------------------------------------------------

COMPONENTS_PATH = str(SEED_DIR / "components.json")
GENETIC = {
    "population": 60,
    "generations": 40,
    "tournament": 3,
    "mutation": 0.15,
    "elitism": 2,
    "top_n": 5,
    # Partage de fitness : rayon de niche en distance de Hamming normalisee (A VALIDER)
    "sharing_radius": 0.5,
    # Une paire presente dans au moins ce nombre de produits est deja frequente, donc exclue (A VALIDER)
    "pair_frequent_min": 20,
    # Co-occurrence minimale d'un composant dans les produits du secteur (A VALIDER)
    "cooccurrence_min": 1,
}
# Poids de la fitness des idees, exploratoires seulement (A VALIDER)
FITNESS_WEIGHTS = {"durabilite": 0.35, "nouveaute": 0.25, "coherence": 0.25, "adequation": 0.15}
IDEA_MENTION = "idée exploratoire non validée par les données"

# ---------------------------------------------------------------------------
# RG47 a RG49 newsletters, abonnements et fichier client
# ---------------------------------------------------------------------------

NEWSLETTER_SECTORS = ["food_beverage", "fragrance", "beauty", "general"]
SECTOR_LABELS = {"food_beverage": "Food & Beverage", "fragrance": "Fragrance", "beauty": "Beauty",
                 "general": "toutes catégories", "cross": "inter secteurs"}
NEWSLETTER_MAX_EMERGING = 3
NEWSLETTER_MAX_CLIENTS = 3
NEWSLETTER_DRY_RUN = _env_bool("NEWSLETTER_DRY_RUN", True)
NEWSLETTER_DEMO_CLIENTS = _env_bool("NEWSLETTER_DEMO_CLIENTS", False)
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "")
# Adresse publique de l'API pour les liens de confirmation et de desinscription
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "http://localhost:8000")
OUTBOX_DIR = str(DATA_DIR / "outbox")
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "")
MARKET_GROUPS = {
    "france": ["FR"],
    "europe": ["FR", "GB", "DE"],
    "amerique_du_nord": ["US"],
    "asie_pacifique": ["JP", "KR"],
}
NEWSLETTER_BLOCKS = ["tendances", "opportunites_clients", "inspiration"]
# Secret des jetons de desinscription (HMAC). Vide : API_KEY. Le jeton n'est stocke qu'en hash.
SUBSCRIPTION_TOKEN_SECRET = os.getenv("SUBSCRIPTION_TOKEN_SECRET", "")
# RG48 texte de consentement versionne. Toute modification change la version.
CONSENT_TEXT_VERSION = "2026-12-01"
CONSENT_TEXT = ("J'accepte de recevoir par email la veille TrendPulse selon les secteurs et marchés choisis. "
                "Mon adresse sert uniquement à cet envoi, elle n'est jamais transmise ni utilisée par l'agent IA. "
                "Je peux me désinscrire en un clic depuis chaque email.")
# Ligne d'abonnement purgee apres la desinscription (A VALIDER)
SUBSCRIPTION_RETENTION_DAYS_AFTER_UNSUB = 30
# RG49 import du fichier client
IMPORT_MAX_BYTES = 5 * 1024 * 1024
IMPORT_MAX_ROWS = 5000

# ---------------------------------------------------------------------------
# Execution (RG50 lancement automatique et manuel)
# ---------------------------------------------------------------------------

SCHEDULE = {
    # Collecte quotidienne des sources rapides
    "daily_sources": ["google_trends", "wikipedia_pageviews", "gdelt", "rss_trade_press", "youtube"],
    "daily_hour": 5,
    # Run complet hebdomadaire, composition des editions puis envoi (heures UTC)
    "weekly_run": {"day_of_week": "sun", "hour": 22},
    "digest": {"day_of_week": "mon", "hour": 6},
    "send": {"day_of_week": "mon", "hour": 7},
}
# Etapes sautees par la collecte quotidienne : le scoring complet est hebdomadaire
# RG62 : "discover" retire de la liste, la decouverte tourne chaque jour
# DAILY_SKIP_STEPS = ["discover", "score_ets", ...]
DAILY_SKIP_STEPS = ["score_ets", "score_durability", "status", "forecast", "score_timing",
                    "match_clients", "alert", "recommend", "ideate", "narrate", "digest"]
WORKER_POLL_SECONDS = 10
RUN_STALE_MINUTES = 180
# Rattrapage au demarrage du worker (A VALIDER)
RUN_CATCHUP_HOURS = 26
HEARTBEAT_SECONDS = 60

# RG37 conservation des textes libres (chat, note de feedback). A VALIDER avec le DPO.
# Exception documentee a RG14 (append-only) : seuls ces textes sont purges.
RETENTION_DAYS_TEXT = 90
# RG38 journal d'acces. A VALIDER avec le DPO.
ACCESS_LOG_RETENTION_DAYS = 365
# Heure UTC du job quotidien de purge (RG37, RG38)
PURGE_HOUR = 3

# RG51 retention des donnees brutes. None : desactive. Strategie finale a decider (A VALIDER).
RETENTION_RAW_PAYLOAD_DAYS = None
RETENTION_RAW_POINTS_DAYS = None
RETENTION_OUTBOX_DAYS = None
# Tables jamais purgees (RG14)
NEVER_PURGED_TABLES = ["weekly_signals", "ets_scores", "trend_scores", "trend_status_history", "forecasts"]

# ---------------------------------------------------------------------------
# Parametres A VALIDER ajoutes par RG42 a RG53 (relus par make doctor et le README)
# ---------------------------------------------------------------------------

PARAMS_A_VALIDER = [
    "YOUTUBE_BACKFILL_WEEKS", "CONFIRMATION_FAMILY", "ETS_WINDOW_DAYS", "ETS_WINDOW_POINTS_WEEKLY", "ETS_EPS_PCT",
    "ETS_DEFAULT_WEIGHTS", "ETS_ADAPTIVE_GAMMA", "ETS_CONFIRM_MIN", "STATUS_INSTALLED_WEEKS",
    "STATUS_INSTALLED_DURABILITY_MIN", "STATUS_DECLINE_WINDOWS", "STATUS_DECLINE_RETENTION_MAX", "STATUS_RANK",
    "PEAK_MAX_RATIO",
    "FORECAST_RELIABILITY", "FORECAST_DIRECTION_HORIZON", "FITNESS_WEIGHTS", "GENETIC.sharing_radius",
    "GENETIC.pair_frequent_min", "GENETIC.cooccurrence_min", "SUBSCRIPTION_RETENTION_DAYS_AFTER_UNSUB",
    "RUN_CATCHUP_HOURS", "RETENTION_RAW_PAYLOAD_DAYS", "RETENTION_RAW_POINTS_DAYS", "RETENTION_OUTBOX_DAYS",
    "SCRAPING.min_pause_seconds", "PINTEREST_CONFIRM_MIN_GROWTH_PCT", "FORECAST_MARKET_SCOPES",
    "TIKTOK_CREATIVE_CENTER.industry_by_sector", "SEASONAL_MAX_GAP_PCT", "ETS_WINDOW_MIN_POINTS_WEEKLY",
    ]

# ---------------------------------------------------------------------------
# API v1 pour le front (RG55) : contrat docs/api/contrat_api_front.md
# Tous les seuils ci dessous sont A VALIDER avec les Product Owners.
# ---------------------------------------------------------------------------

API_V1_VERSION = "v1"
# 1 : l'API sert les JSON de data/seed/maquette (donnees_simulees = true). 0 : donnees de la base.
DONNEES_SIMULEES = os.environ.get("DONNEES_SIMULEES", "0") == "1"
# 0 (defaut) : les clients de demonstration du seed (client_data_source = simule) ne sont ni rapproches ni listes.
# Seuls comptent les clients que le front envoie (POST /api/clients/import, client_data_source = reel).
# 1 : tests et laboratoire, qui s'appuient sur les clients du seed.
CLIENTS_SIMULES_ACTIFS = os.environ.get("CLIENTS_SIMULES", "0") == "1"
# RG83 : jeu de demonstration fige (docker-compose.demo.yml). Signale dans /api/dashboard et /api/health
# pour que le front affiche "donnees de demonstration". Jamais actif en production.
JEU_DEMO = os.environ.get("JEU_DEMO", "0") == "1"
MAQUETTE_DIR = str(SEED_DIR / "maquette")
# Jeton de test du mode maquette, a remplacer par le SSO (decision 8 du contrat). Un jeton "test-<nom>" donne l'utilisateur <nom>.
MAQUETTE_TOKEN = os.environ.get("MAQUETTE_TOKEN", "maquette-test")
SCORE_VALIDEE = 75  # durabilite minimale d'une tendance validee (A VALIDER)
SCORE_EMERGENTE = 60  # durabilite minimale d'une tendance emergente (A VALIDER)
CONFIANCE_MIN = 70  # confiance minimale : preuves suffisantes (A VALIDER)
OPP_MIN = 70  # Opportunity minimale d'une compatibilite forte (A VALIDER)
FIT_MIN = 65  # Client Fit minimal d'une compatibilite forte (A VALIDER)
WATCH_OPP = 55  # Opportunity minimale d'une compatibilite moyenne (A VALIDER)
WATCH_FIT = 50  # Client Fit minimal d'une compatibilite moyenne (A VALIDER)
DELAI_RETRAIT_JOURS = 21  # retrait d'une tendance trop tard, en jours (A VALIDER)
INSPIRATION_CONFIANCE_MIN = 50  # confiance minimale d'une tendance source d'inspiration (A VALIDER)
CYCLE_DEFAUT_MOIS = 9
# Verdict de temps : centre = (min + max) / 2 - cycle. Au dessus de GO_CENTRE_MIN : go. A partir de URGENCE_CENTRE_MIN : urgence (A VALIDER).
GO_CENTRE_MIN = 6
URGENCE_CENTRE_MIN = 1
# Classes du contrat (bornes basses), A VALIDER : 0 buzz, 40 signal faible, 60 emergente, 75 confirmee, 90 forte acceleration
CLASSES_V1 = [(90, "forte_acceleration"), (75, "confirmee"), (60, "emergente"), (40, "signal_faible"), (0, "buzz")]
# Croissance annuelle : 12 dernieres semaines contre les 12 memes semaines un an avant, null sous 64 semaines
CROISSANCE_SEMAINES = 12
CROISSANCE_MIN_SEMAINES = 64
SPARKLINE_MAX_POINTS = 60
# Contexte par defaut sans profil (maquette)
CONTEXTE_DEFAUT = {"domaines": ["fragrance"], "rythme": "quinzaine", "portefeuille": ["E", "G", "H"]}
# Periodes : cle -> (libelle, libelle_action), jours apres le prochain mardi pour le briefing (A VALIDER)
PERIODES = {
    "hebdo": {"libelle": "de la semaine", "libelle_action": "cette semaine", "decalage_jours": 0},
    "quinzaine": {"libelle": "de la quinzaine", "libelle_action": "cette quinzaine", "decalage_jours": 7},
    "mois": {"libelle": "du mois", "libelle_action": "ce mois-ci", "decalage_jours": 21},
}
RYTHMES_LIBELLES = {"hebdo": "Toutes les semaines", "quinzaine": "Toutes les deux semaines", "mois": "Tous les mois"}
SECTEURS_FRONT = {"food": "Food & Beverage", "fragrance": "Fragrance", "beauty": "Beauty"}
# Correspondance secteur de la base vers secteur du front (hygiene vers beauty, a confirmer)
SECTEUR_BASE_VERS_FRONT = {"food_beverage": "food", "fragrance": "fragrance", "beauty": "beauty"}
EXPERTS = {"food": "aromaticien", "fragrance": "parfumeur", "beauty": "formulateur"}
# Edition de chaque domaine : (tendance principale, trouvaille), recopie de la maquette (EDITION de tableau-commun.js)
EDITIONS_MAQUETTE = {"food": ["yuzu", "osmanthus"], "fragrance": ["osmanthus", "hojicha"], "beauty": ["tremella", "yuzu"]}
# Import du portefeuille
IMPORT_MAX_OCTETS = 500 * 1024
IMPORT_MAX_LIGNES = 200
IMPORT_EXTENSIONS = (".xlsx", ".csv", ".md")
# Inspiration : longueurs maximales et allegations refusees (RG17, RG18)
INSPIRATION_TITRE_MAX = 80
INSPIRATION_TEXTE_MAX = 220
INSPIRATION_ESSAIS = 2
INSPIRATION_ALLEGATIONS = ["anti-âge", "anti-age", "booste", "guérit", "guerit", "détox", "detox", "efficace", "prouvé", "prouve"]
INSPIRATION_ACCROCHE = "Piste à explorer :"
INSPIRATION_AVERTISSEMENT = "À valider avec des données et un {expert}."

PARAMS_A_VALIDER += [
    "WATCHLIST_GOOGLE_MARKET", "CATALOGUE_WEEKDAY", "DISCOVERY_YOUTUBE_QUERIES_PER_DAY", "DISCOVERY_NGRAM_MIN_COUNT",
    "DISCOVERY_NGRAM_MIN_RATIO", "DISCOVERY_NGRAM_MAX_BASE", "DISCOVERY_MAX_TRACKED_PER_NIGHT", "DISCOVERY_NO_SIGNAL_WEEKS",
    "SCORE_VALIDEE", "SCORE_EMERGENTE", "CONFIANCE_MIN", "OPP_MIN", "FIT_MIN", "WATCH_OPP", "WATCH_FIT",
    "DELAI_RETRAIT_JOURS", "INSPIRATION_CONFIANCE_MIN", "GO_CENTRE_MIN", "URGENCE_CENTRE_MIN", "CLASSES_V1",
    "CROISSANCE_MIN_SEMAINES", "PERIODES.decalage_jours",
]

# Continents et pays du front (referentiels, import du portefeuille, controle des lieux d'une inspiration)
CONTINENTS_V1 = {
    "europe": {"nom": "Europe", "pays": {"FR": "France", "DE": "Allemagne", "IT": "Italie", "ES": "Espagne", "BE": "Belgique",
                                          "GB": "Royaume-Uni", "NL": "Pays-Bas", "CH": "Suisse"}},
    "amnord": {"nom": "Amérique du Nord", "pays": {"US": "États-Unis", "CA": "Canada"}},
    "amlatine": {"nom": "Amérique latine", "pays": {"MX": "Mexique", "BR": "Brésil", "AR": "Argentine", "CO": "Colombie", "CL": "Chili"}},
    "asie": {"nom": "Asie-Pacifique", "pays": {"CN": "Chine", "JP": "Japon", "KR": "Corée du Sud", "IN": "Inde", "SG": "Singapour",
                                                  "TH": "Thaïlande", "ID": "Indonésie", "AU": "Australie"}},
    "mea": {"nom": "Moyen-Orient et Afrique", "pays": {"AE": "Émirats arabes unis", "SA": "Arabie saoudite", "TR": "Turquie",
                                                         "EG": "Égypte", "MA": "Maroc", "ZA": "Afrique du Sud", "NG": "Nigeria"}},
}
PAYS_NOMS = {code: nom for c in CONTINENTS_V1.values() for code, nom in c["pays"].items()}
SECTEUR_FRONT_VERS_BASE = {"food": "food_beverage", "fragrance": "fragrance", "beauty": "beauty"}

# ---------------------------------------------------------------------------
# RG57 a RG63 : decouverte de ce qui monte maintenant (V3). Seuils A VALIDER.
#   RG57 collecte (trending.py)           RG58 normalisation, regroupement, secteur
#   RG59 score de buzz                    RG60 enregistrement et promotion
#   RG61 nature buzz ou tendance          RG62 pipeline et run quotidien
#   RG63 API /api/v1/decouvertes
# ---------------------------------------------------------------------------

DISCOVERY_ENABLED = _env_bool("DISCOVERY_ENABLED", True)
# RG57 graines precises (ingredients, notes, saveurs). Les graines larges amenaient du bruit.
DISCOVERY_SEEDS = {
    "food_beverage": _env_list("DISCOVERY_SEEDS_FOOD", ["pistachio", "matcha", "ube", "black sesame"]),
    "fragrance": _env_list("DISCOVERY_SEEDS_FRAGRANCE", ["oud", "tonka", "vetiver", "neroli"]),
    "beauty": _env_list("DISCOVERY_SEEDS_BEAUTY", ["niacinamide", "centella", "peptide", "ceramide"]),
}
DISCOVERY_SEEDS_PER_SECTOR = int(os.getenv("DISCOVERY_SEEDS_PER_SECTOR", "4"))
DISCOVERY_PAUSE_SECONDS = 2
DISCOVERY_CACHE_DIR = str(DATA_DIR / "cache" / "decouverte")
DISCOVERY_MAX_ITEMS = 50
# Flux "RSS feed" de la page Trending now : releve sur le flux reel, non specifie par Google
DISCOVERY_GOOGLE_RSS_URL = "https://trends.google.com/trending/rss"
DISCOVERY_GOOGLE_RSS_NAMESPACE = "https://trends.google.com/trending/rss"
# 429 pytrends : delai croissant (base x 1, 2, 4), puis source indisponible
DISCOVERY_GOOGLE_RETRIES = 2
DISCOVERY_GOOGLE_BACKOFF_SECONDS = 30
DISCOVERY_WIKI_TOP_URL = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top"
# Projet vers marche. L'anglais couvre plusieurs pays : ZZ. ja et ko attendent un traitement du texte non latin.
DISCOVERY_WIKI_PROJECTS = {"en.wikipedia": "ZZ", "fr.wikipedia": "FR", "de.wikipedia": "DE"}
DISCOVERY_WIKI_SKIP = ["Main_Page", "Wikipedia:Accueil_principal", "-"]
DISCOVERY_WIKI_MAX_CHECK = 25
DISCOVERY_WIKI_BASE_DAYS = 30
DISCOVERY_WIKI_MIN_BASE_DAYS = 20
DISCOVERY_WIKI_MIN_RATIO = 3.0
# Open Facts : produits recents contre ajouts plus anciens (pages plus profondes du meme tri)
DISCOVERY_FACTS_PAGES = 3
# RG57 d) profondeur limitee : Open Beauty Facts refuse (401) les pages lointaines aux visiteurs anonymes
# DISCOVERY_FACTS_BASE_PAGE = 31
DISCOVERY_FACTS_BASE_PAGE = 6
# Recherche v2 documentee (states_tags, sort_by=created_t). Valeur du filtre verifiee dans la taxonomie
# states.json. 100 pour cent des produits retournes ont alors leurs ingredients.
DISCOVERY_FACTS_SEARCH_URLS = {"facts_food": "https://world.openfoodfacts.org/api/v2/search",
                               "facts_beauty": "https://world.openbeautyfacts.org/api/v2/search"}
DISCOVERY_FACTS_STATE = "en:ingredients-completed"
DISCOVERY_FACTS_PAGE_SIZE = 100
DISCOVERY_FACTS_PAUSE_SECONDS = 6.5
DISCOVERY_FACTS_MIN_SAMPLE = 40
DISCOVERY_FACTS_MIN_PRODUCTS = int(os.getenv("DISCOVERY_MIN_MENTIONS", "5"))
DISCOVERY_FACTS_MIN_RATIO = 1.5
# RG58 embeddings (seuils mesures sur nomic-embed-text : variantes a 0,80 et plus, termes sans rapport a 0,62 au plus)
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
DISCOVERY_EMBEDDINGS = _env_bool("DISCOVERY_EMBEDDINGS", True)
DISCOVERY_EMBED_BATCH = 64
DISCOVERY_MERGE_THRESHOLD = float(os.getenv("DISCOVERY_MERGE_THRESHOLD", "0.78"))
DISCOVERY_TEXT_MERGE_RATIO = 0.88
DISCOVERY_MAX_WORDS = 4
DISCOVERY_DOMAIN_FILTER = _env_bool("DISCOVERY_DOMAIN_FILTER", True)
DISCOVERY_DOMAIN_MIN = float(os.getenv("DISCOVERY_DOMAIN_MIN", "0.68"))
DISCOVERY_PREFILTER_MIN = 0.65
DISCOVERY_SECTOR_PROTOTYPES = {
    "food_beverage": ["food flavor ingredient", "beverage drink recipe", "fruit spice dessert"],
    "fragrance": ["perfume fragrance note", "scent aroma essential oil"],
    "beauty": ["cosmetic skincare ingredient", "beauty makeup hair care product"],
}
DISCOVERY_EXCLUDED_PROTOTYPES = ["football sport match team", "politician election government",
                                 "actor singer celebrity person biography", "film television series video game"]
DISCOVERY_DOMAIN_WORDS = {
    "food_beverage": ["flavor", "flavour", "saveur", "tea", "coffee", "chocolate", "yogurt", "snack", "sauce", "syrup"],
    "fragrance": ["perfume", "parfum", "fragrance", "eau de parfum", "eau de toilette", "cologne"],
    "beauty": ["serum", "skincare", "cream", "shampoo", "sunscreen", "lipstick", "mascara", "moisturizer"],
}
DISCOVERY_EXCLUDE_TERMS = _env_list("DISCOVERY_EXCLUDE_TERMS", [
    "football", "soccer", "basketball", "tennis", "rugby", "match", "league", "cup", "election", "president",
    "minister", "senator", "war", "police", "movie", "film", "series", "episode", "lyrics"])
# Requetes de lieu, de service et d'alerte (appliquees au terme normalise)
DISCOVERY_EXCLUDE_PATTERNS = [
    r"\bnear me\b", r"\bnearby\b", r"\bshops?\b", r"\bstores?\b", r"\bhow to\b", r"\balert\b", r"\brecall\b",
    r"\bcoupons?\b", r"\bprice\b", r"\bdeals?\b", r"\bopen now\b", r"\bday 20\d\d\b", r"\bcom\b"]
# RG58 description de page qui designe une personne, une oeuvre, une organisation ou un lieu (anglais et
# francais, appliquees a la description normalisee). Une annee dans la description suit la meme regle.
DISCOVERY_CONTEXT_EXCLUDE_PATTERNS = [
    r"\b(born|actor|actress|singer|songwriter|musician|rapper|filmmaker|director|comedian|writer|author|journalist|model)\b",
    r"\b(politician|footballer|player|athlete|entrepreneur|businessman|businesswoman)\b",
    r"\b(acteur|actrice|chanteur|chanteuse|musicien|realisateur|realisatrice|romancier|romanciere|ecrivain|journaliste)\b",
    r"\b(mannequin|politique|footballeur|joueur|joueuse|juriste|homme d affaire|femme d affaire|personnalite)\b",
    r"\b(film|movie|serie|album|song|company|conglomerate|entreprise|commune|city|town|village|ville)\b",
    r"\b(19|20)\d\d\b"]
# RG58 sources sans filtre editorial ni description : le secteur exige un mot du lexique, les embeddings
# seuls classaient des villes et des personnes
DISCOVERY_LEXICON_ONLY_SOURCES = ["google_daily"]
# RG65 roles des sources : les produits Open Facts et les recherches en hausse (pinterest compris) creent
# les candidats. Toute autre source (Wikipedia, recherches du jour Google) ne fait que confirmer un candidat.
# RG71 : seuls les signaux de recherche et de contenu creent un candidat (requetes Google en hausse, Pinterest,
# YouTube, presse). Open Facts enrichit et classe, Wikipedia et les recherches du jour Google confirment.
DISCOVERY_CREATOR_SOURCES = ["google_rising", "pinterest", "youtube", "press", "gdelt"]
# RG65 promotion : au moins une source creatrice et ce nombre de familles de sources differentes
DISCOVERY_PROMOTE_MIN_FAMILIES = 2
# RG65 secondes entre deux graines des requetes Google en hausse (429 frequents)
DISCOVERY_GOOGLE_PAUSE_SECONDS = float(os.getenv("DISCOVERY_GOOGLE_PAUSE_SECONDS", "60"))
# RG66 ingredients de base jamais proposes comme tendance (fichier de donnees modifiable)
DISCOVERY_EXCLUDED_INGREDIENTS_PATH = str(DATA_DIR / "seed" / "ingredients_exclus.json")
# RG67 un ingredient Open Facts doit etre cite par des produits recents d'au moins ce nombre de marques
# differentes. S'ajoute aux seuils existants (nombre de produits, hausse). A VALIDER.
DISCOVERY_FACTS_MIN_BRANDS = int(os.getenv("DISCOVERY_FACTS_MIN_BRANDS", "3"))
# Origines autorisees pour un navigateur (CORS). Vide : toutes, necessaire pour ouvrir le front de test
# directement depuis un fichier.
CORS_ORIGINS = _env_list("CORS_ORIGINS", []) or ["*"]
# RG59 score de buzz
DISCOVERY_WEIGHTS = {"sources": 0.50, "rang": 0.20, "vitesse": 0.20, "nouveaute": 0.10}
DISCOVERY_SOURCES_FULL = 3
DISCOVERY_RANK_MAX = 50
DISCOVERY_RATIO_FULL = 5.0
DISCOVERY_SOURCE_FAMILY = {"google_daily": "google", "google_rising": "google", "wikipedia_top": "wikipedia",
                           "facts_food": "open_facts", "facts_beauty": "open_facts", "pinterest": "pinterest",
                           "youtube": "video", "press": "presse", "gdelt": "presse_generale"}
DISCOVERY_WINDOW_DAYS = 14
DISCOVERY_NOVELTY_DAYS = 90
DISCOVERY_NOVELTY_RECENT_DAYS = 7
# Nouveaute non mesurable tant que le journal des mentions est plus court
DISCOVERY_NOVELTY_MIN_DAYS = 14
# RG64 liste fixe de data/seed/trends.json (liste de surveillance). false (defaut) : elle n'est ni chargee,
# ni collectee, ni affichee, seules les tendances trouvees par la decouverte sont suivies. Rien n'est supprime.
WATCHLIST_ENABLED = _env_bool("WATCHLIST_ENABLED", False)
# RG70 : la liste de suivi n'est mesuree sur Google Trends que sur ce marche (A VALIDER). YouTube est reserve a la decouverte.
WATCHLIST_GOOGLE_MARKET = os.getenv("WATCHLIST_GOOGLE_MARKET", "FR")
# RG74 : YouTube ne mesure aucune tendance suivie (liste de suivi ou decouverte), il sert seulement a la decouverte.
# Les tendances decouvertes sont mesurees par Wikipedia, GDELT et Google Trends, sur le meme marche Google.
WATCHLIST_EXCLUDED_SOURCES = ["youtube"]
# RG71 pipeline A (detection, chaque jour) et pipeline B (catalogue produits Open Facts, une fois par semaine).
# Jour de la semaine du pipeline B : 0 = lundi (A VALIDER)
CATALOGUE_WEEKDAY = int(os.getenv("CATALOGUE_WEEKDAY", "0"))
# RG72 decouverte YouTube : videos publiees ces derniers jours, quelques requetes par secteur, reparties sur
# plusieurs jours. Cout : 100 unites par recherche, 1 par lot de 50 videos pour les tags. Arret a 90 pour cent
# du quota quotidien (YOUTUBE["stop_ratio"]).
DISCOVERY_YOUTUBE_QUERIES = {
    "food_beverage": _env_list("DISCOVERY_YOUTUBE_QUERIES_FOOD", ["new drink trend", "viral dessert", "nouvelle boisson tendance",
                                                                   "dessert tendance", "new flavor 2026", "nouvelle saveur"]),
    "beauty": _env_list("DISCOVERY_YOUTUBE_QUERIES_BEAUTY", ["new skincare ingredient", "viral skincare", "nouveau soin visage",
                                                             "ingredient skincare tendance", "korean skincare new", "actif cosmetique"]),
    "fragrance": _env_list("DISCOVERY_YOUTUBE_QUERIES_FRAGRANCE", ["new perfume notes", "viral fragrance", "nouveau parfum notes",
                                                                   "parfum tendance", "niche perfume new", "note olfactive"]),
}
DISCOVERY_YOUTUBE_MARKETS = _env_list("DISCOVERY_YOUTUBE_MARKETS", ["FR", "US"])
DISCOVERY_YOUTUBE_DAYS = 7
# Requetes lancees par jour, tous secteurs confondus, la liste tourne d'un jour a l'autre (A VALIDER).
# 15 requetes sur 2 marches : 30 recherches, 3 030 unites sur 10 000. Les unites deja depensees dans la
# journee sont gardees dans le cache : un second calcul le meme jour ne depasse jamais le plafond.
DISCOVERY_YOUTUBE_QUERIES_PER_DAY = int(os.getenv("DISCOVERY_YOUTUBE_QUERIES_PER_DAY", "15"))
DISCOVERY_YOUTUBE_MAX_RESULTS = 50
DISCOVERY_YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
DISCOVERY_YOUTUBE_VIDEOS_COST_UNITS = 1
# RG73 extraction des termes (titres et tags YouTube, titres de presse) : groupes de 1 a 3 mots compares a
# leur frequence habituelle des semaines precedentes. Seuils A VALIDER.
DISCOVERY_NGRAM_MAX = 3
DISCOVERY_NGRAM_MIN_COUNT = int(os.getenv("DISCOVERY_NGRAM_MIN_COUNT", "3"))
DISCOVERY_NGRAM_BASE_WEEKS = 4
DISCOVERY_NGRAM_MIN_BASE_FILES = 2
DISCOVERY_NGRAM_MIN_RATIO = float(os.getenv("DISCOVERY_NGRAM_MIN_RATIO", "2.0"))
# Niveau habituel maximal : un terme deja frequent n'est pas nouveau, meme s'il monte (A VALIDER)
DISCOVERY_NGRAM_MAX_BASE = float(os.getenv("DISCOVERY_NGRAM_MAX_BASE", "3"))
DISCOVERY_NGRAM_DIR = str(DATA_DIR / "cache" / "decouverte" / "ngrammes")
DISCOVERY_STOPWORDS = [
    "a", "an", "and", "are", "at", "be", "best", "by", "can", "do", "for", "from", "how", "i", "in", "is", "it", "my",
    "new", "of", "on", "or", "our", "the", "this", "to", "try", "trying", "vs", "we", "what", "why", "with", "you",
    "your", "easy", "recipe", "recipes", "review", "tutorial", "video", "shorts", "short", "viral", "trend",
    "trending", "tiktok", "youtube", "official", "part", "day", "week", "make", "making", "homemade", "top", "first",
    "au", "aux", "avec", "ce", "ces", "comment", "dans", "de", "des", "du", "en", "et", "la", "le", "les", "ma",
    "mes", "mon", "ne", "nouveau", "nouvelle", "ou", "par", "pas", "pour", "qui", "sans", "sur", "un", "une",
    "recette", "recettes", "facile", "tendance", "tendances", "test", "avis", "meilleur", "meilleure", "jour"]
# RG77 marques exclues de la decouverte, fichier modifiable, alimente par les rejets "marque" de la relecture
BRANDS_EXCLUDED_PATH = str(DATA_DIR / "marques_exclues.txt")
# RG87 : marques reconnues pour l'attribution (colonne Marques), jamais pour exclure un terme
BRANDS_KNOWN_PATH = str(DATA_DIR / "marques_connues.txt")
# RG78 decouverte GDELT : titres d'articles des 7 derniers jours, une requete par secteur (1 requete toutes les
# GDELT["pause_seconds"]). Termes extraits comme pour la presse (RG73).
DISCOVERY_GDELT_QUERIES = {
    "food_beverage": '("new flavor" OR "food trend" OR "drink trend" OR "nouvelle saveur")',
    "beauty": '("skincare ingredient" OR "beauty trend" OR "skincare trend")',
    "fragrance": '("perfume notes" OR "fragrance trend" OR "new fragrance")',
}
DISCOVERY_GDELT_MAX_RECORDS = 250
# RG76 limite de tendances decouvertes suivies par collecte nocturne, les plus recemment confirmees d'abord (A VALIDER)
DISCOVERY_MAX_TRACKED_PER_NIGHT = int(os.getenv("DISCOVERY_MAX_TRACKED_PER_NIGHT", "12"))
# RG85 : une decouverte dont le score de buzz depasse ce seuil entre dans les tendances suivies (statut surveille),
# calculee comme les officielles. La confirmation (DISCOVERY_PROMOTE_MIN et 2 familles) ne change pas (A VALIDER)
DISCOVERY_TRACK_MIN = float(os.getenv("DISCOVERY_TRACK_MIN", "30"))
# RG85 : nouvelles decouvertes suivies au plus par nuit (A VALIDER)
DISCOVERY_TRACK_NEW_PER_NIGHT = int(os.getenv("DISCOVERY_TRACK_NEW_PER_NIGHT", "10"))
# RG85 : decouvertes suivies au plus en tout, statuts surveille, suivi et publie (A VALIDER)
RADAR_MAX_TRACKED = int(os.getenv("RADAR_MAX_TRACKED", "40"))
# RG76 une tendance decouverte sans aucun signal depuis ce nombre de semaines sort du suivi, historique garde (A VALIDER)
DISCOVERY_NO_SIGNAL_WEEKS = int(os.getenv("DISCOVERY_NO_SIGNAL_WEEKS", "6"))
# RG79 journal des decisions de relecture et journal des changements de regles (une ligne JSON par evenement)
REVIEW_JOURNAL_PATH = str(DATA_DIR / "suivi" / "journal_relecture.jsonl")
RULES_JOURNAL_PATH = str(DATA_DIR / "suivi" / "journal_regles.jsonl")
REPORTS_DIR = str(DATA_DIR / "suivi" / "rapports")
RULES_SNAPSHOT_PATH = str(DATA_DIR / "suivi" / "regles_appliquees.json")
REVIEW_MAX_SIGNALS = 20
# RG74 tendances promues par la decouverte, hors des 18 de data/seed/trends.json. Ecrit par le pipeline.
DISCOVERED_TRENDS_PATH = str(DATA_DIR / "suivi" / "tendances_decouvertes.json")
# RG60 promotion
DISCOVERY_PROMOTE_MIN = float(os.getenv("DISCOVERY_PROMOTE_MIN", "60"))
DISCOVERY_MAX_NEW_PER_RUN = int(os.getenv("DISCOVERY_MAX_NEW_PER_RUN", "5"))
DISCOVERY_EXPIRE_WEEKS = 8
DISCOVERY_WIKI_HISTORY_START = "2015-07-01"
# RG61 une tendance decouverte reste au maximum emergente avant ce nombre de semaines d'observation
DISCOVERY_MIN_WEEKS_FOR_VALIDATED = int(os.getenv("DISCOVERY_MIN_WEEKS_FOR_VALIDATED", "8"))
# RG62 etapes executees chaque jour pour les seuls termes promus
DISCOVERY_SCORING_STEPS = ["score_ets", "score_durability", "status"]
# RG86 : semaines de signal minimum pour la prevision, le bon moment et le resume IA d'une tendance.
# En dessous, la tendance est ignoree par ces etapes avec le drapeau "historique insuffisant" (A VALIDER)
HISTORY_MIN_WEEKS = int(os.getenv("HISTORY_MIN_WEEKS", "8"))
# RG88 : analyses IA courtes de decouvertes suivies au plus par calcul, les mieux notees sans analyse d'abord (A VALIDER)
DISCOVERY_ANALYSIS_PER_RUN = int(os.getenv("DISCOVERY_ANALYSIS_PER_RUN", "5"))
DISCOVERY_SOURCE_LABELS = {"google_daily": "recherches du jour Google", "google_rising": "requêtes Google en hausse",
                           "wikipedia_top": "Wikipedia", "facts_food": "produits alimentaires récents",
                           "facts_beauty": "produits beauté récents", "pinterest": "Pinterest"}


# ===========================================================================
# RG81 : regles de traitement lues dans data/regles.toml (un seul fichier modifiable sans coder)
# Ordre : valeur par defaut du code, puis fichier, puis variable d'environnement (la plus forte).
# ===========================================================================

RULES_PATH = str(DATA_DIR / "regles.toml")
# (section, cle) -> (nom dans config, variable d'environnement, type, explication)
RULES_MAP = {
    ("sources", "actives"): ("ENABLED_SOURCES", "ENABLED_SOURCES", list, "sources collectees"),
    ("marches", "liste"): ("MARKETS", "MARKETS", list, "marches suivis"),
    ("marches", "suivi_google"): ("WATCHLIST_GOOGLE_MARKET", "WATCHLIST_GOOGLE_MARKET", str, "marche Google des tendances suivies"),
    ("requetes", "google_food"): ("DISCOVERY_SEEDS.food_beverage", "DISCOVERY_SEEDS_FOOD", list, "graines Google, food"),
    ("requetes", "google_beauty"): ("DISCOVERY_SEEDS.beauty", "DISCOVERY_SEEDS_BEAUTY", list, "graines Google, beaute"),
    ("requetes", "google_fragrance"): ("DISCOVERY_SEEDS.fragrance", "DISCOVERY_SEEDS_FRAGRANCE", list, "graines Google, parfum"),
    ("requetes", "youtube_food"): ("DISCOVERY_YOUTUBE_QUERIES.food_beverage", "DISCOVERY_YOUTUBE_QUERIES_FOOD", list, "recherches YouTube, food"),
    ("requetes", "youtube_beauty"): ("DISCOVERY_YOUTUBE_QUERIES.beauty", "DISCOVERY_YOUTUBE_QUERIES_BEAUTY", list, "recherches YouTube, beaute"),
    ("requetes", "youtube_fragrance"): ("DISCOVERY_YOUTUBE_QUERIES.fragrance", "DISCOVERY_YOUTUBE_QUERIES_FRAGRANCE", list, "recherches YouTube, parfum"),
    ("promotion", "sources_createurs"): ("DISCOVERY_CREATOR_SOURCES", None, list, "sources qui creent un candidat"),
    ("promotion", "familles_min"): ("DISCOVERY_PROMOTE_MIN_FAMILIES", None, int, "familles de sources minimum"),
    ("promotion", "score_buzz_min"): ("DISCOVERY_PROMOTE_MIN", "DISCOVERY_PROMOTE_MIN", float, "score de buzz minimum"),
    ("promotion", "nouveaux_max_par_calcul"): ("DISCOVERY_MAX_NEW_PER_RUN", "DISCOVERY_MAX_NEW_PER_RUN", int, "promotions par calcul"),
    ("suivi", "liste_de_suivi_active"): ("WATCHLIST_ENABLED", "WATCHLIST_ENABLED", bool, "liste de suivi des 8 tendances"),
    ("suivi", "score_buzz_suivi"): ("DISCOVERY_TRACK_MIN", "DISCOVERY_TRACK_MIN", float, "score de buzz pour suivre une decouverte"),
    ("suivi", "nouvelles_suivies_par_nuit"): ("DISCOVERY_TRACK_NEW_PER_NIGHT", "DISCOVERY_TRACK_NEW_PER_NIGHT", int, "nouvelles decouvertes suivies par nuit"),
    ("suivi", "max_suivies"): ("RADAR_MAX_TRACKED", "RADAR_MAX_TRACKED", int, "decouvertes suivies au plus"),
    ("suivi", "max_par_nuit"): ("DISCOVERY_MAX_TRACKED_PER_NIGHT", "DISCOVERY_MAX_TRACKED_PER_NIGHT", int, "tendances decouvertes par nuit"),
    ("suivi", "semaines_sans_signal"): ("DISCOVERY_NO_SIGNAL_WEEKS", "DISCOVERY_NO_SIGNAL_WEEKS", int, "semaines sans signal avant retrait"),
    ("suivi", "youtube_requetes_par_jour"): ("DISCOVERY_YOUTUBE_QUERIES_PER_DAY", "DISCOVERY_YOUTUBE_QUERIES_PER_DAY", int, "recherches YouTube par jour"),
    ("suivi", "catalogue_jour"): ("CATALOGUE_WEEKDAY", "CATALOGUE_WEEKDAY", int, "jour du catalogue Open Facts (0 lundi)"),
    ("exclusions", "mots"): ("RADAR_STOPLIST_PATH", None, str, "liste d'exclusion de mots"),
    ("exclusions", "marques"): ("BRANDS_EXCLUDED_PATH", None, str, "marques exclues"),
    ("exclusions", "ingredients_de_base"): ("DISCOVERY_EXCLUDED_INGREDIENTS_PATH", None, str, "ingredients de base exclus"),
}
RULES_ERRORS = []


def _rule_get(name):
    if "." in name:
        dict_name, key = name.split(".", 1)
        return globals()[dict_name].get(key)
    return globals()[name]


def _rule_set(name, value):
    if "." in name:
        dict_name, key = name.split(".", 1)
        globals()[dict_name][key] = value
    else:
        globals()[name] = value


def _rule_check(section, key, kind, value):
    """Retourne la valeur convertie ou leve ValueError avec un message en francais."""
    if kind is list:
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ValueError(section + "." + key + " doit etre une liste de textes")
        return [v.strip() for v in value]
    if kind is bool:
        if not isinstance(value, bool):
            raise ValueError(section + "." + key + " doit valoir true ou false")
        return value
    if kind is int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(section + "." + key + " doit etre un entier positif")
        if key == "catalogue_jour" and value > 6:
            raise ValueError("suivi.catalogue_jour doit aller de 0 (lundi) a 6 (dimanche)")
        return value
    if kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise ValueError(section + "." + key + " doit etre un nombre de 0 a 100")
        return float(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(section + "." + key + " doit etre un texte")
    value = value.strip()
    if key == "suivi_google" and (len(value) != 2 or not value.isupper()):
        raise ValueError("marches.suivi_google doit etre un code pays de 2 lettres majuscules")
    return value


def load_rules(path=None):
    """RG81 : lit et valide le fichier. Retourne (valeurs {(section, cle): valeur}, erreurs). Fichier absent : rien."""
    import tomllib

    path = Path(path or RULES_PATH)
    if not path.exists():
        return {}, []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, ["fichier illisible : " + str(exc)]
    values, errors = {}, []
    for section, block in data.items():
        for key, value in (block or {}).items():
            spec = RULES_MAP.get((section, key))
            if spec is None:
                errors.append("cle inconnue : " + section + "." + key)
                continue
            try:
                values[(section, key)] = _rule_check(section, key, spec[2], value)
            except ValueError as exc:
                errors.append(str(exc))
    return values, errors


def apply_rules(path=None):
    """RG81 : applique le fichier sauf quand la variable d'environnement est fournie. Un fichier invalide ne change rien."""
    values, errors = load_rules(path)
    RULES_ERRORS[:] = errors
    if errors:
        return
    for (section, key), value in values.items():
        name, env, _kind, _label = RULES_MAP[(section, key)]
        if env and os.getenv(env):
            continue
        if name.endswith("_PATH") and not Path(value).is_absolute():
            value = str(BASE_DIR / value)
        _rule_set(name, value)


def effective_rules():
    """{section.cle: valeur appliquee}, pour le journal et l'explication."""
    return {s + "." + k: _rule_get(spec[0]) for (s, k), spec in RULES_MAP.items()}


def journal_rules(origin):
    """RG81 : compare les regles appliquees a la derniere photo et ecrit chaque changement date. Retourne les changements."""
    import json as _json
    from datetime import datetime as _dt, timezone as _tz

    now = {k: v for k, v in effective_rules().items()}
    snap = Path(RULES_SNAPSHOT_PATH)
    try:
        before = _json.loads(snap.read_text(encoding="utf-8")) if snap.exists() else None
    except (OSError, ValueError):
        before = None
    changes = []
    if before is not None:
        for k, v in now.items():
            if _json.dumps(before.get(k), sort_keys=True, default=str) != _json.dumps(v, sort_keys=True, default=str):
                changes.append({"regle": k, "avant": before.get(k), "apres": v})
    if before is None or changes:
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(_json.dumps(now, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        with Path(RULES_JOURNAL_PATH).open("a", encoding="utf-8") as f:
            f.write(_json.dumps({"date": _dt.now(_tz.utc).isoformat(timespec="seconds"), "origine": origin,
                                 "changements": changes if before is not None else "photo initiale"},
                                ensure_ascii=False, default=str) + "\n")
    return changes


def rules_report(path=None):
    """RG81 : (ok, lignes) en francais simple pour python run.py regles."""
    values, errors = load_rules(path)
    lines = ["Fichier de regles : " + str(Path(path or RULES_PATH))]
    if not Path(path or RULES_PATH).exists():
        lines.append("Fichier absent : les valeurs par defaut du code s'appliquent.")
    if errors:
        lines.append("Fichier REFUSE, rien n'est applique tant que ces erreurs restent :")
        lines += ["  - " + e for e in errors]
        return False, lines
    lines.append("Fichier valide. Regles appliquees :")
    for (section, key), spec in RULES_MAP.items():
        name, env, _kind, label = spec
        value = _rule_get(name)
        shown = ", ".join(value) if isinstance(value, list) else ("oui" if value is True else "non" if value is False else value)
        origin = "variable " + env if env and os.getenv(env) else ("fichier" if (section, key) in values else "defaut du code")
        lines.append("  - " + label + " : " + str(shown) + "  (" + origin + ")")
    for label, p in (("mots exclus", RADAR_STOPLIST_PATH), ("marques exclues", BRANDS_EXCLUDED_PATH)):
        n = sum(1 for line in Path(p).read_text(encoding="utf-8").splitlines() if line.split("#", 1)[0].strip()) \
            if Path(p).exists() else 0
        lines.append("  - " + label + " : " + str(n) + " entrees")
    changes = journal_rules("commande regles")
    lines.append("Changements depuis la derniere verification : " + (str(len(changes)) if changes else "aucun")
                 + " (journal : " + RULES_JOURNAL_PATH + ")")
    for c in changes:
        lines.append("  - " + c["regle"] + " : " + str(c["avant"]) + " -> " + str(c["apres"]))
    return True, lines


apply_rules()
