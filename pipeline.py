"""
Pipeline TrendPulse : orchestration des 15 etapes, worker et scheduler, rattrapage
au demarrage et sante (RG50).

Etapes isolees aux noms stables, futures tasks Airflow (task_id identiques) :
  collect, flatten, normalize, discover, score_ets, score_durability, status,
  forecast, score_timing, match_clients, alert, recommend, ideate, narrate, digest
Chaque etape lit et ecrit en base (session, run). Rien ne passe par la memoire
d'une etape a l'autre, donc chaque etape peut etre rejouee seule.
Historique append-only (RG14) : uniquement des INSERT sur les tables d'historique.

Lancement direct : python pipeline.py [--sources gdelt,google_trends] [--skip-collect]
"""

import argparse
import csv
import io
import json
import re
import logging
import statistics
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select, text, update

import agent
import analytics
import collect
import config
import newsletter
import scoring
import trending
from collect import last_closed_week
from models import (
    is_followed,
    AlertStatus, ConfidenceLevel, MaturityStage, RunStatus, SourceStatus, SourceType,
    Alert, CalendarEvent, CaseSeries, Client, ClientMatch, ComparableCase, KnownEvent, Notification, Recommendation,
    RecommendationRecord, TrendCandidate, Narrative, Run, SourceObservation,
    TimingEstimate, Trend, TrendScore, WeeklySignal, AccessLog, ChatMessage, Feedback,
    CreativeIdea, EtsCalibration, EtsScore, Forecast, NewsletterIssue, RawPoint, SystemState,
    TrendStatusHistory, TrendStatusRow, TrendMention, TrendIn, clients_actifs,
)

logger = logging.getLogger("trendpulse.pipeline")

GEO_SOURCES = set(config.GEO_SOURCES)
CATEGORY_SOURCES = {"open_food_facts", "open_beauty_facts"}


def utcnow():
    return datetime.now(timezone.utc)


def _trend_dict(t):
    return {"id": t.id, "label": t.label, "sector": t.sector.value, "category": t.category,
            "query_terms": t.query_terms or {}, "profile": t.profile or {}}


def _client_dict(c):
    return {"id": c.id, "label": c.label, "sector": c.sector.value, "brand_positioning": c.brand_positioning,
            "price_tier": c.price_tier, "brand_values": c.brand_values, "target_segments": c.target_segments,
            "target_age_range": c.target_age_range, "product_categories": c.product_categories,
            "recent_launches": c.recent_launches, "active_markets": c.active_markets,
            "account_size_tier": c.account_size_tier, "strategic_flag": c.strategic_flag,
            "innovation_cycle_months": c.innovation_cycle_months, "next_launch_window": c.next_launch_window,
            "relationship_status": c.relationship_status, "client_data_source": c.client_data_source.value}


def _case_dict(c):
    return {"case_id": c.case_id, "sector": c.sector.value, "target_market": c.target_market,
            "verified": c.verified, "source_url": c.source_url, "observed_delay_months": c.observed_delay_months}


def _signal_dict(s):
    return {"id": s.id, "observation_id": s.observation_id, "market": s.market, "week": s.week,
            "source_type": s.source_type.value, "source_name": s.source_name,
            "volume": s.signal_volume, "data": s.sector_data or {},
            "granularity": s.granularity or "hebdomadaire", "tone_mean": s.tone_mean}


def _run_today(run):
    value = (run.params or {}).get("as_of_date")
    return date.fromisoformat(value) if value else utcnow().date()


def candidate_trend_id(candidate_id):
    """RG44 : identifiant de la tendance qui suit un candidat (memes calculs que les tendances)."""
    return config.CANDIDATE_TREND_PREFIX + str(candidate_id)


def candidate_statuses(session):
    """{trend_id de candidat: statut du candidat}."""
    return {candidate_trend_id(c.id): c.status for c in session.scalars(select(TrendCandidate))}


def _selected_trends(session, run):
    """
    Tendances du run. Les candidats rejetes ne sont plus suivis (RG44). Un candidat
    cree par l'etape discover de ce run n'est suivi qu'a partir de la collecte suivante.
    """
    ids = (run.params or {}).get("trend_ids")
    q = select(Trend).order_by(Trend.id)
    if ids:
        q = q.where(Trend.id.in_(ids))
    cands = {candidate_trend_id(c.id): c for c in session.scalars(select(TrendCandidate))}
    created = set(((run.source_status or {}).get("_discover") or {}).get("created_ids") or [])
    # RG64 : liste fixe ecartee quand elle est coupee. RG76 : un candidat retire n'est plus collecte
    # RG85 : une decouverte n'est collectee que si elle est suivie (surveille, suivi, publie). Le radar RG43 ne change pas
    out = [t for t in session.scalars(q) if is_followed(t) and t.id not in created
           and getattr(cands.get(t.id), "status", None) not in ("rejete", "retire")
           and (t.id not in cands or cands[t.id].grouping != "decouverte" or cands[t.id].status in TRACKED_STATUSES)]
    if ids:
        return out
    # RG76 : au plus DISCOVERY_MAX_TRACKED_PER_NIGHT tendances decouvertes, les plus recemment vues d'abord
    found = [t for t in out if t.origine == "decouverte"]
    if len(found) > config.DISCOVERY_MAX_TRACKED_PER_NIGHT:
        def seen(t):
            c = cands.get(t.id)
            return (c.last_observed or c.first_observed or date.min) if c else (t.detectee_le or date.min)
        keep = {t.id for t in sorted(found, key=lambda t: (seen(t), t.id), reverse=True)[:config.DISCOVERY_MAX_TRACKED_PER_NIGHT]}
        out = [t for t in out if t.origine != "decouverte" or t.id in keep]
    return out


def _collect_markets(collector, trend):
    """
    RG70 : liste de suivi sans YouTube et sur un seul marche Google Trends.
    RG74 : meme regle pour les tendances decouvertes, YouTube sert seulement a la decouverte.
    """
    if collector.name in config.WATCHLIST_EXCLUDED_SOURCES:
        return []
    if collector.name == "google_trends":
        return [config.WATCHLIST_GOOGLE_MARKET]
    return config.MARKETS if collector.geo_capable else [None]


def _load_signals(session, trend_id, as_of):
    start = as_of - timedelta(weeks=config.DURABILITY["window_weeks"] - 1)
    rows = session.scalars(select(WeeklySignal).where(
        WeeklySignal.trend_id == trend_id, WeeklySignal.week >= start, WeeklySignal.week <= as_of))
    return [_signal_dict(s) for s in rows], start


def _load_history(session, trend_id, as_of):
    """Historique complet jusqu'a as_of (la v2 desaisonnalise sur 104 semaines et plus)."""
    rows = session.scalars(select(WeeklySignal).where(WeeklySignal.trend_id == trend_id, WeeklySignal.week <= as_of))
    return [_signal_dict(s) for s in rows]


def _calendar_weeks(session, market):
    """RG23a : semaines couvertes par calendar_events pour un marche (ZZ pour la portee globale)."""
    weeks = set()
    for ev in session.scalars(select(CalendarEvent).where(CalendarEvent.market == (market or config.GLOBAL_MARKET))):
        d = ev.date_start
        while d <= ev.date_end:
            weeks.add(collect.week_start(d))
            d += timedelta(days=1)
    return weeks


def parse_partial_date(value):
    """Date des cas comparables : AAAA-MM-JJ, AAAA-MM (premier du mois) ou None. L'annee seule est trop imprecise."""
    value = (value or "").strip()
    parts = value.split("-")
    try:
        if len(parts) == 3:
            return date.fromisoformat(value)
        if len(parts) == 2:
            return date(int(parts[0]), int(parts[1]), 1)
    except ValueError:
        return None
    return None


def fill_case_series(session, today, collector):
    """
    RG26 : historique Google Trends des cas verifies, collecte une seule fois
    par cas (case_series append-only). Fenetre de 26 semaines avant le premier
    signal, 5 ans au plus (granularite hebdomadaire de Google Trends).
    """
    done = {"collected": [], "skipped": [], "errors": []}
    for case in session.scalars(select(ComparableCase).where(ComparableCase.verified.is_(True))):
        if session.scalar(select(func.count(CaseSeries.id)).where(CaseSeries.case_id == case.case_id)):
            done["skipped"].append(case.case_id)
            continue
        first = parse_partial_date(case.first_signal_date)
        if first is None or parse_partial_date(case.mainstream_date) is None:
            done["skipped"].append(case.case_id)
            continue
        since = first - timedelta(weeks=26)
        until = min(since + timedelta(weeks=260), today)
        geo = case.target_market if case.target_market and case.target_market != config.GLOBAL_MARKET else None
        trend = {"id": "case_" + case.case_id, "sector": case.sector.value,
                 "query_terms": {"google_trends": [case.case_label.lower()]}}
        res = collector.safe_collect(trend, geo, since, until)
        if res["status"] != "success":
            done["errors"].append(case.case_id + " : " + str(res.get("error")))
            continue
        rows = collect._norm_google(res["payload"], {"market": geo or config.GLOBAL_MARKET}, until + timedelta(days=1))
        for r in rows:
            session.add(CaseSeries(case_id=case.case_id, market=r["market"], week=r["week"], value=r["volume"]))
        done["collected"].append(case.case_id)
    session.commit()
    return done


def _case_series(session, sector):
    """Series des cas verifies du secteur, pour les analogues DTW."""
    out = []
    for case in session.scalars(select(ComparableCase).where(ComparableCase.verified.is_(True),
                                                             ComparableCase.sector == sector)):
        rows = list(session.scalars(select(CaseSeries).where(CaseSeries.case_id == case.case_id).order_by(CaseSeries.week)))
        if rows:
            out.append({"case_id": case.case_id, "label": case.case_label, "weeks": [r.week for r in rows],
                        "values": [r.value for r in rows], "first_signal_date": parse_partial_date(case.first_signal_date),
                        "mainstream_date": parse_partial_date(case.mainstream_date)})
    return out


def _events(session, trend_id):
    return [{"market": e.market, "event_date": e.event_date, "event_label": e.event_label}
            for e in session.scalars(select(KnownEvent).where(KnownEvent.trend_id == trend_id))]


def _cases(session):
    return [_case_dict(c) for c in session.scalars(select(ComparableCase))]


def tracked_markets(signals):
    """Marches suivis (config.MARKETS) presents dans les signaux. La diffusion globale compte tous les pays."""
    return sorted({s["market"] for s in signals if s["market"] in config.MARKETS})


def _weeks(start, end):
    out = []
    w = start
    while w <= end:
        out.append(w)
        w += timedelta(days=7)
    return out


# ---------------------------------------------------------------------------
# 1. collect
# ---------------------------------------------------------------------------


def get_state(session, key):
    row = session.get(SystemState, key)
    return row.value if row else None


def set_state(session, key, value):
    """RG50 : system_state (cle, valeur, date). Commit par l'appelant."""
    row = session.get(SystemState, key)
    if row is None:
        session.add(SystemState(key=key, value=value, updated_at=utcnow()))
    else:
        row.value, row.updated_at = value, utcnow()


def _prepare_collector(session, collector, today):
    """Etat technique pose avant la collecte : budget YouTube du jour, semaines YouTube deja collectees."""
    if collector.name != "youtube":
        return
    used = (get_state(session, "youtube_units:" + today.isoformat()) or {}).get("used", 0)
    collector.budget = collect.QuotaBudget(config.YOUTUBE["daily_units"], used, config.YOUTUBE["stop_ratio"])
    known = defaultdict(set)
    for trend_id, market, d in session.execute(select(RawPoint.trend_id, RawPoint.market, RawPoint.point_date).where(
            RawPoint.source_name == "youtube", RawPoint.value.is_not(None))):
        known[(trend_id, market)].add(d.isoformat())
    collector.known_weeks = dict(known)


def _finish_collector(session, collector, today):
    if collector.name == "youtube":
        set_state(session, "youtube_units:" + today.isoformat(), {"used": collector.budget.used})


def step_collect(session, run, today):
    params = run.params or {}
    # RG60 : l'historique d'un terme promu peut remonter plus loin
    since = today - timedelta(weeks=params.get("lookback_weeks") or config.COLLECT_LOOKBACK_WEEKS)
    trends = _selected_trends(session, run)
    status = dict(run.source_status or {})
    for name in collect.disabled_source_names(params.get("sources")):
        status[name] = {"state": SourceStatus.disabled.value}
    for collector in collect.enabled_collectors(params.get("sources")):
        summary = {"state": "done", "success": 0, "error": 0, "not_applicable": 0, "requests": 0, "errors": []}
        _prepare_collector(session, collector, today)
        stopped = None
        for trend in trends:
            td = _trend_dict(trend)
            if td["sector"] not in collector.sectors:
                continue
            markets = _collect_markets(collector, trend)
            if not markets:
                continue
            for market in markets:
                if stopped:
                    # RG52, RG53 : source bloquee ou quota atteint, aucun nouvel essai pendant ce run
                    res = collector.result(td, market, stopped[0], error=stopped[1])
                else:
                    res = collector.safe_collect(td, market, since, today)
                    if res["status"] in (SourceStatus.bloquee.value, SourceStatus.quota.value):
                        stopped = (SourceStatus(res["status"]), "source arretee pour ce run : " + str(res.get("error")))
                session.add(SourceObservation(
                    run_id=run.id, trend_id=td["id"], source_type=SourceType(res["source_type"]), source_name=res["source_name"],
                    source_url=res.get("source_url"), market=res["market"],
                    collected_at=datetime.fromisoformat(res["collected_at"]), status=SourceStatus(res["status"]),
                    error=res.get("error"), content_hash=collect.content_hash(res["payload"]),
                    raw_payload=res["payload"],
                ))
                summary[res["status"]] = summary.get(res["status"], 0) + 1
                summary["requests"] += res.get("request_count", 0)
                if res.get("error") and len(summary["errors"]) < 5:
                    summary["errors"].append(td["id"] + "/" + res["market"] + " : " + res["error"])
        if summary["success"] == 0 and summary["error"] > 0:
            summary["state"] = "failed"
        if stopped:
            summary["state"] = stopped[0].value
        _finish_collector(session, collector, today)
        status[collector.name] = summary
        logger.info("collect | %s | %s", collector.name, {k: v for k, v in summary.items() if k != "errors"})
        session.commit()
        if collector.name == "google_trends":
            status["_case_series"] = fill_case_series(session, today, collector)
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# 2. normalize
# ---------------------------------------------------------------------------


def step_normalize(session, run, today):
    obs_rows = session.scalars(select(SourceObservation).where(
        SourceObservation.run_id == run.id, SourceObservation.status == SourceStatus.success))
    trends = {t.id: _trend_dict(t) for t in session.scalars(select(Trend))}
    inserted = skipped = 0
    for obs in obs_rows:
        trend = trends[obs.trend_id]
        payload = obs.raw_payload
        if obs.source_name == "rss_trade_press":
            # Les flux ne gardent que les derniers articles : fusion avec les collectes precedentes
            history = session.scalars(select(SourceObservation.raw_payload).where(
                SourceObservation.trend_id == obs.trend_id, SourceObservation.source_name == "rss_trade_press",
                SourceObservation.status == SourceStatus.success, SourceObservation.id <= obs.id))
            payload = collect.merge_rss_payloads(list(history))
        obs_dict = {"id": obs.id, "source_name": obs.source_name, "source_url": obs.source_url,
                    "market": obs.market, "status": obs.status.value, "raw_payload": payload}
        signals = collect.normalize_observation(obs_dict, trend, _events(session, obs.trend_id), today)
        if not signals:
            continue
        names = {sig.source_name for sig in signals}
        existing = set(session.execute(select(WeeklySignal.source_name, WeeklySignal.market, WeeklySignal.week).where(
            WeeklySignal.trend_id == obs.trend_id, WeeklySignal.source_name.in_(names))).all())
        for sig in signals:
            key = (sig.source_name, sig.market, sig.week)
            if key in existing:
                # Semaine deja ecrite : jamais de mise a jour (RG14)
                skipped += 1
                continue
            existing.add(key)
            session.add(WeeklySignal(**sig.model_dump()))
            inserted += 1
        session.commit()
    status = dict(run.source_status or {})
    status["_normalize"] = {"inserted": inserted, "skipped_existing_weeks": skipped}
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# discover (RG44, apres normalize)
# ---------------------------------------------------------------------------


