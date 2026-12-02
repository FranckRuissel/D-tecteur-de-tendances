"""
API REST TrendPulse.

Toutes les routes sauf /api/health exigent l'en-tete X-API-Key (exposition
ngrok). Sans API_KEY configuree, les routes protegees repondent 503.
RG36 : roles admin, commercial (perimetre client_ids, 403 sinon), lecture (aucune
ecriture). RG38 : chaque requete est journalisee dans access_log, sans corps.
Toutes les reponses sont des modeles Pydantic.

Lancement : uvicorn api:app --host 0.0.0.0 --port 8000
"""

import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, select, text

import agent
import collect
import config
import newsletter
import pipeline
import scoring
from collect import last_closed_week
from models import (
    AlertOut, AlertStatus, ClientOut, ComparableCaseOut, DashboardKpis, DashboardOut, HealthOut, MatchOut,
    NarrativeOut, NarrativeRecordOut, Origin, PitchOut, RunCreate, RunOut, Sector, TimingOut, TimingWithCases,
    TrendDetailOut, TrendListItem, TrendOut, TrendScoreOut, WeeklyPoint, ExplainOut, Recommendation,
    RecommendationRecord, RecommendationRecordOut, RecommendationsOut, AgentChatIn, AgentChatOut, ChatMessage,
    SynthesisIn, SynthesisOut, BacktestResult, Feedback, FeedbackIn, FeedbackOut, ImportOut,
    TrendCandidate, TrendCandidateOut, WhatIfIn, CandidatePatch, SubscriptionIn, SubscriptionOut, SubscriptionPrefs,
    AccessLog, find_api_key,
    Alert, Client, ClientMatch, ComparableCase, EtsScore, Forecast, Narrative, NewsletterIssue, Run, Subscription,
    TimingEstimate, Trend, TrendScore, TrendStatusRow, WeeklySignal,
)

VALIDATED_CLASSES = ("Validated Trend", "Accelerating Trend")


log_access = logging.getLogger("trendpulse.access")

# RG38 : key_id de la cle d'amorcage API_KEY dans access_log
BOOTSTRAP_KEY_ID = 0


@dataclass(frozen=True)
class Principal:
    """RG36 : identite de la cle appelante. client_ids None = tous les clients."""
    key_id: int
    role: str
    client_ids: Optional[frozenset]
    label: str

    def can_write(self):
        return self.role in ("admin", "commercial")

    def sees(self, client_id):
        return self.client_ids is None or client_id in self.client_ids


def check_client(request, principal, client_id):
    """RG36 : 403 si le client est hors du perimetre. Note le client pour le journal (RG38)."""
    if client_id:
        request.state.client_id = str(client_id)[:40]
        if not principal.sees(client_id):
            raise HTTPException(status_code=403, detail="Client hors du perimetre de cette cle")


