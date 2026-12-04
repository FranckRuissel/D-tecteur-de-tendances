"""
Commandes en ligne de commande de TrendPulse.

  python run.py worker         worker de runs avec scheduler embarque (service Docker)
  python run.py scheduler      scheduler seul
  python run.py seed           chargement des referentiels
  python run.py run            pipeline complet immediat (make run) : [--sources] [--trends]
  python run.py ingest         collecte et aplatissement des donnees brutes : [--sources] [--trends]
                               [--full | --flatten-only] (ex ingest.py)
  python run.py digest         composition des editions de la semaine et apercu dans data/outbox (RG47)
  python run.py send           envoi des editions (RG47) : [--no-dry-run]
  python run.py ets-calibrate  calibration explicite de l'ETS par source (RG42), jamais automatique
  python run.py backtest       backtest du Trend Durability Score : [--compare v1 v2] [--ets]
  python run.py db-upgrade     ajout idempotent des tables et colonnes manquantes
  python run.py create-key     cle d'API par utilisateur (RG36) : --label --role [--clients]
  python run.py revoke-key     revocation d'une cle (RG36) : --id
  python run.py purge          purge RG37, RG38, RG48 et RG51 : [--dry-run]
  python run.py doctor         sante : base, worker, age du dernier run, taille des donnees, Ollama (RG50)
"""

import calendar
import csv
import json
import logging
import signal
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text

import analytics
import collect
import config
import pipeline
import scoring
from models import (
    upgrade_db, BacktestResult, CalendarEvent, CalendarEventIn, Client, ClientIn, ComparableCase, ComparableCaseIn, init_db, KnownEvent, KnownEventIn, make_engine, make_session_factory, Run, RunStatus, Trend, TrendIn,
)


# ===========================================================================
# Section : worker et scheduler (la logique est dans pipeline.py, RG50)
# Le worker execute les runs QUEUED, embarque le scheduler, ecrit un battement
# chaque minute et rattrape au demarrage un run ou une edition manquee.
# Lancement : python run.py worker (service Docker)
# ===========================================================================

log_worker = logging.getLogger("trendpulse.worker")


def worker_main():
    from apscheduler.schedulers.background import BackgroundScheduler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = init_db(make_engine())
    factory = make_session_factory(engine)
    with factory() as s:
        seed(s)
        n = pipeline.recover_stale_runs(s)
        if n:
            log_worker.warning("worker | %s run(s) bloque(s) passe(s) en FAILED", n)
        log_worker.info("worker | rattrapage au demarrage : %s", pipeline.startup_catchup(s))

    bg = BackgroundScheduler(timezone="UTC")
    pipeline.schedule_jobs(bg, factory)
    bg.start()

    stop = {"flag": False}

    def handle(signum, frame):
        log_worker.info("worker | arret demande")
        stop["flag"] = True
        pipeline.stop_current_run()           # RG69

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)

    while not stop["flag"]:
        try:
            if pipeline.work_once(factory) is None:
                time.sleep(config.WORKER_POLL_SECONDS)
        except Exception:
            log_worker.exception("worker | erreur inattendue")
            time.sleep(config.WORKER_POLL_SECONDS)
    bg.shutdown(wait=False)


def scheduler_main():
    """Scheduler seul, sans execution de runs (le worker les execute)."""
    from apscheduler.schedulers.blocking import BlockingScheduler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    factory = make_session_factory(init_db(make_engine()))
    scheduler = pipeline.schedule_jobs(BlockingScheduler(timezone="UTC"), factory)

    def stop(signum, frame):
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    scheduler.start()



# ===========================================================================
# Section : ex seed.py
# Chargement des referentiels depuis data/seed/.
#
# Idempotent : un deuxieme lancement met a jour les referentiels sans doublon.
# Les referentiels (tendances, clients, cas, evenements) ne sont pas soumis a
# RG14, seules les tables d'historique sont append-only.
#
# Lancement : python run.py seed
# ===========================================================================

log_seed = logging.getLogger("trendpulse.seed")


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _events_path(seed_dir=None):
    return Path(seed_dir) / "events.csv" if seed_dir else Path(config.EVENTS_PATH)


def load_seed_files(seed_dir=None):
    """Lit et valide les fichiers seed. Leve une erreur si un fichier est invalide.
    events.csv : les lignes avec trend_id sont les evenements connus (RG06)."""
    seed_dir = Path(seed_dir or config.SEED_DIR)
    trends = [TrendIn.model_validate(t) for t in _read_json(seed_dir / "trends.json")]
    # RG74 : les tendances promues par la decouverte sont lues dans un fichier a part, jamais dans trends.json
    trends += pipeline.discovered_trends_in()
    clients = [ClientIn.model_validate(c) for c in _read_json(seed_dir / "clients.json")]
    cases = []
    for row in _read_csv(seed_dir / "comparable_cases.csv"):
        row["verified"] = str(row.get("verified", "")).strip().lower() == "true"
        cases.append(ComparableCaseIn.model_validate(row))
    events = []
    path = _events_path(seed_dir)
    for row in (_read_csv(path) if path.exists() else []):
        if not (row.get("trend_id") or "").strip():
            continue
        events.append(KnownEventIn.model_validate({
            "trend_id": row["trend_id"], "market": row.get("market") or None, "event_date": row["date_start"],
            "event_label": row["name"], "source_url": row.get("source_url") or None}))
    return trends, clients, cases, events