def _raw_rows(session, trend_id=None, sources=None, run_id=None):
    q = select(RawPoint)
    if trend_id is not None:
        q = q.where(RawPoint.trend_id == trend_id)
    if sources:
        q = q.where(RawPoint.source_name.in_(sources))
    if run_id is not None:
        q = q.where(RawPoint.run_id == run_id)
    return [{"observation_id": r.observation_id, "run_id": r.run_id, "trend_id": r.trend_id,
             "source_name": r.source_name, "market": r.market, "series": r.series, "point_date": r.point_date,
             "metric": r.metric, "value": r.value, "attrs": r.attrs or {}} for r in session.scalars(q)]


def _ensure_candidate_trend(session, cand):
    """RG44 : un candidat suivi devient une tendance cand_<id> aux termes de recherche generiques."""
    tid = candidate_trend_id(cand.id)
    if session.get(Trend, tid) is not None:
        return None
    term = cand.ngram
    # RG44 : libelle = terme d'origine (display_term), recherches sur la forme normalisee
    # RG74 : mesuree par Wikipedia (pages ajoutees a la promotion), GDELT et Google Trends, jamais par YouTube
    # query_terms avant RG74 : google_trends, gdelt, rss_trade_press, youtube, pinterest_trends et Open Facts
    session.add(Trend(id=tid, label=cand.display_term or term, sector=cand.sector, category="radar", to_confirm=True,
                      notes="candidat radar RG44, a valider par un admin",
                      origine="decouverte", detectee_le=cand.first_observed or utcnow().date(),
                      query_terms={"google_trends": [term], "gdelt": [term]},
                      profile={"estimated": True}))
    return tid


def step_discover(session, run, today):
    """
    RG44, RG71 : un seul systeme de decouverte (ancien radar RG44 et decouverte RG57 fusionnes). Pipeline A
    chaque jour (recherche et contenu), pipeline B le jour CATALOGUE_WEEKDAY (Open Facts, enrichissement).
    Le calcul "historique" charge seulement l'historique des termes promus (RG68).
    """
    if (run.params or {}).get("kind") == "historique":      # RG68
        step_history(session, run, today)
        return
    step_trending(session, run, today)


# ---------------------------------------------------------------------------
# RG60 decouverte : enregistrement, score de buzz, promotion (RG57 a RG59 dans trending.py)
# ---------------------------------------------------------------------------


def _watchlist_terms(session):
    """Termes de la liste de surveillance : deja suivis, jamais redecouverts.
    RG70 : les termes de la liste de validation sont toujours exclus, ils ne comptent jamais comme decouvertes."""
    if config.WATCHLIST_ENABLED:
        q = select(Trend).where(or_(Trend.origine.is_(None), Trend.origine != "decouverte"))
    else:      # RG64 : la decouverte peut alors retrouver les termes de la liste de suivi elle-meme
        q = select(Trend).where(Trend.origine == "validation")
    terms = []
    for t in session.scalars(q):
        terms.append(t.label)
        for values in (t.query_terms or {}).values():
            terms += [v if isinstance(v, str) else v.get("article", "") for v in values or []]
    return terms


def _record_cluster(session, run, today, cluster, by_ngram):
    """RG60 : candidat cree ou mis a jour, mentions ajoutees une seule fois (RG14)."""
    keys = [cluster["term"]] + [analytics.normalize_term(m["term"]) for m in cluster["mentions"]]
    cand = next((by_ngram[k] for k in keys if k in by_ngram), None)
    created = cand is None
    if created:
        cand = TrendCandidate(ngram=cluster["term"][:120], display_term=cluster["display"][:120], sector=cluster["sector"],
                              recent_count=len(cluster["mentions"]), baseline_count=0, rise_ratio=cluster["ratio"],
                              sources=cluster["sources"], status="candidat", grouping="decouverte", first_observed=today)
        session.add(cand)
        session.flush()
        by_ngram[cand.ngram] = cand
    seen = {(m.source, m.market, m.observed_on, m.ref) for m in session.scalars(
        select(TrendMention).where(TrendMention.candidate_id == cand.id))}
    for m in cluster["mentions"]:
        day = date.fromisoformat(m["date"])
        key = (m["source"], m["market"], day, m["ref"])
        if key in seen:
            continue
        seen.add(key)
        session.add(TrendMention(candidate_id=cand.id, run_id=run.id, source=m["source"], market=m["market"],
                                 observed_on=day, value=m["value"], rank=m["rank"], ratio=m["ratio"], ref=m["ref"],
                                 brand_count=m.get("brands")))
    session.flush()
    cand.first_observed = cand.first_observed or today
    cand.last_observed = today
    return cand, created


def _score_candidate(session, cand, today, history_start):
    """RG59 : score sur les mentions de la fenetre. Nouveaute null tant que le journal est trop court."""
    mentions = list(session.scalars(select(TrendMention).where(TrendMention.candidate_id == cand.id)))
    window = [m for m in mentions if m.observed_on >= today - timedelta(days=config.DISCOVERY_WINDOW_DAYS)]
    families = {config.DISCOVERY_SOURCE_FAMILY.get(m.source, m.source) for m in window}
    new = None
    if history_start and history_start <= today - timedelta(days=config.DISCOVERY_NOVELTY_MIN_DAYS):
        old = today - timedelta(days=config.DISCOVERY_NOVELTY_RECENT_DAYS)
        oldest = today - timedelta(days=config.DISCOVERY_NOVELTY_DAYS)
        new = not any(oldest <= m.observed_on < old for m in mentions)
    ranks = [m.rank for m in window if m.rank]
    ratios = [m.ratio for m in window if m.ratio is not None]
    cand.sources = sorted({m.source for m in window}) or cand.sources
    cand.n_sources = len(families) or None
    cand.buzz_score = trending.buzz_score(len(families), min(ranks) if ranks else None, max(ratios) if ratios else None, new)


def _promotable(cand):
    """
    RG65 : une promotion exige un signal produit ou recherche (source creatrice) et au moins une autre
    famille de source. cand.sources contient les sources de la fenetre (voir _score_candidate).
    """
    sources = set(cand.sources or [])
    families = {config.DISCOVERY_SOURCE_FAMILY.get(s, s) for s in sources}
    return bool(sources & set(config.DISCOVERY_CREATOR_SOURCES)) and len(families) >= config.DISCOVERY_PROMOTE_MIN_FAMILIES


# ---------------------------------------------------------------------------
# RG74 et RG75 : fichier des tendances decouvertes (data/suivi/tendances_decouvertes.json)
# ---------------------------------------------------------------------------


def name_variants(text):
    """RG74 : formes comparees pour eviter les doublons (normalisee, parentheses, sans "note olfactive")."""
    out = set()
    raw = str(text or "")
    parts = [raw] + re.findall(r"\(([^)]*)\)", raw) + [re.sub(r"\([^)]*\)", " ", raw)]
    for part in parts:
        norm = analytics.normalize_term(part)
        if norm:
            out.add(norm)
            out.add(re.sub(r"^note olfactive ", "", norm))
    return {v for v in out if v}


def _trend_variants(trend):
    out = name_variants(trend.label)
    for values in (trend.query_terms or {}).values():
        for v in values or []:
            out |= name_variants(v if isinstance(v, str) else v.get("article", ""))
    return out


def load_discovered():
    path = Path(config.DISCOVERED_TRENDS_PATH)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("tendances", [])


def _save_discovered(entries):
    path = Path(config.DISCOVERED_TRENDS_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"note": "Ecrit par la decouverte (RG74). Une tendance rejetee dans la file de relecture est retiree (RG75).",
               "tendances": entries}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def discovered_trends_in():
    """RG74 : entrees du fichier sous forme de TrendIn (origine decouverte), lues avec data/seed/trends.json."""
    out = []
    for e in load_discovered():
        term = analytics.normalize_term(e["nom"])
        out.append(TrendIn(id=e["id"], label=e["nom"], sector=e["secteur"], category="decouverte", to_confirm=True,
                           notes="tendance decouverte, statut " + str(e.get("statut")), origine="decouverte",
                           query_terms={"google_trends": [term], "gdelt": [term]}))
    return out


def record_discovered(session, cand, trend_id, today, status="suivi"):
    """
    RG74 : une tendance promue absente des 18 de data/seed/trends.json et du fichier est ajoutee au fichier,
    statut a_valider. Retourne True si une entree a ete ajoutee.
    """
    variants = name_variants(cand.display_term or cand.ngram) | name_variants(cand.ngram)
    for t in session.scalars(select(Trend).where(or_(Trend.origine.is_(None), Trend.origine != "decouverte"))):
        if variants & _trend_variants(t):
            return False
    entries = load_discovered()
    for e in entries:
        if e["id"] == trend_id or variants & name_variants(e["nom"]):
            return False
    sources = sorted(set(cand.sources or []))
    entries.append({"id": trend_id, "nom": cand.display_term or cand.ngram, "secteur": cand.sector,
                    "origine": "decouverte", "date_decouverte": today.isoformat(), "sources": sources,
                    "familles": sorted({config.DISCOVERY_SOURCE_FAMILY.get(s, s) for s in sources}),
                    "statut": "a_valider",
                    # RG85 : suivie sur son score de buzz (surveille) ou confirmee (suivi)
                    "suivi_par": "score_buzz" if status == "surveille" else "confirmation",
                    "score_buzz": cand.buzz_score})
    _save_discovered(entries)
    return True


def _set_discovered_status(trend_id, status):
    entries = load_discovered()
    for e in entries:
        if e["id"] == trend_id:
            e["statut"] = status
            _save_discovered(entries)
            return


def reject_discovered(cand, motif=None):
    """RG75 : rejet en relecture. Retire l'entree du fichier et ajoute le terme a la liste d'exclusion (radar_stoplist.txt).
    Rien n'est efface en base : l'historique de la tendance reste."""
    tid = candidate_trend_id(cand.id)
    variants = name_variants(cand.display_term or cand.ngram) | name_variants(cand.ngram)
    entries = load_discovered()
    kept = [e for e in entries if e["id"] != tid and not (variants & name_variants(e["nom"]))]
    if len(kept) != len(entries):
        _save_discovered(kept)
    # RG77 : un rejet "marque" alimente data/marques_exclues.txt, les autres la liste d'exclusion du radar
    brand = motif == "marque"
    path = Path(config.BRANDS_EXCLUDED_PATH if brand else config.RADAR_STOPLIST_PATH)
    term = analytics.normalize_term(cand.ngram)
    known = analytics.load_brands() if brand else analytics.load_stoplist()
    if term and term not in known:
        with path.open("a", encoding="utf-8") as f:
            f.write(("\n" if path.exists() and not path.read_text(encoding="utf-8").endswith("\n") else "")
                    + "# rejet relecture " + utcnow().date().isoformat() + "\n" + term + "\n")


# ---------------------------------------------------------------------------
# RG79 : file de relecture et transparence des candidats
# ---------------------------------------------------------------------------


def _append_jsonl(path, entry):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def _read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def record_review(cand, action, key_id=None, **details):
    """RG79 : chaque decision de relecture est ecrite avec sa date dans data/suivi/journal_relecture.jsonl."""
    _append_jsonl(config.REVIEW_JOURNAL_PATH, {"date": utcnow().isoformat(timespec="seconds"), "candidat_id": cand.id,
                                               "terme": cand.display_term or cand.ngram, "action": action, "cle": key_id,
                                               **{k: v for k, v in details.items() if v is not None}})


def review_decisions():
    """{candidat_id: [decisions]} depuis le journal de relecture."""
    out = defaultdict(list)
    for e in _read_jsonl(config.REVIEW_JOURNAL_PATH):
        out[e.get("candidat_id")].append(e)
    return out


def apply_review(session, cand, body, key_id=None):
    """RG79 : renommer, fusionner, changer de secteur ou noter. approve et reject restent dans api.patch_candidate."""
    if body.action == "rename":
        old = cand.display_term or cand.ngram
        cand.display_term = body.nouveau_nom.strip()
        trend = session.get(Trend, candidate_trend_id(cand.id))
        if trend is not None:
            trend.label = cand.display_term
        entries = load_discovered()
        for e in entries:
            if e["id"] == candidate_trend_id(cand.id):
                e["nom"] = cand.display_term
                _save_discovered(entries)
                break
        record_review(cand, "rename", key_id, ancien_nom=old, nouveau_nom=cand.display_term, note=body.note)
    elif body.action == "merge":
        target = session.get(TrendCandidate, body.fusion_avec) if body.fusion_avec else None
        if target is None or target.id == cand.id:
            raise ValueError("candidat cible de la fusion inconnu")
        # RG14 : aucune mention n'est deplacee ni effacee, le candidat fusionne reste lisible
        cand.status = "fusionne"
        cand.group_label = target.ngram
        target.sources = sorted(set(target.sources or []) | set(cand.sources or []))
        reject_discovered_entry(candidate_trend_id(cand.id))
        record_review(cand, "merge", key_id, fusion_avec=target.id, terme_cible=target.display_term or target.ngram,
                      note=body.note)
    elif body.action == "sector":
        if body.sector is None:
            raise ValueError("secteur requis")
        old = cand.sector
        cand.sector = body.sector.value
        trend = session.get(Trend, candidate_trend_id(cand.id))
        if trend is not None:
            trend.sector = body.sector.value
        record_review(cand, "sector", key_id, ancien_secteur=old, nouveau_secteur=cand.sector, note=body.note)
    elif body.action == "note":
        record_review(cand, "note", key_id, note=body.note)


def reject_discovered_entry(trend_id):
    entries = load_discovered()
    kept = [e for e in entries if e["id"] != trend_id]
    if len(kept) != len(entries):
        _save_discovered(kept)


def candidate_reason(cand, families):
    """RG79 : raison lisible du statut (promotion, refus, attente), d'apres les regles RG60, RG65, RG76."""
    sources = set(cand.sources or [])
    creators = sources & set(config.DISCOVERY_CREATOR_SOURCES)
    if cand.status == "rejete":
        return "Rejete : refuse en relecture, ou jamais confirme en " + str(config.DISCOVERY_EXPIRE_WEEKS) + " semaines."
    if cand.status == "retire":
        return ("Retire du suivi : aucun signal depuis " + str(config.DISCOVERY_NO_SIGNAL_WEEKS)
                + " semaines. Historique conserve.")
    if cand.status == "fusionne":
        return "Fusionne avec " + str(cand.group_label) + " en relecture."
    if cand.status == "surveille":
        return ("Suivie : score de buzz " + str(cand.buzz_score) + " au-dessus de " + str(config.DISCOVERY_TRACK_MIN)
                + ", calculee comme les tendances officielles. Pas encore confirmee (il faut plus de "
                + str(config.DISCOVERY_PROMOTE_MIN) + " et " + str(config.DISCOVERY_PROMOTE_MIN_FAMILIES) + " familles de sources).")
    if cand.status in ("suivi", "publie"):
        return ("Promu : signal de recherche ou de contenu (" + ", ".join(sorted(creators)) + ") confirme par "
                + str(len(families)) + " familles de sources (" + ", ".join(sorted(families)) + ")"
                + (", valide en relecture." if cand.status == "publie" else ", en attente de relecture."))
    if not creators:
        return "En attente : aucune source de recherche ou de contenu, une confirmation seule ne suffit pas."
    if len(families) < config.DISCOVERY_PROMOTE_MIN_FAMILIES:
        return ("En attente : une seule famille de sources (" + ", ".join(sorted(families))
                + "), il en faut " + str(config.DISCOVERY_PROMOTE_MIN_FAMILIES) + ".")
    if cand.buzz_score is None:
        return "En attente : score de buzz non calculable (rang et hausse inconnus)."
    if cand.buzz_score <= config.DISCOVERY_PROMOTE_MIN:
        return ("En attente : score de buzz " + str(cand.buzz_score) + " sous le seuil de promotion "
                + str(config.DISCOVERY_PROMOTE_MIN) + ".")
    return "En attente : promotion limitee a " + str(config.DISCOVERY_MAX_NEW_PER_RUN) + " termes par calcul."


