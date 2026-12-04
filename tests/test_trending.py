"""
Decouverte de ce qui monte (RG57 a RG65). Sans reseau ni Ollama : reponses enregistrees
et faux embeddings deterministes.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

import analytics
import collect
import config
import conftest
import models
import pipeline
import trending
from api import create_app
from models import EtsScore, RunStatus, Trend, TrendCandidate, TrendMention, TrendScore, upgrade_db
from test_api import URL, _integration, pg  # noqa: F401  (pg : fixture PostgreSQL)

TODAY = conftest.TODAY
H = {"X-API-Key": "test-key"}

# --- faux embeddings : un axe par secteur, un axe pour les themes exclus, un axe par terme inconnu -------

_AXES = {"food_beverage": 0, "fragrance": 1, "beauty": 2, "exclu": 3}


def _vector(index, weight=1.0, own=None):
    v = [0.0] * 24
    v[index] = weight
    if own is not None:
        v[own[0]] = own[1]
    norm = sum(x * x for x in v) ** 0.5
    return [x / norm for x in v]


def fake_embed(table):
    """table : {texte: vecteur}. Les prototypes pointent sur l'axe de leur theme."""
    unknown = {}

    def embed(texts):
        out = []
        for t in texts:
            key = t.removeprefix("classification: ")
            proto = next((s for s, ps in config.DISCOVERY_SECTOR_PROTOTYPES.items() if key in ps), None)
            if proto:
                out.append(_vector(_AXES[proto]))
            elif key in config.DISCOVERY_EXCLUDED_PROTOTYPES:
                out.append(_vector(_AXES["exclu"]))
            elif key in table:
                out.append(table[key])
            else:
                out.append(_vector(4 + unknown.setdefault(key, len(unknown))))
        return out

    return embed


def item(term, source, rank=1, ratio=None, value=None, sector=None, ref=None, market="ZZ", context="", day=TODAY):
    return trending._item(term, source, market, day, rank=rank, value=value, ratio=ratio,
                          ref=ref or term, sector_hint=sector, context=context)


def results(*items, unavailable=()):
    by_source = {}
    for i in items:
        by_source.setdefault(i["source"], []).append(i)
    return ([trending._result(s, found) for s, found in by_source.items()]
            + [trending._result(s, reason="HTTP 429") for s in unavailable])


@pytest.fixture
def discovery(monkeypatch):
    """Decouverte activee. found["r"] = resultats que les sources retourneraient."""
    found = {"r": []}
    monkeypatch.setattr(config, "DISCOVERY_ENABLED", True)
    monkeypatch.setattr(trending, "collect_all", lambda today: found["r"])
    monkeypatch.setattr(collect, "_transport", conftest.make_transport())
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    monkeypatch.setattr(collect.GoogleTrendsCollector, "_fetch", conftest.fake_google_fetch)
    return found


def discover(session, day=TODAY):
    params = pipeline.run_params_for_kind("discover")
    run = pipeline.run_now(session, requested_by="test", as_of_date=day.isoformat(), **params)
    assert run.status == RunStatus.SUCCESS, run.error
    return run


def candidate(session, term):
    return session.scalar(select(TrendCandidate).where(TrendCandidate.ngram == term))


def strong(term, sector):
    """Trois familles distinctes, rang 1, forte vitesse : au dessus du seuil de promotion.
    RG71 : la recherche en hausse cree le candidat, Open Facts et Wikipedia le confirment."""
    return [item(term, "google_rising", ratio=None, sector=sector), item(term, "facts_food", ratio=6.0, sector=sector),
            item(term, "wikipedia_top", ratio=6.0, sector=sector, ref="en.wikipedia/" + term.title())]


# --- RG57 sources : reponses enregistrees ------------------------------------------------------------

def products(n, tags, prefix):
    return [{"code": prefix + str(i), "ingredients_tags": tags(i), "brands_tags": ["marque%d" % (i % 7)]} for i in range(n)]


def test_rg57_ingredients_en_hausse_gardes_stables_ecartes():
    recent = products(100, lambda i: ["en:water"] + (["en:kalamansi"] if i < 20 else []) + (["en:rare"] if i < 4 else []), "r")
    base = products(100, lambda i: ["en:water"] + (["en:kalamansi"] if i < 2 else []), "b")
    out = trending.ingredient_rises(recent, base, TODAY, "facts_food", "food_beverage")
    assert [i["term"] for i in out["items"]] == ["kalamansi"]          # water stable, rare sous le minimum de produits
    assert out["items"][0]["ratio"] == pytest.approx(10.0) and out["items"][0]["value"] == 20
    assert out["items"][0]["sector_hint"] == "food_beverage"


def test_rg57_recherche_filtree_sur_les_ingredients_renseignes(monkeypatch):
    calls = []

    def get(url, params=None, **kw):
        calls.append((url, params["states_tags"], params["sort_by"], params["page"]))
        tags = ["en:kalamansi"] if params["page"] < config.DISCOVERY_FACTS_BASE_PAGE else ["en:water"]
        assert "brands_tags" in params["fields"]                       # RG67
        return {"products": [{"code": str(i), "ingredients_tags": tags, "brands_tags": ["m%d" % (i % 4)]}
                             for i in range(20)]}, 1

    monkeypatch.setattr(collect, "http_get_json", get)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.open_beauty_facts(TODAY)
    assert [i["term"] for i in out["items"]] == ["kalamansi"]
    assert {c[:3] for c in calls} == {(config.DISCOVERY_FACTS_SEARCH_URLS["facts_beauty"], "en:ingredients-completed", "created_t")}
    assert max(c[3] for c in calls) <= 10


def test_rg57_echantillon_insuffisant_indisponible_jamais_zero():
    out = trending.ingredient_rises(products(3, lambda i: ["en:kalamansi"], "r"), [], TODAY, "facts_beauty", "beauty")
    assert out["state"] == "indisponible" and out["items"] == [] and "insuffisant" in out["reason"]