def seed(session, seed_dir=None):
    trends, clients, cases, events = load_seed_files(seed_dir)
    if not config.WATCHLIST_ENABLED:
        # RG64 : liste fixe coupee. Les evenements dependent d'une tendance de cette liste.
        # RG70 : la liste de validation reste chargee (test de reussite), RG74 les decouvertes aussi.
        trends = [t for t in trends if t.origine != "surveillance"]
        kept = {t.id for t in trends}
        events = [e for e in events if e.trend_id in kept]

    for t in trends:
        data = t.model_dump(mode="json")
        data["profile"] = t.profile.model_dump(mode="json")
        existing = session.get(Trend, t.id)
        if existing is None:
            session.add(Trend(**data))
        elif t.origine == "decouverte":
            continue        # RG74 : une tendance decouverte deja en base garde ses termes et son historique
        else:
            for key, value in data.items():
                setattr(existing, key, value)

    for c in clients:
        data = c.model_dump(mode="json")
        existing = session.get(Client, c.id)
        if existing is None:
            session.add(Client(**data))
        else:
            for key, value in data.items():
                setattr(existing, key, value)

    for case in cases:
        data = case.model_dump(mode="json")
        existing = session.get(ComparableCase, case.case_id)
        if existing is None:
            session.add(ComparableCase(**data))
        else:
            for key, value in data.items():
                setattr(existing, key, value)

    session.flush()
    for ev in events:
        found = session.scalar(select(KnownEvent).where(
            KnownEvent.trend_id == ev.trend_id,
            KnownEvent.event_date == ev.event_date,
            KnownEvent.event_label == ev.event_label,
        ))
        if found is None:
            session.add(KnownEvent(**ev.model_dump()))
        else:
            found.market = ev.market
            found.source_url = ev.source_url

    session.commit()
    calendar_report = seed_calendar(session, seed_dir)
    verified = sum(1 for c in cases if c.verified)
    log_seed.info("seed | %s tendances, %s clients, %s cas (%s verifies), %s evenements, calendrier %s",
                  len(trends), len(clients), len(cases), verified, len(events), calendar_report)
    return {"trends": len(trends), "clients": len(clients), "cases": len(cases),
            "verified_cases": verified, "events": len(events), "calendar": calendar_report}


def holiday_events(markets, years):
    """RG23a : jours feries par pays, issus de la bibliotheque holidays (aucune date saisie a la main)."""
    import holidays

    rows = []
    for market in markets:
        try:
            days = holidays.country_holidays(market, years=years)
        except NotImplementedError:
            continue
        for d, name in sorted(days.items()):
            rows.append(CalendarEventIn(date_start=d, date_end=d, name=str(name)[:200], market=market,
                                        kind="jour_ferie", source_url=config.CALENDAR["holidays_source_url"]))
    return rows


def black_friday(year):
    """
    RG23a : Black Friday = lendemain du quatrieme jeudi de novembre
    (Thanksgiving aux Etats-Unis le quatrieme jeudi, Black Friday le vendredi suivant).
    """
    first = date(year, 11, 1)
    first_thursday = first + timedelta(days=(3 - first.weekday()) % 7)
    return first_thursday + timedelta(weeks=3, days=1)


def black_friday_events(markets, years):
    rows = []
    for market in [m for m in config.BLACK_FRIDAY_MARKETS if m in markets]:
        for y in years:
            d = black_friday(y)
            rows.append(CalendarEventIn(date_start=d, date_end=d, name="Black Friday", market=market,
                                        kind="commercial", source_url=None))
    return rows


def load_calendar_csv(path):
    """Evenements mobiles sources (lignes de events.csv sans trend_id). Une ligne sans date (TODO) est ignoree,
    jamais completee."""
    rows, todo = [], []
    if not Path(path).exists():
        return rows, todo
    for row in _read_csv(path):
        if (row.get("trend_id") or "").strip():
            continue
        if "TODO" in (row.get("date_start") or "TODO") or "TODO" in (row.get("date_end") or "TODO"):
            todo.append(row.get("name"))
            continue
        rows.append(CalendarEventIn.model_validate({k: row.get(k) or None for k in
                                                    ("date_start", "date_end", "name", "market", "kind", "source_url")}))
    return rows, todo


def seed_calendar(session, seed_dir=None):
    """Remplit calendar_events (referentiel, idempotent)."""
    year = datetime.now(timezone.utc).year
    years = list(range(year - config.CALENDAR["years_back"], year + config.CALENDAR["years_forward"] + 1))
    mobile, todo = load_calendar_csv(_events_path(seed_dir))
    existing = set(session.execute(select(CalendarEvent.date_start, CalendarEvent.name, CalendarEvent.market)).all())
    added = 0
    for ev in holiday_events(config.MARKETS, years) + black_friday_events(config.MARKETS, years) + mobile:
        key = (ev.date_start, ev.name, ev.market)
        if key in existing:
            continue
        existing.add(key)
        session.add(CalendarEvent(**ev.model_dump()))
        added += 1
    session.commit()
    return {"added": added, "todo_without_date": len(todo)}




def seed_main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = init_db(make_engine())
    with make_session_factory(engine)() as session:
        print(seed(session))



# ===========================================================================
# Section : ex backtest.py
# Backtest du Trend Durability Score sur des cas etiquetes par l'equipe.
#
# data/validation_cases.csv : term, sector, label (durable, buzz, seasonal), as_of_date.
#   - seules les lignes avec un label et une as_of_date sont utilisees
#   - as_of_date au format AAAA-MM est lue comme le dernier jour du mois
#   - les series sont demandees jusqu'a as_of_date puis tronquees a cette date :
#     aucune donnee posterieure n'entre dans le calcul (pas de fuite temporelle)
#   - calibration du seuil durable sur une moitie des cas, evaluation sur l'autre
#   - sortie : matrice de confusion et rapport JSON dans data/backtest_report.json
#
# Ce backtest mesure la coherence du score sur un petit echantillon. Il ne
# donne AUCUN taux de precision commerciale.
#
# Lancement : python run.py backtest
# ===========================================================================

log_backtest = logging.getLogger("trendpulse.backtest")

LABELS = ["durable", "buzz", "seasonal"]
HISTORY_WEEKS = 156
# Autocorrelation a 52 semaines au-dela de laquelle on parle de saisonnalite (A VALIDER)
SEASONAL_ACF_MIN = config.SEASONAL_ACF_MIN
REPORT_PATH = config.DATA_DIR / "backtest_report.json"