def candidate_transparency(session, cands):
    """RG79 : {candidat_id: champs de transparence} (familles, signaux bruts, raison, decisions)."""
    ids = [c.id for c in cands]
    mentions = defaultdict(list)
    if ids:
        for m in session.scalars(select(TrendMention).where(TrendMention.candidate_id.in_(ids))
                                 .order_by(TrendMention.observed_on.desc(), TrendMention.id.desc())):
            mentions[m.candidate_id].append(m)
    decisions = review_decisions()
    index, brands = concept_index(session), known_brands()      # RG87
    out = {}
    for c in cands:
        ms = mentions.get(c.id, [])
        families = sorted({config.DISCOVERY_SOURCE_FAMILY.get(s, s) for s in (c.sources or [])})
        out[c.id] = {
            "familles": families,
            "signaux": [{"source": m.source, "famille": config.DISCOVERY_SOURCE_FAMILY.get(m.source, m.source),
                         "date": m.observed_on.isoformat(), "marche": m.market, "valeur_brute": m.value, "rang": m.rank,
                         "hausse": m.ratio, "marques": m.brand_count, "reference": m.ref}
                        for m in ms[:config.REVIEW_MAX_SIGNALS]],
            "raison": candidate_reason(c, families),
            "decisions": decisions.get(c.id, []),
            **discovery_meta(c.display_term or c.ngram, c.sector, index, brands),
        }
    return out


def retire_silent(session, today):
    """RG76 : une tendance decouverte sans mention ni signal mesure depuis DISCOVERY_NO_SIGNAL_WEEKS sort du suivi
    (statut retire). Son historique reste en base. Retourne les identifiants retires."""
    limit = today - timedelta(weeks=config.DISCOVERY_NO_SIGNAL_WEEKS)
    retired = []
    for cand in session.scalars(select(TrendCandidate).where(TrendCandidate.grouping == "decouverte",
                                                             TrendCandidate.status.in_(["surveille", "suivi", "publie"]))):
        tid = candidate_trend_id(cand.id)
        signal_week = session.scalar(select(func.max(WeeklySignal.week)).where(
            WeeklySignal.trend_id == tid, WeeklySignal.signal_volume > 0))
        last = max([d for d in (cand.last_observed, signal_week, cand.first_observed) if d], default=None)
        if last is not None and last < limit:
            cand.status = "retire"
            _set_discovered_status(tid, "retire_sans_signal")
            retired.append(tid)
    return retired


def _promote(session, cand, today, status="suivi"):
    """RG60 : le candidat devient une tendance suivie d'origine decouverte. La publication reste a un admin (RG44).
    RG85 : status="surveille" pour une decouverte suivie sur son seul score de buzz, avant confirmation."""
    cand.status = status
    tid = _ensure_candidate_trend(session, cand) or candidate_trend_id(cand.id)
    session.flush()
    trend = session.get(Trend, tid)
    trend.origine, trend.detectee_le = "decouverte", today
    wiki = [m.ref for m in session.scalars(select(TrendMention).where(
        TrendMention.candidate_id == cand.id, TrendMention.source == "wikipedia_top"))]
    if wiki:
        pages = [dict(zip(("project", "article"), ref.split("/", 1))) for ref in sorted(set(wiki))]
        trend.query_terms = {**trend.query_terms, "wikipedia_pageviews": pages}
    if not record_discovered(session, cand, tid, today, status) and status == "suivi":      # RG74, RG85
        entries = load_discovered()
        for e in entries:
            if e["id"] == tid and e.get("suivi_par") == "score_buzz":
                e["suivi_par"] = "confirmation"           # une decouverte suivie vient d'etre confirmee
                _save_discovered(entries)
                break
    return tid


TRACKED_STATUSES = ("surveille", "suivi", "publie")


def known_brands(path=None):
    """RG87 : {forme normalisee: nom affiche} depuis data/marques_connues.txt ("Nom | variante"), plus les marques
    exclues. Sert a l'attribution seulement."""
    out = {}
    p = Path(path or config.BRANDS_KNOWN_PATH)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            names = [x.strip() for x in line.split("#", 1)[0].split("|") if x.strip()]
            for n in names:
                norm = analytics.normalize_term(n)
                if norm:
                    out.setdefault(norm, names[0])
    for norm in analytics.load_brands():
        out.setdefault(norm, norm.title())
    return out


def concept_index(session):
    """RG87 : {forme normalisee: [(tendance_id, libelle, secteur)]} des tendances officielles et de validation,
    puis des graines de requetes (sans tendance)."""
    idx = defaultdict(list)
    for t in session.scalars(select(Trend).where(or_(Trend.origine.is_(None), Trend.origine != "decouverte"))):
        sector = getattr(t.sector, "value", t.sector)
        for v in name_variants(t.label) | {analytics.normalize_term(q) for q in (t.query_terms or {}).get("google_trends", [])}:
            if v and len(v) >= 3:
                idx[v].append((t.id, t.label, sector))
    for sector, seeds in config.DISCOVERY_SEEDS.items():
        for s in seeds:
            v = analytics.normalize_term(s)
            if v and not idx.get(v):
                idx[v].append((None, s, sector))
    return idx


def discovery_meta(term, sector, index, brands):
    """RG87 : concept parent (meme secteur d'abord, forme la plus longue, tendance plutot que graine) et marque."""
    norm = analytics.normalize_term(term)
    hits = [(v, e) for v, entries in index.items() if analytics.contains_any(norm, [v]) for e in entries]
    parent = max(hits, key=lambda h: (h[1][2] == sector, h[1][0] is not None, len(h[0])))[1] if hits else None
    found = [n for n in brands if analytics.contains_any(norm, [n])]
    return {"parent_trend": parent[1] if parent else None, "parent_trend_id": parent[0] if parent else None,
            "marque": brands[max(found, key=len)] if found else None}


def analysis_ready(session, trend_ids):
    """RG88 : tendances qui ont deja une analyse IA rattachee a l'un de leurs scores."""
    if not trend_ids:
        return set()
    scores = dict(session.execute(select(TrendScore.id, TrendScore.trend_id).where(TrendScore.trend_id.in_(trend_ids))).all())
    if not scores:
        return set()
    done = session.scalars(select(Narrative.entity_id).where(Narrative.entity_type == "trend_score",
                                                             Narrative.entity_id.in_([str(i) for i in scores])))
    return {scores[int(i)] for i in done}


def analyse_discoveries(session, run, today):
    """
    RG88 : a chaque calcul, analyse courte de DISCOVERY_ANALYSIS_PER_RUN decouvertes suivies au plus, les mieux
    notees sans analyse d'abord. Redaction existante (agent.summarize_trend) : lecture seule, aucun SQL genere,
    controle RG18 des chiffres, modele de repli si le LLM echoue. Rattachee au dernier score de la tendance,
    donc lue par la fiche (GET /api/trends/{id}, champ narrative). Une erreur n'arrete jamais le calcul.
    """
    cands = list(session.scalars(select(TrendCandidate).where(TrendCandidate.grouping == "decouverte",
                                                              TrendCandidate.status.in_(TRACKED_STATUSES))))
    ids = {candidate_trend_id(c.id): c for c in cands}
    ready = analysis_ready(session, list(ids))
    todo = sorted((c for t, c in ids.items() if t not in ready), key=lambda c: (-(c.buzz_score or 0), c.id))
    done, as_of = [], last_closed_week(today)
    for cand in todo[:config.DISCOVERY_ANALYSIS_PER_RUN]:
        tid = candidate_trend_id(cand.id)
        ts = session.scalar(select(TrendScore).where(TrendScore.trend_id == tid).order_by(TrendScore.id.desc()).limit(1))
        trend = session.get(Trend, tid)
        if ts is None or trend is None:
            continue                       # pas encore de score : l'analyse reste en attente
        try:
            out = agent.summarize_trend({
                "trend": _trend_dict(trend), "classification": ts.classification, "missing": ts.missing_criteria,
                "penalty": (ts.criteria or {}).get("_penalite", {}).get("value"),
                "active_types": (ts.criteria or {}).get("diversite", {}).get("detail", {}).get("active_types", []),
                "observation_weeks": (ts.criteria or {}).get("_confiance", {}).get("inputs", {}).get("observation_weeks"),
                "evidence": build_evidence(session, tid, as_of),
            })
            session.add(Narrative(entity_type="trend_score", entity_id=str(ts.id), origin=out.origin,
                                  model=out.model, content=out.content))
            session.commit()
            done.append(tid)
        except Exception:                  # noqa: BLE001 : RG88, jamais de plantage du calcul
            session.rollback()
            logger.exception("analyse IA de %s non ecrite", tid)
    return done


def _excluded_term(cand, stoplist, brands):
    """RG85 : un terme des listes d'exclusion (mots entiers, marques) ou une requete de bruit n'est jamais suivi."""
    terms = {analytics.normalize_term(cand.display_term or cand.ngram), analytics.normalize_term(cand.ngram)}
    return any(t in stoplist or analytics.is_noise_query(t) or analytics.contains_any(t, brands) for t in terms)


def track_discoveries(session, cands, today):
    """
    RG85 : une decouverte dont le score de buzz depasse DISCOVERY_TRACK_MIN entre dans les tendances suivies
    (statut surveille, tendance cand_<id>, entree dans tendances_decouvertes.json), avec les memes calculs que
    les officielles. Au plus DISCOVERY_TRACK_NEW_PER_NIGHT nouvelles par jour et RADAR_MAX_TRACKED en tout.
    Score de DISCOVERY_TRACK_MIN ou moins : rien ne change, le candidat reste au radar.
    """
    stoplist, brands = analytics.load_stoplist(), analytics.load_brands()
    total = session.scalar(select(func.count()).select_from(TrendCandidate).where(
        TrendCandidate.grouping == "decouverte", TrendCandidate.status.in_(TRACKED_STATUSES))) or 0
    today_new = sum(1 for e in load_discovered() if e.get("suivi_par") == "score_buzz"
                    and e.get("date_decouverte") == today.isoformat())
    room = max(0, min(config.DISCOVERY_TRACK_NEW_PER_NIGHT - today_new, config.RADAR_MAX_TRACKED - total))
    eligible = sorted((c for c in cands if c.grouping == "decouverte" and c.status == "candidat"
                       and c.sector != config.RADAR_UNCLASSIFIED and c.buzz_score is not None
                       and c.buzz_score > config.DISCOVERY_TRACK_MIN and not _excluded_term(c, stoplist, brands)),
                      key=lambda c: (-c.buzz_score, c.id))
    return [_promote(session, c, today, status="surveille") for c in eligible[:room]]


def _backfill(session, run, today, trend_ids, sources):
    """RG60 : historique des termes promus (Wikipedia depuis 2015, Google Trends en hebdomadaire) puis normalisation."""
    params, status = dict(run.params or {}), dict(run.source_status or {})
    weeks = (today - date.fromisoformat(config.DISCOVERY_WIKI_HISTORY_START)).days // 7
    errors = []
    for source, lookback in (("wikipedia_pageviews", weeks), ("google_trends", None)):
        if source not in sources or source not in config.ENABLED_SOURCES:
            continue
        try:
            run.params = {**params, "trend_ids": trend_ids, "sources": [source], "lookback_weeks": lookback}
            run.source_status = {}
            step_collect(session, run, today)
        except Exception as exc:          # RG16 : un historique manquant n'arrete pas le run
            session.rollback()
            errors.append(source + " " + type(exc).__name__ + " " + str(exc)[:100])
    try:
        run.params, run.source_status = params, {}
        collect.step_flatten(session, run, today)
        step_normalize(session, run, today)
    finally:
        run.params, run.source_status = params, status
        session.commit()
    return errors


def step_history(session, run, today):
    """RG68 : historique Google Trends des tendances promues, calcul de type "historique" (appele par step_discover)."""
    params = run.params or {}
    if not params.get("trend_ids"):
        return
    errors = _backfill(session, run, today, params["trend_ids"], ("google_trends",))
    status = dict(run.source_status or {})
    status["_history"] = {"tendances": params["trend_ids"], "erreurs": errors}
    run.source_status = status
    session.commit()


def step_trending(session, run, today):
    """RG57 a RG62 : collecte de ce qui monte, candidats, score, promotion, rejet apres 8 semaines, journal."""
    if not config.DISCOVERY_ENABLED:
        return
    results = trending.collect_all(today)
    existing = list(session.scalars(select(TrendCandidate).order_by(TrendCandidate.id)))
    by_ngram = {c.ngram: c for c in existing}
    # RG65 : les sources de confirmation peuvent completer les candidats deja enregistres
    clusters, journal = trending.build_candidates(results, _watchlist_terms(session), analytics.load_stoplist(),
                                                  {c.ngram: c.sector for c in existing})
    history_start = session.scalar(select(func.min(TrendMention.observed_on)))
    touched, created = [], 0
    for cluster in clusters:
        cand, new = _record_cluster(session, run, today, cluster, by_ngram)
        created += new
        _score_candidate(session, cand, today, history_start)
        touched.append(cand)
    # Rejet des candidats jamais confirmes : rien n'est supprime (RG14)
    expired = 0
    limit = today - timedelta(weeks=config.DISCOVERY_EXPIRE_WEEKS)
    for cand in by_ngram.values():
        if cand.grouping == "decouverte" and cand.status == "candidat" and cand.first_observed and cand.first_observed < limit:
            cand.status = "rejete"
            expired += 1
    previous = ((run.source_status or {}).get("_trending") or {}).get("promus") or []
    eligible = sorted((c for c in touched if c.grouping == "decouverte" and c.status in ("candidat", "surveille")
                       and c.sector != config.RADAR_UNCLASSIFIED and c.buzz_score is not None
                       and c.buzz_score > config.DISCOVERY_PROMOTE_MIN and _promotable(c)),     # RG65
                      key=lambda c: (-c.buzz_score, c.id))
    room = max(0, config.DISCOVERY_MAX_NEW_PER_RUN - len(previous))
    promoted = previous + [_promote(session, c, today) for c in eligible[:room]]
    # RG85 : toute decouverte dont le score de buzz est encore valable (vue dans la fenetre des mentions) est examinee
    recent = today - timedelta(days=config.DISCOVERY_WINDOW_DAYS)
    pool = {c.id: c for c in touched}
    pool.update({c.id: c for c in by_ngram.values() if c.last_observed and c.last_observed >= recent})
    tracked = track_discoveries(session, list(pool.values()), today)      # RG85
    retired = retire_silent(session, today)      # RG76
    session.commit()
    new_ids = [t for t in promoted if t not in previous] + [t for t in tracked if t not in promoted]
    # RG68 : Wikipedia (rapide) est charge tout de suite, Google Trends (429 frequents) par un calcul separe
    # errors = _backfill(session, run, today, new_ids) if new_ids else []
    errors = _backfill(session, run, today, new_ids, ("wikipedia_pageviews",)) if new_ids else []
    history = create_run(session, requested_by="decouverte", as_of_date=today.isoformat(), trend_ids=new_ids,
                         **run_params_for_kind("historique")).id if new_ids else None
    status = dict(run.source_status or {})
    status["_trending"] = {
        **journal, "termes_par_source": {r["source"]: len(r["items"]) for r in results},
        "indisponibles": {r["source"]: r["reason"] for r in results if r["state"] == "indisponible"},
        "partielles": {r["source"]: r["reason"] for r in results if r["state"] == "ok" and r["reason"]},
        "hors_calendrier": {r["source"]: r["reason"] for r in results if r["state"] == "hors_calendrier"},
        "candidats": len(touched), "nouveaux": created, "rejetes_expires": expired, "promus": promoted,
        "suivis_score_buzz": tracked,
        "retires_sans_signal": retired,
        "erreurs_historique": errors, "calcul_historique": history}
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# score_ets (RG42)
# ---------------------------------------------------------------------------