RSS_GOOGLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>kalamansi latte</title><ht:approx_traffic>2,000+</ht:approx_traffic></item>
<item><title>match de football</title></item></channel></rss>"""


def test_rg57_flux_google_du_jour(monkeypatch):
    monkeypatch.setattr(config, "MARKETS", ["FR"])
    monkeypatch.setattr(collect, "http_get_text", lambda url, params=None, **kw: (RSS_GOOGLE, 1))
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.google_daily(TODAY)
    assert [(i["term"], i["rank"], i["value"], i["market"]) for i in out["items"]] == [
        ("kalamansi latte", 1, 2000, "FR"), ("match de football", 2, None, "FR")]


def test_rg57_wikipedia_hausse_contre_30_jours(monkeypatch):
    day = TODAY - timedelta(days=1)

    def get(url, params=None, **kw):
        if "/top/" in url:
            if "en.wikipedia" not in url:
                return {"items": [{"articles": []}]}, 1
            return {"items": [{"articles": [{"article": "Ube_cream", "views": 900, "rank": 3},
                                            {"article": "Coffee", "views": 100, "rank": 4},
                                            {"article": "Special:Search", "views": 999, "rank": 1}]}]}, 1
        if "page/summary" in url:
            return {"description": "purple yam dessert"}, 1
        today_views = 900 if "Ube_cream" in url else 110
        rows = [{"timestamp": (day - timedelta(days=k)).strftime("%Y%m%d") + "00", "views": 100} for k in range(1, 31)]
        return {"items": rows + [{"timestamp": day.strftime("%Y%m%d") + "00", "views": today_views}]}, 1

    monkeypatch.setattr(config, "DISCOVERY_DOMAIN_FILTER", False)
    monkeypatch.setattr(collect, "http_get_json", get)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.wikipedia(TODAY)
    assert [i["term"] for i in out["items"]] == ["Ube cream"]     # Coffee stable, page technique ignoree
    assert out["items"][0]["ratio"] == pytest.approx(9.0) and out["items"][0]["context"] == "purple yam dessert"


def test_rg57_google_429_delai_croissant_puis_source_arretee(monkeypatch):
    waits, calls = [], []

    def refuse(self, anchor, geo, cat, timeframe=None):
        calls.append(anchor)
        raise RuntimeError("429")

    monkeypatch.setattr(collect.PytrendsBackend, "rising_queries", refuse)
    monkeypatch.setattr(collect, "_sleep", waits.append)
    monkeypatch.setattr(config, "DISCOVERY_GOOGLE_RETRIES", 2)
    out = trending.google_rising(TODAY)
    assert out["state"] == "indisponible" and out["items"] == []
    # RG71 : arret au premier 429, sans nouvel essai ni delai croissant (avant : 3 essais, delais 30 puis 60)
    assert len(calls) == 1
    assert not [w for w in waits if w >= config.DISCOVERY_GOOGLE_BACKOFF_SECONDS]


def test_rg57_source_en_panne_ou_sans_cle_indisponible_sans_arreter(monkeypatch):
    def crash(today):
        raise requests.ConnectionError("coupure")

    monkeypatch.setattr(trending, "SOURCES", {"google_daily": ("google_trends", crash),
                                              "pinterest": ("pinterest_trends", trending.pinterest)})
    monkeypatch.setattr(config, "ENABLED_SOURCES", ["google_trends", "pinterest_trends"])
    monkeypatch.setattr(config, "DISCOVERY_CACHE_DIR", "/nonexistent")
    out = trending.collect_all(TODAY)
    assert [(r["source"], r["state"], r["items"]) for r in out] == [
        ("google_daily", "indisponible", []), ("pinterest", "indisponible", [])]
    assert "PINTEREST_ACCESS_TOKEN" in out[1]["reason"]


def test_rg57_cache_journalier(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(config, "DISCOVERY_CACHE_DIR", str(tmp_path))

    def build(today):
        calls.append(today)
        return trending._result("google_daily", [item("kalamansi", "google_daily")])

    assert trending._cached("google_daily", TODAY, build) == trending._cached("google_daily", TODAY, build)
    assert len(calls) == 1


# --- RG58 regroupement, domaine, exclusions ----------------------------------------------------------

def test_rg58_variantes_regroupees_par_embeddings(monkeypatch):
    table = {"yuzu": _vector(10, 1.0), "yuzu citru": _vector(10, 1.0, own=(11, 0.4)), "oud": _vector(12)}
    monkeypatch.setattr(trending, "embed", fake_embed(table))
    heads, method = trending.group(["yuzu", "yuzu citru", "oud"])
    assert method == "embeddings" and heads == {"yuzu": "yuzu", "yuzu citru": "yuzu", "oud": "oud"}


def test_rg58_repli_textuel_sans_ollama(monkeypatch, caplog):
    def down(*a, **kw):
        raise requests.ConnectionError("Ollama absent")

    monkeypatch.setattr(config, "DISCOVERY_EMBEDDINGS", True)
    monkeypatch.setattr(trending.requests, "post", down)
    with caplog.at_level(logging.WARNING, logger="trendpulse.trending"):
        heads, method = trending.group(["niacinamide", "niacinamid", "vetiver"])
    assert method == "textuel" and heads["niacinamid"] == "niacinamide" and heads["vetiver"] == "vetiver"
    assert "repli textuel" in caplog.text


def test_rg58_filtre_de_domaine_et_exclusions(monkeypatch):
    found = results(item("Vanilla Perfume", "pinterest"), item("Jean Dupont", "pinterest", rank=2),
                    item("football match", "pinterest", rank=3), item("sephora near me", "pinterest", rank=4),
                    item("toxin alert", "pinterest", rank=5), item("ambroxan", "pinterest", rank=6))
    table = {"ambroxan": _vector(1, 1.0, own=(20, 0.5)), "Jean Dupont": _vector(3, 1.0, own=(21, 0.3))}
    monkeypatch.setattr(trending, "embed", fake_embed(table))
    clusters, journal = trending.build_candidates(found, [], analytics.load_stoplist())
    assert {c["term"]: c["sector"] for c in clusters} == {"vanilla perfume": "fragrance", "ambroxan": "fragrance"}
    assert journal["termes_exclus"] == 3 and journal["termes_sans_secteur"] == 1

    monkeypatch.setattr(config, "DISCOVERY_DOMAIN_FILTER", False)
    clusters, _journal = trending.build_candidates(found, [], analytics.load_stoplist())
    assert {c["term"]: c["sector"] for c in clusters}["jean dupont"] == config.RADAR_UNCLASSIFIED


def test_rg58_faux_positifs_releves_sur_donnees_reelles(monkeypatch):
    near_fragrance = _vector(1, 1.0, own=(20, 0.3))
    found = results(
        item("Ester Exposito", "pinterest", context="actrice et mannequin espagnole"),
        item("Ramdane Touhami", "pinterest", context="French entrepreneur (born 1974)"),
        item("aire-sur-la-lys", "google_daily"),
        item("L'Amant double perfume", "pinterest", context="film franco-belge de 2017"),
        item("Ambrette", "pinterest", context="species of plant used in perfumery"))
    table = {t: near_fragrance for t in ("Ester Exposito actrice et mannequin espagnole", "Aire-sur-la-lys",
                                         "aire-sur-la-lys", "Ambrette species of plant used in perfumery")}
    monkeypatch.setattr(trending, "embed", fake_embed(table))
    clusters, journal = trending.build_candidates(found, [], set())
    assert [c["term"] for c in clusters] == ["ambrette"] and journal["termes_sans_secteur"] == 3
    assert journal["confirmations_sans_candidat"] == 1


def test_rg58_termes_deja_surveilles_ignores():
    clusters, _journal = trending.build_candidates(results(item("yuzu", "pinterest", sector="food_beverage")), ["Yuzu"], set())
    assert clusters == []


# --- RG59 score de buzz ------------------------------------------------------------------------------

def test_rg59_bornes_null_et_nombre_de_sources():
    assert trending.buzz_score(0, 1, 10.0, True) is None
    assert trending.buzz_score(2) is None                         # ni rang ni vitesse : jamais zero par defaut
    assert trending.buzz_score(2, new=True) is None
    assert trending.buzz_score(3, 1, 50.0, True) == 100.0
    assert 0.0 <= trending.buzz_score(1, 500, 0.1, False) <= 100.0
    one, two, three = (trending.buzz_score(n, 5, 3.0, True) for n in (1, 2, 3))
    assert one < two < three and trending.buzz_score(7, 5, 3.0, True) == three


def test_rg59_source_indisponible_aucune_mention(session, discovery):
    discovery["r"] = results(item("kalamansi", "pinterest", rank=40, sector="food_beverage"), unavailable=["facts_food"])
    run = discover(session)
    assert session.scalar(select(func.count()).select_from(TrendMention)) == 1
    assert session.scalar(select(TrendMention.source)) == "pinterest"
    assert run.source_status["_trending"]["indisponibles"] == {"facts_food": "HTTP 429"}
    cand = candidate(session, "kalamansi")
    assert cand.n_sources == 1 and cand.buzz_score is not None and cand.status == "candidat"


# --- RG60 enregistrement, promotion, idempotence ------------------------------------------------------

def test_rg60_seuil_limite_par_run_et_idempotence(session, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_MAX_NEW_PER_RUN", 2)
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), *strong("tonka", "fragrance"),
                             *strong("bakuchiol", "beauty"), item("sudachi", "pinterest", rank=45, sector="food_beverage"))
    run = discover(session)
    first = run.source_status["_trending"]["promus"]
    assert len(first) == 2 and run.source_status["_trending"]["candidats"] == 4
    assert candidate(session, "sudachi").status == "candidat"
    assert candidate(session, "sudachi").buzz_score <= config.DISCOVERY_PROMOTE_MIN
    for tid in first:
        trend = session.get(Trend, tid)
        assert trend.origine == "decouverte" and trend.detectee_le == TODAY and trend.to_confirm is True
    mentions = session.scalar(select(func.count()).select_from(TrendMention))

    second = discover(session).source_status["_trending"]["promus"]
    assert len(second) == 1 and not set(second) & set(first)      # le troisieme attendait la limite par run
    assert session.scalar(select(func.count()).select_from(TrendMention)) == mentions
    assert discover(session).source_status["_trending"]["promus"] == []
    assert session.scalar(select(func.count()).select_from(Trend).where(Trend.origine == "decouverte")) == 3
    assert session.scalar(select(func.count()).select_from(TrendCandidate)) == 4


def test_rg62_les_promus_sont_scores_sans_attendre_le_dimanche(session, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    run = discover(session)
    promoted = run.source_status["_trending"]["promus"]
    assert len(promoted) == 1
    for model in (TrendScore, EtsScore):
        assert set(session.scalars(select(model.trend_id).where(model.run_id == run.id))) == set(promoted)
    steps = run.source_status["_steps"]
    assert steps["collect"] == "skipped" and isinstance(steps["score_durability"], float)
    assert run.source_status["_trending"]["erreurs_historique"] == []
    history = session.get(models.Run, run.source_status["_trending"]["calcul_historique"])
    assert history.status == RunStatus.QUEUED and history.params["trend_ids"] == promoted


def test_rg60_candidat_jamais_confirme_rejete_sans_suppression(session, discovery):
    discovery["r"] = results(item("sudachi", "pinterest", rank=45, sector="food_beverage"))
    discover(session)
    discovery["r"] = []
    run = discover(session, TODAY + timedelta(weeks=config.DISCOVERY_EXPIRE_WEEKS, days=1))
    assert candidate(session, "sudachi").status == "rejete"
    assert run.source_status["_trending"]["rejetes_expires"] == 1
    assert session.scalar(select(func.count()).select_from(TrendMention)) == 1


def test_rg60_migration_idempotente_et_liste_existante_en_surveillance(session, engine):
    session.execute(text("UPDATE trends SET origine = NULL"))
    session.commit()
    upgrade_db(engine)
    upgrade_db(engine)
    session.expire_all()
    assert set(session.scalars(select(Trend.origine))) == {"surveillance"}


# --- RG64 liste fixe coupee ---------------------------------------------------------------------------

def test_rg64_liste_fixe_coupee_base_neuve_puis_decouverte(session_factory, discovery, monkeypatch):
    import api
    from run import seed

    monkeypatch.setattr(config, "WATCHLIST_ENABLED", False)
    monkeypatch.setattr(config, "DONNEES_SIMULEES", False)
    monkeypatch.setattr(api, "_aujourdhui", lambda: TODAY)
    with session_factory() as session:
        seed(session)
        # RG70 : seule la liste de validation est chargee, jamais suivie
        assert session.scalar(select(func.count()).select_from(Trend).where(Trend.origine != "validation")) == 0
        run = pipeline.run_now(session, requested_by="test", as_of_date=TODAY.isoformat())
        assert run.status == RunStatus.SUCCESS, run.error                       # run complet sans aucune tendance
        discovery["r"] = results(*strong("yuzu", "food_beverage"))
        assert len(discover(session).source_status["_trending"]["promus"]) == 1  # un terme de l'ancienne liste est trouvable
    with TestClient(create_app(session_factory)) as client:
        assert client.get("/api/dashboard", headers=H).json()["kpis"]["trends_tracked"] == 1


def test_rg64_base_existante_rien_supprime(session, session_factory, monkeypatch):
    monkeypatch.setattr(config, "WATCHLIST_ENABLED", False)
    before = session.scalar(select(func.count()).select_from(Trend))
    with TestClient(create_app(session_factory)) as client:
        assert client.get("/api/trends", headers=H).json() == []
        assert client.get("/api/dashboard", headers=H).json()["kpis"]["trends_tracked"] == 0
    assert pipeline._selected_trends(session, models.Run(params={}, source_status={})) == []
    assert session.scalar(select(func.count()).select_from(Trend)) == before > 0


# --- RG65 sources creatrices et confirmations ---------------------------------------------------------

def test_rg65_une_confirmation_seule_ne_cree_aucun_candidat(session, discovery):
    discovery["r"] = results(item("kalamansi", "google_daily", sector="food_beverage"),
                             item("tonka", "wikipedia_top", ratio=9.0, sector="fragrance"))
    run = discover(session)
    assert session.scalar(select(func.count()).select_from(TrendCandidate)) == 0
    assert run.source_status["_trending"]["confirmations_sans_candidat"] == 2


@pytest.mark.parametrize("sources", [("facts_food",), ("google_rising",), ("facts_food", "facts_beauty"),
                                     ("google_rising", "google_daily"), ("youtube",)])
def test_rg65_pas_de_promotion_sans_seconde_famille(session, discovery, monkeypatch, sources):
    monkeypatch.setattr(config, "DISCOVERY_PROMOTE_MIN", 0)          # seule la regle RG65 bloque
    discovery["r"] = results(*[item("kalamansi", s, ratio=9.0, sector="food_beverage") for s in sources])
    run = discover(session)
    # RG71 : Open Facts seul ne cree plus de candidat (enrichissement seulement)
    cand = candidate(session, "kalamansi")
    assert run.source_status["_trending"]["promus"] == [] and (cand is None or cand.status == "candidat")


# RG71 : facts_food n'est plus une source creatrice, remplace par youtube
@pytest.mark.parametrize("creator", ["youtube", "google_rising"])
def test_rg65_confirmation_au_run_suivant_puis_promotion(session, discovery, creator):
    discovery["r"] = results(item("kalamansi", creator, ratio=9.0, sector="food_beverage"))
    assert discover(session).source_status["_trending"]["promus"] == []
    # Le lendemain seule la page Wikipedia monte, sans secteur propre : elle complete le candidat connu
    tomorrow = TODAY + timedelta(days=1)
    discovery["r"] = results(item("kalamansi", "wikipedia_top", ratio=9.0, ref="en.wikipedia/Ube", day=tomorrow))
    run = discover(session, tomorrow)
    assert len(run.source_status["_trending"]["promus"]) == 1
    cand = candidate(session, "kalamansi")
    assert cand.n_sources == 2 and cand.sector == "food_beverage" and set(cand.sources) == {creator, "wikipedia_top"}


def test_rg65_requetes_google_espacees(monkeypatch):
    waits = []
    monkeypatch.setattr(collect.PytrendsBackend, "rising_queries", lambda self, *a, **kw: [])
    monkeypatch.setattr(collect, "_sleep", waits.append)
    monkeypatch.setattr(config, "DISCOVERY_GOOGLE_PAUSE_SECONDS", 60.0)
    trending.google_rising(TODAY)
    seeds = sum(len(v[:config.DISCOVERY_SEEDS_PER_SECTOR]) for v in config.DISCOVERY_SEEDS.values())
    assert waits == [60.0] * seeds


# --- RG66 ingredients de base, RG67 marques ------------------------------------------------------------

def test_rg66_ingredients_de_base_ecartes_sur_le_terme_entier():
    rules = analytics.load_excluded_ingredients()
    for term in ("EAU", "Deionized Water", "zinc", "May Contain", "e160b", "E 296", "e503ii", "e450vii", "ci 15850", "Iron Oxides"):
        assert analytics.is_excluded_ingredient(analytics.normalize_term(term), rules), term
    for term in ("black sesame", "bakuchiol", "coconut water", "kalamansi", "bisabolol"):
        assert not analytics.is_excluded_ingredient(analytics.normalize_term(term), rules), term
    clusters, journal = trending.build_candidates(results(item("water", "pinterest", sector="food_beverage")), [], set())
    assert clusters == [] and journal["termes_exclus"] == 1


def test_rg66_liste_modifiable(monkeypatch, tmp_path):
    path = tmp_path / "exclus.json"
    path.write_text(json.dumps({"termes": {"a": ["kalamansi"]}}), encoding="utf-8")
    monkeypatch.setattr(config, "DISCOVERY_EXCLUDED_INGREDIENTS_PATH", str(path))
    rules = analytics.load_excluded_ingredients()
    assert analytics.is_excluded_ingredient("kalamansi", rules) and not analytics.is_excluded_ingredient("water", rules)


@pytest.mark.parametrize("brands,kept", [(1, False), (2, False), (3, True)])
def test_rg67_hausse_portee_par_trop_peu_de_marques_ecartee(brands, kept):
    recent = [{"code": "r%d" % i, "ingredients_tags": ["en:kalamansi"] if i < 20 else ["en:oat"],
               "brands_tags": ["marque%d" % (i % brands)]} for i in range(50)]
    recent.append({"code": "sans", "ingredients_tags": ["en:kalamansi"]})          # sans marque : ne compte pas
    base = [{"code": "b%d" % i, "ingredients_tags": ["en:oat"]} for i in range(50)]
    found = trending.ingredient_rises(recent, base, TODAY, "facts_food", "food_beverage")["items"]
    assert [(i["term"], i["brands"]) for i in found] == ([("kalamansi", 3)] if kept else [])


# --- RG68 historique separe, RG69 calcul interrompu ----------------------------------------------------

def test_rg68_calcul_historique_charge_et_score(session, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    first = discover(session)
    queued = session.get(models.Run, first.source_status["_trending"]["calcul_historique"])
    queued.status, queued.started_at = RunStatus.RUNNING, models.utcnow()
    session.commit()
    done = pipeline.execute_run(session, queued)
    assert done.status == RunStatus.SUCCESS, done.error
    assert done.source_status["_history"]["erreurs"] == [] and "_trending" not in done.source_status


def test_rg69_arret_pendant_un_calcul_marque_en_echec(session, discovery, monkeypatch):
    monkeypatch.setattr(trending, "collect_all", lambda today: pipeline.stop_current_run())
    run = pipeline.run_now(session, requested_by="test", as_of_date=TODAY.isoformat(),
                           **pipeline.run_params_for_kind("discover"))
    assert run.status == RunStatus.FAILED and "worker arrete" in run.error
    pipeline.stop_current_run()                                             # hors calcul : sans effet


def test_rg69_calcul_orphelin_libere_sans_redemarrage(session, session_factory):
    old = pipeline.create_run(session, **pipeline.run_params_for_kind("discover"))
    old.status, old.started_at = RunStatus.RUNNING, models.utcnow() - timedelta(minutes=config.RUN_STALE_MINUTES + 1)
    session.commit()
    pipeline.work_once(session_factory)
    session.expire_all()
    assert session.get(models.Run, old.id).status == RunStatus.FAILED


# --- RG61 nature et plafond --------------------------------------------------------------------------

def test_rg61_buzz_ou_tendance():
    low, high = config.SCORE_EMERGENTE - 1, config.SCORE_EMERGENTE
    assert trending.nature(None, 5, ["peak_recent"]) is None
    assert trending.nature(low, 5, []) == "buzz" and trending.nature(low, None, ["peak_recent"]) == "buzz"
    assert trending.nature(high, 5, ["peak_recent"]) == "tendance"
    assert trending.nature(low, None, []) == "tendance"


def test_rg61_decouverte_recente_au_maximum_emergente(session, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    run = discover(session)
    trend = session.get(Trend, run.source_status["_trending"]["promus"][0])
    rows = list(session.scalars(select(TrendScore).where(TrendScore.run_id == run.id, TrendScore.trend_id == trend.id)))
    assert rows
    old = TODAY + timedelta(weeks=config.DISCOVERY_MIN_WEEKS_FOR_VALIDATED)
    rows[0].classification = "Validated Trend"
    pipeline._apply_nature(session, run, trend, old)
    assert rows[0].classification == "Validated Trend"
    pipeline._apply_nature(session, run, trend, TODAY)
    assert rows[0].classification == "Emerging Trend"
    watched = session.get(Trend, "food_yuzu")
    assert pipeline.is_capped(watched, TODAY) is False


# --- RG62 digest, RG63 API ---------------------------------------------------------------------------

def test_rg62_digest_sans_chiffre_invente(session, discovery):
    import newsletter

    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    discover(session)
    since = datetime.combine(TODAY - timedelta(days=7), datetime.min.time(), tzinfo=timezone.utc)
    found = newsletter._discoveries(session, since)
    assert [d["label"].lower() for d in found] == ["kalamansi"]
    assert not any(isinstance(v, (int, float)) for d in found for v in d.values())


def test_rg63_decouvertes_avec_cle_api(session, session_factory, discovery, monkeypatch):
    import api

    monkeypatch.setattr(config, "DONNEES_SIMULEES", False)
    monkeypatch.setattr(api, "_aujourdhui", lambda: TODAY)
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), item("sudachi", "pinterest", rank=45, sector="food_beverage"))
    discover(session)
    with TestClient(create_app(session_factory)) as client:
        assert client.get("/api/v1/decouvertes").status_code == 401
        assert client.post("/api/v1/decouvertes", headers=H).status_code == 405
        data = client.get("/api/v1/decouvertes", headers=H).json()["data"]
        assert [(d["terme"].lower(), d["statut"]) for d in data] == [("kalamansi", "suivi"), ("sudachi", "candidat")]
        assert data[0]["tendance_id"] and data[0]["nb_sources"] == 3 and data[1]["tendance_id"] is None
        assert data[1]["marques"] is None                                   # RG67 : source sans marque
        only = client.get("/api/v1/decouvertes?statut=suivi", headers=H).json()
        assert only["total"] == 1
        # La regle d'affichage existante reste : sous la classe emergente, inclure=signal_faible est necessaire
        found = client.get("/api/v1/tendances?origine=decouverte&inclure=signal_faible", headers=H).json()["data"]
        assert [t["origine_suivi"] for t in found] == ["decouverte"] and found[0]["detectee_le"] == TODAY.isoformat()
        watched = client.get("/api/v1/tendances?origine=surveillance&inclure=signal_faible&limit=200", headers=H).json()["data"]
        assert watched and all(t["origine_suivi"] == "surveillance" for t in watched)


def test_rg63_mode_maquette(session_factory, monkeypatch):
    monkeypatch.setattr(config, "DONNEES_SIMULEES", True)
    with TestClient(create_app(session_factory)) as client:
        r = client.get("/api/v1/decouvertes", headers={"Authorization": "Bearer " + config.MAQUETTE_TOKEN})
    assert r.status_code == 200 and r.json()["donnees_simulees"] is True
    data = r.json()["data"]
    assert 3 <= len(data) <= 4
    for d in data:
        models.Decouverte.model_validate(d)
    examples = json.loads((Path(config.SEED_DIR) / "maquette" / "decouvertes.json").read_text(encoding="utf-8"))
    assert {d["nature"] for d in examples} >= {"buzz", "tendance", None}


@_integration
def test_rg36_decouverte_compte_applicatif_dml_seulement(pg, monkeypatch):  # noqa: F811
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ProgrammingError
    from models import create_app_role, make_engine

    engine, _factory = pg
    monkeypatch.setattr(config, "APP_DB_USER", "tp_app_test")
    monkeypatch.setattr(config, "APP_DB_PASSWORD", "test-app-pw")
    upgrade_db(engine)
    create_app_role(engine)
    app_engine = make_engine(make_url(URL).set(username="tp_app_test", password="test-app-pw")
                             .render_as_string(hide_password=False))
    try:
        with app_engine.connect() as c:
            c.execute(text("INSERT INTO trend_candidates (ngram, sector, recent_count, baseline_count, sources, status, "
                           "grouping, created_at) VALUES ('kalamansi', 'food_beverage', 1, 0, '[]', 'candidat', 'decouverte', now())"))
            c.execute(text("SELECT count(*) FROM trend_mentions")).scalar()
            c.rollback()
        for stmt in ("DROP TABLE trend_mentions", "ALTER TABLE trends ADD COLUMN x int",
                     "ALTER TABLE trend_candidates DROP COLUMN buzz_score"):
            with app_engine.connect() as c, pytest.raises(ProgrammingError):
                c.execute(text(stmt))
    finally:
        app_engine.dispose()



# ---------------------------------------------------------------------------
# Bloc 2 : RG71 a RG76
# ---------------------------------------------------------------------------


def test_rg71_open_facts_ne_cree_aucun_candidat_et_ingredients_separes(session, discovery):
    discovery["r"] = results(item("kalamansi", "facts_food", ratio=6.0, sector="food_beverage"),
                             item("kalamansis", "facts_food", ratio=5.0, sector="food_beverage"))
    discover(session)
    assert candidate(session, "kalamansi") is None
    # deux ingredients Open Facts proches restent deux groupes (ici le pluriel est le meme terme normalise)
    heads, _m = trending.group(["sudachi", "sudach"], ingredients=["sudachi", "sudach"])
    assert heads == {"sudachi": "sudachi", "sudach": "sudach"}
    heads, _m = trending.group(["sudachi", "sudach"], ingredients=["sudachi"])
    assert heads["sudach"] == "sudachi"


def test_rg71_pipeline_b_seulement_le_jour_du_catalogue(monkeypatch):
    monkeypatch.setattr(config, "ENABLED_SOURCES", ["open_food_facts"])
    monkeypatch.setattr(trending, "_cached", lambda name, today, fn: trending._result(name, [item("x", name)]))
    monkeypatch.setattr(config, "CATALOGUE_WEEKDAY", (TODAY.weekday() + 1) % 7)
    out = {r["source"]: r for r in trending.collect_all(TODAY)}
    assert out["facts_food"]["state"] == "hors_calendrier" and not out["facts_food"]["items"]
    out = {r["source"]: r for r in trending.collect_all(TODAY, catalogue=True)}
    assert out["facts_food"]["state"] == "ok"


def test_rg71_lieux_rejetes(session, discovery):
    discovery["r"] = results(*strong("japon", "food_beverage"), *strong("kalamansi", "food_beverage"))
    discover(session)
    assert candidate(session, "japon") is None and candidate(session, "kalamansi") is not None


def test_rg71_arret_au_premier_429_sans_nouvel_essai(monkeypatch):
    calls = []

    class Backend:
        def rising_queries(self, seed, geo, cat):
            calls.append(seed)
            raise RuntimeError("The request failed: Google returned a response with code 429")
    monkeypatch.setattr(collect, "google_trends_backend", lambda: Backend())
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.google_rising(TODAY)
    assert len(calls) == 1 and "429" in out["reason"] and out["state"] == "indisponible"


def test_rg73_extraction_hausse_depuis_un_niveau_bas(monkeypatch):
    def texts(n, term):
        return [("Recette " + term + " facile", "food_beverage", "v" + str(i)) for i in range(n)] + \
               [("Best matcha latte recipe", "food_beverage", "m" + str(i)) for i in range(6)]
    # deux semaines precedentes : le matcha deja courant, le kalamansi presque absent
    for k in (8, 15):
        trending.extract_terms(texts(1, "kalamansi"), "youtube", TODAY - timedelta(days=k), "ZZ")
    items, reason = trending.extract_terms(texts(5, "kalamansi"), "youtube", TODAY, "ZZ")
    terms = {i["term"]: i for i in items}
    assert reason is None
    assert "kalamansi" in terms and terms["kalamansi"]["ratio"] >= config.DISCOVERY_NGRAM_MIN_RATIO
    assert terms["kalamansi"]["sector_hint"] == "food_beverage"
    assert not any("matcha" in t for t in terms)            # deja courant : pas une nouveaute
    assert not any(t in ("recette", "facile") for t in terms)       # mots vides


def test_rg73_sans_base_la_hausse_n_est_pas_mesurable():
    items, reason = trending.extract_terms([("kalamansi soda", None, "a")] * 4, "press", TODAY, "ZZ")
    assert items and all(i["ratio"] is None for i in items) and "insuffisante" in reason


def test_rg72_youtube_cle_absente_puis_quota(monkeypatch):
    monkeypatch.setitem(config.YOUTUBE, "api_key", "")
    assert trending.youtube(TODAY)["state"] == "indisponible"
    monkeypatch.setitem(config.YOUTUBE, "api_key", "cle-de-test")
    monkeypatch.setitem(config.YOUTUBE, "daily_units", 100)       # 90 unites autorisees : aucune recherche
    out = trending.youtube(TODAY)
    assert out["state"] == "quota" and not out["items"]


def test_rg72_youtube_titres_et_tags_sept_jours(monkeypatch):
    seen = []

    def fake_json(url, params=None, **kw):
        seen.append((url, dict(params or {})))
        if "videos" in url:
            return {"items": [{"id": "v1", "snippet": {"tags": ["kalamansi drink"]}}]}, 1
        return {"items": [{"id": {"videoId": "v1"}, "snippet": {"title": "kalamansi drink"}}]}, 1
    monkeypatch.setitem(config.YOUTUBE, "api_key", "cle-de-test")
    monkeypatch.setattr(config, "DISCOVERY_NGRAM_MIN_COUNT", 1)
    monkeypatch.setattr(collect, "http_get_json", fake_json)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.youtube(TODAY)
    searches = [p for u, p in seen if "search" in u]
    assert len(searches) == config.DISCOVERY_YOUTUBE_QUERIES_PER_DAY * len(config.DISCOVERY_YOUTUBE_MARKETS)
    assert {p["regionCode"] for p in searches} == {"FR", "US"}
    assert searches[0]["publishedAfter"].startswith((TODAY - timedelta(days=7)).isoformat())
    assert "kalamansi drink" in {i["term"] for i in out["items"]}
    # les requetes tournent d'un jour a l'autre
    assert trending._youtube_queries(TODAY) != trending._youtube_queries(TODAY + timedelta(days=1))


def test_rg72_presse_seulement_flux_actives(tmp_path, monkeypatch):
    feeds = tmp_path / "rss_feeds.json"
    feeds.write_text(json.dumps({"feeds": [{"name": "off", "url": "http://x/off", "enabled": False}]}), encoding="utf-8")
    monkeypatch.setattr(config, "RSS_FEEDS_PATH", str(feeds))
    assert trending.press(TODAY)["state"] == "indisponible"
    feeds.write_text(json.dumps({"feeds": [{"name": "on", "url": "http://x/on", "enabled": True, "sector": "food_beverage"}]}),
                     encoding="utf-8")
    day = TODAY.strftime("%a, %d %b %Y 08:00:00 +0000")
    body = "<rss><channel>" + "<item><title>Kalamansi soda launch</title><link>http://x/a</link><pubDate>" + day + \
           "</pubDate></item>" * 1 + "</channel></rss>"
    monkeypatch.setattr(collect, "http_get_text", lambda url, **kw: (body, 1))
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    monkeypatch.setattr(config, "DISCOVERY_NGRAM_MIN_COUNT", 1)
    out = trending.press(TODAY)
    assert out["state"] == "ok" and any("kalamansi" in i["term"] and i["ref"] == "http://x/a" for i in out["items"])


def test_rg71_promotion_exige_un_signal_de_contenu_et_une_autre_famille(session, discovery):
    # YouTube seul : une seule famille, jamais promu. YouTube et presse : deux familles, promu.
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"),
                             item("sudachi", "youtube", ratio=6.0, sector="food_beverage"),
                             item("sudachi", "press", ratio=6.0, sector="food_beverage"),
                             item("sudachi", "wikipedia_top", ratio=6.0, sector="food_beverage", ref="en.wikipedia/Sudachi"))
    run = discover(session)
    assert candidate(session, "kalamansi").status == "candidat"
    assert candidate(session, "sudachi").status == "suivi" and run.source_status["_trending"]["promus"]


def test_rg74_promue_ajoutee_au_fichier_sans_doublon_ni_trends_json(session, discovery):
    seed_before = Path(config.SEED_DIR, "trends.json").read_text(encoding="utf-8")
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), *strong("yuzu", "food_beverage"))
    discover(session)
    entries = pipeline.load_discovered()
    assert [e["nom"].lower() for e in entries] == ["kalamansi"]          # yuzu est deja dans les 18
    e = entries[0]
    assert e["origine"] == "decouverte" and e["statut"] == "a_valider" and e["date_decouverte"] == TODAY.isoformat()
    assert set(e["familles"]) == {"google", "open_facts", "wikipedia"} and "google_rising" in e["sources"]
    assert Path(config.SEED_DIR, "trends.json").read_text(encoding="utf-8") == seed_before
    # une variante du meme nom n'ajoute rien
    cand = candidate(session, "kalamansi")
    assert pipeline.record_discovered(session, cand, "cand_999", TODAY) is False
    # mesuree par Google et GDELT (Wikipedia a la promotion), jamais par YouTube
    trend = session.get(Trend, e["id"])
    assert "youtube" not in trend.query_terms and {"google_trends", "gdelt"} <= set(trend.query_terms)
    assert pipeline._collect_markets(collect.YouTubeCollector(), trend) == []
    # le chargement lit les deux fichiers
    ids = {t.id for t in __import__("run").load_seed_files()[0]}
    assert e["id"] in ids and "food_yuzu" in ids


def test_rg75_rejet_retire_du_fichier_et_alimente_l_exclusion(session, session_factory, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    discover(session)
    cand = candidate(session, "kalamansi")
    with TestClient(create_app(session_factory)) as client:
        r = client.patch("/api/candidates/" + str(cand.id), headers=H, json={"action": "reject"})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert pipeline.load_discovered() == []
    assert "kalamansi" in analytics.load_stoplist()
    assert session.get(Trend, pipeline.candidate_trend_id(cand.id)) is not None       # historique garde


def test_rg76_limite_par_nuit_et_retrait_sans_signal(session, discovery, monkeypatch):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), *strong("sudachi", "food_beverage"))
    discover(session)
    monkeypatch.setattr(config, "DISCOVERY_MAX_TRACKED_PER_NIGHT", 1)
    run = pipeline.create_run(session, requested_by="test", as_of_date=TODAY.isoformat())
    found = [t for t in pipeline._selected_trends(session, run) if t.origine == "decouverte"]
    assert len(found) == 1
    # sans aucun signal pendant DISCOVERY_NO_SIGNAL_WEEKS : retire du suivi, rien n'est efface
    later = TODAY + timedelta(weeks=config.DISCOVERY_NO_SIGNAL_WEEKS + 1)
    retired = pipeline.retire_silent(session, later)
    assert len(retired) == 2 and candidate(session, "kalamansi").status == "retire"
    assert {e["statut"] for e in pipeline.load_discovered()} == {"retire_sans_signal"}
    assert not [t for t in pipeline._selected_trends(session, run) if t.origine == "decouverte"]
    assert session.get(Trend, retired[0]) is not None


# --- RG77 marques exclues, RG78 GDELT, budget YouTube sur la journee ----------------------------------

def test_rg77_marques_exclues_de_l_extraction_et_des_candidats(session, discovery):
    items, _r = trending.extract_terms([("Starbucks kalamansi latte", None, "a")] * 4, "press", TODAY, "ZZ")
    assert items and not any("starbucks" in i["term"] for i in items)
    discovery["r"] = results(*strong("starbucks sudachi", "food_beverage"), *strong("kalamansi", "food_beverage"))
    discover(session)
    assert candidate(session, "starbucks sudachi") is None and candidate(session, "kalamansi") is not None


def test_rg77_rejet_marque_alimente_le_fichier_des_marques(session, session_factory, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    discover(session)
    cand = candidate(session, "kalamansi")
    with TestClient(create_app(session_factory)) as client:
        r = client.patch("/api/candidates/" + str(cand.id), headers=H, json={"action": "reject", "motif": "marque"})
    assert r.status_code == 200, r.text
    assert "kalamansi" in analytics.load_brands() and "kalamansi" not in analytics.load_stoplist()


def test_rg78_gdelt_titres_de_la_semaine(monkeypatch):
    seen = []

    def fake_json(url, params=None, **kw):
        seen.append(params)
        return {"articles": [{"title": "Kalamansi soda conquers cafes", "url": "http://g/1"}] * 3}, 1
    monkeypatch.setattr(collect, "http_get_json", fake_json)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    out = trending.gdelt(TODAY)
    assert len(seen) == len(config.DISCOVERY_GDELT_QUERIES) and all(p["timespan"] == "7d" for p in seen)
    assert out["state"] == "ok" and any("kalamansi" in i["term"] for i in out["items"])
    assert config.DISCOVERY_SOURCE_FAMILY["gdelt"] != config.DISCOVERY_SOURCE_FAMILY["press"]


def test_rg72_budget_youtube_garde_sur_la_journee(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DISCOVERY_CACHE_DIR", str(tmp_path))
    monkeypatch.setitem(config.YOUTUBE, "api_key", "cle-de-test")
    monkeypatch.setitem(config.YOUTUBE, "daily_units", 1000)        # 900 unites autorisees
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    calls = []

    def fake_json(url, params=None, **kw):
        calls.append(url)
        return {"items": []}, 1
    monkeypatch.setattr(collect, "http_get_json", fake_json)
    trending.youtube(TODAY)
    first = len(calls)
    assert first == 9                     # 9 recherches de 100 unites (900), la dixieme depasserait le plafond
    trending.youtube(TODAY)
    assert len(calls) == first            # second calcul le meme jour : plus aucune recherche
    trending.youtube(TODAY + timedelta(days=1))
    assert len(calls) > first             # nouveau jour, nouveau budget


# --- RG79 a RG82 : relecture, exports, regles, rapport ------------------------------------------------

def test_rg79_relecture_renommer_fusionner_secteur_note_et_transparence(session, session_factory, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), item("sudachi", "pinterest", rank=45, sector="food_beverage"))
    discover(session)
    main, twin = candidate(session, "kalamansi"), candidate(session, "sudachi")
    with TestClient(create_app(session_factory)) as client:
        url = "/api/candidates/"
        r = client.patch(url + str(main.id), headers=H, json={"action": "rename", "nouveau_nom": "Kalamansi (agrume)"})
        assert r.status_code == 200 and r.json()["display_term"] == "Kalamansi (agrume)"
        r = client.patch(url + str(twin.id), headers=H, json={"action": "merge", "fusion_avec": main.id})
        assert r.status_code == 200 and r.json()["status"] == "fusionne"
        assert client.patch(url + str(main.id), headers=H, json={"action": "merge", "fusion_avec": main.id}).status_code in (400, 422)
        assert client.patch(url + str(main.id), headers=H, json={"action": "note", "note": "a verifier"}).status_code == 200
        data = {c["id"]: c for c in client.get("/api/candidates", headers=H).json()}
    assert data[twin.id]["status"] == "fusionne" and "Fusionne avec kalamansi" in data[twin.id]["raison"]
    c = data[main.id]
    assert c["familles"] and c["signaux"] and c["raison"].startswith("Promu")
    assert [d["action"] for d in c["decisions"]] == ["rename", "note"]
    assert all(s["date"] and s["source"] for s in c["signaux"])
    assert pipeline.load_discovered()[0]["nom"] == "Kalamansi (agrume)"


def test_rg80_exports_csv_par_etape(session, session_factory, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"))
    discover(session)
    with TestClient(create_app(session_factory)) as client:
        for step in pipeline.EXPORT_STEPS:
            r = client.get("/api/exports/" + step + ".csv", headers=H)
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
            assert ";" in r.text.splitlines()[0]
        assert client.get("/api/exports/inconnu.csv", headers=H).status_code == 404
        assert client.get("/api/exports/candidats.csv").status_code == 401
        assert "kalamansi" in client.get("/api/exports/candidats.csv", headers=H).text


def test_rg81_fichier_de_regles_valide_applique_et_journalise(tmp_path, monkeypatch):
    rules = tmp_path / "regles.toml"
    rules.write_text('[promotion]\nfamilles_min = 3\nscore_buzz_min = 70\n[suivi]\ncatalogue_jour = 2\n', encoding="utf-8")
    monkeypatch.setattr(config, "DISCOVERY_PROMOTE_MIN_FAMILIES", 2)
    monkeypatch.setattr(config, "DISCOVERY_PROMOTE_MIN", 60.0)
    monkeypatch.setattr(config, "CATALOGUE_WEEKDAY", 0)
    monkeypatch.setenv("CATALOGUE_WEEKDAY", "4")                 # la variable d'environnement reste prioritaire
    config.journal_rules("test")                                 # photo initiale
    config.apply_rules(str(rules))
    assert config.DISCOVERY_PROMOTE_MIN_FAMILIES == 3 and config.DISCOVERY_PROMOTE_MIN == 70.0
    assert config.CATALOGUE_WEEKDAY == 0
    ok, lines = config.rules_report(str(rules))
    text_out = "\n".join(lines)
    assert ok and "(variable CATALOGUE_WEEKDAY)" in text_out and "(fichier)" in text_out
    journal = [json.loads(x) for x in Path(config.RULES_JOURNAL_PATH).read_text(encoding="utf-8").splitlines()]
    changed = {c["regle"]: (c["avant"], c["apres"]) for c in journal[-1]["changements"]}
    assert changed["promotion.familles_min"] == (2, 3) and changed["promotion.score_buzz_min"] == (60.0, 70.0)
    # fichier invalide : refuse en entier, rien n'est applique
    rules.write_text('[promotion]\nfamilles_min = "deux"\n[inconnu]\nx = 1\n', encoding="utf-8")
    config.apply_rules(str(rules))
    assert config.DISCOVERY_PROMOTE_MIN_FAMILIES == 3 and len(config.RULES_ERRORS) == 2
    ok, lines = config.rules_report(str(rules))
    assert not ok and any("cle inconnue" in x for x in lines)
    monkeypatch.setattr(config, "RULES_ERRORS", [])


def test_rg81_fichier_livre_identique_aux_valeurs_du_code():
    values, errors = config.load_rules()
    assert not errors and values
    assert values[("promotion", "familles_min")] == 2 and values[("suivi", "catalogue_jour")] == 0


def test_rg82_rapport_apres_chaque_calcul(session, discovery):
    discovery["r"] = results(*strong("kalamansi", "food_beverage"), unavailable=("youtube",))
    run = discover(session)
    text_out = (Path(config.REPORTS_DIR) / ("rapport_" + str(run.id) + ".txt")).read_text(encoding="utf-8")
    assert text_out == (Path(config.REPORTS_DIR) / "rapport_dernier_calcul.txt").read_text(encoding="utf-8")
    assert "Resultat : reussi" in text_out and "youtube" in text_out and "indisponible" in text_out
    assert "kalamansi" in text_out.lower() and "familles :" in text_out and "Anomalies" in text_out
    assert ";" not in text_out and "\u2014" not in text_out
    assert pipeline.run_report(session, 999999) == "Aucun calcul termine."


def test_rg83_jeu_de_demonstration_signale(session_factory, monkeypatch):
    with TestClient(create_app(session_factory)) as client:
        assert client.get("/api/dashboard", headers=H).json()["jeu_demo"] is False
        monkeypatch.setattr(config, "JEU_DEMO", True)
        assert client.get("/api/dashboard", headers=H).json()["jeu_demo"] is True
        assert client.get("/api/health", headers=H).json()["jeu_demo"] is True


# --- RG85 : decouvertes suivies sur leur score de buzz ---------------------------------------------

# Champs des modeles de reponse avant RG85, figes : aucun ne doit disparaitre, changer de nom ou de type
CHAMPS_FIGES = {
 "TrendOut": {
  "id": "<class 'str'>",
  "label": "<class 'str'>",
  "sector": "<enum 'Sector'>",
  "category": "<class 'str'>",
  "query_terms": "dict[str, Any]",
  "profile": "dict[str, Any]",
  "first_seen_date": "Optional[datetime.date]",
  "first_seen_market": "Optional[str]",
  "origine": "Optional[str]",
  "detectee_le": "Optional[datetime.date]",
  "nature": "Optional[str]"
 },
 "TrendScoreOut": {
  "id": "<class 'int'>",
  "run_id": "<class 'int'>",
  "trend_id": "<class 'str'>",
  "market": "Optional[str]",
  "as_of_week": "<class 'datetime.date'>",
  "durability": "Optional[float]",
  "confidence": "Optional[float]",
  "classification": "Optional[str]",
  "criteria": "dict[str, Any]",
  "missing_criteria": "list[str]",
  "observation_ids": "list[int]",
  "scoring_version": "<class 'str'>",
  "score_low": "Optional[float]",
  "score_high": "Optional[float]",
  "class_uncertain": "Optional[bool]",
  "flags": "Optional[list[str]]"
 },
 "TrendListItem": {
  "trend": "<class 'models.TrendOut'>",
  "latest_score": "Optional[models.TrendScoreOut]"
 },
 "DashboardKpis": {
  "trends_tracked": "<class 'int'>",
  "trends_validated_or_better": "<class 'int'>",
  "active_alerts": "<class 'int'>",
  "watchlist": "<class 'int'>",
  "mean_durability": "Optional[float]",
  "last_run_id": "Optional[int]",
  "last_run_status": "Optional[models.RunStatus]",
  "last_run_finished_at": "Optional[datetime.datetime]"
 },
 "DashboardOut": {
  "kpis": "<class 'models.DashboardKpis'>",
  "top_trends": "list[models.TrendListItem]",
  "alerts": "list[models.AlertOut]",
  "source_status": "dict[str, Any]",
  "jeu_demo": "<class 'bool'>"
 },
 "TrendCandidateOut": {
  "id": "<class 'int'>",
  "ngram": "<class 'str'>",
  "display_term": "Optional[str]",
  "sector": "Optional[str]",
  "group_label": "Optional[str]",
  "recent_count": "<class 'int'>",
  "baseline_count": "<class 'int'>",
  "rise_ratio": "Optional[float]",
  "sources": "list[str]",
  "status": "<class 'str'>",
  "grouping": "<class 'str'>",
  "created_at": "<class 'datetime.datetime'>",
  "first_observed": "Optional[datetime.date]",
  "last_observed": "Optional[datetime.date]",
  "buzz_score": "Optional[float]",
  "n_sources": "Optional[int]",
  "familles": "list[str]",
  "signaux": "list[dict[str, Any]]",
  "raison": "Optional[str]",
  "decisions": "list[dict[str, Any]]"
 },
 "Decouverte": {
  "id": "<class 'str'>",
  "terme": "<class 'str'>",
  "secteur": "Optional[str]",
  "statut": "<class 'str'>",
  "nature": "Optional[str]",
  "score_buzz": "Optional[float]",
  "nb_sources": "Optional[int]",
  "marques": "Optional[int]",
  "sources": "list[str]",
  "premiere_observation": "Optional[datetime.date]",
  "derniere_observation": "Optional[datetime.date]",
  "tendance_id": "Optional[str]",
  "familles": "list[str]",
  "signaux": "list[dict[str, Any]]",
  "raison": "Optional[str]",
  "decisions": "list[dict[str, Any]]"
 },
 "HealthOut": {
  "status": "<class 'str'>",
  "database": "<class 'bool'>",
  "llm": "dict[str, Any]",
  "enabled_sources": "list[str]",
  "scoring_version": "<class 'str'>",
  "worker_last_seen": "Optional[datetime.datetime]",
  "last_success_run_age_hours": "Optional[float]",
  "last_issue_at": "Optional[datetime.datetime]",
  "jeu_demo": "<class 'bool'>"
 },
 "AlertOut": {
  "id": "<class 'int'>",
  "match_id": "<class 'int'>",
  "run_id": "<class 'int'>",
  "trend_id": "<class 'str'>",
  "client_id": "<class 'str'>",
  "market": "Optional[str]",
  "status": "<enum 'AlertStatus'>",
  "conditions": "dict[str, Any]",
  "created_at": "<class 'datetime.datetime'>"
 },
 "CandidatePatch": {
  "action": "<class 'str'>",
  "sector": "Optional[models.Sector]",
  "nouveau_nom": "Optional[str]",
  "fusion_avec": "Optional[int]",
  "note": "Optional[str]",
  "motif": "Optional[str]"
 }
}


def test_rg85_aucun_champ_existant_ne_change():
    for name, fields in CHAMPS_FIGES.items():
        now = {k: str(f.annotation).replace("typing.", "") for k, f in getattr(models, name).model_fields.items()}
        for field, annotation in fields.items():
            assert field in now, name + "." + field + " a disparu"
            assert now[field] == annotation, name + "." + field + " a change de type"
    added = set(models.TrendListItem.model_fields) - set(CHAMPS_FIGES["TrendListItem"])
    assert added == {"origine", "score_type", "score", "statut_decouverte", "parent_trend", "parent_trend_id", "marque",
                     "analyse_ia", "score_ets", "score_ets_flag"}
    assert all(not models.TrendListItem.model_fields[f].is_required() for f in added)


def test_rg85_suivi_par_score_de_buzz_sans_toucher_au_radar(session, session_factory, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    # kalamansi : une seule famille (video), score de buzz eleve, donc suivie mais pas confirmee
    # sudachi : score de buzz de 30 ou moins, reste au radar comme aujourd'hui
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"),
                             item("sudachi", "pinterest", rank=45, sector="food_beverage"))
    run = discover(session)
    kal, sud = candidate(session, "kalamansi"), candidate(session, "sudachi")
    assert kal.buzz_score > 30 and kal.status == "surveille"
    assert sud.buzz_score <= 30 and sud.status == "candidat"
    tid = pipeline.candidate_trend_id(kal.id)
    assert run.source_status["_trending"]["suivis_score_buzz"] == [tid] and run.source_status["_trending"]["promus"] == []
    trend = session.get(Trend, tid)
    assert trend.origine == "decouverte"
    entry = next(e for e in pipeline.load_discovered() if e["id"] == tid)
    assert entry["suivi_par"] == "score_buzz" and entry["score_buzz"] == kal.buzz_score and entry["statut"] == "a_valider"
    with TestClient(create_app(session_factory)) as client:
        items = client.get("/api/trends", headers=H).json()
        by_id = {i["trend"]["id"]: i for i in items}
        assert by_id[tid]["origine"] == "decouverte" and by_id[tid]["score_type"] == "buzz"
        # calculee comme les officielles dans le meme calcul, sans durabilite encore : le score de buzz reste affiche
        assert by_id[tid]["latest_score"] is not None and by_id[tid]["latest_score"]["durability"] is None
        assert by_id[tid]["score"] == kal.buzz_score
        assert pipeline.candidate_trend_id(sud.id) not in by_id
        assert all(i["origine"] == "officielle" for k, i in by_id.items() if k != tid)
        k = client.get("/api/dashboard", headers=H).json()["kpis"]
        assert k["trends_discovered"] == 1 and k["trends_official"] + 1 == k["trends_tracked"]
        cands = {c["ngram"]: c for c in client.get("/api/candidates", headers=H).json()}
        assert cands["sudachi"]["status"] == "candidat" and cands["kalamansi"]["status"] == "surveille"
        assert cands["kalamansi"]["raison"].startswith("Suivie")


def test_rg90_le_score_de_buzz_reste_affiche_et_l_ets_va_a_cote(session, session_factory, discovery, monkeypatch):
    # RG90 remplace la regle RG85 ou l'ETS prenait la place du score de buzz
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"))
    run = discover(session)
    tid = pipeline.candidate_trend_id(candidate(session, "kalamansi").id)
    session.add(TrendScore(run_id=run.id, trend_id=tid, market=None, as_of_week=TODAY, durability=47.5,
                           classification="Weak Signal", scoring_version=pipeline.primary_version()))
    session.commit()
    with TestClient(create_app(session_factory)) as client:
        item_ = next(i for i in client.get("/api/trends", headers=H).json() if i["trend"]["id"] == tid)
    buzz = candidate(session, "kalamansi").buzz_score
    assert item_["score_type"] == "buzz" and item_["score"] == buzz
    assert item_["score_ets"] == 47.5 and item_["score_ets_flag"] is None


def test_rg90_serie_nulle_donne_score_ets_null_jamais_zero(session, session_factory, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"))
    run = discover(session)
    tid = pipeline.candidate_trend_id(candidate(session, "kalamansi").id)
    obs = models.SourceObservation(run_id=run.id, trend_id=tid, source_type=models.SourceType.social,
                                   source_name="google_trends", market="FR",
                                   collected_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
                                   status=models.SourceStatus.success, raw_payload={})
    session.add(obs)
    session.flush()
    for n in range(52):      # serie presente mais nulle sur toute la periode
        session.add(models.WeeklySignal(observation_id=obs.id, trend_id=tid, market="FR",
                                        week=TODAY - timedelta(weeks=n), source_type=models.SourceType.social,
                                        source_name="google_trends", signal_volume=0.0))
    session.add(TrendScore(run_id=run.id, trend_id=tid, market=None, as_of_week=TODAY, durability=0.0,
                           classification="Noise/Buzz", scoring_version=pipeline.primary_version()))
    session.commit()
    with TestClient(create_app(session_factory)) as client:
        item_ = next(i for i in client.get("/api/trends", headers=H).json() if i["trend"]["id"] == tid)
    assert item_["score_ets"] is None and item_["score_ets_flag"] == "serie_nulle"
    assert item_["score_type"] == "buzz" and item_["score"] == candidate(session, "kalamansi").buzz_score
    # une seule semaine non nulle suffit : l'ETS calcule est rendu tel quel
    session.add(models.WeeklySignal(observation_id=obs.id, trend_id=tid, market="FR", week=TODAY - timedelta(weeks=60),
                                    source_type=models.SourceType.social, source_name="google_trends",
                                    signal_volume=3.0))
    session.commit()
    with TestClient(create_app(session_factory)) as client:
        item_ = next(i for i in client.get("/api/trends", headers=H).json() if i["trend"]["id"] == tid)
    assert item_["score_ets"] == 0.0 and item_["score_ets_flag"] is None


def test_rg85_limites_par_nuit_total_et_exclusions(session, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    monkeypatch.setattr(config, "DISCOVERY_TRACK_NEW_PER_NIGHT", 2)
    monkeypatch.setattr(config, "RADAR_MAX_TRACKED", 3)
    Path(config.RADAR_STOPLIST_PATH).write_text("routine\n", encoding="utf-8")
    words = ["kalamansi", "sudachi", "calamondin", "routine"]
    discovery["r"] = results(*[item(w, "youtube", ratio=6.0, sector="food_beverage") for w in words])
    discover(session)
    tracked = [w for w in words if candidate(session, w) and candidate(session, w).status == "surveille"]
    assert len(tracked) == 2 and "routine" not in tracked            # 2 par nuit, mot exclu jamais suivi
    discover(session)                                                # meme nuit : plus de place
    assert sum(1 for w in words if candidate(session, w) and candidate(session, w).status == "surveille") == 2
    discover(session, TODAY + timedelta(days=1))                     # nuit suivante : total plafonne a 3
    assert sum(1 for w in words if candidate(session, w) and candidate(session, w).status == "surveille") == 3


def test_rg85_la_confirmation_reste_score_60_et_deux_familles(session, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"))
    discover(session)
    assert candidate(session, "kalamansi").status == "surveille"
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"),
                             item("kalamansi", "press", ratio=6.0, sector="food_beverage"))
    discover(session)
    cand = candidate(session, "kalamansi")
    assert cand.status == "suivi" and cand.buzz_score > config.DISCOVERY_PROMOTE_MIN
    entry = next(e for e in pipeline.load_discovered() if e["id"] == pipeline.candidate_trend_id(cand.id))
    assert entry["suivi_par"] == "confirmation"


def test_rg85_une_decouverte_deja_scoree_est_suivie_sans_nouvelle_mention(session, discovery, monkeypatch):
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"))
    discover(session)                                                # seuil coupe : reste candidat
    assert candidate(session, "kalamansi").status == "candidat"
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(unavailable=("youtube",))               # quota : aucune mention ce jour-la
    discover(session, TODAY + timedelta(days=1))
    assert candidate(session, "kalamansi").status == "surveille"
    discover(session, TODAY + timedelta(days=config.DISCOVERY_WINDOW_DAYS + 2))      # score trop ancien : rien de plus
    assert candidate(session, "kalamansi").status == "surveille"


def test_rg86_calcul_complet_avec_decouverte_sans_historique(session, discovery, monkeypatch):
    """RG86 : une decouverte suivie sans historique traverse toutes les etapes sans plantage."""
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(item("kalamansi", "youtube", ratio=6.0, sector="food_beverage"))
    discover(session)
    tid = pipeline.candidate_trend_id(candidate(session, "kalamansi").id)
    run = pipeline.run_now(session, requested_by="test", as_of_date=TODAY.isoformat(),
                           skip_steps=["collect", "flatten", "normalize", "discover"])
    assert run.status == RunStatus.SUCCESS, run.error
    steps = run.source_status["_steps"]
    assert all(isinstance(v, (int, float)) for k, v in steps.items() if k not in ("collect", "flatten", "normalize", "discover"))
    history = run.source_status.get("_historique_insuffisant") or {}
    assert tid in history.get("tendances", [])



# --- RG87 a RG89 : concept parent, marque, analyse IA differee, YouTube alimentaire ---------------------

def test_rg87_concept_parent_et_marque(session, session_factory, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    discovery["r"] = results(item("dairy queen ube", "google_rising", ratio=6.0, sector="food_beverage"),
                             item("redbull pistachio berries", "google_rising", ratio=6.0, sector="food_beverage"),
                             item("ube creamer", "google_rising", ratio=6.0, sector="food_beverage"),
                             item("kalamansi", "google_rising", ratio=6.0, sector="food_beverage"))
    discover(session)
    index, brands = pipeline.concept_index(session), pipeline.known_brands()
    meta = lambda term: pipeline.discovery_meta(term, "food_beverage", index, brands)
    assert meta("dairy queen ube")["marque"] == "Dairy Queen" and meta("dairy queen ube")["parent_trend_id"] == "food_ube"
    assert meta("redbull pistachio berries")["marque"] == "Red Bull"
    assert meta("redbull pistachio berries")["parent_trend_id"] == "food_pistachio"      # meme secteur que la note parfum
    assert meta("kalamansi") == {"parent_trend": None, "parent_trend_id": None, "marque": None}
    with TestClient(create_app(session_factory)) as client:
        items = {i["trend"]["label"]: i for i in client.get("/api/trends", headers=H).json() if i["origine"] == "decouverte"}
        assert items["dairy queen ube"]["marque"] == "Dairy Queen" and items["ube creamer"]["parent_trend_id"] == "food_ube"
        assert items["ube creamer"]["statut_decouverte"] == "surveille" and items["ube creamer"]["analyse_ia"] == "prete"      # RG88 : redigee dans le meme calcul
        k = client.get("/api/dashboard", headers=H).json()["kpis"]
        assert k["trends_discovered"] == 4 and k["concepts_discovered"] == 3          # ube, pistache, kalamansi
        cands = {c["ngram"]: c for c in client.get("/api/candidates", headers=H).json()}
        assert cands["dairy queen ube"]["marque"] == "Dairy Queen" and cands["dairy queen ube"]["parent_trend"] == "Ube"
        dec = {d["terme"]: d for d in client.get("/api/v1/decouvertes?limit=50", headers=H).json()["data"]}
        assert dec["dairy queen ube"]["marque"] == "Dairy Queen" and dec["dairy queen ube"]["marques"] is None


def test_rg88_analyse_ia_differee_cinq_au_plus(session, session_factory, discovery, monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_TRACK_MIN", 30.0)
    monkeypatch.setattr(config, "DISCOVERY_ANALYSIS_PER_RUN", 2)
    words = ["kalamansi", "sudachi", "calamondin"]
    discovery["r"] = results(*[item(w, "youtube", ratio=6.0, sector="food_beverage") for w in words])
    run = discover(session)
    analysed = run.source_status.get("_analyses_ia") or []
    assert len(analysed) == 2                                          # plafond par calcul
    run2 = discover(session)
    assert len(run2.source_status.get("_analyses_ia") or []) == 1      # la derniere en attente, les autres gardees
    with TestClient(create_app(session_factory)) as client:
        tid = analysed[0]
        fiche = client.get("/api/trends/" + tid, headers=H).json()
        summary = fiche["narrative"]["content"]["summary"]
        assert summary and " 0 semaines" not in summary                # RG05 : jamais 0 pour une duree inconnue
        assert fiche["narrative"]["origin"] == "template"              # LLM coupe dans les tests : modele de repli
        items = [i for i in client.get("/api/trends", headers=H).json() if i["origine"] == "decouverte"]
        assert all(i["analyse_ia"] == "prete" for i in items)


def test_rg89_youtube_entrelace_les_secteurs(monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_YOUTUBE_QUERIES_PER_DAY", 3)
    for offset in range(6):
        sectors = [s for s, _q in trending._youtube_queries(TODAY + timedelta(days=offset))]
        assert len(set(sectors)) == 3                                  # un budget de 3 couvre food, beaute et parfum