def parse_as_of(value):
    value = (value or "").strip()
    if not value:
        return None
    parts = [int(p) for p in value.split("-")]
    if len(parts) == 2:
        return date(parts[0], parts[1], calendar.monthrange(parts[0], parts[1])[1])
    return date(parts[0], parts[1], parts[2])


def load_cases(path=None):
    """Retourne (cas utilisables, lignes ignorees avec la raison)."""
    path = path or (config.DATA_DIR / "validation_cases.csv")
    usable, skipped = [], []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            term = (row.get("term") or "").strip()
            label = (row.get("label") or "").strip()
            as_of = parse_as_of(row.get("as_of_date"))
            if not term or term == "TODO" or label not in LABELS or as_of is None:
                skipped.append({"term": term, "reason": "label ou as_of_date manquant"})
                continue
            usable.append({"term": term, "sector": row.get("sector") or "food_beverage", "label": label, "as_of": as_of})
    return usable, skipped


def truncate_payload(payload, as_of):
    """Supprime tout point posterieur a as_of (defense contre la fuite temporelle)."""
    series = {t: [p for p in pts if p["date"] <= as_of.isoformat()] for t, pts in (payload.get("series") or {}).items()}
    return {**payload, "series": series}


def autocorrelation(values, lag):
    n = len(values)
    if n <= lag + 4:
        return None
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values)
    if var == 0:
        return None
    return sum((values[i] - mean) * (values[i - lag] - mean) for i in range(lag, n)) / var


def _signal_as_dict(sig):
    """WeeklySignalIn vers le format attendu par pipeline.durability_for_scope."""
    return {"id": 0, "observation_id": 0, "market": sig.market, "week": sig.week,
            "source_type": sig.source_type.value, "source_name": sig.source_name,
            "volume": sig.signal_volume, "data": sig.sector_data}


# RG84 : sources d'historique du backtest. Wikipedia sert de repli quand Google Trends repond 429.
BACKTEST_SOURCES = ("google_trends", "wikipedia_pageviews")
WIKI_FIRST_DAY = date(2015, 7, 1)          # premier jour servi par l'API Wikimedia des vues de pages


def wiki_article(term):
    """RG84 : article de Wikipedia en anglais pour un terme, redirections suivies. None si absent ou injoignable."""
    try:
        data, _ = collect.http_get_json("https://en.wikipedia.org/w/api.php", params={
            "action": "query", "titles": term[:1].upper() + term[1:], "redirects": 1, "format": "json"})
        page = next(iter(data["query"]["pages"].values()))
    except Exception as exc:                 # noqa: BLE001 : un cas non mesurable n'arrete pas le backtest
        log_backtest.warning("article wikipedia de %s introuvable : %s", term, exc)
        return None
    return None if "missing" in page else page["title"]


def truncate_wikipedia(payload, as_of):
    """RG84 : supprime tout point de vues posterieur a as_of."""
    return {**payload, "series": [{**s, "points": [p for p in s["points"] if p["date"] <= as_of.isoformat()]}
                                  for s in payload.get("series") or []]}


def score_case(case, source="google_trends"):
    """Collecte l'historique (Google Trends ou Wikipedia, RG84) jusqu'a as_of, normalise, calcule durabilite et saisonnalite."""
    as_of = case["as_of"]
    since = as_of - timedelta(weeks=HISTORY_WEEKS)
    trend = {"id": "bt_" + case["term"].replace(" ", "_"), "label": case["term"], "sector": case["sector"],
             "query_terms": {"google_trends": [case["term"]]}}
    case = {**case, "source": source}
    if source == "wikipedia_pageviews":
        article = wiki_article(case["term"])
        case["article"] = article
        if article is None:
            return {**case, "error": "aucun article Wikipedia en anglais", "durability": None, "acf52": None}
        trend["query_terms"] = {"wikipedia_pageviews": [{"project": "en.wikipedia", "article": article}]}
        if as_of < WIKI_FIRST_DAY:
            return {**case, "error": "as_of_date avant le debut des donnees Wikipedia", "durability": None, "acf52": None}
        res = collect.WikipediaPageviewsCollector().safe_collect(trend, None, max(since, WIKI_FIRST_DAY), as_of)
    else:
        res = collect.GoogleTrendsCollector().safe_collect(trend, case.get("market") or None, since, as_of)
    if res["status"] != "success":
        return {**case, "error": res.get("error"), "durability": None, "acf52": None}
    payload = (truncate_wikipedia if source == "wikipedia_pageviews" else truncate_payload)(res["payload"], as_of)
    obs = {"id": 0, "source_name": source, "source_url": None, "market": res["market"],
           "status": "success", "raw_payload": payload}
    # today = lendemain d'as_of : la derniere semaine close est la semaine d'as_of au plus
    signals = [_signal_as_dict(s) for s in collect.normalize_observation(obs, trend, [], as_of + timedelta(days=1))]
    signals = [s for s in signals if s["week"] <= as_of]
    as_of_week = collect.last_closed_week(as_of + timedelta(days=1))
    start = as_of_week - timedelta(weeks=config.DURABILITY["window_weeks"] - 1)
    window = [s for s in signals if s["week"] >= start]
    scored = pipeline.durability_for_scope(window, [], 0, None, start, as_of_week, as_of)
    full = sorted(signals, key=lambda s: s["week"])
    # v2 sur tout l'historique tronque a as_of (desaisonnalisation possible des 104 semaines)
    v2 = pipeline.durability_v2_for_scope(full, scored, [], 0, None, as_of, set())
    return {**case, "durability": scored["durability"], "classification": scored["classification"],
            "missing": scored["missing"], "acf52": autocorrelation([s["volume"] for s in full], 52),
            "last_signal_week": full[-1]["week"] if full else None,
            "v2_durability": v2["durability"], "v2_classification": v2["classification"],
            "v2_score_low": v2["score_low"], "v2_score_high": v2["score_high"], "v2_flags": v2["flags"],
            "v2_features": pipeline.score_features(v2["criteria"])}