def latest_calibrations(session):
    """Derniere calibration figee par source (run.py ets-calibrate). Jamais recalculee automatiquement."""
    out = {}
    for c in session.scalars(select(EtsCalibration).order_by(EtsCalibration.id)):
        out[c.source_name] = {"id": c.id, "k": c.params.get("k"), "weights": c.weights,
                              "default_weights": c.default_weights}
    return out


def ets_series_for_trend(session, trend_id):
    """{source: {marche: serie}} depuis raw_points (jamais weekly_signals)."""
    rows = defaultdict(list)
    for r in _raw_rows(session, trend_id=trend_id):
        rows[r["source_name"]].append(r)
    return {src: analytics.ets_series_from_raw(src, rs) for src, rs in rows.items()}


def step_score_ets(session, run, today):
    """RG42 : ETS par source, tendance et marche, append-only dans ets_scores. NULL sous 8 fenetres, jamais 0."""
    as_of = last_closed_week(today)
    end = as_of + timedelta(days=6)
    calibrations = latest_calibrations(session)
    n = 0
    for trend in _selected_trends(session, run):
        for source, by_market in ets_series_for_trend(session, trend.id).items():
            cal = calibrations.get(source)
            for market, serie in by_market.items():
                res = analytics.ets_for_series(serie["points"], serie["daily"], end, cal)
                flags = list(res["flags"])
                if serie["data_origin"] == "simule":
                    flags.append("donnees_simulees")
                session.add(EtsScore(
                    run_id=run.id, trend_id=trend.id, market=market, source_name=source,
                    family=scoring.family_of(source), window_end=res["window_end"],
                    indicators=json.loads(json.dumps({**res["indicators"], "metric": serie["metric"],
                                                      "contributions": res["contributions"]}, default=str)),
                    ets=res["ets"], flags=sorted(set(flags)), data_origin=serie["data_origin"],
                    scoring_version=config.ETS_VERSION, calibration_id=(cal or {}).get("id")))
                n += 1
        session.commit()
    status = dict(run.source_status or {})
    status["_score_ets"] = {"rows": n}
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# 3. score_durability
# ---------------------------------------------------------------------------


def durability_for_scope(signals, events, sector_case_count, market, start, as_of, today):
    """
    Calcul pur du Trend Durability Score et de la confiance pour une portee
    (market=None : global, sinon un code ISO). Retourne un dict pret a stocker.
    """
    scoped = signals if market is None else [s for s in signals if s["market"] == market]
    weeks = _weeks(start, as_of)

    # Persistance et regularite : series continues, sinon toutes les sources
    def series_of(rows):
        by_key = defaultdict(dict)
        for s in rows:
            by_key[(s["source_name"], s["market"])][s["week"]] = s["volume"]
        return list(by_key.values())

    persist_rows = [s for s in scoped if s["source_name"] in config.PERSISTENCE_SOURCES]
    series_source = "persistance"
    series_list = series_of(persist_rows)
    if not series_list:
        series_list = series_of(scoped)
        series_source = "toutes_sources"
    present_weeks = [w for w in weeks if any(w in s for s in series_list)]
    values = scoring.activity_series(series_list, present_weeks)

    pers = scoring.persistence(values) if values else (None, {})
    reg = scoring.regularity(values) if values else (None, {})

    active_types = {s["source_type"] for s in scoped if s["volume"] > 0}
    responded_types = {s["source_type"] for s in scoped}
    div = scoring.diversity(active_types, responded_types)

    geo_rows = [s for s in scoped if s["source_name"] in GEO_SOURCES or s["source_type"] == "retail_ecommerce"]
    cat_rows = [s for s in scoped if s["source_name"] in CATEGORY_SOURCES]
    markets = {s["market"] for s in geo_rows if s["volume"] > 0} if market is None else None
    categories = None
    if cat_rows:
        categories = sorted({c for s in cat_rows if s["volume"] > 0 for c in (s["data"].get("categories") or [])})
    # Diffusion par marche calculable seulement si une source geolocalisee a repondu pour un vrai pays (RG05)
    geo_known = any(s["market"] != config.GLOBAL_MARKET for s in geo_rows)
    dif = scoring.diffusion(markets, categories, markets_available=(market is None and geo_known))

    early_types = set(config.DURABILITY["early_adoption_types"])
    early_rows = [s for s in scoped if s["source_type"] in early_types or s["source_type"] == "lancement_produit"]
    has_early = any(s["volume"] > 0 and (s["source_type"] in early_types or
                    s["data"].get("launch_brand_tier") in config.DURABILITY["reference_brand_tiers"])
                    for s in early_rows)
    early = scoring.early_adoption(has_early, bool(early_rows))

    crit = scoring.build_durability_criteria({
        "persistance": (pers[0], pers[1], series_source),
        "regularite": (reg[0], reg[1], series_source),
        "diversite": (div[0], div[1], "source_types"),
        "diffusion": (dif[0], dif[1], "geo+categories"),
        "adoption_precoce": (early[0], early[1], "recherche/brevet/lancement"),
    })

    scoped_events = [e for e in events if market is None or e.get("market") in (None, "", market)]
    is_spike, idx, spike_detail = scoring.detect_isolated_spike(values)
    peak_week = present_weeks[idx] if idx is not None and idx < len(present_weeks) else None
    penalty, pen_detail = scoring.event_penalty(is_spike, peak_week, scoped_events)
    result = scoring.durability_score(crit, penalty)

    covered = sorted({s["market"] for s in geo_rows if s["market"] != config.GLOBAL_MARKET})
    last_week = max((s["week"] for s in scoped), default=None)
    days_since = (today - (last_week + timedelta(days=6))).days if last_week else None
    n_types = len(set(div[1].get("active_types", [])))
    obs_weeks = len({s["week"] for s in scoped})
    market_covered = bool(covered) if market is None else market in covered
    confidence, conf_parts = scoring.confidence_score(
        n_types, obs_weeks, days_since, market_covered, sector_case_count, "absent", result["available_weight_share"])

    crit["_penalite"] = {"value": penalty, "detail": {**pen_detail, **spike_detail}}
    crit["_confiance"] = {"value": confidence, "detail": conf_parts, "inputs": {
        "n_source_types": n_types, "observation_weeks": obs_weeks, "days_since_last": days_since,
        "covered_markets": covered, "comparable_cases": sector_case_count,
        "criteria_weight_share": result["available_weight_share"], "client_data_source": "absent"}}
    return {
        "durability": result["score"], "classification": result["classification"], "confidence": confidence,
        "criteria": crit, "missing": result["missing"], "penalty": penalty,
        "observation_ids": sorted({s["observation_id"] for s in scoped}),
        "active_types": sorted(div[1].get("active_types", [])), "values": values, "weeks": present_weeks,
    }


def durability_v2_for_scope(history, v1, events, verified_cases, market, today, calendar_weeks, n_boot=None):
    """
    Calcul pur v2 (RG23a, RG23b, RG24, RG25, RG29) pour une portee. Diversite, diffusion et
    adoption precoce sont reprises de la v1 (memes definitions, RG03 et RG04).
    """
    scoped = history if market is None else [s for s in history if s["market"] == market]
    rows = [s for s in scoped if s["source_name"] in config.PERSISTENCE_SOURCES] or \
        [s for s in scoped if s.get("granularity", "hebdomadaire") == "hebdomadaire"]
    by_key = defaultdict(dict)
    for s in rows:
        by_key[(s["source_name"], s["market"])][s["week"]] = s["volume"]
    weeks = sorted({w for series in by_key.values() for w in series})
    values = scoring.activity_series(list(by_key.values()), weeks)
    others = {k: (v1["criteria"][k]["value"], v1["criteria"][k]["detail"], v1["criteria"][k]["source"])
              for k in ("diversite", "diffusion", "adoption_precoce")}
    scoped_events = [e for e in events if market is None or e.get("market") in (None, "", market)]
    res = scoring.durability_v2(values, weeks, others, calendar_weeks, scoped_events, n_boot)
    inputs = v1["criteria"]["_confiance"]["inputs"]
    covered = inputs["covered_markets"]
    market_covered = bool(covered) if market is None else market in covered
    confidence, parts = scoring.confidence_v2(
        inputs["n_source_types"], inputs["observation_weeks"], inputs["days_since_last"], market_covered,
        verified_cases, "absent", res["available_weight_share"], res["score_low"], res["score_high"], res["flags"])
    crit = res["criteria"]
    crit["_confiance"] = {"value": confidence, "detail": parts, "inputs": {
        **inputs, "verified_cases": verified_cases, "score_low": res["score_low"], "score_high": res["score_high"],
        "flags": res["flags"], "criteria_weight_share": res["available_weight_share"]}}
    return {"durability": res["score"], "classification": res["classification"], "confidence": confidence,
            "criteria": crit, "missing": res["missing"], "penalty": crit["_penalite"]["value"],
            "score_low": res["score_low"], "score_high": res["score_high"], "class_uncertain": res["class_uncertain"],
            "flags": res["flags"], "observation_ids": v1["observation_ids"], "values": values, "weeks": weeks}


def step_score_durability(session, run, today):
    as_of = last_closed_week(today)
    cases = _cases(session)
    for trend in _selected_trends(session, run):
        signals, start = _load_signals(session, trend.id, as_of)
        events = _events(session, trend.id)
        n_cases = len(scoring.eligible_cases(cases, trend.sector.value))
        markets = tracked_markets(signals)
        history = _load_history(session, trend.id, as_of)
        for market in [None] + markets:
            res = durability_for_scope(signals, events, n_cases, market, start, as_of, today)
            session.add(TrendScore(
                run_id=run.id, trend_id=trend.id, market=market, as_of_week=as_of,
                durability=res["durability"], confidence=res["confidence"], classification=res["classification"],
                criteria=json.loads(json.dumps(res["criteria"], default=str)), missing_criteria=res["missing"],
                observation_ids=res["observation_ids"], scoring_version=config.SCORING_VERSION,
            ))
            # v2 stockee a cote de la v1 (RG14 append-only, v1 conservee pour comparaison)
            v2 = durability_v2_for_scope(history, res, events, n_cases, market, today, _calendar_weeks(session, market))
            session.add(TrendScore(
                run_id=run.id, trend_id=trend.id, market=market, as_of_week=as_of,
                durability=v2["durability"], confidence=v2["confidence"], classification=v2["classification"],
                criteria=json.loads(json.dumps(v2["criteria"], default=str)), missing_criteria=v2["missing"],
                observation_ids=v2["observation_ids"], scoring_version=config.SCORING_VERSION_V2,
                score_low=v2["score_low"], score_high=v2["score_high"], class_uncertain=v2["class_uncertain"],
                flags=v2["flags"],
            ))
        # Premiere apparition (referentiel, pas d'historique)
        _apply_nature(session, run, trend, today)
        if trend.first_seen_date is None:
            positive = sorted((s for s in signals if s["volume"] > 0 and s["market"] != config.GLOBAL_MARKET
                               and s["source_name"] in GEO_SOURCES), key=lambda s: s["week"])
            if positive:
                trend.first_seen_date = positive[0]["week"]
                trend.first_seen_market = positive[0]["market"]
        session.commit()


# ---------------------------------------------------------------------------
# status (RG43, apres score_durability)
# ---------------------------------------------------------------------------


def _apply_nature(session, run, trend, today):
    """
    RG61 : nature (buzz ou tendance) d'apres la portee globale v2. Une tendance decouverte observee depuis
    moins de DISCOVERY_MIN_WEEKS_FOR_VALIDATED semaines reste au maximum emergente. Aucun score modifie.
    """
    session.flush()
    rows = list(session.scalars(select(TrendScore).where(TrendScore.run_id == run.id, TrendScore.trend_id == trend.id)))
    glob = next((r for r in rows if r.market is None and r.scoring_version == config.SCORING_VERSION_V2), None)
    if glob is not None:
        penalty = ((glob.criteria or {}).get("_penalite") or {}).get("value")
        trend.nature = trending.nature(glob.durability, penalty, glob.flags)
    if is_capped(trend, today):
        for r in rows:
            if r.classification in ("Validated Trend", "Accelerating Trend"):
                r.classification = "Emerging Trend"


def is_capped(trend, today):
    """RG61 : tendance decouverte trop recente pour depasser la classe emergente."""
    if trend.origine != "decouverte" or trend.detectee_le is None:
        return False
    return (today - trend.detectee_le).days // 7 < config.DISCOVERY_MIN_WEEKS_FOR_VALIDATED


def _extra_confirmations(session, run, trend_id):
    """Familles confirmees par les sources sans ETS du run : TikTok (top 100), Pinterest (croissance)."""
    out = defaultdict(set)
    for obs in session.scalars(select(SourceObservation).where(
            SourceObservation.run_id == run.id, SourceObservation.trend_id == trend_id,
            SourceObservation.status == SourceStatus.success,
            SourceObservation.source_name.in_(["tiktok_creative_center", "pinterest_trends"]))):
        payload = obs.raw_payload or {}
        fam = scoring.family_of(obs.source_name)
        if obs.source_name == "tiktok_creative_center" and payload.get("matched"):
            out[obs.market].add(fam)
        if obs.source_name == "pinterest_trends" and not payload.get("has_time_series"):
            if any((k.get("pct_growth_mom") or 0) >= config.PINTEREST_CONFIRM_MIN_GROWTH_PCT
                   for k in payload.get("keywords") or []):
                out[obs.market].add(fam)
    return out


def scope_ets(rows, market):
    """
    ETS par source pour une portee. Marche : series du marche plus series globales
    (ZZ). Global (ZZ) : serie ZZ si elle existe, sinon mediane des marches.
    """
    by_source = defaultdict(dict)
    for r in rows:
        by_source[r.source_name][r.market] = r
    out, used = {}, {}
    for source, per_market in by_source.items():
        if market != config.GLOBAL_MARKET:
            row = per_market.get(market) or per_market.get(config.GLOBAL_MARKET)
            out[source] = row.ets if row else None
            used[source] = row
        elif config.GLOBAL_MARKET in per_market:
            out[source] = per_market[config.GLOBAL_MARKET].ets
            used[source] = per_market[config.GLOBAL_MARKET]
        else:
            vals = [r.ets for r in per_market.values() if r.ets is not None]
            out[source] = statistics.median(vals) if vals else None
            used[source] = None
    return out, used


def _retention(score):
    if score is None:
        return None
    return ((score.criteria or {}).get("_penalite", {}).get("detail", {}).get("peak") or {}).get("retention")


