"""
Fixtures pytest communes. Base SQLite en memoire, aucun reseau.

Contient aussi les fausses reponses des sources (ex fixtures.py) : donnees de
TEST uniquement, generees par formule. Elles ne representent aucune tendance
reelle. Les tests y accedent par "import conftest".
"""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Les modules de l'application sont a la racine du depot
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
import requests  # noqa: E402

import agent  # noqa: E402
import collect  # noqa: E402
import config  # noqa: E402
from models import init_db, make_engine, make_session_factory  # noqa: E402
from run import seed  # noqa: E402


def pytest_configure(config):
    """Ex pytest.ini : marqueur integration."""
    config.addinivalue_line("markers", "integration: tests sur PostgreSQL reel, ignores sans DATABASE_URL PostgreSQL")


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch, tmp_path):
    """Aucun test ne doit toucher le reseau ni Ollama."""
    monkeypatch.setattr(config, "LLM_ENABLED", False)
    # RG57, RG58 : la decouverte est activee par les seuls tests qui la verifient (test_trending.py)
    monkeypatch.setattr(config, "DISCOVERY_ENABLED", False)
    monkeypatch.setattr(config, "DISCOVERY_EMBEDDINGS", False)
    # RG64 : les tests historiques s'appuient sur la liste fixe, coupee par defaut en exploitation
    monkeypatch.setattr(config, "WATCHLIST_ENABLED", True)
    # Les tests s'appuient sur les clients du seed (simules) : en production ils sont ignores
    monkeypatch.setattr(config, "CLIENTS_SIMULES_ACTIFS", True)
    agent.llm_cache.clear()
    monkeypatch.setattr(config, "API_KEY", "test-key")
    monkeypatch.setitem(config.HTTP, "backoff_seconds", 0)
    monkeypatch.setitem(config.GOOGLE_TRENDS, "cache_dir", str(tmp_path / "gt_cache"))
    for section in (config.GOOGLE_TRENDS, config.OPEN_FOOD_FACTS,
                    config.OPEN_BEAUTY_FACTS, config.WIKI_PAGEVIEWS, config.GDELT, config.OPENALEX, config.RSS):
        monkeypatch.setitem(section, "pause_seconds", 0)
    # Les tests v1 tournent avec les sources v1. Les tests des nouvelles sources les activent eux-memes.
    monkeypatch.setattr(config, "ENABLED_SOURCES", list(V1_SOURCES))
    monkeypatch.setitem(config.OPENALEX, "api_key", "")
    monkeypatch.setattr(config, "CSV_IMPORT_DIR", str(tmp_path / "import"))
    monkeypatch.setattr(config, "RSS_FEEDS_PATH", str(tmp_path / "rss_feeds.json"))
    # Bootstrap reduit pour la duree des tests (les tests RG25 fixent leur propre n)
    monkeypatch.setattr(config, "BOOTSTRAP_N", 20)
    # RG42 a RG53 : aucune cle ni scraping, projections allegees et portee globale seulement
    monkeypatch.setitem(config.YOUTUBE, "api_key", "")
    monkeypatch.setitem(config.YOUTUBE, "pause_seconds", 0)
    # Pause Google de la decouverte : aucune attente pendant les tests
    monkeypatch.setattr(config, "DISCOVERY_GOOGLE_PAUSE_SECONDS", 0)
    # RG73, RG74, RG75 : fichiers ecrits par la decouverte, jamais dans le depot pendant les tests
    monkeypatch.setattr(config, "DISCOVERY_NGRAM_DIR", str(tmp_path / "ngrammes"))
    monkeypatch.setattr(config, "DISCOVERED_TRENDS_PATH", str(tmp_path / "suivi" / "tendances_decouvertes.json"))
    # RG85 : suivi par score de buzz coupe par defaut, les tests RG85 le reactivent (seuil 30)
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 1000.0)
    # RG79 a RG82 : journaux, photo des regles et rapports dans le dossier du test
    for name, file in (("REVIEW_JOURNAL_PATH", "journal_relecture.jsonl"), ("RULES_JOURNAL_PATH", "journal_regles.jsonl"),
                       ("RULES_SNAPSHOT_PATH", "regles_appliquees.json"), ("REPORTS_DIR", "rapports")):
        monkeypatch.setattr(config, name, str(tmp_path / "suivi" / file))
    stoplist = tmp_path / "radar_stoplist.txt"
    stoplist.write_text(Path(config.RADAR_STOPLIST_PATH).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(config, "RADAR_STOPLIST_PATH", str(stoplist))
    brands = tmp_path / "marques_exclues.txt"
    brands.write_text(Path(config.BRANDS_EXCLUDED_PATH).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(config, "BRANDS_EXCLUDED_PATH", str(brands))
    monkeypatch.setitem(config.PINTEREST, "access_token", "")
    monkeypatch.setitem(config.PINTEREST, "pause_seconds", 0)
    monkeypatch.setattr(config, "SCRAPING_ENABLED_SOURCES", [])
    monkeypatch.setattr(config, "FORECAST_BOOTSTRAP_N", 20)
    monkeypatch.setattr(config, "FORECAST_BACKTEST_MAX_ORIGINS", 2)
    monkeypatch.setattr(config, "FORECAST_MARKET_SCOPES", ["ZZ"])
    # Algorithme genetique reduit pour la duree des tests (les tests RG46 verifient le comportement, pas la taille)
    monkeypatch.setitem(config.GENETIC, "population", 24)
    monkeypatch.setitem(config.GENETIC, "generations", 8)
    monkeypatch.setattr(config, "OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(config, "NEWSLETTER_DRY_RUN", True)
    monkeypatch.setattr(config, "NEWSLETTER_DEMO_CLIENTS", False)
    monkeypatch.setattr(config, "SMTP_HOST", "")
    # Requetes montantes Google Trends (radar RG44) : jamais de reseau en test
    monkeypatch.setattr(collect.PytrendsBackend, "rising_queries", lambda self, anchor, geo, cat, timeframe=None: [])


@pytest.fixture
def engine():
    return init_db(make_engine("sqlite://"))


@pytest.fixture
def session_factory(engine):
    return make_session_factory(engine)


@pytest.fixture
def session(session_factory):
    with session_factory() as s:
        seed(s)
        yield s


# ===========================================================================
# Section : fausses reponses des sources (ex fixtures.py)
# ===========================================================================

TODAY = date(2026, 11, 12)
V1_SOURCES = ["google_trends", "wikipedia_pageviews", "open_food_facts", "open_beauty_facts", "fragrance_seed"]
NEW_SOURCES = ["gdelt", "openalex", "rss_trade_press", "csv_import"]


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = text if text is not None else ""
        self._is_text = text is not None

    def json(self):
        if self._is_text:
            raise ValueError("pas du JSON")
        return self._payload


def _ts(d):
    return datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc).timestamp() + 3600


# Profils de test : (base, pente par semaine, semaine du pic ou None)
PROFILES = {
    "yuzu": (30.0, 0.35, None),
    "matcha": (70.0, 0.05, None),
    "hojicha": (8.0, 0.4, None),
    "dubai chocolate": (5.0, 0.0, 60),
    "centella asiatica": (40.0, 0.1, None),
    "cica cream": (20.0, 0.1, None),
    "snail mucin": (50.0, -0.1, None),
    "rice toner": (15.0, 0.2, None),
    "rice skincare": (10.0, 0.2, None),
    "yuzu perfume": (5.0, 0.05, None),
}


def term_value(term, i):
    base, slope, peak = PROFILES.get(term, (10.0, 0.0, None))
    value = base + slope * i + (i % 3)
    if peak is not None and i == peak:
        value = 100.0
    return max(value, 0.0)


def fake_google_fetch(self, keywords, geo, timeframe, cat):
    """Remplace GoogleTrendsCollector._fetch : semaines datees au dimanche comme pytrends."""
    start = date.fromisoformat(timeframe.split(" ")[0])
    first_sunday = start + timedelta(days=(6 - start.weekday()) % 7)
    rows = []
    i = 0
    d = first_sunday
    while d <= TODAY:
        values = {k: (50.0 if k in ("coffee", "moisturizer", "perfume") else term_value(k, i)) for k in keywords}
        rows.append({"date": d.isoformat(), "values": values, "is_partial": d + timedelta(days=6) > TODAY})
        d += timedelta(days=7)
        i += 1
    return rows


def _wiki(url):
    parts = url.split("/")
    article = parts[-4]
    start = datetime.strptime(parts[-2][:8], "%Y%m%d").date()
    end = datetime.strptime(parts[-1][:8], "%Y%m%d").date()
    items = []
    d = start
    i = 0
    while d <= end:
        items.append({"article": article, "timestamp": d.strftime("%Y%m%d") + "00", "views": 100 + (i // 7) % 20})
        d += timedelta(days=1)
        i += 1
    return FakeResponse(200, {"items": items})


def _facts(params, beauty=False):
    term = params["search_terms"]
    products = []
    for k in range(20):
        d = TODAY - timedelta(days=10 * k + 3)
        countries = ["en:france", "en:germany", "en:united-states"] if k % 4 == 0 else ["en:france"]
        products.append({"code": term[:3] + str(k), "product_name": "Produit test " + term, "brands": "Marque test",
                         "countries_tags": countries, "categories_tags": ["en:beverages" if not beauty else "en:face-care"],
                         "labels_tags": ["en:organic"], "created_t": _ts(d)})
    old = TODAY - timedelta(weeks=300)
    products.append({"code": "old1", "product_name": "ancien", "countries_tags": ["en:france"],
                     "categories_tags": [], "labels_tags": [], "created_t": _ts(old)})
    return FakeResponse(200, {"count": len(products), "products": products})


def _gdelt(params, tone_missing=False):
    """Timeline journaliere : volume regulier, ton entre 1 et 3."""
    start = datetime.strptime(params["startdatetime"][:8], "%Y%m%d").date()
    end = datetime.strptime(params["enddatetime"][:8], "%Y%m%d").date()
    tone = params["mode"] == "TimelineTone"
    if tone and tone_missing:
        return FakeResponse(200, text="Invalid mode specified.")
    data = []
    d, i = start, 0
    while d <= end:
        value = (1.0 + (i % 3)) if tone else 3 + (i % 5)
        data.append({"date": d.strftime("%Y%m%d") + "T000000Z", "value": value})
        d += timedelta(days=1)
        i += 1
    series = "Average Tone" if tone else "Article Count"
    return FakeResponse(200, {"query_details": {}, "timeline": [{"series": series, "data": data}]})


def _openalex(params):
    month = params["filter"].split("from_publication_date:")[1][:7]
    return FakeResponse(200, {"meta": {"count": 2 + int(month[-2:]) % 4}})


def rss_xml(term="yuzu", weeks=4):
    """Flux RSS de test : deux articles par jour sur plusieurs semaines, un sur deux cite le terme."""
    items = []
    for k in range(weeks * 7 * 2):
        d = TODAY - timedelta(hours=12 * k)
        title = ("New " + term + " launch") if k % 2 == 0 else "Packaging update"
        items.append("<item><title>" + title + "</title><link>https://exemple.org/a" + str(k) + "</link>"
                     "<pubDate>" + d.strftime("%a, %d %b %Y") + " 08:00:00 +0000</pubDate>"
                     "<description>Texte complet a ne pas stocker</description></item>")
    return "<rss><channel><title>test</title>" + "".join(items) + "</channel></rss>"


def make_transport(fail=None):
    """
    Retourne un faux _transport. fail : dict source -> mode de panne
    ("429" : toujours trop de requetes, "timeout", "403", "500").
    """
    fail = fail or {}
    calls = []

    def transport(url, params, headers, timeout):
        calls.append(url)
        if "openfoodfacts" in url:
            source = "open_food_facts"
        elif "openbeautyfacts" in url:
            source = "open_beauty_facts"
        elif "wikimedia" in url:
            source = "wikipedia_pageviews"
        elif "gdeltproject" in url:
            source = "gdelt"
        elif "openalex" in url:
            source = "openalex"
        elif "exemple-rss.test" in url:
            source = "rss_trade_press"
        elif "googleapis.com/youtube" in url:
            source = "youtube"
        elif "pinterest.com" in url:
            source = "pinterest_trends"
        elif "ads.tiktok.com" in url:
            source = "tiktok_creative_center"
        else:
            raise AssertionError("URL inattendue : " + url)
        mode = fail.get(source)
        if url.endswith("/robots.txt"):
            # RG52 : robots.txt lu avant toute page en scraping
            if mode == "robots_absent":
                return FakeResponse(404)
            rule = "Disallow: /" if mode == "robots_deny" else "Allow: /"
            return FakeResponse(200, text="User-agent: *\n" + rule + "\n")
        if mode == "captcha":
            return FakeResponse(200, text="<html><body>Please complete the captcha</body></html>")
        if mode == "429":
            return FakeResponse(429, headers={"Retry-After": "0"})
        if mode == "timeout":
            raise requests.Timeout("timeout simule")
        if mode == "403":
            return FakeResponse(403)
        if mode == "500":
            return FakeResponse(500)
        if mode == "non_json":
            return FakeResponse(200, text="The specified phrase is too short.")
        if source == "youtube":
            return FakeResponse(200, {"pageInfo": {"totalResults": 100 + len(calls)}, "items": []})
        if source == "pinterest_trends":
            series = {(TODAY - timedelta(weeks=k)).isoformat(): 40 + k for k in range(4)}
            return FakeResponse(200, {"trends": [{"keyword": "yuzu", "pct_growth_wow": 5, "pct_growth_mom": 40,
                                                  "pct_growth_yoy": 120,
                                                  "time_series": series if mode == "time_series" else None},
                                                 {"keyword": "ube latte", "pct_growth_mom": 80}]})
        if source == "tiktok_creative_center":
            return FakeResponse(200, {"data": {"list": [
                {"hashtag_name": "yuzu", "rank": 3, "rank_diff_type": 4, "creator_name": "pseudo_a_ignorer"},
                {"hashtag_name": "matcha", "rank": 10, "rank_diff_type": 1}]}})
        if source == "gdelt":
            return _gdelt(params, tone_missing=(mode == "tone_missing"))
        if source == "openalex":
            return _openalex(params)
        if source == "rss_trade_press":
            return FakeResponse(200, text=rss_xml())
        if source == "wikipedia_pageviews":
            return _wiki(url)
        return _facts(params, beauty=(source == "open_beauty_facts"))

    transport.calls = calls
    return transport