def cases_as_of(row):
    value = row.get("as_of")
    return date.fromisoformat(value) if isinstance(value, str) else value


def store_backtest(session, results, batch=None):
    """Enregistre les resultats (v1 et v2) dans backtest_results, append-only. Aucun taux de precision."""
    batch = batch or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    for r in results:
        if r.get("durability") is None and r.get("v2_durability") is None:
            continue
        common = {"batch": batch, "term": r["term"], "sector": r.get("sector"), "market": r.get("market"),
                  "as_of": r.get("as_of"), "label": r.get("label")}
        session.add(BacktestResult(**common, version=config.SCORING_VERSION, durability=r.get("durability"),
                                   classification=r.get("classification")))
        session.add(BacktestResult(**common, version=config.SCORING_VERSION_V2, durability=r.get("v2_durability"),
                                   classification=r.get("v2_classification"), score_low=r.get("v2_score_low"),
                                   score_high=r.get("v2_score_high"), features=r.get("v2_features")))
    session.commit()
    return batch


def predict(result, threshold):
    if result.get("acf52") is not None and result["acf52"] >= SEASONAL_ACF_MIN:
        return "seasonal"
    if result.get("durability") is None:
        return None
    return "durable" if result["durability"] >= threshold else "buzz"


def split(results):
    """Deux moitiees disjointes, alternees par label pour garder un melange."""
    calib, evalu = [], []
    for i, r in enumerate(sorted(results, key=lambda r: (r["label"], r["term"]))):
        (calib if i % 2 == 0 else evalu).append(r)
    return calib, evalu


def calibrate(calib):
    """Seuil durable qui maximise les bonnes reponses sur la moitie de calibration."""
    best, best_hits = config.DURABILITY_CLASSES[2][0], -1
    for t in range(20, 91):
        hits = sum(1 for r in calib if predict(r, t) == r["label"])
        if hits > best_hits:
            best, best_hits = t, hits
    return best


def confusion(results, threshold):
    matrix = {real: {pred: 0 for pred in LABELS + ["non_calculable"]} for real in LABELS}
    for r in results:
        matrix[r["label"]][predict(r, threshold) or "non_calculable"] += 1
    return matrix


def run_backtest(cases, source="google_trends"):
    results = [score_case(c, source) for c in cases]
    usable = [r for r in results if r.get("durability") is not None or r.get("acf52") is not None]
    report = {"cases_used": len(usable), "cases_failed": [r["term"] for r in results if r not in usable],
              "warning": "Echantillon tres petit. Ce rapport ne donne aucun taux de precision commerciale.",
              "source_historique": source}
    if source != "google_trends":            # RG84
        report["avertissement_source"] = ("Mesure sur une seule source (" + source + ", articles en anglais) : "
                                          "Google Trends est bloque (429). Les scores n'ont pas leur confirmation "
                                          "multi-sources habituelle.")
    if len(usable) < 4:
        report["status"] = "insuffisant"
        report["message"] = "Cas insuffisants pour calibrer et evaluer (minimum 4 cas avec as_of_date)."
        report["threshold"] = None
        report["confusion_matrix"] = None
    else:
        calib, evalu = split(usable)
        threshold = calibrate(calib)
        report.update({"status": "ok", "threshold": threshold,
                       "calibration_terms": [r["term"] for r in calib],
                       "evaluation_terms": [r["term"] for r in evalu],
                       "confusion_matrix": confusion(evalu, threshold)})
    report["per_case"] = [{k: (v.isoformat() if isinstance(v, date) else v) for k, v in r.items()} for r in results]
    return report


def print_cases(rows, threshold=None):
    """RG84 : un cas par ligne. Un cas non mesurable affiche sa raison, jamais de chiffre."""
    print("terme".ljust(17) + "label".ljust(10) + "as_of".ljust(12) + "article".ljust(22) + "v1".ljust(26)
          + "v2".ljust(26) + "predit")
    for r in rows:
        head = r["term"].ljust(17) + str(r.get("label")).ljust(10) + str(r.get("as_of"))[:10].ljust(12) \
            + str(r.get("article") or "-")[:21].ljust(22)
        if r.get("durability") is None and r.get("acf52") is None:
            print(head + "non mesurable : " + str(r.get("error") or "donnees insuffisantes")[:90])
            continue
        v1 = (str(round(r["durability"], 1)) + " " + str(r.get("classification"))) if r.get("durability") is not None \
            else "non calculable"
        v2 = (str(round(r["v2_durability"], 1)) + " " + str(r.get("v2_classification"))) \
            if r.get("v2_durability") is not None else "non calculable"
        pred = predict(r, threshold) if threshold is not None else None
        print(head + v1[:25].ljust(26) + v2[:25].ljust(26) + (pred or "sans seuil calibre"))


def print_matrix(matrix):
    cols = LABELS + ["non_calculable"]
    print("reel \\ predit".ljust(16) + "".join(c.ljust(16) for c in cols))
    for real in LABELS:
        print(real.ljust(16) + "".join(str(matrix[real][c]).ljust(16) for c in cols))




# Cas de comparaison v1 contre v2 demandes par l'equipe (data/validation_cases.csv)
COMPARE_TERMS = ["yuzu", "dubai chocolate", "k-beauty"]