def step_status(session, run, today):
    """RG43 : statut par tendance et marche (trend_status) et historique append-only (trend_status_history)."""
    as_of = last_closed_week(today)
    cands = {c.id: c for c in session.scalars(select(TrendCandidate))}
    changes = 0
    for trend in _selected_trends(session, run):
        rows = list(session.scalars(select(EtsScore).where(EtsScore.run_id == run.id, EtsScore.trend_id == trend.id)))
        extra = _extra_confirmations(session, run, trend.id)
        scores = {s.market: s for s in session.scalars(select(TrendScore).where(
            TrendScore.run_id == run.id, TrendScore.trend_id == trend.id,
            TrendScore.scoring_version == config.SCORING_VERSION_V2))}
        markets = sorted({r.market for r in rows if r.market != config.GLOBAL_MARKET} & set(config.MARKETS))
        best = None
        for market in [config.GLOBAL_MARKET] + markets:
            ets, _used = scope_ets(rows, market)
            if market == config.GLOBAL_MARKET:
                extra_fams = set().union(*extra.values()) if extra else set()
            else:
                extra_fams = extra.get(market, set()) | extra.get(config.GLOBAL_MARKET, set())
            fams = scoring.confirming_families(ets, extra_fams)
            intensity = scoring.ets_intensity(ets)
            prev = session.scalar(select(TrendStatusRow).where(TrendStatusRow.trend_id == trend.id,
                                                               TrendStatusRow.market == market))
            history = list((prev.detail or {}).get("intensity_history", []) if prev else [])
            if prev is not None and (prev.detail or {}).get("as_of") == as_of.isoformat() and history:
                # Meme semaine evaluee deux fois : la derniere valeur est remplacee, pas ajoutee
                history = history[:-1] + [intensity]
            else:
                history = (history + [intensity])[-(config.STATUS_DECLINE_WINDOWS + 1):]
            ts = scores.get(None if market == config.GLOBAL_MARKET else market) or scores.get(None)
            status, reason, since = scoring.decide_status(
                ets, fams, {"status": prev.status, "confirmed_since": prev.confirmed_since} if prev else None,
                history, ts.durability if ts else None, _retention(ts), as_of)
            reason["ets_intensity"] = intensity
            detail = {"as_of": as_of.isoformat(), "intensity_history": history,
                      "n_windows_max": max([(r.indicators or {}).get("n_windows_history", 0) for r in rows] or [0])}
            if prev is None:
                session.add(TrendStatusRow(trend_id=trend.id, market=market, status=status, ets_intensity=intensity,
                                           confirmation=len(fams), families=fams, confirmed_since=since, run_id=run.id,
                                           detail=detail, updated_at=utcnow()))
            else:
                prev.ets_intensity, prev.confirmation, prev.families = intensity, len(fams), fams
                prev.confirmed_since, prev.run_id, prev.detail, prev.updated_at = since, run.id, detail, utcnow()
            old = prev.status if prev else None
            if prev is not None:
                prev.status = status
            if old != status:
                session.add(TrendStatusHistory(trend_id=trend.id, market=market, from_status=old, to_status=status,
                                               run_id=run.id, reason=json.loads(json.dumps(reason, default=str))))
                changes += 1
            if market == config.GLOBAL_MARKET:
                best = (status, fams, detail["n_windows_max"])
        # RG44 : passage automatique a suivi (8 fenetres d'historique et au moins 2 familles)
        if trend.id.startswith(config.CANDIDATE_TREND_PREFIX) and best:
            cand = cands.get(int(trend.id[len(config.CANDIDATE_TREND_PREFIX):]))
            if cand and cand.status == "candidat" and best[2] >= config.ETS_MIN_WINDOWS \
                    and len(best[1]) >= config.RADAR_MIN_FAMILIES:
                cand.status = "suivi"
        session.commit()
    status = dict(run.source_status or {})
    status["_status"] = {"changes": changes}
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# forecast (RG45, apres status). Ne declenche jamais d'alerte.
# ---------------------------------------------------------------------------


def primary_series(series_by_source, market):
    """Source primaire selon FORECAST_PRIMARY_SOURCES pour une portee. Retourne (source, points) ou (None, None)."""
    for source in config.FORECAST_PRIMARY_SOURCES:
        by_market = series_by_source.get(source) or {}
        serie = by_market.get(market) or (by_market.get(config.GLOBAL_MARKET) if source == "gdelt" else None)
        if serie and serie["points"]:
            return source, serie["points"]
    return None, None


def forecast_for_trend(session, trend_id, markets, seed=None):
    """Projection par portee. Retourne une liste de (marche, source, sortie forecast_series)."""
    series = ets_series_for_trend(session, trend_id)
    out = []
    for market in markets:
        source, points = primary_series(series, market)
        if source is None:
            out.append((market, None, {"label": config.FORECAST_LABEL, "status": "non_disponible",
                                       "reason": "aucune serie primaire (" + ", ".join(config.FORECAST_PRIMARY_SOURCES) + ")"}))
            continue
        weeks, values = analytics.weekly_series(points)
        out.append((market, source, analytics.forecast_series(values, weeks, seed=seed)))
    return out


def short_history(session, run, step):
    """
    RG86 : tendances du run avec moins de HISTORY_MIN_WEEKS semaines de signal. Elles sont ignorees par la prevision,
    le bon moment et le resume IA, et notees dans source_status._historique_insuffisant. Jamais de plantage.
    """
    ids = [t.id for t in _selected_trends(session, run)]
    if not ids:
        return set()
    weeks = dict(session.execute(select(WeeklySignal.trend_id, func.count(func.distinct(WeeklySignal.week)))
                                 .where(WeeklySignal.trend_id.in_(ids), WeeklySignal.signal_volume.is_not(None))
                                 .group_by(WeeklySignal.trend_id)).all())
    short = {t for t in ids if weeks.get(t, 0) < config.HISTORY_MIN_WEEKS}
    if short:
        status = dict(run.source_status or {})
        log = dict(status.get("_historique_insuffisant") or {})
        log["tendances"] = sorted(set(log.get("tendances") or []) | short)
        log["semaines_min"] = config.HISTORY_MIN_WEEKS
        log["etapes"] = sorted(set(log.get("etapes") or []) | {step})
        status["_historique_insuffisant"] = log
        run.source_status = status
    return short


def step_forecast(session, run, today):
    """RG45 : table forecasts append-only, fiabilite mesuree sur toutes les series du run (par source primaire)."""
    results = []
    short = short_history(session, run, "forecast")      # RG86
    for trend in _selected_trends(session, run):
        if trend.id in short:
            continue
        markets = [r.market for r in session.scalars(select(TrendStatusRow).where(TrendStatusRow.trend_id == trend.id))]
        if config.FORECAST_MARKET_SCOPES is not None:
            markets = [m for m in markets if m in config.FORECAST_MARKET_SCOPES]
        for market, source, res in forecast_for_trend(session, trend.id, sorted(set(markets))):
            results.append((trend.id, market, source, res))
    pooled = {}
    for src in {r[2] for r in results if r[2]}:
        pooled[src] = analytics.pooled_reliability([r[3]["backtest"] for r in results
                                                    if r[2] == src and r[3].get("status") == "ok"])
    for trend_id, market, source, res in results:
        rel = pooled.get(source) or {"label": "non_disponible"}
        session.add(Forecast(
            run_id=run.id, trend_id=trend_id, market=market, source_name=source, label=config.FORECAST_LABEL,
            status=res.get("status"), horizons=res.get("horizons") or {}, direction=res.get("direction"),
            peak=res.get("peak") or {}, duration=res.get("duration") or {}, reliability=rel["label"],
            reliability_detail=json.loads(json.dumps({"pooled": rel, "series": res.get("backtest"),
                                                      "seasonality": res.get("seasonality"),
                                                      "reason": res.get("reason")}, default=str)),
            scoring_version=config.ETS_VERSION))
    session.commit()


# ---------------------------------------------------------------------------
# 4. score_timing
# ---------------------------------------------------------------------------


def timing_for_market(signals, market, sector, cases, client=None, as_of=None, case_series=None):
    """Calcul pur RG09 et RG10 pour une tendance dans un marche, analogues DTW (RG26)."""
    rows = [s for s in signals if s["market"] == market]
    by_key = defaultdict(dict)
    for s in rows:
        by_key[s["source_name"]][s["week"]] = s["volume"]
    weeks = sorted({s["week"] for s in rows})
    values = scoring.activity_series(list(by_key.values()), weeks)
    growth = scoring.local_growth(values)
    launch_rows = [s for s in rows if s["source_type"] == "lancement_produit"]
    competition_available = bool(launch_rows)
    launch_count = int(sum(s["volume"] for s in launch_rows)) if competition_available else None
    first_launch = min((s["week"] for s in launch_rows if s["volume"] > 0), default=None)
    stage = scoring.maturity_stage(values, growth, launch_count)
    window = scoring.analog_window(cases, sector, market)
    verified = len(scoring.eligible_cases(cases, sector))
    analogs = analytics.find_analogs(values, case_series or [], verified)
    if analogs["status"] == "ok":
        # RG26 alimente la fenetre de tir RG10, toujours en intervalle
        window = {**window, "low": analogs["analog_delay_low"], "high": analogs["analog_delay_high"],
                  "case_ids": [a["case_id"] for a in analogs["analogs"]], "count": len(analogs["analogs"]),
                  "message": None, "source": "dtw"}
    cycle_fit = scoring.client_cycle_fit(client.get("innovation_cycle_months"), window) if client else None
    score, crit, missing = scoring.timing_score(stage, growth, launch_count, competition_available, cycle_fit)
    channel = next((s["data"].get("menu_channel") for s in reversed(rows) if s["data"].get("menu_channel")), None)
    return {
        "market": market, "maturity_stage": stage, "local_growth_rate": growth,
        "competitor_launch_count": launch_count, "competitor_first_launch_date": first_launch,
        "client_cycle_fit": cycle_fit, "channel_stage": channel, "window": window,
        "timing_score": score, "criteria": crit, "missing": missing, "analogs": analogs,
    }


def _store_timing(session, run, trend_id, res, client_id=None):
    w = res["window"]
    row = TimingEstimate(
        run_id=run.id, trend_id=trend_id, market=res["market"], client_id=client_id,
        maturity_stage=MaturityStage(res["maturity_stage"]) if res["maturity_stage"] else None, local_growth_rate=res["local_growth_rate"],
        competitor_launch_count=res["competitor_launch_count"],
        competitor_first_launch_date=res["competitor_first_launch_date"],
        client_cycle_fit=res["client_cycle_fit"], channel_stage=res["channel_stage"],
        analog_delay_low=w["low"], analog_delay_high=w["high"], analog_case_count=w["count"],
        analog_case_ids=w["case_ids"], confidence_level=ConfidenceLevel(w["confidence_level"]), timing_score=res["timing_score"],
        criteria=json.loads(json.dumps(res["criteria"], default=str)), window_message=w["message"],
        scoring_version=config.SCORING_VERSION, analogs=json.loads(json.dumps(res.get("analogs"), default=str)),
    )
    session.add(row)
    session.flush()
    return row


def step_score_timing(session, run, today):
    as_of = last_closed_week(today)
    cases = _cases(session)
    short = short_history(session, run, "score_timing")      # RG86
    for trend in _selected_trends(session, run):
        if trend.id in short:
            continue
        signals, _ = _load_signals(session, trend.id, as_of)
        markets = tracked_markets(signals)
        series = _case_series(session, trend.sector)
        for market in markets:
            _store_timing(session, run, trend.id, timing_for_market(signals, market, trend.sector.value, cases,
                                                                    case_series=series))
        session.commit()


# ---------------------------------------------------------------------------
# 5. match_clients
# ---------------------------------------------------------------------------


def step_match_clients(session, run, today):
    as_of = last_closed_week(today)
    cases = _cases(session)
    cands = candidate_statuses(session)
    for trend in _selected_trends(session, run):
        # RG44 : un candidat non publie par un admin n'est jamais propose a un client (aucune alerte)
        if trend.id in cands and cands[trend.id] != "publie":
            continue
        td = _trend_dict(trend)
        scores = {s.market: s for s in session.scalars(select(TrendScore).where(
            TrendScore.run_id == run.id, TrendScore.trend_id == trend.id,
            TrendScore.scoring_version == primary_version()))}
        global_score = scores.get(None)
        if global_score is None:
            continue
        signals, _ = _load_signals(session, trend.id, as_of)
        signal_markets = set(tracked_markets(signals))
        inputs = global_score.criteria["_confiance"]["inputs"]
        clients = clients_actifs(session, trend.sector)
        series = _case_series(session, trend.sector)
        for client in clients:
            cd = _client_dict(client)
            for market in sorted(set(cd["active_markets"]) | signal_markets):
                ts = scores.get(market) or global_score
                timing_row = None
                window = None
                if market in signal_markets:
                    res = timing_for_market(signals, market, td["sector"], cases, client=cd, case_series=series)
                    timing_row = _store_timing(session, run, trend.id, res, client_id=client.id)
                    window = res["window"]
                fit = scoring.client_fit(td, cd, market, window, today)
                timing_value = timing_row.timing_score if timing_row else None
                opp, opp_missing = scoring.opportunity_score(ts.durability, fit["score"], timing_value)
                conf_inputs = ts.criteria["_confiance"]["inputs"] if ts is not global_score else inputs
                confidence = match_confidence(ts, conf_inputs, market in inputs["covered_markets"],
                                              window["count"] if window else conf_inputs["comparable_cases"],
                                              cd["client_data_source"])
                session.add(ClientMatch(
                    run_id=run.id, trend_id=trend.id, client_id=client.id, market=market,
                    fit_score=fit["score"], fit_level=fit["level"],
                    fit_criteria={**fit["criteria"], "_missing": fit["missing"],
                                  "_durability_scope": ts.market or "global"},
                    timing_estimate_id=timing_row.id if timing_row else None, trend_score_id=ts.id,
                    durability_score=ts.durability, timing_score=timing_value, opportunity_score=opp,
                    confidence_score=confidence, level=scoring.opportunity_level(opp),
                    missing_inputs=opp_missing, scoring_version=config.SCORING_VERSION,
                ))
        session.commit()


def primary_version():
    """Version de score utilisee en aval (config.SCORING_PRIMARY, v2 par defaut)."""
    return config.SCORING_PRIMARY if config.SCORING_PRIMARY == config.SCORING_VERSION_V2 else config.SCORING_VERSION


def match_confidence(ts, inputs, market_covered, cases, client_source):
    """Confiance d'un match : RG12 pour un score v1, RG29 pour un score v2."""
    if ts.scoring_version == config.SCORING_VERSION_V2:
        return scoring.confidence_v2(
            inputs["n_source_types"], inputs["observation_weeks"], inputs["days_since_last"], market_covered,
            cases, client_source, inputs["criteria_weight_share"], ts.score_low, ts.score_high, ts.flags or [])[0]
    return scoring.confidence_score(
        inputs["n_source_types"], inputs["observation_weeks"], inputs["days_since_last"], market_covered,
        cases, client_source, inputs["criteria_weight_share"])[0]


# ---------------------------------------------------------------------------
# 6. alert
# ---------------------------------------------------------------------------


def step_alert(session, run, today):
    for m in session.scalars(select(ClientMatch).where(ClientMatch.run_id == run.id)):
        status, snapshot = scoring.alert_decision(m.durability_score, m.fit_score, m.opportunity_score, m.confidence_score)
        if status:
            session.add(Alert(match_id=m.id, status=AlertStatus(status), conditions=json.loads(json.dumps(snapshot, default=str))))
    session.commit()


# ---------------------------------------------------------------------------
# 6 bis. recommend (RG33 a RG35)
# ---------------------------------------------------------------------------


def _scope_signals(signals, market):
    rows = [s for s in signals if s["market"] == market]
    return rows or signals


def _activity(rows):
    persist = [s for s in rows if s["source_name"] in config.PERSISTENCE_SOURCES] or \
        [s for s in rows if s.get("granularity", "hebdomadaire") == "hebdomadaire"]
    by_key = defaultdict(dict)
    for s in persist:
        by_key[(s["source_name"], s["market"])][s["week"]] = s["volume"]
    weeks = sorted({w for series in by_key.values() for w in series})
    return scoring.activity_series(list(by_key.values()), weeks)


def scope_activity(history, market=None):
    """Semaines et activite 0 a 100 d'une portee (sources de persistance, sinon sources hebdomadaires)."""
    rows = _scope_signals(history, market) if market else history
    persist = [s for s in rows if s["source_name"] in config.PERSISTENCE_SOURCES] or \
        [s for s in rows if s.get("granularity", "hebdomadaire") == "hebdomadaire"]
    by_key = defaultdict(dict)
    for s in persist:
        by_key[(s["source_name"], s["market"])][s["week"]] = s["volume"]
    weeks = sorted({w for series in by_key.values() for w in series})
    return weeks, scoring.activity_series(list(by_key.values()), weeks)


def score_features(criteria):
    """Indicateurs RG24 d'un score v2, stockes avec les resultats de backtest."""
    feats = {k: (criteria.get(k) or {}).get("value") for k in ("persistance", "regularite", "diversite", "diffusion",
                                                               "adoption_precoce")}
    feats["penalite"] = (criteria.get("_penalite") or {}).get("value")
    return feats