def create_app(session_factory=None):
    state = {"factory": session_factory}

    @asynccontextmanager
    async def lifespan(app):
        if state["factory"] is None:
            from models import init_db, make_engine, make_session_factory
            from run import seed

            engine = init_db(make_engine())
            state["factory"] = make_session_factory(engine)
            with state["factory"]() as s:
                seed(s)
        yield

    app = FastAPI(title="TrendPulse API", version=config.SCORING_VERSION, docs_url="/docs", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    def get_session():
        with state["factory"]() as s:
            yield s

    def current_principal(request: Request, x_api_key: Optional[str] = Header(default=None)):
        """RG36 : cle d'amorcage API_KEY (admin) ou cle de la table api_keys, comparees en temps constant."""
        if not config.API_KEY:
            raise HTTPException(status_code=503, detail="API_KEY non configuree cote serveur")
        if not x_api_key:
            raise HTTPException(status_code=401, detail="X-API-Key invalide ou absente")
        # Comparaison en octets : compare_digest leve TypeError sur une chaine non ASCII (500 au lieu de 401)
        if secrets.compare_digest(x_api_key.encode(), config.API_KEY.encode()):
            principal = Principal(BOOTSTRAP_KEY_ID, "admin", None, "amorcage")
        else:
            with state["factory"]() as s:
                row = find_api_key(s, x_api_key)
                if row is None:
                    raise HTTPException(status_code=401, detail="X-API-Key invalide ou absente")
                row.last_used_at = datetime.now(timezone.utc)
                s.commit()
                ids = row.client_ids
                if row.role == "commercial":
                    # RG49 : le commercial voit les clients de son perimetre et ceux qu'il a importes, rien d'autre
                    owned = list(s.scalars(select(Client.id).where(Client.owner_key_id == row.id)))
                    ids = sorted(set(ids or []) | set(owned))
                principal = Principal(row.id, row.role, None if ids is None else frozenset(ids), row.label)
        request.state.key_id = principal.key_id
        # client_id porte par le chemin ou la requete : verifie ici pour toutes les routes
        check_client(request, principal,
                     request.path_params.get("client_id") or request.query_params.get("client_id"))
        return principal

    def require_writer(principal: Principal = Depends(current_principal)):
        if not principal.can_write():
            raise HTTPException(status_code=403, detail="Role lecture : aucune ecriture autorisee")
        return principal

    def require_admin(principal: Principal = Depends(current_principal)):
        if principal.role != "admin":
            raise HTTPException(status_code=403, detail="Role admin requis")
        return principal

    auth = [Depends(current_principal)]
    admin_auth = [Depends(require_admin)]

    def write_access_log(entry):
        try:
            with state["factory"]() as s:
                s.add(AccessLog(**entry))
                s.commit()
        except Exception as exc:          # le journal ne doit jamais casser une reponse
            log_access.warning("access_log | ecriture impossible : %s", exc)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        """RG38 : ts, key_id, route, method, status, client_id. Jamais le corps ni le texte du chat."""
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", None) or request.url.path
            await run_in_threadpool(write_access_log, {
                "ts": datetime.now(timezone.utc), "key_id": getattr(request.state, "key_id", None),
                "route": route[:200], "method": request.method[:10], "status": status,
                "client_id": getattr(request.state, "client_id", None)})

    # -- helpers -----------------------------------------------------------

    def latest_scores(session, market=None):
        """Dernier score par tendance pour une portee (global si market est None)."""
        cond = TrendScore.market.is_(None) if market is None else TrendScore.market == market
        # Version principale seulement (v2), la v1 reste en base pour comparaison
        sub = select(func.max(TrendScore.id)).where(cond, TrendScore.scoring_version == pipeline.primary_version()) \
            .group_by(TrendScore.trend_id)
        return {s.trend_id: s for s in session.scalars(select(TrendScore).where(TrendScore.id.in_(sub)))}

    def hidden_candidates(session):
        """RG44 : un candidat au statut candidat ou rejete n'est pas encore une tendance a montrer."""
        return {t for t, st in pipeline.candidate_statuses(session).items() if st in ("candidat", "rejete")}

    def latest_match_run_id(session):
        return session.scalar(select(func.max(ClientMatch.run_id)))

    def match_out(m, sources=None):
        # RG30 : chaque ligne porte le libelle reel ou simule de son client
        out = MatchOut.model_validate(m)
        out.client_data_source = (sources or {}).get(m.client_id)
        return out

    def client_sources(session):
        return {c.id: c.client_data_source.value for c in session.scalars(select(Client))}

    def alert_out(a, m):
        return AlertOut(id=a.id, match_id=a.match_id, run_id=m.run_id, trend_id=m.trend_id, client_id=m.client_id,
                        market=m.market, status=a.status, conditions=a.conditions, created_at=a.created_at)

    def run_alerts(session, status=None):
        run_id = latest_match_run_id(session)
        if run_id is None:
            return []
        q = (select(Alert, ClientMatch).join(ClientMatch, Alert.match_id == ClientMatch.id)
             .where(ClientMatch.run_id == run_id).order_by(ClientMatch.opportunity_score.desc()))
        if status:
            q = q.where(Alert.status == status)
        return [alert_out(a, m) for a, m in session.execute(q).all()]

    # -- routes ------------------------------------------------------------

    @app.get("/api/health", response_model=HealthOut)
    def health(session=Depends(get_session)):
        try:
            session.execute(text("SELECT 1"))
            db_ok = True
        except Exception:
            db_ok = False
        llm = {**agent.check_ollama(), "cache": agent.llm_cache.stats()}
        snap = pipeline.health_snapshot(session) if db_ok else {}
        return HealthOut(status="ok" if db_ok else "degraded", database=db_ok, llm=llm,
                         enabled_sources=config.ENABLED_SOURCES, scoring_version=config.SCORING_VERSION, **snap)

    @app.get("/api/dashboard", response_model=DashboardOut)
    def dashboard(session=Depends(get_session), principal: Principal = Depends(current_principal)):
        hidden = hidden_candidates(session)
        scores = {k: v for k, v in latest_scores(session).items() if k not in hidden}
        trends = {t.id: t for t in session.scalars(select(Trend)) if t.id not in hidden}
        values = [s.durability for s in scores.values() if s.durability is not None]
        alerts = [a for a in run_alerts(session) if principal.sees(a.client_id)]   # RG36
        last_run = session.scalar(select(Run).order_by(Run.id.desc()).limit(1))
        top = sorted(scores.values(), key=lambda s: (s.durability is not None, s.durability or 0), reverse=True)[:5]
        return DashboardOut(
            kpis=DashboardKpis(
                trends_tracked=len(trends),
                trends_validated_or_better=sum(1 for s in scores.values() if s.classification in VALIDATED_CLASSES),
                active_alerts=sum(1 for a in alerts if a.status == AlertStatus.ALERT),
                watchlist=sum(1 for a in alerts if a.status == AlertStatus.WATCHLIST),
                mean_durability=sum(values) / len(values) if values else None,
                last_run_id=last_run.id if last_run else None,
                last_run_status=last_run.status if last_run else None,
                last_run_finished_at=last_run.finished_at if last_run else None,
            ),
            top_trends=[TrendListItem(trend=TrendOut.model_validate(trends[s.trend_id]),
                                      latest_score=TrendScoreOut.model_validate(s)) for s in top],
            alerts=alerts[:5],
            source_status=(last_run.source_status if last_run else {}),
        )

    @app.get("/api/trends", response_model=list[TrendListItem], dependencies=auth)
    def list_trends(sector: Optional[Sector] = None, market: Optional[str] = None,
                    classification: Optional[str] = None, session=Depends(get_session)):
        scores = latest_scores(session, market.upper() if market else None)
        q = select(Trend).order_by(Trend.id)
        if sector:
            q = q.where(Trend.sector == sector)
        items = []
        hidden = hidden_candidates(session)
        for t in session.scalars(q):
            if t.id in hidden:
                continue
            s = scores.get(t.id)
            if classification and (s is None or s.classification != classification):
                continue
            if market and s is None:
                continue
            items.append(TrendListItem(trend=TrendOut.model_validate(t),
                                       latest_score=TrendScoreOut.model_validate(s) if s else None))
        return sorted(items, key=lambda i: (i.latest_score is not None and i.latest_score.durability is not None,
                                            i.latest_score.durability if i.latest_score and i.latest_score.durability else 0),
                      reverse=True)

    @app.get("/api/trends/{trend_id}", response_model=TrendDetailOut, dependencies=auth)
    def trend_detail(trend_id: str, market: Optional[str] = None, session=Depends(get_session)):
        trend = session.get(Trend, trend_id)
        if trend is None:
            raise HTTPException(status_code=404, detail="Tendance inconnue")
        cond = TrendScore.market.is_(None) if not market else TrendScore.market == market.upper()
        history = list(session.scalars(select(TrendScore).where(
            TrendScore.trend_id == trend_id, cond, TrendScore.scoring_version == pipeline.primary_version())
            .order_by(TrendScore.id)))
        as_of = history[-1].as_of_week if history else last_closed_week(datetime.now(timezone.utc).date())
        start = as_of - timedelta(weeks=config.DURABILITY["window_weeks"] - 1)
        sig_q = select(WeeklySignal).where(WeeklySignal.trend_id == trend_id, WeeklySignal.week >= start,
                                           WeeklySignal.week <= as_of).order_by(WeeklySignal.week)
        if market:
            sig_q = sig_q.where(WeeklySignal.market == market.upper())
        signals = list(session.scalars(sig_q))
        origins = {}
        for s in signals:
            o = (s.sector_data or {}).get("data_origin", "reel")
            origins[o] = origins.get(o, 0) + 1
        timing_items = []
        last_timing_run = session.scalar(select(func.max(TimingEstimate.run_id)).where(TimingEstimate.trend_id == trend_id))
        if last_timing_run:
            for te in session.scalars(select(TimingEstimate).where(
                    TimingEstimate.run_id == last_timing_run, TimingEstimate.trend_id == trend_id,
                    TimingEstimate.client_id.is_(None)).order_by(TimingEstimate.market)):
                cases = session.scalars(select(ComparableCase).where(ComparableCase.case_id.in_(te.analog_case_ids or [])))
                timing_items.append(TimingWithCases(estimate=TimingOut.model_validate(te),
                                                    comparable_cases=[ComparableCaseOut.model_validate(c) for c in cases]))
        narrative = None
        if history:
            n = session.scalar(select(Narrative).where(
                Narrative.entity_type == "trend_score",
                Narrative.entity_id.in_([str(h.id) for h in history])).order_by(Narrative.id.desc()).limit(1))
            narrative = NarrativeRecordOut.model_validate(n) if n else None
        return TrendDetailOut(
            trend=TrendOut.model_validate(trend),
            score_history=[TrendScoreOut.model_validate(h) for h in history],
            weekly_signals=[WeeklyPoint(week=s.week, market=s.market, source_type=s.source_type,
                                        source_name=s.source_name, signal_volume=s.signal_volume,
                                        event_linked=s.event_linked,
                                        data_origin=(s.sector_data or {}).get("data_origin")) for s in signals],
            timing=timing_items, narrative=narrative, data_origins=origins,
        )

    @app.get("/api/matches", response_model=list[MatchOut])
    def matches(trend_id: Optional[str] = None, client_id: Optional[str] = None, market: Optional[str] = None,
                level: Optional[str] = None, limit: int = Query(default=100, le=500), session=Depends(get_session),
                principal: Principal = Depends(current_principal)):
        run_id = latest_match_run_id(session)
        if run_id is None:
            return []
        q = select(ClientMatch).where(ClientMatch.run_id == run_id)
        if trend_id:
            q = q.where(ClientMatch.trend_id == trend_id)
        if client_id:
            q = q.where(ClientMatch.client_id == client_id)
        if market:
            q = q.where(ClientMatch.market == market.upper())
        if level:
            q = q.where(ClientMatch.level == level)
        rows = sorted((m for m in session.scalars(q) if principal.sees(m.client_id)),   # RG36
                      key=lambda m: m.opportunity_score or 0, reverse=True)[:limit]
        sources = client_sources(session)
        return [match_out(m, sources) for m in rows]

    @app.get("/api/alerts", response_model=list[AlertOut])
    def alerts(status: Optional[AlertStatus] = None, session=Depends(get_session),
               principal: Principal = Depends(current_principal)):
        return [a for a in run_alerts(session, status) if principal.sees(a.client_id)]   # RG36

    @app.get("/api/clients", response_model=list[ClientOut])
    def clients(session=Depends(get_session), principal: Principal = Depends(current_principal)):
        return [ClientOut.model_validate(c) for c in session.scalars(select(Client).order_by(Client.id))
                if principal.sees(c.id)]   # RG36

    @app.get("/api/pitch/{trend_id}/{client_id}", response_model=PitchOut)
    def pitch(trend_id: str, client_id: str, market: Optional[str] = None, refresh: bool = False,
              session=Depends(get_session), principal: Principal = Depends(current_principal)):
        run_id = latest_match_run_id(session)
        q = select(ClientMatch).where(ClientMatch.run_id == run_id, ClientMatch.trend_id == trend_id,
                                      ClientMatch.client_id == client_id)
        if market:
            q = q.where(ClientMatch.market == market.upper())
        candidates = sorted(session.scalars(q), key=lambda m: m.opportunity_score or 0, reverse=True)
        if not candidates:
            raise HTTPException(status_code=404, detail="Aucun match pour ce couple, lancez POST /api/runs")
        match = candidates[0]
        today = datetime.now(timezone.utc).date()
        ctx = pipeline.build_pitch_context(session, match, today)
        # Un match appartient a un run : un pitch LLM deja redige pour ce match
        # (par le step narrate ou un appel precedent) reste valable. refresh=true force
        # une nouvelle generation. Un pitch template est regenere : le LLM a pu revenir.
        stored = None if refresh else session.scalar(
            select(Narrative).where(Narrative.entity_type == "client_match", Narrative.entity_id == str(match.id),
                                    Narrative.origin == Origin.llm).order_by(Narrative.id.desc()).limit(1))
        allowed = {e["evidence_id"] for e in ctx["evidence"]}
        if stored and set(stored.content.get("cited_evidence_ids") or []) <= allowed:
            out = NarrativeOut(origin=stored.origin, model=stored.model, content=stored.content)
        else:
            out = agent.generate_pitch(ctx)
            if principal.can_write():   # RG36 : le role lecture n'ecrit rien, le pitch est seulement renvoye
                session.add(Narrative(entity_type="client_match", entity_id=str(match.id), origin=out.origin,
                                      model=out.model, content=out.content))
                session.commit()
        return PitchOut(trend_id=trend_id, client_id=client_id, market=match.market, match=match_out(match),
                        narrative=out, evidence_ids=[e["evidence_id"] for e in ctx["evidence"]])

    @app.post("/api/runs", response_model=RunOut, status_code=202, dependencies=admin_auth)
    def create_run(body: RunCreate, session=Depends(get_session)):
        known = set(collect.build_registry())
        unknown = sorted(set(body.sources or []) - known)
        if unknown:
            raise HTTPException(status_code=422, detail="Sources inconnues : " + ", ".join(unknown))
        if body.trend_ids:
            found = set(session.scalars(select(Trend.id).where(Trend.id.in_(body.trend_ids))))
            missing = sorted(set(body.trend_ids) - found)
            if missing:
                raise HTTPException(status_code=422, detail="Tendances inconnues : " + ", ".join(missing))
        # RG50 : kind=full (pipeline complet), daily (collecte rapide), digest (composition des editions)
        params = pipeline.run_params_for_kind(body.kind)
        if body.sources:
            params["sources"] = body.sources
        run = pipeline.create_run(session, requested_by=body.requested_by, trend_ids=body.trend_ids,
                                  as_of_date=body.as_of_date.isoformat() if body.as_of_date else None, **params)
        return RunOut.model_validate(run)

    @app.get("/api/runs/{run_id}", response_model=RunOut, dependencies=auth)
    def get_run(run_id: int, session=Depends(get_session)):
        run = session.get(Run, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run inconnu")
        return RunOut.model_validate(run)

    # -- phase D : explication et recommandations ------------------------------

    @app.get("/api/trend/{trend_id}/explain", response_model=ExplainOut, dependencies=auth)
    def explain(trend_id: str, market: Optional[str] = None, session=Depends(get_session)):
        """RG31 : contribution de chaque critere, la somme des points egale le score."""
        if session.get(Trend, trend_id) is None:
            raise HTTPException(status_code=404, detail="Tendance inconnue")
        mk = market.upper() if market else None
        ts = latest_scores(session, mk).get(trend_id)
        if ts is None:
            raise HTTPException(status_code=404, detail="Aucun score pour cette portee")
        crit = ts.criteria or {}
        penalty = (crit.get("_penalite") or {}).get("value") or 0
        items = scoring.explain_contributions(crit, penalty, ts.durability)
        te = None
        if mk:
            te = session.scalar(select(TimingEstimate).where(TimingEstimate.trend_id == trend_id,
                                                             TimingEstimate.market == mk,
                                                             TimingEstimate.client_id.is_(None))
                                .order_by(TimingEstimate.id.desc()))
        v2 = crit.get("_v2") or {}
        # RG42 : ETS par source du dernier run, contribution de chaque indicateur (somme = ETS de la source)
        scope = mk or config.GLOBAL_MARKET
        last_run = session.scalar(select(func.max(EtsScore.run_id)).where(EtsScore.trend_id == trend_id))
        ets_items = []
        for r in session.scalars(select(EtsScore).where(EtsScore.trend_id == trend_id, EtsScore.run_id == last_run,
                                                        EtsScore.market.in_([scope, config.GLOBAL_MARKET]))
                                 .order_by(EtsScore.source_name, EtsScore.market)):
            ets_items.append({"source_name": r.source_name + ("" if r.market == scope else " (global)"),
                              "family": r.family, "window_end": r.window_end, "ets": r.ets, "flags": r.flags or [],
                              "data_origin": r.data_origin,
                              "contributions": (r.indicators or {}).get("contributions") or []})
        st = session.scalar(select(TrendStatusRow).where(TrendStatusRow.trend_id == trend_id,
                                                         TrendStatusRow.market == scope))
        status_out = None if st is None else {"status": st.status, "label": config.STATUS_LABELS.get(st.status),
                                              "ets_intensity": st.ets_intensity, "confirmation": st.confirmation,
                                              "families": st.families}
        return ExplainOut(
            ets_by_source=ets_items, status=status_out,
            trend_id=trend_id, market=mk, scoring_version=ts.scoring_version, score=ts.durability,
            classification=ts.classification, contributions=items,
            points_total=sum(i["points"] for i in items) if ts.durability is not None else None,
            indicators_v2={"persistance": (crit.get("persistance") or {}).get("detail"),
                           "regularite": (crit.get("regularite") or {}).get("detail"),
                           "penalite": (crit.get("_penalite") or {}).get("detail"),
                           "saisonnalite": v2.get("season"), "debut_tendance": v2.get("trend_start")},
            flags=ts.flags or [], interval={"score_low": ts.score_low, "score_high": ts.score_high},
            analogs=te.analogs if te else None, missing_criteria=ts.missing_criteria or [],
        )

    def _latest_reco_run(session, client_id):
        return session.scalar(select(func.max(RecommendationRecord.run_id)).where(
            RecommendationRecord.client_id == client_id))

    @app.get("/api/recommendations/{client_id}", response_model=RecommendationsOut, dependencies=auth)
    def recommendations(client_id: str, market: Optional[str] = None, limit: int = Query(5, ge=1, le=5),
                        session=Depends(get_session)):
        client = session.get(Client, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client inconnu")
        run_id = _latest_reco_run(session, client_id)
        out = RecommendationsOut(client_id=client_id, client_data_source=client.client_data_source.value,
                                 run_id=run_id, market=market.upper() if market else None)
        if run_id is None:
            out.message = "Aucune recommandation calculee pour ce client"
            return out
        q = select(RecommendationRecord).where(RecommendationRecord.client_id == client_id,
                                               RecommendationRecord.run_id == run_id)
        if market:
            q = q.where(RecommendationRecord.market == market.upper())
        for r in session.scalars(q.order_by(RecommendationRecord.market, RecommendationRecord.rank)):
            if r.bucket == "sorti":
                out.sorties.append(r.payload)
                continue
            bucket = getattr(out, r.bucket)
            if r.rank <= min(limit, config.RECO_LIMITS[r.bucket]):
                bucket.append(Recommendation.model_validate(r.payload))
        return out

    @app.get("/api/recommendations/{client_id}/history", response_model=list[RecommendationRecordOut],
             dependencies=auth)
    def recommendations_history(client_id: str, session=Depends(get_session)):
        if session.get(Client, client_id) is None:
            raise HTTPException(status_code=404, detail="Client inconnu")
        return list(session.scalars(select(RecommendationRecord).where(RecommendationRecord.client_id == client_id)
                                    .order_by(RecommendationRecord.run_id, RecommendationRecord.id)))

    # -- phase E : agent en lecture seule (RG17, RG18) --------------------------

    def agent_connection(session):
        """Connexion de l'agent : role agent_ro si AGENT_DATABASE_URL est fourni, sinon la base courante."""
        if config.AGENT_DATABASE_URL:
            if "agent_engine" not in state:
                from models import make_engine
                state["agent_engine"] = make_engine(config.AGENT_DATABASE_URL)
            return state["agent_engine"].connect()
        return session.connection()

    @app.post("/api/agent/chat", response_model=AgentChatOut)
    def agent_chat(body: AgentChatIn, request: Request, session=Depends(get_session),
                   principal: Principal = Depends(require_writer)):
        check_client(request, principal, body.context.client_id if body.context else None)
        # RG36 : la memoire est cloisonnee par cle, un session_id ne donne pas acces a l'historique d'un autre
        stored_session = (str(principal.key_id) + ":" + body.session_id)[:80]
        n = config.AGENT_MEMORY_EXCHANGES * 2
        history = list(session.scalars(select(ChatMessage).where(ChatMessage.session_id == stored_session)
                                       .order_by(ChatMessage.id.desc()).limit(n)))[::-1]
        conn = agent_connection(session)
        try:
            ans = agent.chat(conn, body.message, body.context.model_dump() if body.context else None,
                             [{"role": h.role, "content": h.content} for h in history],
                             allowed_clients=principal.client_ids)
        finally:
            if config.AGENT_DATABASE_URL:
                conn.close()
        session.add(ChatMessage(session_id=stored_session, role="user", content=body.message))
        session.add(ChatMessage(session_id=stored_session, role="assistant", content=ans.answer,
                                origin=ans.origin.value, tools_used=ans.tools_used))
        session.commit()
        return AgentChatOut(session_id=body.session_id, **ans.model_dump())

    @app.post("/api/agent/synthesis", response_model=SynthesisOut)
    def agent_synthesis(body: SynthesisIn, request: Request, session=Depends(get_session),
                        principal: Principal = Depends(require_writer)):
        check_client(request, principal, body.client_id)
        if body.kind.value == "trend_brief" and not body.trend_id:
            raise HTTPException(status_code=422, detail="trend_id requis pour trend_brief")
        if body.kind.value == "client_brief" and not body.client_id:
            raise HTTPException(status_code=422, detail="client_id requis pour client_brief")
        conn = agent_connection(session)
        try:
            ans = agent.synthesis(conn, body.kind.value, body.trend_id, body.client_id,
                                  body.market.upper() if body.market else None, allowed_clients=principal.client_ids)
        finally:
            if config.AGENT_DATABASE_URL:
                conn.close()
        entity = body.trend_id or body.client_id or "global"
        row = Narrative(entity_type="synthesis_" + body.kind.value, entity_id=entity, origin=ans.origin,
                        model=config.AGENT_LLM_MODEL if ans.origin.value == "llm" else None,
                        content=ans.model_dump(mode="json"))
        session.add(row)
        session.commit()
        return SynthesisOut(kind=body.kind, narrative_id=row.id, **ans.model_dump())

    # -- RG45 : projection statistique (remplace RG19) ---------------------------

    @app.get("/api/predict/{trend_id}", dependencies=auth)
    def predict(trend_id: str, market: Optional[str] = None, session=Depends(get_session)):
        """Derniere projection stockee (table forecasts), sinon calculee a la volee sans stockage. Jamais d'alerte."""
        if session.get(Trend, trend_id) is None:
            raise HTTPException(status_code=404, detail="Tendance inconnue")
        mk = market.upper() if market else config.GLOBAL_MARKET
        fc = session.scalar(select(Forecast).where(Forecast.trend_id == trend_id, Forecast.market == mk)
                            .order_by(Forecast.id.desc()))
        if fc is not None:
            out = {"source": fc.source_name, "status": fc.status, "horizons": fc.horizons, "direction": fc.direction,
                   "peak": fc.peak, "duration": fc.duration, "reliability": fc.reliability,
                   "reliability_detail": fc.reliability_detail, "run_id": fc.run_id, "stored": True}
        else:
            (_m, source, res), = pipeline.forecast_for_trend(session, trend_id, [mk])
            out = {"source": source, **{k: v for k, v in res.items() if k != "label"}, "stored": False}
        return {"trend_id": trend_id, "market": mk, "label": config.FORECAST_LABEL, **out, "alert_triggered": False}

    # -- phase G : fonctionnalites commerciales -------------------------------

    @app.post("/api/clients/import", response_model=ImportOut)
    async def clients_import(request: Request, kind: str = Query(..., pattern="^(clients|sales)$"),
                             client_id: Optional[str] = None, principal: Principal = Depends(require_writer)):
        """
        RG30, RG49 : import des clients (kind=clients) ou des ventes (kind=sales, client_id
        requis) en JSON (liste) ou CSV (text/csv). Le fichier est rattache a la cle
        appelante (clients.owner_key_id), client_data_source = reel. UTF-8, 5 Mo et 5000
        lignes au plus, rejet ligne par ligne, formules refusees. Le fichier brut n'est
        jamais conserve. Les ventes passent par le collecteur csv_import.
        """
        raw = await request.body()
        try:
            rows, is_csv = newsletter.parse_upload(raw, request.headers.get("content-type"))
        except newsletter.ImportRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        owner = principal.key_id
        with state["factory"]() as session:
            if kind == "clients":
                return newsletter.import_clients(session, rows, is_csv, owner)
            if not client_id or session.get(Client, client_id) is None:
                raise HTTPException(status_code=422, detail="client_id existant requis pour importer des ventes")
            check_client(request, principal, client_id)
            return newsletter.import_sales(session, rows, client_id, owner)

    @app.get("/api/trackrecord", dependencies=auth)
    def trackrecord(session=Depends(get_session)):
        """Resultats du backtest stockes, libelles "retro-test sur N cas". Aucun taux de precision."""
        rows = list(session.scalars(select(BacktestResult).order_by(BacktestResult.id)))
        batches = {}
        for r in rows:
            b = batches.setdefault(r.batch, {"batch": r.batch, "cases": {}})
            case = b["cases"].setdefault((r.term, r.market, str(r.as_of)), {
                "term": r.term, "market": r.market, "as_of": r.as_of, "label_equipe": r.label})
            case[r.version] = {"durability": r.durability, "classification": r.classification,
                               "score_low": r.score_low, "score_high": r.score_high}
        out = []
        for b in batches.values():
            cases = list(b["cases"].values())
            out.append({"batch": b["batch"], "label": "rétro-test sur " + str(len(cases)) + " cas", "cases": cases})
        return {"label": "rétro-test sur " + str(sum(len(b["cases"]) for b in out)) + " cas",
                "note": "résultats descriptifs, aucun taux de précision", "batches": out}

    @app.post("/api/feedback", response_model=FeedbackOut, status_code=201)
    def feedback(body: FeedbackIn, request: Request, session=Depends(get_session),
                 principal: Principal = Depends(require_writer)):
        """RG20 : stocke le retour commercial. Les poids ne sont jamais modifies."""
        match = session.get(ClientMatch, body.match_id)
        if match is None:
            raise HTTPException(status_code=404, detail="Match inconnu")
        check_client(request, principal, match.client_id)   # RG36
        row = Feedback(match_id=body.match_id, status=body.status, note=body.note)
        session.add(row)
        session.commit()
        return row

    @app.post("/api/whatif")
    def whatif(body: WhatIfIn, request: Request, session=Depends(get_session),
               principal: Principal = Depends(current_principal)):
        """Rien n'est enregistre : autorise au role lecture. RG36 : client dans le perimetre."""
        check_client(request, principal, body.client_id)
        res = pipeline.whatif(session, body.trend_id, body.client_id, body.market.upper() if body.market else None,
                              body.innovation_cycle_months)
        if res is None:
            raise HTTPException(status_code=404, detail="Tendance ou client inconnu")
        return res

    @app.get("/api/brief/{match_id}")
    def brief(match_id: int, request: Request, format: str = Query("json", pattern="^(json|markdown)$"),
              session=Depends(get_session), principal: Principal = Depends(current_principal)):
        match = session.get(ClientMatch, match_id)
        if match is not None:
            check_client(request, principal, match.client_id)   # RG36
        res = pipeline.build_brief(session, match_id)
        if res is None:
            raise HTTPException(status_code=404, detail="Match inconnu")
        data, md = res
        if format == "markdown":
            return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")
        return {**data, "markdown": md}

    # -- RG44 : radar de candidats ----------------------------------------------

    @app.get("/api/candidates", response_model=list[TrendCandidateOut], dependencies=auth)
    def candidates(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), session=Depends(get_session)):
        """Candidats du radar (candidat, suivi, publie, rejete). Jamais d'alerte sur un candidat non publie."""
        q = select(TrendCandidate).order_by(TrendCandidate.id.desc()).limit(limit)
        if status:
            q = q.where(TrendCandidate.status == status)
        return list(session.scalars(q))

    @app.patch("/api/candidates/{candidate_id}", response_model=TrendCandidateOut, dependencies=admin_auth)
    def patch_candidate(candidate_id: int, body: CandidatePatch, session=Depends(get_session)):
        """RG44 : approve (publie) ou reject (rejete). sector classe un candidat a_classer."""
        cand = session.get(TrendCandidate, candidate_id)
        if cand is None:
            raise HTTPException(status_code=404, detail="Candidat inconnu")
        if body.sector is not None:
            cand.sector = body.sector.value
        if body.action == "approve":
            if cand.sector not in ("food_beverage", "fragrance", "beauty"):
                raise HTTPException(status_code=422, detail="Secteur requis pour publier un candidat a_classer")
            cand.status = "publie"
        else:
            cand.status = "rejete"
        session.commit()
        return cand

    # -- RG48 : abonnements ----------------------------------------------------

    @app.post("/api/subscriptions", status_code=202)
    def subscribe(body: SubscriptionIn, session=Depends(get_session), principal: Principal = Depends(current_principal)):
        """Double opt-in : un email de confirmation est envoye (ecrit dans data/outbox en dry run)."""
        bad = [c for c in body.client_ids if not principal.sees(c)]
        if bad:
            raise HTTPException(status_code=403, detail="Clients hors du perimetre de cette cle")
        sub, state_value = newsletter.create_subscription(session, body, principal.key_id)
        if state_value == "deja_actif":
            raise HTTPException(status_code=409, detail="Abonnement deja actif, utilisez PUT /api/subscriptions/me")
        return {"id": sub.id, "status": "confirmation_envoyee", "consent_text_version": sub.consent_text_version}

    @app.get("/api/subscriptions/confirm/{token}", response_class=HTMLResponse)
    def subscription_confirm(token: str, session=Depends(get_session)):
        """Sans cle d'API. Jeton a usage unique, stocke en hash."""
        if newsletter.confirm_subscription(session, token) is None:
            raise HTTPException(status_code=404, detail="Lien invalide ou deja utilise")
        return HTMLResponse("<p>Abonnement confirme. Vous recevrez la prochaine edition TrendPulse.</p>")

    @app.get("/api/subscriptions/unsubscribe/{token}", response_class=HTMLResponse)
    def subscription_unsubscribe(token: str, session=Depends(get_session)):
        """Desinscription en un clic, sans cle d'API. Jeton a usage unique, stocke en hash."""
        if newsletter.unsubscribe(session, token) is None:
            raise HTTPException(status_code=404, detail="Lien invalide ou deja utilise")
        return HTMLResponse("<p>Vous etes desinscrit de la veille TrendPulse.</p>")

    @app.post("/api/subscriptions/unsubscribe/{token}", response_class=HTMLResponse)
    def subscription_unsubscribe_post(token: str, session=Depends(get_session)):
        """List-Unsubscribe-Post (desinscription en un clic depuis le client mail)."""
        return subscription_unsubscribe(token, session)

    def _my_subscription(session, principal):
        sub = session.scalar(select(Subscription).where(Subscription.owner_key_id == principal.key_id)
                             .order_by(Subscription.id.desc()))
        if sub is None:
            raise HTTPException(status_code=404, detail="Aucun abonnement pour cette cle")
        return sub

    @app.get("/api/subscriptions/me", response_model=SubscriptionOut)
    def subscription_me(session=Depends(get_session), principal: Principal = Depends(current_principal)):
        return _my_subscription(session, principal)

    @app.put("/api/subscriptions/me", response_model=SubscriptionOut)
    def subscription_me_update(body: SubscriptionPrefs, session=Depends(get_session),
                               principal: Principal = Depends(current_principal)):
        bad = [c for c in body.client_ids if not principal.sees(c)]
        if bad:
            raise HTTPException(status_code=403, detail="Clients hors du perimetre de cette cle")
        sub = _my_subscription(session, principal)
        newsletter.update_subscription(sub, body)
        session.commit()
        return sub

    @app.get("/api/subscriptions", response_model=list[SubscriptionOut], dependencies=admin_auth)
    def subscriptions_list(session=Depends(get_session)):
        return list(session.scalars(select(Subscription).order_by(Subscription.id)))

    @app.delete("/api/subscriptions/{subscription_id}", status_code=204, dependencies=admin_auth)
    def subscription_delete(subscription_id: int, session=Depends(get_session)):
        sub = session.get(Subscription, subscription_id)
        if sub is None:
            raise HTTPException(status_code=404, detail="Abonnement inconnu")
        session.delete(sub)
        session.commit()

    # -- RG47, RG50 : newsletters ------------------------------------------------

    @app.post("/api/newsletters/send", dependencies=admin_auth)
    def newsletters_send(dry_run: bool = True, session=Depends(get_session)):
        """Envoi des editions de la semaine. dry_run=true : HTML ecrit dans data/outbox."""
        return newsletter.send_week(session, dry_run=dry_run)

    @app.get("/api/newsletters/preview", response_class=HTMLResponse)
    def newsletters_preview(sector: str = Query(..., pattern="^(food_beverage|fragrance|beauty|general)$"),
                            subscription_id: Optional[int] = None, session=Depends(get_session),
                            principal: Principal = Depends(current_principal)):
        """Apercu de la derniere edition composee, personnalisee pour un abonnement (admin ou titulaire)."""
        issue = session.scalar(select(NewsletterIssue).where(NewsletterIssue.sector == sector)
                               .order_by(NewsletterIssue.iso_week.desc(), NewsletterIssue.version.desc()))
        if issue is None:
            raise HTTPException(status_code=404, detail="Aucune edition composee, lancez make digest")
        sub = None
        if subscription_id is not None:
            sub = session.get(Subscription, subscription_id)
            if sub is None:
                raise HTTPException(status_code=404, detail="Abonnement inconnu")
            if principal.role != "admin" and sub.owner_key_id != principal.key_id:
                raise HTTPException(status_code=403, detail="Abonnement d'une autre cle")
        _sections, _subject, html_value, _text, _unsub = newsletter.build_email(issue, sub)
        return HTMLResponse(html_value)

    return app


app = create_app()