def compare_versions(path=None, terms=None, session=None):
    """
    Classe et score v1 contre v2 pour les cas connus a leur as_of_date.
    Un cas sans as_of_date n'est pas calcule. Aucun taux de precision.
    """
    path = path or (config.DATA_DIR / "validation_cases.csv")
    terms = terms or COMPARE_TERMS
    rows = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            term = (row.get("term") or "").strip()
            if term not in terms:
                continue
            as_of = parse_as_of(row.get("as_of_date"))
            base = {"term": term, "market": (row.get("market") or "").strip() or None,
                    "sector": row.get("sector") or "food_beverage", "label": (row.get("label") or "").strip() or None}
            if as_of is None:
                rows.append({**base, "status": "as_of_date manquante, cas non calcule"})
                continue
            res = score_case({**base, "as_of": as_of})
            if session is not None:
                store_backtest(session, [res], batch="compare-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S"))
            rows.append({**base, "as_of": as_of.isoformat(), "status": "calcule" if res.get("durability") is not None else
                         "non calculable : " + str(res.get("error")),
                         "v1": {"score": res.get("durability"), "classe": res.get("classification")},
                         "v2": {"score": res.get("v2_durability"), "classe": res.get("v2_classification"),
                                "intervalle": [res.get("v2_score_low"), res.get("v2_score_high")],
                                "flags": res.get("v2_flags")}})
    return {"cases": rows, "warning": "Comparaison descriptive sur quelques cas. Aucun taux de precision."}


def _fmt_score(v):
    return "n/d" if v is None else str(round(v, 1))


def print_comparison(report):
    for r in report["cases"]:
        head = r["term"] + (" (" + r["market"] + ")" if r.get("market") else "")
        if "v1" not in r:
            print(head + " : " + r["status"])
            continue
        v1, v2 = r["v1"], r["v2"]
        low, high = v2["intervalle"]
        print(head + " au " + r["as_of"] + " | v1 " + _fmt_score(v1["score"]) + " " + str(v1["classe"])
              + " | v2 " + _fmt_score(v2["score"]) + " [" + _fmt_score(low) + " a " + _fmt_score(high) + "] "
              + str(v2["classe"]) + " | flags " + ", ".join(v2["flags"] or []))
    print(report["warning"])


def ets_adaptive_report(session):
    """
    RG42.7 : comparateur ets_adaptive (agregation adaptative de l'exemple ETS V3) face a
    ets_intensity (mediane, utilisee pour le classement). Lecture seule, rien n'est stocke
    ni utilise pour classer.
    """
    from models import EtsScore

    last = session.scalar(select(func.max(EtsScore.run_id)))
    rows = defaultdict(dict)
    for r in session.scalars(select(EtsScore).where(EtsScore.run_id == last, EtsScore.ets.is_not(None))):
        if r.family not in config.EXCLUDED_FAMILIES:
            rows[(r.trend_id, r.market)][r.source_name] = r.ets
    out = []
    for (trend_id, market), ets in sorted(rows.items()):
        adaptive, weights = analytics.ets_adaptive(ets)
        out.append({"trend_id": trend_id, "market": market, "ets_intensity": scoring.ets_intensity(ets),
                    "ets_adaptive": adaptive, "weights": weights})
    return {"run_id": last, "gamma": config.ETS_ADAPTIVE_GAMMA, "rows": out,
            "note": "comparateur seulement, le classement reste fonde sur ets_intensity"}


def backtest_main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="run.py backtest")
    parser.add_argument("--compare", nargs=2, metavar=("V1", "V2"))
    parser.add_argument("--ets", action="store_true", help="comparateur ets_adaptive contre ets_intensity (RG42)")
    parser.add_argument("--source", choices=BACKTEST_SOURCES, default="google_trends",
                        help="source d'historique (RG84) : wikipedia_pageviews si Google Trends repond 429")
    args, _ = parser.parse_known_args(argv)
    if args.ets:
        with make_session_factory(init_db(make_engine()))() as session:
            report = ets_adaptive_report(session)
        print("Run " + str(report["run_id"]) + ", gamma " + str(report["gamma"]) + ". " + report["note"])
        for r in report["rows"]:
            print(r["trend_id"].ljust(28) + r["market"].ljust(4) + " intensite " + _fmt_score(r["ets_intensity"])
                  + " | adaptatif " + _fmt_score(r["ets_adaptive"]))
        return
    if args.compare:
        if sorted(args.compare) != ["v1", "v2"]:
            print("Seule la comparaison v1 v2 est disponible.")
            return
        logging.basicConfig(level=logging.WARNING)
        with make_session_factory(init_db(make_engine()))() as session:
            print_comparison(compare_versions(session=session))
        return
    _backtest_v1(args.source)


def _backtest_v1(source="google_trends"):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cases, skipped = load_cases()
    print(str(len(cases)) + " cas utilisables, " + str(len(skipped)) + " ignores (as_of_date ou label manquant)")
    report = run_backtest(cases, source)
    report["skipped"] = skipped
    with make_session_factory(init_db(make_engine()))() as session:
        report["batch"] = store_backtest(session, [{**r, "as_of": cases_as_of(r)} for r in report["per_case"]])
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    if report["confusion_matrix"]:
        print("Seuil durable calibre : " + str(report["threshold"]))
        print_matrix(report["confusion_matrix"])
    else:
        print(report["message"])
    print(report["warning"])
    if report.get("avertissement_source"):
        print(report["avertissement_source"])
    print_cases(report["per_case"], report.get("threshold"))
    print("Rapport : " + str(REPORT_PATH))


# ===========================================================================
# Section : ligne de commande
# ===========================================================================