def based_on_items(signals, market, as_of):
    """
    RG34 : un element par type de source, tire de weekly_signals, avec son
    evidence_id (sig-<id>). Signal le plus fort des 13 dernieres semaines.
    """
    start = as_of - timedelta(weeks=config.TIMING["growth_weeks"] - 1)
    recent = [s for s in _scope_signals(signals, market) if s["week"] >= start and s["volume"] > 0]
    best = {}
    for s in recent:
        if s["source_type"] not in best or s["volume"] > best[s["source_type"]]["volume"]:
            best[s["source_type"]] = s
    items = []
    for stype, s in sorted(best.items()):
        total = sum(x["volume"] for x in recent if x["source_type"] == stype)
        items.append({"source_type": stype, "evidence_id": "sig-" + str(s["id"]),
                      "summary": (s["source_name"] + ", marche " + s["market"] + " : volume " + str(round(s["volume"], 1))
                                  + " la semaine du " + s["week"].isoformat() + ", total " + str(round(total, 1))
                                  + " sur 13 semaines")})
    return items


def _launch_counts(signals, market, as_of):
    n = config.TIMING["growth_weeks"]
    rows = [s for s in signals if s["market"] == market and s["source_type"] == "lancement_produit"]
    if not rows:
        return None, None
    recent = sum(s["volume"] for s in rows if s["week"] > as_of - timedelta(weeks=n))
    previous = sum(s["volume"] for s in rows if as_of - timedelta(weeks=2 * n) < s["week"] <= as_of - timedelta(weeks=n))
    return recent, previous


def _unavailable_sources(run):
    out = []
    for name, st in (run.source_status or {}).items():
        if name.startswith("_") or not isinstance(st, dict):
            continue
        if st.get("state") == "failed" or st.get("indisponible"):
            out.append(name)
    return out


def _why_for_client(fit_criteria):
    items = []
    for name, c in (fit_criteria or {}).items():
        if name.startswith("_") or not isinstance(c, dict):
            continue
        pts = c["value"] * c["weight"] if c.get("value") is not None else None
        items.append({"criterion": name, "value": c.get("value"), "weight": c["weight"],
                      "points": None if pts is None else round(pts, 1)})
    items.sort(key=lambda i: -(i["points"] if i["points"] is not None else -1))
    return items[:2]


def _previous_recommendations(session, run, client_id):
    prev_run = session.scalar(select(func.max(RecommendationRecord.run_id)).where(
        RecommendationRecord.client_id == client_id, RecommendationRecord.run_id < run.id))
    if prev_run is None:
        return {}
    return {(r.trend_id, r.market): (r.bucket, (r.payload.get("scores") or {}).get("opportunity"))
            for r in session.scalars(select(RecommendationRecord).where(
                RecommendationRecord.client_id == client_id, RecommendationRecord.run_id == prev_run))
            if r.bucket != "sorti"}


def build_recommendation(session, run, match, bucket, missing, as_of, signals, unavailable):
    trend = session.get(Trend, match.trend_id)
    client = session.get(Client, match.client_id)
    ts = session.get(TrendScore, match.trend_score_id) if match.trend_score_id else None
    te = session.get(TimingEstimate, match.timing_estimate_id) if match.timing_estimate_id else None
    flags = list((ts.flags if ts else None) or [])
    inputs = (ts.criteria.get("_confiance", {}).get("inputs", {}) if ts else {})
    peak = (ts.criteria.get("_penalite", {}).get("detail", {}).get("peak", {}) if ts else {})
    penalty = ts.criteria.get("_penalite", {}).get("value") if ts else None
    recent, previous = _launch_counts(signals, match.market, as_of)
    caveats = []
    if client.client_data_source.value == "simule":
        caveats.append("données client simulées, classement à libeller comme démonstration")
    if trend.sector.value == "fragrance" and (inputs.get("n_source_types") or 0) < config.FRAGRANCE_MIN_SOURCE_TYPES:
        caveats.append("couverture Fragrance faible : peu de sources disponibles, confiance laissée basse sans compensation")
    if te is None or te.analog_delay_low is None:
        caveats.append("fenêtre de tir non disponible : " + ((te.window_message if te else None)
                                                            or config.INSUFFICIENT_ANALOGS_MESSAGE))
    reason = None
    if bucket == "ecartees":
        parts = [c["condition"] + " " + ("non calculable" if c["value"] is None else
                                         str(round(c["value"], 1)) + " sous le seuil " + str(c["threshold"]))
                 for c in missing]
        if penalty:
            parts.append("pénalité événementielle de " + str(round(penalty, 1)) + " points")
        reason = ", ".join(parts)
    rec = {
        "trend_id": trend.id, "trend_label": trend.label, "market": match.market, "client_id": client.id,
        "client_data_source": client.client_data_source.value, "bucket": bucket,
        "why_for_client": _why_for_client(match.fit_criteria),
        "based_on": based_on_items(signals, match.market, as_of),
        "analogs": te.analogs if te else None,
        "timing_window": {"low": te.analog_delay_low if te else None, "high": te.analog_delay_high if te else None,
                          "message": te.window_message if te else config.INSUFFICIENT_ANALOGS_MESSAGE},
        "scores": {"durability": match.durability_score, "fit": match.fit_score, "timing": match.timing_score,
                   "opportunity": match.opportunity_score, "confidence": match.confidence_score,
                   "score_low": ts.score_low if ts else None, "score_high": ts.score_high if ts else None},
        "caveats": caveats,
        "counter_evidence": scoring.counter_evidence(peak.get("retention"), inputs.get("n_source_types"),
                                                     recent, previous, flags, unavailable),
        "missing_condition": missing[0]["condition"] if bucket == "a_surveiller" else None,
        "reason": reason,
    }
    text, origin = agent.suggested_action(rec)
    rec["suggested_action"], rec["origin"] = text, origin.value
    return rec


def step_recommend(session, run, today):
    """Paniers a_proposer, a_surveiller, ecartees par client et marche, append-only (RG14)."""
    as_of = last_closed_week(today)
    matches = list(session.scalars(select(ClientMatch).where(ClientMatch.run_id == run.id)))
    signals_by_trend = {}
    rises = {}
    for m in matches:
        if m.trend_id not in signals_by_trend:
            signals_by_trend[m.trend_id] = _load_signals(session, m.trend_id, as_of)[0]
        key = (m.trend_id, m.market)
        if key not in rises:
            rises[key] = scoring.recent_rise(_activity(_scope_signals(signals_by_trend[m.trend_id], m.market)))
    popular = scoring.popular_keys(rises)
    unavailable = _unavailable_sources(run)
    grouped = defaultdict(lambda: defaultdict(list))
    for m in matches:
        conds = scoring.rg13_conditions(m.durability_score, m.fit_score, m.opportunity_score, m.confidence_score)
        bucket, missing = scoring.recommendation_bucket(conds, (m.trend_id, m.market) in popular)
        if bucket:
            grouped[(m.client_id, m.market)][bucket].append((m, missing))
    earlier_clients = set(session.scalars(select(RecommendationRecord.client_id).where(
        RecommendationRecord.run_id < run.id).distinct()))
    previous_by_client = {c: _previous_recommendations(session, run, c)
                          for c in earlier_clients | {c for c, _m in grouped}}
    stored = set()
    for (client_id, market), buckets in sorted(grouped.items()):
        prev = previous_by_client[client_id]
        for bucket, items in buckets.items():
            items.sort(key=lambda it: -(it[0].opportunity_score if it[0].opportunity_score is not None else -1))
            for rank, (m, missing) in enumerate(items[:config.RECO_LIMITS[bucket]], start=1):
                rec = build_recommendation(session, run, m, bucket, missing, as_of, signals_by_trend[m.trend_id],
                                           unavailable)
                rec["rank"] = rank
                rec["change_vs_last_run"] = scoring.change_vs_last(prev.get((m.trend_id, market)),
                                                                   (bucket, m.opportunity_score))
                payload = Recommendation.model_validate(rec).model_dump(mode="json")
                session.add(RecommendationRecord(run_id=run.id, client_id=client_id, trend_id=m.trend_id,
                                                 market=market, bucket=bucket, rank=rank, payload=payload))
                stored.add((client_id, m.trend_id, market))
    # Sortis : presents au run precedent, absents de tout panier maintenant
    for client_id, prev in previous_by_client.items():
        for (trend_id, market), (bucket, _opp) in prev.items():
            if (client_id, trend_id, market) not in stored:
                session.add(RecommendationRecord(run_id=run.id, client_id=client_id, trend_id=trend_id, market=market,
                                                 bucket="sorti", rank=0, payload={
                                                     "trend_id": trend_id, "market": market, "previous_bucket": bucket,
                                                     "change_vs_last_run": "sorti"}))
    session.commit()


# ---------------------------------------------------------------------------
# 7. narrate
# ---------------------------------------------------------------------------


def build_evidence(session, trend_id, as_of):
    """Preuves citables par le LLM : signaux forts de weekly_signals."""
    signals, _ = _load_signals(session, trend_id, as_of)
    evidence = []
    best = {}
    for s in signals:
        key = (s["source_name"], s["market"])
        if s["volume"] > 0 and (key not in best or s["volume"] > best[key]["volume"]):
            best[key] = s
    for (source, market), s in sorted(best.items()):
        evidence.append({"evidence_id": "sig-" + str(s["id"]), "kind": "signal", "external": False,
                         "text": source + " marche " + market + " semaine " + s["week"].isoformat()
                                 + " volume " + str(round(s["volume"], 1))})
    return evidence[:config.LLM_MAX_EVIDENCE]


def build_pitch_context(session, match, today):
    trend = session.get(Trend, match.trend_id)
    client = session.get(Client, match.client_id)
    ts = session.get(TrendScore, match.trend_score_id) if match.trend_score_id else None
    te = session.get(TimingEstimate, match.timing_estimate_id) if match.timing_estimate_id else None
    window = {"low": te.analog_delay_low, "high": te.analog_delay_high} if te else None
    active = ts.criteria.get("diversite", {}).get("detail", {}).get("active_types", []) if ts else []
    return {
        "trend": _trend_dict(trend), "client": _client_dict(client),
        "match": {"id": match.id, "market": match.market}, "window": window,
        "classification": ts.classification if ts else None, "active_types": active,
        "evidence": build_evidence(session, trend.id, last_closed_week(today)),
    }


def step_narrate(session, run, today):
    as_of = last_closed_week(today)
    alerts = list(session.scalars(select(Alert).join(ClientMatch, Alert.match_id == ClientMatch.id)
                                  .where(ClientMatch.run_id == run.id).order_by(ClientMatch.opportunity_score.desc())))
    for alert in alerts[:config.NARRATE_MAX_ITEMS]:
        match = session.get(ClientMatch, alert.match_id)
        out = agent.generate_pitch(build_pitch_context(session, match, today))
        session.add(Narrative(entity_type="client_match", entity_id=str(match.id), origin=out.origin,
                              model=out.model, content=out.content))
    scores = session.scalars(select(TrendScore).where(TrendScore.run_id == run.id, TrendScore.market.is_(None),
                                                      TrendScore.scoring_version == primary_version()))
    short = short_history(session, run, "narrate")      # RG86
    for ts in [s for s in scores if s.trend_id not in short][:config.NARRATE_MAX_ITEMS]:
        trend = session.get(Trend, ts.trend_id)
        out = agent.summarize_trend({
            "trend": _trend_dict(trend), "classification": ts.classification, "missing": ts.missing_criteria,
            "penalty": ts.criteria.get("_penalite", {}).get("value"),
            "active_types": ts.criteria.get("diversite", {}).get("detail", {}).get("active_types", []),
            "observation_weeks": ts.criteria.get("_confiance", {}).get("inputs", {}).get("observation_weeks"),
            "evidence": build_evidence(session, trend.id, as_of),
        })
        session.add(Narrative(entity_type="trend_score", entity_id=str(ts.id), origin=out.origin,
                              model=out.model, content=out.content))
    session.commit()


# ---------------------------------------------------------------------------
# ideate (RG46, avant narrate). Idees exploratoires, aucun score officiel ni alerte.
# ---------------------------------------------------------------------------


def iso_week_label(d):
    y, w, _ = d.isocalendar()
    return str(y) + "-W" + str(w).zfill(2)


def _idea_context(session, sector, catalog):
    """Durabilite des composants (trend_scores v2), co-occurrences dans Open Food et Beauty Facts."""
    norm = analytics.normalize_term
    durability = {}
    sub = select(func.max(TrendScore.id)).where(TrendScore.market.is_(None),
                                                 TrendScore.scoring_version == config.SCORING_VERSION_V2) \
        .group_by(TrendScore.trend_id)
    trends = {t.id: t for t in session.scalars(select(Trend))}
    for ts in session.scalars(select(TrendScore).where(TrendScore.id.in_(sub))):
        t = trends.get(ts.trend_id)
        if t is None or ts.durability is None:
            continue
        for term in [t.label] + list((t.query_terms or {}).get("google_trends") or []):
            durability[norm(term)] = ts.durability
    comps = {norm(c): c for c in catalog}
    sources = ["open_food_facts"] if sector == "food_beverage" else ["open_beauty_facts"] if sector in (
        "beauty", "fragrance") else ["open_food_facts", "open_beauty_facts"]
    products = {}
    for r in _raw_rows(session, sources=sources):
        if r["metric"] == "product_added" and r["series"]:
            products[r["series"]] = r["attrs"] or {}
    term_counts, pair_counts = defaultdict(int), defaultdict(int)
    for attrs in products.values():
        text_value = " " + " ".join([norm(attrs.get("product_name"))] + [norm(t) for t in (attrs.get("categories_tags") or [])]
                                    + [norm(t) for t in (attrs.get("labels_tags") or [])]) + " "
        present = sorted(c for n, c in comps.items() if n and (" " + n + " ") in text_value)
        for c in present:
            term_counts[c] += 1
        for i, a in enumerate(present):
            for b in present[i + 1:]:
                pair_counts[(a, b)] += 1
    return {"durability": {c: durability.get(norm(c)) for c in catalog if durability.get(norm(c)) is not None},
            "pair_counts": dict(pair_counts), "term_counts": dict(term_counts)}


def step_ideate(session, run, today):
    """RG46 : top 5 idees par secteur et idees croisees (secteur cross), graine semaine ISO et secteur."""
    data = analytics.load_components()
    if not data.get("sectors"):
        return
    week = iso_week_label(last_closed_week(today) + timedelta(days=7))
    stoplist = analytics.load_stoplist()
    forbidden = data.get("forbidden_claims") or []
    cands = {candidate_trend_id(c.id): c for c in session.scalars(select(TrendCandidate))}
    followed = defaultdict(list)
    for t in session.scalars(select(Trend)):
        if t.origine == "validation":      # RG70 : jamais source d'idees
            continue
        c = cands.get(t.id)
        if c is None or c.status in ("suivi", "publie"):
            followed[t.sector.value].append(t.label.lower())
    sectors = dict(data["sectors"])
    sectors["cross"] = {"components": sorted({x for v in data["sectors"].values() for x in v["components"]}),
                        "formats": sorted({x for v in data["sectors"].values() for x in v["formats"]}),
                        "claims": sorted({x for v in data["sectors"].values() for x in v.get("claims", [])})}
    for sector, cat in sectors.items():
        extra = [x for x in (followed.get(sector, []) if sector != "cross" else sum(followed.values(), []))]
        components = sorted(set(cat["components"]) | set(extra))
        pools = {"components": components, "formats": cat["formats"], "claims": cat.get("claims", []),
                 "markets": list(config.MARKETS)}
        ctx = _idea_context(session, sector, components)
        ctx["sector_components"] = set(cat["components"]) | set(extra)
        if sector == "cross":
            ctx["sector_components"] = set(components)
        for rank, idea in enumerate(analytics.genetic_ideas(sector, week, pools, ctx, stoplist, forbidden), start=1):
            text, origin = agent.idea_sentence(idea)
            # seed : colonne Integer 32 bits, la graine complete se recalcule avec idea_seed(semaine, secteur)
            session.add(CreativeIdea(run_id=run.id, iso_week=week, sector=sector, seed=idea["seed"] % (2 ** 31),
                                     generation=idea["generation"], rank=rank, individual=idea["individual"],
                                     fitness=idea["fitness"],
                                     # RG46 : flags (durabilite_inconnue) gardes avec les composantes
                                     fitness_components={**idea["components"],
                                                         **({"_flags": idea["flags"]} if idea.get("flags") else {})},
                                     status="exploratoire", origin="genetique", text=text, text_origin=origin.value))
    session.commit()


# ---------------------------------------------------------------------------
# digest (RG47) : composition des editions, l'envoi est separe
# ---------------------------------------------------------------------------


def step_digest(session, run, today):
    res = newsletter.compose_all(session, run, today)
    status = dict(run.source_status or {})
    status["_digest"] = res
    run.source_status = status
    session.commit()


# ---------------------------------------------------------------------------
# Phase G : notifications (RG32), what-if et brief
# Hors liste des steps : les noms des steps restent stables.
# ---------------------------------------------------------------------------


def notify(session, kind, text, details=None):
    """
    RG32 : message compatible Slack ({"text": ...}). dry_run par defaut :
    rien n'est envoye, l'envoi simule est journalise dans notifications.
    """
    payload = {"text": text, "trendpulse": {"kind": kind, **(details or {})}}
    dry = config.WEBHOOK_DRY_RUN or not config.WEBHOOK_URL
    row = Notification(kind=kind, payload=payload, dry_run=dry, status="dry_run" if dry else "a_envoyer")
    if not dry:
        try:
            code = collect.post_json(config.WEBHOOK_URL, payload)
            row.status = "envoye" if code < 300 else "echec"
            row.error = None if code < 300 else "HTTP " + str(code)
        except Exception as exc:
            row.status, row.error = "echec", type(exc).__name__ + " " + str(exc)[:200]
    session.add(row)
    session.commit()
    return row


def notify_alerts(session, run):
    """RG32 : seules les alertes RG13 (statut ALERT) sont envoyees, jamais les watchlists ni les projections."""
    rows = list(session.execute(select(Alert, ClientMatch).join(ClientMatch, Alert.match_id == ClientMatch.id)
                                .where(ClientMatch.run_id == run.id, Alert.status == AlertStatus.ALERT)))
    if not rows:
        return None
    lines = []
    for alert, m in rows:
        trend = session.get(Trend, m.trend_id)
        client = session.get(Client, m.client_id)
        lines.append("- " + trend.label + " pour " + client.label + " (" + m.market + ", données client "
                     + client.client_data_source.value + ") : opportunité " + str(round(m.opportunity_score or 0, 1)))
    text = "TrendPulse, alertes RG13 du run " + str(run.id) + " :\n" + "\n".join(lines)
    return notify(session, "alert", text, {"run_id": run.id, "alert_ids": [a.id for a, _m in rows]})


def send_weekly_digest(session):
    """RG32 : digest hebdomadaire redige par l'agent (lecture seule) puis envoye ou simule."""
    ans = agent.synthesis(session.connection(), "weekly_digest")
    return notify(session, "weekly_digest", "TrendPulse, digest hebdomadaire : " + ans.answer,
                  {"origin": ans.origin.value, "tools_used": ans.tools_used})


def purge_expired(session, now=None):
    """
    RG37, RG38 : purge quotidienne (job du scheduler, python run.py purge).

    Exception documentee au principe append-only RG14 : RG14 protege la tracabilite
    des signaux et des scores (source_observations, weekly_signals, trend_scores,
    client_matches, recommendations), qui ne sont jamais touches ici. Les textes
    libres saisis par les utilisateurs peuvent contenir des donnees personnelles :
    leur conservation est limitee (minimisation RGPD).
      - chat_messages plus anciens que RETENTION_DAYS_TEXT : supprimes
      - feedback.note plus ancienne que RETENTION_DAYS_TEXT : mise a NULL, le statut reste
      - access_log plus ancien que ACCESS_LOG_RETENTION_DAYS : supprime
    Retourne les compteurs, jamais le contenu.
    """
    now = now or datetime.now(timezone.utc)
    text_cutoff = now - timedelta(days=config.RETENTION_DAYS_TEXT)
    log_cutoff = now - timedelta(days=config.ACCESS_LOG_RETENTION_DAYS)
    chat = session.execute(delete(ChatMessage).where(ChatMessage.created_at < text_cutoff)).rowcount
    notes = session.execute(update(Feedback).where(Feedback.created_at < text_cutoff, Feedback.note.is_not(None))
                            .values(note=None)).rowcount
    logs = session.execute(delete(AccessLog).where(AccessLog.ts < log_cutoff)).rowcount
    session.commit()
    out = {"chat_messages_deleted": chat, "feedback_notes_cleared": notes, "access_log_deleted": logs}
    logger.info("purge | %s", out)
    return out


def whatif(session, trend_id, client_id, market=None, innovation_cycle_months=None, today=None):
    """Recalcule fit, timing et opportunite avec des entrees modifiees, sans rien persister."""
    today = today or utcnow().date()
    as_of = last_closed_week(today)
    trend = session.get(Trend, trend_id)
    client = session.get(Client, client_id)
    if trend is None or client is None:
        return None
    td, cd = _trend_dict(trend), _client_dict(client)
    signals, _ = _load_signals(session, trend_id, as_of)
    cases = _cases(session)
    series = _case_series(session, trend.sector)

    def compute(cdict, mk):
        mk = mk or (cdict["active_markets"][0] if cdict["active_markets"] else config.GLOBAL_MARKET)
        res = timing_for_market(signals, mk, td["sector"], cases, client=cdict, case_series=series) \
            if any(s["market"] == mk for s in signals) else None
        fit = scoring.client_fit(td, cdict, mk, res["window"] if res else None, today)
        ts = session.scalar(select(TrendScore).where(TrendScore.trend_id == trend_id,
                                                     TrendScore.scoring_version == primary_version(),
                                                     TrendScore.market == mk).order_by(TrendScore.id.desc())) or \
            session.scalar(select(TrendScore).where(TrendScore.trend_id == trend_id, TrendScore.market.is_(None),
                                                    TrendScore.scoring_version == primary_version())
                           .order_by(TrendScore.id.desc()))
        durability = ts.durability if ts else None
        timing_value = res["timing_score"] if res else None
        opp, missing = scoring.opportunity_score(durability, fit["score"], timing_value)
        return {"market": mk, "fit": fit["score"], "fit_level": fit["level"], "timing": timing_value,
                "durability": durability, "opportunity": opp, "opportunity_level": scoring.opportunity_level(opp),
                "missing": missing, "innovation_cycle_months": cdict.get("innovation_cycle_months")}

    baseline = compute(cd, market)
    scenario_client = dict(cd)
    if innovation_cycle_months is not None:
        scenario_client["innovation_cycle_months"] = innovation_cycle_months
    scenario = compute(scenario_client, market or baseline["market"])
    session.rollback()
    return {"trend_id": trend_id, "client_id": client_id, "client_data_source": cd["client_data_source"],
            "baseline": baseline, "scenario": scenario, "persisted": False}


def build_brief(session, match_id):
    """Export d'un match : scores, recommandation, pitch, en JSON et en markdown."""
    m = session.get(ClientMatch, match_id)
    if m is None:
        return None
    trend, client = session.get(Trend, m.trend_id), session.get(Client, m.client_id)
    reco = session.scalar(select(RecommendationRecord).where(
        RecommendationRecord.run_id == m.run_id, RecommendationRecord.client_id == m.client_id,
        RecommendationRecord.trend_id == m.trend_id, RecommendationRecord.market == m.market))
    pitch = session.scalar(select(Narrative).where(Narrative.entity_type == "client_match",
                                                   Narrative.entity_id == str(m.id)).order_by(Narrative.id.desc()))
    data = {"match_id": m.id, "run_id": m.run_id, "trend": {"id": trend.id, "label": trend.label, "sector": trend.sector.value},
            "client": {"id": client.id, "label": client.label, "client_data_source": client.client_data_source.value},
            "market": m.market,
            "scores": {"durability": m.durability_score, "fit": m.fit_score, "timing": m.timing_score,
                       "opportunity": m.opportunity_score, "confidence": m.confidence_score, "level": m.level},
            "recommendation": reco.payload if reco else None,
            "pitch": {"origin": pitch.origin.value, "content": pitch.content} if pitch else None}

    def fmt(v):
        return "non disponible" if v is None else str(round(v, 1))
    md = ["# Brief " + trend.label + " pour " + client.label, "",
          "Marché : " + m.market + ". Données client : " + client.client_data_source.value + ".", "",
          "## Scores", ""]
    for k, v in data["scores"].items():
        md.append("- " + k + " : " + (v if isinstance(v, str) else fmt(v)))
    if reco:
        p = reco.payload
        md += ["", "## Recommandation (" + reco.bucket + ")", "", p.get("suggested_action", ""), "",
               "### Signaux contraires", ""] + ["- " + x for x in p.get("counter_evidence", [])]
        if p.get("based_on"):
            md += ["", "### Preuves", ""] + ["- " + b["summary"] + " (" + b["evidence_id"] + ")" for b in p["based_on"]]
    if pitch:
        md += ["", "## Pitch (" + pitch.origin.value + ")", ""] + ["- " + k + " : " + str(v) for k, v in pitch.content.items()
                                                                  if k != "cited_evidence_ids"]
    return data, "\n".join(md) + "\n"


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

STEPS = [
    ("collect", step_collect),
    # Donnees brutes aplaties (raw_points), entree de l'ETS, sans traitement
    ("flatten", collect.step_flatten),
    ("normalize", step_normalize),
    ("discover", step_discover),
    ("score_ets", step_score_ets),
    ("score_durability", step_score_durability),
    ("status", step_status),
    ("forecast", step_forecast),
    ("score_timing", step_score_timing),
    ("match_clients", step_match_clients),
    ("alert", step_alert),
    ("recommend", step_recommend),
    ("ideate", step_ideate),
    ("narrate", step_narrate),
    ("digest", step_digest),
]


def create_run(session, requested_by="cli", **params):
    run = Run(status=RunStatus.QUEUED, requested_by=requested_by, scoring_version=config.SCORING_VERSION,
              params={k: v for k, v in params.items() if v is not None}, source_status={})
    session.add(run)
    session.commit()
    return run


def _for_trends(session, run, today, fn, trend_ids):
    """RG62 : execute une etape pour une liste de tendances seulement."""
    params = dict(run.params or {})
    run.params = {**params, "trend_ids": trend_ids}
    try:
        fn(session, run, today)
    finally:
        run.params = params


class WorkerStop(BaseException):
    """RG69 : arret demande pendant un calcul. BaseException pour traverser les reprises RG16."""


_executing = False


def stop_current_run():
    """RG69 : appele par le gestionnaire de signal du worker."""
    if _executing:
        raise WorkerStop()


def execute_run(session, run):
    """Execute toutes les etapes. Le run doit deja etre RUNNING (reserve par le worker)."""
    today = _run_today(run)
    skip = set((run.params or {}).get("skip_steps") or [])
    steps_log = {}
    global _executing
    try:
        _executing = True
        for name, fn in STEPS:
            # RG62 : run quotidien ou "discover", les seuls termes promus sont scores sans attendre le dimanche
            trending_log = (run.source_status or {}).get("_trending") or {}
            promoted = (trending_log.get("promus") or []) + (trending_log.get("suivis_score_buzz") or [])     # RG85
            if (name in skip and name in config.DISCOVERY_SCORING_STEPS and promoted
                    and (run.params or {}).get("kind") in ("daily", "discover")):
                t0 = time.monotonic()
                _for_trends(session, run, today, fn, promoted)
                steps_log[name] = round(time.monotonic() - t0, 2)
                continue
            if name in skip:
                steps_log[name] = "skipped"
                continue
            t0 = time.monotonic()
            fn(session, run, today)
            steps_log[name] = round(time.monotonic() - t0, 2)
        # RG88 : analyses IA differees des decouvertes suivies, a chaque calcul
        analysed = analyse_discoveries(session, run, today) if config.DISCOVERY_ENABLED else []
        if analysed:
            run.source_status = {**(run.source_status or {}), "_analyses_ia": analysed}
        run.status = RunStatus.SUCCESS
        # RG32 : seules les alertes RG13 sont notifiees (dry_run par defaut)
        notify_alerts(session, run)
    except Exception as exc:
        session.rollback()
        logger.exception("run %s en echec", run.id)
        run.status = RunStatus.FAILED
        run.error = type(exc).__name__ + " " + str(exc)[:500]
    except WorkerStop:                        # RG69
        _executing = False
        session.rollback()
        run.status = RunStatus.FAILED
        run.error = "worker arrete pendant le calcul"
    finally:
        _executing = False
    status = dict(run.source_status or {})
    status["_steps"] = steps_log
    run.source_status = status
    run.finished_at = utcnow()
    session.commit()
    # RG82 : rapport en francais simple ecrit apres chaque calcul, sans jamais faire echouer le calcul
    try:
        config.journal_rules("calcul " + str(run.id))
        write_report(session, run)
    except Exception:
        logger.exception("rapport du calcul %s non ecrit", run.id)
    return run


def run_now(session, **params):
    """Cree un run et l'execute immediatement (CLI et tests)."""
    run = create_run(session, **params)
    run.status = RunStatus.RUNNING
    run.started_at = utcnow()
    session.commit()
    return execute_run(session, run)


# ===========================================================================
# Section : worker, scheduler, rattrapage et sante (RG50)
#
# Reservation des runs par SELECT ... FOR UPDATE SKIP LOCKED. Un seul run actif
# a la fois : sous PostgreSQL un verrou consultatif serialise les reservations.
# Un run RUNNING trop ancien (worker arrete brutalement) passe en FAILED.
# Le scheduler ne lance rien lui-meme : il cree des runs QUEUED que le worker
# execute, sauf l'envoi des editions et la purge, faits directement.
#   collecte quotidienne des sources rapides       chaque jour a SCHEDULE daily_hour
#   run complet hebdomadaire                        dimanche 22 h UTC
#   composition des editions (run kind digest)      lundi 6 h UTC
#   envoi des editions                              lundi 7 h UTC
#   battement du worker                             chaque minute (system_state)
# ===========================================================================

log_worker = logging.getLogger("trendpulse.worker")
log_scheduler = logging.getLogger("trendpulse.scheduler")
CLAIM_LOCK_KEY = 74_210_001
HEARTBEAT_KEY = "worker_heartbeat"


def recover_stale_runs(session):
    limit = utcnow() - timedelta(minutes=config.RUN_STALE_MINUTES)
    stale = list(session.scalars(select(Run).where(Run.status == RunStatus.RUNNING)))
    count = 0
    for run in stale:
        started = run.started_at
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if started is None or started < limit:
            run.status = RunStatus.FAILED
            run.error = "worker interrompu, run marque en echec au redemarrage"
            run.finished_at = utcnow()
            count += 1
    session.commit()
    return count


def claim_next_run(session):
    """Reserve le plus ancien run QUEUED. Retourne None si un run est deja actif ou si la file est vide."""
    if session.bind.dialect.name == "postgresql":
        # Verrou de transaction : deux workers ne peuvent pas reserver en meme temps
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CLAIM_LOCK_KEY})
    active = session.scalar(select(func.count(Run.id)).where(Run.status == RunStatus.RUNNING))
    if active:
        session.rollback()
        return None
    run = session.scalar(select(Run).where(Run.status == RunStatus.QUEUED).order_by(Run.id)
                         .limit(1).with_for_update(skip_locked=True))
    if run is None:
        session.rollback()
        return None
    run.status = RunStatus.RUNNING
    run.started_at = utcnow()
    session.commit()
    return run


def work_once(session_factory):
    """Reserve et execute un run. Retourne le run termine ou None."""
    with session_factory() as session:
        # RG69 : un calcul orphelin (arret brutal) est libere sans attendre un nouveau redemarrage
        recover_stale_runs(session)
        run = claim_next_run(session)
        if run is None:
            return None
        log_worker.info("worker | run %s demarre", run.id)
        run = execute_run(session, run)
        log_worker.info("worker | run %s termine : %s", run.id, run.status.value)
        return run