def db_upgrade_main():
    """RG36 : seul point de DDL. Compte administrateur (ADMIN_DATABASE_URL), jamais le compte applicatif."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    added = upgrade_db(make_engine(config.ADMIN_DATABASE_URL or config.DATABASE_URL))
    print("Colonnes ajoutees : " + (", ".join(added) if added else "aucune, schema a jour"))


def create_key_main(argv=None):
    """RG36 : cree une cle d'API. La cle en clair est affichee ici une seule fois, seul son hash est stocke."""
    import argparse

    from models import create_api_key

    p = argparse.ArgumentParser(prog="run.py create-key")
    p.add_argument("--label", required=True)
    p.add_argument("--role", required=True, choices=config.API_ROLES)
    p.add_argument("--clients", default="", help="client_ids separes par des virgules (obligatoire pour commercial)")
    args = p.parse_args(argv)
    with make_session_factory(init_db(make_engine()))() as session:
        try:
            row, key = create_api_key(session, args.label, args.role, args.clients.split(","))
        except ValueError as exc:
            print("erreur : " + str(exc), file=sys.stderr)
            sys.exit(2)
    print("cle " + str(row.id) + " creee (role " + row.role + ", clients " + (", ".join(row.client_ids or []) or "tous") + ")")
    print("X-API-Key : " + key)
    print("Conservez-la maintenant : elle ne sera plus jamais affichee.")


def revoke_key_main(argv=None):
    """RG36 : revoque une cle (revoked_at). La ligne reste pour le journal d'acces."""
    import argparse

    from models import ApiKey

    p = argparse.ArgumentParser(prog="run.py revoke-key")
    p.add_argument("--id", type=int, required=True)
    args = p.parse_args(argv)
    with make_session_factory(init_db(make_engine()))() as session:
        row = session.get(ApiKey, args.id)
        if row is None:
            print("erreur : cle inconnue", file=sys.stderr)
            sys.exit(2)
        row.revoked_at = row.revoked_at or datetime.now(timezone.utc)
        session.commit()
    print("cle " + str(args.id) + " revoquee")


def _print_summary(run, flat_stats):
    print()
    if run is not None:
        print("Run " + str(run.id) + " : " + run.status.value + ((" (" + run.error + ")") if run.error else ""))
        print("{:<22} {:>8} {:>7} {:>9}".format("source", "success", "error", "requetes"))
        for name, st in sorted((run.source_status or {}).items()):
            if name.startswith("_") or not isinstance(st, dict):
                continue
            if st.get("state") == "disabled":
                continue
            print("{:<22} {:>8} {:>7} {:>9}".format(name, st.get("success", 0), st.get("error", 0), st.get("requests", 0)))
            for err in st.get("errors") or []:
                print("    ! " + err)
        flat_stats = (run.source_status or {}).get("_flatten") or flat_stats
    if flat_stats:
        print("Points bruts ajoutes dans raw_points : " + str(flat_stats.get("points", 0)) + " "
              + json.dumps(flat_stats.get("by_source", {}), ensure_ascii=False))
        for err in flat_stats.get("errors") or []:
            print("    ! " + err)


def ingest_main(argv=None):
    """Collecte puis aplatissement des donnees brutes (ex ingest.py). --full enchaine tout le pipeline."""
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="run.py ingest", description="Collecte et aplatissement des donnees brutes")
    p.add_argument("--sources", help="sources separees par des virgules (defaut : ENABLED_SOURCES)")
    p.add_argument("--trends", help="identifiants de tendances separes par des virgules (defaut : toutes)")
    p.add_argument("--full", action="store_true", help="enchaine tout le pipeline apres la collecte")
    p.add_argument("--flatten-only", action="store_true", help="aucune collecte, aplatit l'existant")
    args = p.parse_args(argv)

    factory = make_session_factory(init_db(make_engine()))
    with factory() as session:
        if args.flatten_only:
            _print_summary(None, collect.flatten_pending(session))
            return 0
        seed(session)
        # Cree directement en RUNNING : le worker ne reserve que les runs QUEUED, il ne le prendra pas
        run = Run(status=RunStatus.RUNNING, requested_by="ingest", scoring_version=config.SCORING_VERSION,
                  started_at=datetime.now(timezone.utc), source_status={},
                  params={k: v for k, v in {
                      "sources": args.sources.split(",") if args.sources else None,
                      "trend_ids": args.trends.split(",") if args.trends else None,
                      "skip_steps": None if args.full else collect.SCORING_STEPS,
                  }.items() if v is not None})
        session.add(run)
        session.commit()
        run = pipeline.execute_run(session, run)
        _print_summary(run, None)
        return 0 if run.status == RunStatus.SUCCESS else 1


def ets_calibrate(session, today=None):
    """
    RG42 : calibration explicite par source (k par indicateur, poids CRITIC) sur toutes
    les series disponibles, figee dans ets_calibrations. Jamais lancee automatiquement.
    """
    from models import EtsCalibration, RawPoint

    today = today or datetime.now(timezone.utc).date()
    end = collect.last_closed_week(today) + timedelta(days=6)
    rows = defaultdict(list)
    for r in session.scalars(select(RawPoint)):
        rows[(r.source_name, r.trend_id)].append({
            "observation_id": r.observation_id, "market": r.market, "series": r.series, "point_date": r.point_date,
            "metric": r.metric, "value": r.value, "attrs": r.attrs or {}})
    per_source = defaultdict(list)
    for (source, _trend), rs in rows.items():
        for serie in analytics.ets_series_from_raw(source, rs).values():
            wins = analytics.ets_windows(serie["points"], serie["daily"], end)
            per_source[source].append([w for _e, w in wins])
    version = config.ETS_VERSION + "-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    out = {}
    for source, series in sorted(per_source.items()):
        cal = analytics.calibrate_source(series)
        session.add(EtsCalibration(source_name=source, version=version, params={"k": cal["k"]}, weights=cal["weights"],
                                   window={"end": end.isoformat(), "days": config.ETS_WINDOW_DAYS,
                                           "points_weekly": config.ETS_WINDOW_POINTS_WEEKLY},
                                   n_windows=cal["n_windows"], default_weights=bool(cal["flags"])))
        out[source] = {"n_windows": cal["n_windows"], "weights": cal["weights"], "flags": cal["flags"]}
    session.commit()
    return {"version": version, "sources": out}