def run_params_for_kind(kind):
    """RG50 : parametres d'un run selon son type (full, daily, digest)."""
    if kind == "daily":
        return {"sources": [x for x in config.SCHEDULE["daily_sources"] if x in config.ENABLED_SOURCES],
                "skip_steps": list(config.DAILY_SKIP_STEPS), "kind": "daily"}
    if kind == "discover":
        return {"skip_steps": [name for name, _fn in STEPS if name != "discover"], "kind": "discover"}
    if kind == "historique":                  # RG68 : historique puis scores des seules tendances demandees
        keep = ["discover", *config.DISCOVERY_SCORING_STEPS]     # "discover" charge alors l'historique
        return {"skip_steps": [name for name, _fn in STEPS if name not in keep], "kind": "historique"}
    if kind == "digest":
        return {"skip_steps": [name for name, _fn in STEPS if name != "digest"], "kind": "digest"}
    return {"kind": "full"}


def enqueue_run(session_factory, sources, requested_by, kind=None):
    """Cree un run QUEUED, sauf si un run identique attend deja."""
    params = run_params_for_kind(kind) if kind else {}
    if sources is not None:
        params["sources"] = sources
    with session_factory() as s:
        for run in s.scalars(select(Run).where(Run.status == RunStatus.QUEUED)):
            p = run.params or {}
            if sorted(p.get("sources") or []) == sorted(params.get("sources") or []) and p.get("kind") == params.get("kind"):
                log_scheduler.info("scheduler | run %s deja en attente", run.id)
                return None
        run = create_run(s, requested_by=requested_by, **params)
        log_scheduler.info("scheduler | run %s cree (%s)", run.id, params.get("kind") or "sources")
        return run.id


def purge_job(session_factory):
    """RG37, RG38, RG48, RG51 : job quotidien, voir purge_expired et newsletter.purge_unsubscribed."""
    with session_factory() as s:
        out = purge_expired(s)
        out["subscriptions_deleted"] = newsletter.purge_unsubscribed(s)
        return out


def weekly_digest_job(session_factory):
    with session_factory() as s:
        send_weekly_digest(s)


def send_job(session_factory):
    """RG47 : envoi des editions de la semaine (dry run par defaut, ecrit dans data/outbox)."""
    with session_factory() as s:
        return newsletter.send_week(s, dry_run=config.NEWSLETTER_DRY_RUN)


def heartbeat(session_factory):
    """RG50 : battement du worker dans system_state, toutes les minutes."""
    with session_factory() as s:
        set_state(s, HEARTBEAT_KEY, {"at": utcnow().isoformat()})
        s.commit()


def schedule_jobs(scheduler, session_factory):
    sc = config.SCHEDULE
    common = {"replace_existing": True, "max_instances": 1, "coalesce": True}
    daily = [x for x in sc["daily_sources"] if x in config.ENABLED_SOURCES]
    if daily:
        scheduler.add_job(enqueue_run, "cron", hour=sc["daily_hour"], id="daily_collect",
                          args=[session_factory, None, "scheduler_daily", "daily"], **common)
    scheduler.add_job(enqueue_run, "cron", id="weekly_full_run", args=[session_factory, None, "scheduler_weekly", "full"],
                      **sc["weekly_run"], **common)
    scheduler.add_job(enqueue_run, "cron", id="weekly_digest_compose",
                      args=[session_factory, None, "scheduler_digest", "digest"], **sc["digest"], **common)
    scheduler.add_job(send_job, "cron", id="weekly_newsletter_send", args=[session_factory], **sc["send"], **common)
    # RG32 : digest webhook hebdomadaire le lundi (dry_run par defaut)
    scheduler.add_job(weekly_digest_job, "cron", day_of_week="mon", hour=config.SCHEDULE["daily_hour"] + 2,
                      id="weekly_digest", args=[session_factory], **common)
    # RG37, RG38 : purge quotidienne des textes libres et du journal d'acces
    scheduler.add_job(purge_job, "cron", hour=config.PURGE_HOUR, id="daily_purge", args=[session_factory], **common)
    scheduler.add_job(heartbeat, "interval", seconds=config.HEARTBEAT_SECONDS, id="worker_heartbeat",
                      args=[session_factory], **common)
    return scheduler


def _aware(d):
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def startup_catchup(session, now=None):
    """
    RG50 : au demarrage du worker. Si le dernier run SUCCESS a plus de
    RUN_CATCHUP_HOURS heures (ou n'existe pas), cree un run complet. Un lundi
    apres l'heure de composition, si l'edition de la semaine ISO courante
    n'existe pas, cree un run de composition (digest).
    """
    now = now or utcnow()
    out = {"run_created": None, "digest_created": None}
    last = session.scalar(select(func.max(Run.finished_at)).where(Run.status == RunStatus.SUCCESS))
    queued = session.scalar(select(func.count(Run.id)).where(Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING])))
    if not queued and (last is None or now - _aware(last) > timedelta(hours=config.RUN_CATCHUP_HOURS)):
        out["run_created"] = create_run(session, requested_by="rattrapage", **run_params_for_kind("full")).id
    compose_hour = config.SCHEDULE["digest"]["hour"]
    if now.weekday() == 0 and now.hour >= compose_hour:
        week = iso_week_label(now.date())
        if session.scalar(select(func.count(NewsletterIssue.id)).where(NewsletterIssue.iso_week == week)) == 0:
            out["digest_created"] = create_run(session, requested_by="rattrapage_digest",
                                               **run_params_for_kind("digest")).id
    return out


def health_snapshot(session, now=None):
    """RG50 : battement du worker, age du dernier run reussi, date de la derniere edition."""
    now = now or utcnow()
    beat = get_state(session, HEARTBEAT_KEY) or {}
    last = session.scalar(select(func.max(Run.finished_at)).where(Run.status == RunStatus.SUCCESS))
    issue = session.scalar(select(func.max(NewsletterIssue.created_at)))
    return {"worker_last_seen": datetime.fromisoformat(beat["at"]) if beat.get("at") else None,
            "last_success_run_age_hours": round((now - _aware(last)).total_seconds() / 3600, 2) if last else None,
            "last_issue_at": _aware(issue)}


if __name__ == "__main__":
    from models import init_db, make_engine, make_session_factory
    from run import seed

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Pipeline TrendPulse")
    parser.add_argument("--sources", help="sources separees par des virgules")
    parser.add_argument("--trends", help="identifiants de tendances separes par des virgules")
    parser.add_argument("--skip-collect", action="store_true")
    args = parser.parse_args()

    engine = init_db(make_engine())
    with make_session_factory(engine)() as s:
        seed(s)
        r = run_now(s, requested_by="cli",
                    sources=args.sources.split(",") if args.sources else None,
                    trend_ids=args.trends.split(",") if args.trends else None,
                    skip_steps=["collect", "normalize"] if args.skip_collect else None)
        print(json.dumps({"run_id": r.id, "status": r.status.value, "error": r.error,
                          "source_status": r.source_status}, indent=2, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# RG80 : exports CSV a chaque etape (collecte, normalisation, candidats, scores)
# ---------------------------------------------------------------------------


def _csv(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(header)
    for r in rows:
        w.writerow(["" if v is None else v for v in r])      # une donnee absente reste vide, jamais 0 (RG05)
    return buf.getvalue()


def export_csv(session, step):
    """RG80 : texte CSV (separateur point-virgule) d'une etape : collecte, normalisation, candidats ou scores."""
    if step == "collecte":
        q = select(SourceObservation).order_by(SourceObservation.id.desc()).limit(20000)
        return _csv(["run_id", "tendance", "source", "marche", "date_collecte", "statut", "erreur"],
                    ((o.run_id, o.trend_id, o.source_name, o.market, o.collected_at.isoformat(), o.status.value,
                      (o.error or "")[:200]) for o in session.scalars(q)))
    if step == "normalisation":
        q = select(WeeklySignal).order_by(WeeklySignal.trend_id, WeeklySignal.market, WeeklySignal.week).limit(200000)
        return _csv(["tendance", "marche", "semaine", "type_source", "source", "volume"],
                    ((w.trend_id, w.market, w.week.isoformat(), w.source_type.value, w.source_name, w.signal_volume)
                     for w in session.scalars(q)))
    if step == "candidats":
        cands = list(session.scalars(select(TrendCandidate).order_by(TrendCandidate.id)))
        info = candidate_transparency(session, cands)
        return _csv(["id", "terme", "secteur", "statut", "score_buzz", "nb_familles", "familles", "sources",
                     "premiere_observation", "derniere_observation", "raison"],
                    ((c.id, c.display_term or c.ngram, c.sector, c.status, c.buzz_score, len(info[c.id]["familles"]) or None,
                      ",".join(info[c.id]["familles"]), ",".join(c.sources or []), c.first_observed, c.last_observed,
                      info[c.id]["raison"]) for c in cands))
    if step == "scores":
        sub = select(func.max(TrendScore.id)).where(TrendScore.scoring_version == primary_version()) \
            .group_by(TrendScore.trend_id, TrendScore.market)
        rows = session.scalars(select(TrendScore).where(TrendScore.id.in_(sub)).order_by(TrendScore.trend_id, TrendScore.market))
        return _csv(["tendance", "marche", "semaine", "durabilite", "intervalle_bas", "intervalle_haut", "confiance",
                     "classe", "criteres_manquants", "version"],
                    ((s.trend_id, s.market or "global", s.as_of_week.isoformat(), s.durability, s.score_low, s.score_high,
                      s.confidence, s.classification, ",".join(s.missing_criteria or []), s.scoring_version) for s in rows))
    raise ValueError("etape inconnue : " + str(step))


EXPORT_STEPS = ("collecte", "normalisation", "candidats", "scores")


# ---------------------------------------------------------------------------
# RG82 : rapport lisible d'un calcul
# ---------------------------------------------------------------------------

REPORT_STATES = {"success": "ok", "error": "erreur", "disabled": "desactivee", "not_applicable": "sans objet",
                 "indisponible": "indisponible", "bloquee": "bloquee (403, 429 ou robots)", "quota": "quota atteint",
                 "hors_calendrier": "hors calendrier"}


def run_report(session, run_id=None, top=20):
    """
    RG82 : rapport en francais simple d'un calcul (le dernier par defaut).
    Etat de chaque source, termes extraits, candidats, 20 premiers avec source, secteur, famille et score,
    rejets avec leur raison, anomalies. Une valeur absente est ecrite "inconnu", jamais zero (RG05).
    """
    run = session.get(Run, run_id) if run_id else session.scalars(
        select(Run).where(Run.finished_at.is_not(None)).order_by(Run.id.desc())).first()
    if run is None:
        return "Aucun calcul termine."
    st = run.source_status or {}
    kind = (run.params or {}).get("kind") or "complet"
    lines = ["Rapport du calcul " + str(run.id) + " (" + kind + ")",
             "Resultat : " + ("reussi" if run.status == RunStatus.SUCCESS else "ECHEC, " + str(run.error or "cause inconnue")),
             "Debut : " + (run.started_at.isoformat(timespec="minutes") if run.started_at else "inconnu")
             + ", fin : " + (run.finished_at.isoformat(timespec="minutes") if run.finished_at else "inconnue"), ""]
    anomalies = []
    collect = {k: v for k, v in st.items() if not k.startswith("_") and isinstance(v, dict)}
    if collect:
        lines.append("Collecte des tendances suivies, par source :")
        for name, summary in sorted(collect.items()):
            if "state" in summary:
                lines.append("  - " + name + " : " + REPORT_STATES.get(summary["state"], summary["state"]))
                continue
            parts = [str(n) + " " + REPORT_STATES.get(s, s) for s, n in sorted(summary.items())]
            lines.append("  - " + name + " : " + ", ".join(parts))
            if not summary.get("success"):
                anomalies.append("la source " + name + " n'a rien rapporte de valide")
        lines.append("")
    tr = st.get("_trending")
    if tr:
        counts = tr.get("termes_par_source") or {}
        down = tr.get("indisponibles") or {}
        partial = tr.get("partielles") or {}
        lines.append("Decouverte, par source (termes extraits) :")
        for name in sorted(set(counts) | set(down)):
            fam = config.DISCOVERY_SOURCE_FAMILY.get(name, name)
            if name in down:
                lines.append("  - " + name + " (" + fam + ") : indisponible, " + str(down[name]))
            elif name in (tr.get("hors_calendrier") or {}):
                lines.append("  - " + name + " (" + fam + ") : hors calendrier, " + str(tr["hors_calendrier"][name]))
            else:
                lines.append("  - " + name + " (" + fam + ") : " + str(counts.get(name, 0)) + " termes"
                             + (", " + str(partial[name]) if partial.get(name) else ""))
        total = sum(counts.get(n, 0) for n in counts if n not in down)
        lines.append("Total : " + str(total) + " termes. Candidats touches : " + str(tr.get("candidats", "inconnu"))
                     + ", nouveaux : " + str(tr.get("nouveaux", "inconnu"))
                     + ", promus : " + str(len(tr.get("promus") or [])) + ".")
        lines.append("Exclus par les listes (mots et marques) : " + str(tr.get("termes_exclus", "inconnu"))
                     + ", sans secteur : " + str(tr.get("termes_sans_secteur", "inconnu"))
                     + ", confirmations sans candidat : " + str(tr.get("confirmations_sans_candidat", "inconnu")) + ".")
        if tr.get("rejetes_expires"):
            lines.append("Rejetes car jamais confirmes en " + str(config.DISCOVERY_EXPIRE_WEEKS) + " semaines : "
                         + str(tr["rejetes_expires"]) + ".")
        if tr.get("retires_sans_signal"):
            lines.append("Retires du suivi faute de signal : " + ", ".join(tr["retires_sans_signal"]) + ".")
        creators = [n for n in counts if n not in down and config.DISCOVERY_SOURCE_FAMILY.get(n) is not None
                    and n in config.DISCOVERY_CREATOR_SOURCES]
        if not any(counts.get(n) for n in creators):
            anomalies.append("aucune source creatrice (recherche ou contenu) n'a rapporte de terme : aucune promotion possible")
        if total == 0:
            anomalies.append("aucun terme extrait : sources indisponibles ou bloquees")
        lines.append("")
    cands = list(session.scalars(select(TrendCandidate).where(
        TrendCandidate.grouping == "decouverte", TrendCandidate.status.in_(("candidat", "suivi", "publie")))))
    cands.sort(key=lambda c: (c.buzz_score is None, -(c.buzz_score or 0), c.id))
    if cands:
        info = candidate_transparency(session, cands[:top])
        lines.append(str(min(top, len(cands))) + " premiers candidats sur " + str(len(cands)) + " (score de buzz) :")
        for i, c in enumerate(cands[:top], 1):
            lines.append("  " + str(i) + ". " + (c.display_term or c.ngram) + " | " + str(c.sector or "secteur inconnu")
                         + " | sources : " + ", ".join(c.sources or []) + " | familles : "
                         + ", ".join(info[c.id]["familles"]) + " | score : "
                         + (str(c.buzz_score) if c.buzz_score is not None else "inconnu") + " | statut : " + c.status)
            lines.append("     " + info[c.id]["raison"])
        lines.append("")
    rejected = [e for e in _read_jsonl(config.REVIEW_JOURNAL_PATH) if e.get("action") == "reject"][-10:]
    if rejected:
        lines.append("Derniers refus en relecture :")
        for e in rejected:
            lines.append("  - " + str(e.get("terme")) + " le " + str(e.get("date", ""))[:10] + ", motif : "
                         + str(e.get("motif") or "non precise"))
        lines.append("")
    if config.RULES_ERRORS:
        anomalies.append("fichier de regles refuse, valeurs par defaut appliquees : " + "; ".join(config.RULES_ERRORS))
    lines.append("Anomalies : " + ("aucune." if not anomalies else ""))
    lines += ["  - " + a for a in anomalies]
    return "\n".join(lines).replace("; ", ", ")


def write_report(session, run):
    """RG82 : ecrit data/suivi/rapports/rapport_<id>.txt et garde une copie sous rapport_dernier_calcul.txt."""
    text = run_report(session, run.id)
    folder = Path(config.REPORTS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ("rapport_" + str(run.id) + ".txt")).write_text(text + "\n", encoding="utf-8")
    (folder / "rapport_dernier_calcul.txt").write_text(text + "\n", encoding="utf-8")
    return text