def ets_calibrate_main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with make_session_factory(init_db(make_engine()))() as session:
        res = ets_calibrate(session)
    print("Calibration " + res["version"])
    for source, r in res["sources"].items():
        print(source.ljust(24) + str(r["n_windows"]).rjust(5) + " fenetres  poids " + json.dumps(r["weights"])
              + (" (" + ", ".join(r["flags"]) + ")" if r["flags"] else ""))


def _table_size(session, table):
    if session.bind.dialect.name != "postgresql":
        return None
    return session.execute(text("SELECT pg_total_relation_size(:t)"), {"t": table}).scalar()


def purge_plan(session, now=None):
    """
    RG51 : lignes concernees et taille par table. Les durees valent None par defaut :
    rien n'est concerne. Les tables de NEVER_PURGED_TABLES ne sont jamais touchees (RG14).
    """
    from models import RawPoint, SourceObservation

    now = now or datetime.now(timezone.utc)
    plan = []
    if config.RETENTION_RAW_PAYLOAD_DAYS is not None:
        cutoff = now - timedelta(days=config.RETENTION_RAW_PAYLOAD_DAYS)
        n = session.scalar(select(func.count(SourceObservation.id)).where(SourceObservation.collected_at < cutoff))
    else:
        n = 0
    plan.append({"table": "source_observations.raw_payload", "rows": n, "bytes": _table_size(session, "source_observations"),
                 "retention_days": config.RETENTION_RAW_PAYLOAD_DAYS})
    if config.RETENTION_RAW_POINTS_DAYS is not None:
        cutoff = now - timedelta(days=config.RETENTION_RAW_POINTS_DAYS)
        n = session.scalar(select(func.count(RawPoint.id)).where(RawPoint.collected_at < cutoff))
    else:
        n = 0
    plan.append({"table": "raw_points", "rows": n, "bytes": _table_size(session, "raw_points"),
                 "retention_days": config.RETENTION_RAW_POINTS_DAYS})
    outbox = Path(config.OUTBOX_DIR)
    files = [f for f in outbox.glob("*") if f.is_file()] if outbox.exists() else []
    old = []
    if config.RETENTION_OUTBOX_DAYS is not None:
        cutoff = (now - timedelta(days=config.RETENTION_OUTBOX_DAYS)).timestamp()
        old = [f for f in files if f.stat().st_mtime < cutoff]
    plan.append({"table": "data/outbox", "rows": len(old), "bytes": sum(f.stat().st_size for f in files),
                 "retention_days": config.RETENTION_OUTBOX_DAYS})
    for table in config.NEVER_PURGED_TABLES:
        plan.append({"table": table, "rows": 0, "bytes": _table_size(session, table), "retention_days": None,
                     "note": "jamais purgee (RG14)"})
    return plan, old


def apply_raw_retention(session, now=None):
    """RG51 : applique les durees configurees. Ne touche jamais les tables de NEVER_PURGED_TABLES."""
    from sqlalchemy import delete, update

    from models import RawPoint, SourceObservation

    now = now or datetime.now(timezone.utc)
    out = {}
    if config.RETENTION_RAW_PAYLOAD_DAYS is not None:
        cutoff = now - timedelta(days=config.RETENTION_RAW_PAYLOAD_DAYS)
        out["raw_payload_cleared"] = session.execute(update(SourceObservation).where(
            SourceObservation.collected_at < cutoff).values(raw_payload={})).rowcount
    if config.RETENTION_RAW_POINTS_DAYS is not None:
        cutoff = now - timedelta(days=config.RETENTION_RAW_POINTS_DAYS)
        out["raw_points_deleted"] = session.execute(delete(RawPoint).where(RawPoint.collected_at < cutoff)).rowcount
    _plan, old = purge_plan(session, now)
    for f in old:
        f.unlink()
    out["outbox_files_deleted"] = len(old)
    session.commit()
    return out


def purge_main(argv=None):
    import argparse

    p = argparse.ArgumentParser(prog="run.py purge")
    p.add_argument("--dry-run", action="store_true", help="affiche par table les lignes concernees et la taille")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    factory = make_session_factory(init_db(make_engine()))
    with factory() as session:
        if args.dry_run:
            plan, _old = purge_plan(session)
            print("Simulation, rien n'est supprime.")
            for r in plan:
                size = "n/d" if r["bytes"] is None else str(round(r["bytes"] / 1024 / 1024, 2)) + " Mo"
                days = "desactive" if r["retention_days"] is None else str(r["retention_days"]) + " jours"
                print(r["table"].ljust(34) + str(r["rows"]).rjust(9) + " ligne(s)  " + size.rjust(10) + "  " + days
                      + ("  " + r["note"] if r.get("note") else ""))
            return 0
        print({**pipeline.purge_job(factory), **apply_raw_retention(session)})
    return 0


def run_main(argv=None):
    """make run : pipeline complet immediat."""
    import argparse

    p = argparse.ArgumentParser(prog="run.py run")
    p.add_argument("--sources")
    p.add_argument("--trends")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with make_session_factory(init_db(make_engine()))() as session:
        seed(session)
        r = pipeline.run_now(session, requested_by="cli", kind="full",
                             sources=args.sources.split(",") if args.sources else None,
                             trend_ids=args.trends.split(",") if args.trends else None)
        print(json.dumps({"run_id": r.id, "status": r.status.value, "error": r.error,
                          "steps": (r.source_status or {}).get("_steps")}, indent=2, ensure_ascii=False, default=str))
        return 0 if r.status == RunStatus.SUCCESS else 1


def export_main():
    """RG80 : ecrit data/suivi/exports/<date>/ (dossier monte dans Docker) collecte.csv, normalisation.csv, candidats.csv et scores.csv."""
    folder = Path(config.DATA_DIR) / "suivi" / "exports" / date.today().isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    with make_session_factory(init_db(make_engine()))() as session:
        for step in pipeline.EXPORT_STEPS:
            path = folder / (step + ".csv")
            path.write_text(pipeline.export_csv(session, step), encoding="utf-8")
            print(step.ljust(14) + str(path) + " (" + str(path.read_text(encoding="utf-8").count("\n") - 1) + " lignes)")
    return 0


def regles_main():
    """RG81 : valide data/regles.toml, explique en francais simple les regles appliquees, journalise les changements."""
    ok, lines = config.rules_report()
    print("\n".join(lines))
    return 0 if ok else 1


def rapport_main():
    """RG82 : rapport lisible du dernier calcul (etat des sources, termes, candidats, rejets, anomalies)."""
    with make_session_factory(init_db(make_engine()))() as session:
        print(pipeline.run_report(session))
    return 0


def discover_main():
    """RG62 : decouverte immediate de ce qui monte, avec le score des termes promus."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with make_session_factory(init_db(make_engine()))() as session:
        seed(session)
        r = pipeline.run_now(session, requested_by="cli", **pipeline.run_params_for_kind("discover"))
        print(json.dumps({"run_id": r.id, "status": r.status.value, "error": r.error,
                          "decouverte": (r.source_status or {}).get("_trending")}, indent=2, ensure_ascii=False, default=str))
        return 0 if r.status == RunStatus.SUCCESS else 1


def digest_main():
    """make digest : composition des editions de la semaine, apercu ecrit dans data/outbox."""
    import newsletter

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with make_session_factory(init_db(make_engine()))() as session:
        r = pipeline.run_now(session, requested_by="cli_digest", **pipeline.run_params_for_kind("digest"))
        print(json.dumps((r.source_status or {}).get("_digest"), ensure_ascii=False))
        week = newsletter.edition_week(datetime.now(timezone.utc).date())
        out = Path(config.OUTBOX_DIR)
        out.mkdir(parents=True, exist_ok=True)
        for sector, issue in newsletter.latest_issues(session, week).items():
            if issue.html:
                path = out / ("apercu_" + week + "_" + sector + "_v" + str(issue.version) + ".html")
                path.write_text(issue.html, encoding="utf-8")
                print("apercu : " + str(path))
        return 0 if r.status == RunStatus.SUCCESS else 1


def send_main(argv=None):
    """make send : envoi des editions de la semaine. Dry run par defaut (NEWSLETTER_DRY_RUN)."""
    import argparse

    import newsletter

    p = argparse.ArgumentParser(prog="run.py send")
    p.add_argument("--no-dry-run", action="store_true", help="envoi SMTP reel (sinon NEWSLETTER_DRY_RUN)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with make_session_factory(init_db(make_engine()))() as session:
        print(newsletter.send_week(session, dry_run=False if args.no_dry_run else config.NEWSLETTER_DRY_RUN))
    return 0


def doctor(session, now=None):
    """RG50 : base, battement du worker, age du dernier run, taille des donnees, Ollama, parametres A VALIDER."""
    import agent

    now = now or datetime.now(timezone.utc)
    checks = []
    try:
        session.execute(text("SELECT 1"))
        checks.append(("base", True, session.bind.dialect.name))
    except Exception as exc:
        return [("base", False, type(exc).__name__ + " " + str(exc)[:120])]
    snap = pipeline.health_snapshot(session, now)
    beat = snap["worker_last_seen"]
    age = None if beat is None else (now - beat).total_seconds()
    checks.append(("worker", age is not None and age < 5 * config.HEARTBEAT_SECONDS,
                   "aucun battement" if age is None else "dernier battement il y a " + str(int(age)) + " s"))
    run_age = snap["last_success_run_age_hours"]
    checks.append(("dernier run reussi", run_age is not None and run_age <= config.RUN_CATCHUP_HOURS,
                   "aucun" if run_age is None else str(run_age) + " h"))
    from models import RawPoint, SourceObservation

    sizes = {"source_observations": session.scalar(select(func.count(SourceObservation.id))),
             "raw_points": session.scalar(select(func.count(RawPoint.id)))}
    if session.bind.dialect.name == "postgresql":
        sizes["taille_base_mo"] = round(session.execute(text("SELECT pg_database_size(current_database())")).scalar()
                                        / 1024 / 1024, 1)
    checks.append(("taille des donnees", True, json.dumps(sizes)))
    ollama = agent.check_ollama()
    checks.append(("ollama", bool(ollama.get("reachable")) or not ollama.get("enabled"), json.dumps(ollama)))
    checks.append(("parametres A VALIDER", True, str(len(config.PARAMS_A_VALIDER)) + " (config.PARAMS_A_VALIDER)"))
    return checks


def doctor_main():
    logging.basicConfig(level=logging.WARNING)
    with make_session_factory(init_db(make_engine()))() as session:
        checks = doctor(session)
    for name, ok, detail in checks:
        print(("OK   " if ok else "KO   ") + name.ljust(24) + detail)
    return 0 if all(ok for _n, ok, _d in checks) else 1


COMMANDS = {
    "worker": worker_main,
    "scheduler": scheduler_main,
    "seed": seed_main,
    "run": run_main,
    "ingest": ingest_main,
    "digest": digest_main,
    "discover": discover_main,
    "send": send_main,
    "ets-calibrate": ets_calibrate_main,
    "backtest": backtest_main,
    "db-upgrade": db_upgrade_main,
    "create-key": create_key_main,
    "revoke-key": revoke_key_main,
    "purge": purge_main,
    "doctor": doctor_main,
    "export": export_main,
    "regles": regles_main,
    "rapport": rapport_main,
}

ARGV_COMMANDS = {"backtest", "create-key", "revoke-key", "ingest", "purge", "run", "send"}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="Commandes TrendPulse")
    parser.add_argument("command", choices=sorted(COMMANDS))
    args, rest = parser.parse_known_args(argv)
    if args.command in ARGV_COMMANDS:
        return COMMANDS[args.command](rest)
    return COMMANDS[args.command]()


if __name__ == "__main__":
    sys.exit(main() or 0)
