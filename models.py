"""
Modele de donnees : contrats Pydantic, tables SQLAlchemy et connexion.
"""

import re
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import (
    Boolean, create_engine, inspect, select, text, Date, DateTime, Enum as SAEnum, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

import config


# ===========================================================================
# Section : ex schemas.py
# Contrats de donnees (Pydantic v2).
#
# Listes fermees en Enum. Les schemas sectoriels ont tous leurs champs
# optionnels : None veut dire indisponible, jamais zero (RG05).
# ===========================================================================

# ---------------------------------------------------------------------------
# Listes fermees
# ---------------------------------------------------------------------------


class Sector(str, Enum):
    food_beverage = "food_beverage"
    fragrance = "fragrance"
    beauty = "beauty"


class SourceType(str, Enum):
    # Les 9 types comptes dans la diversite (RG03)
    social = "social"
    presse_generale = "presse_generale"
    presse_professionnelle = "presse_professionnelle"
    recherche_academique = "recherche_academique"
    brevet = "brevet"
    lancement_produit = "lancement_produit"
    retail_ecommerce = "retail_ecommerce"
    salon_professionnel = "salon_professionnel"
    institutionnel_reglementaire = "institutionnel_reglementaire"
    # Hors liste de diversite : Wikipedia Pageviews sert seulement a la persistance
    reference_persistance = "reference_persistance"


class SourceStatus(str, Enum):
    success = "success"
    error = "error"
    disabled = "disabled"
    not_applicable = "not_applicable"
    # RG21 : cle absente, aucun flux active ou aucun fichier a importer.
    # Comme error, ne produit jamais de zero (RG05).
    indisponible = "indisponible"
    # RG52 : 403, 429, captcha ou robots.txt interdit, source arretee pour le run
    bloquee = "bloquee"
    # RG53 : budget de quota atteint (YouTube)
    quota = "quota"


class RunStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class MaturityStage(str, Enum):
    signal_faible = "signal_faible"
    emergent = "emergent"
    croissance = "croissance"
    maturite = "maturite"
    declin = "declin"


class ConfidenceLevel(str, Enum):
    faible = "faible"
    moyen = "moyen"
    eleve = "élevé"


class DataOrigin(str, Enum):
    reel = "reel"
    simule = "simule"
    estime = "estime"
    proxy = "proxy"


class ClientDataSource(str, Enum):
    reel = "reel"
    simule = "simule"
    absent = "absent"


class Origin(str, Enum):
    llm = "llm"
    template = "template"


class AlertStatus(str, Enum):
    ALERT = "ALERT"
    WATCHLIST = "WATCHLIST"


# ---------------------------------------------------------------------------
# Referentiels (seed)
# ---------------------------------------------------------------------------


class TrendProfile(BaseModel):
    """Profil estime de la tendance, sert au Client Fit (RG07)."""
    price_tier: Optional[str] = None
    target_segments: Optional[list[str]] = None
    target_age_range: Optional[list[int]] = None
    claim_types: Optional[list[str]] = None
    estimated: bool = True


class TrendIn(BaseModel):
    id: str
    label: str
    sector: Sector
    category: str
    query_terms: dict[str, Any] = Field(default_factory=dict)
    profile: TrendProfile = Field(default_factory=TrendProfile)
    to_confirm: bool = False
    notes: Optional[str] = None
    # RG70 : "surveillance" = liste de suivi (les 8 de depart), "validation" = tendances deja connues,
    # servent seulement au test de reussite (run.py backtest), jamais collectees chaque jour ni comptees comme decouvertes
    # RG74 : "decouverte" = tendance promue par la decouverte, lue dans data/suivi/tendances_decouvertes.json
    origine: Literal["surveillance", "validation", "decouverte"] = "surveillance"


class LaunchWindow(BaseModel):
    start: Optional[str] = None
    end: Optional[str] = None


class RecentLaunch(BaseModel):
    label: str
    date: Optional[str] = None
    category: Optional[str] = None
    ingredients: list[str] = Field(default_factory=list)


class ClientIn(BaseModel):
    """Client simule (RG08). Libelles generiques, jamais de marque reelle."""
    id: str
    label: str
    sector: Sector
    brand_positioning: Optional[str] = None
    price_tier: Optional[str] = None
    brand_values: list[str] = Field(default_factory=list)
    target_segments: list[str] = Field(default_factory=list)
    target_age_range: Optional[list[int]] = None
    product_categories: list[str] = Field(default_factory=list)
    recent_launches: list[RecentLaunch] = Field(default_factory=list)
    active_markets: list[str] = Field(default_factory=list)
    account_size_tier: Optional[str] = None
    strategic_flag: Optional[bool] = None
    innovation_cycle_months: Optional[int] = None
    next_launch_window: Optional[LaunchWindow] = None
    relationship_status: Optional[str] = None
    client_data_source: ClientDataSource = ClientDataSource.simule


class ComparableCaseIn(BaseModel):
    case_id: str
    case_label: str
    sector: Sector
    origin_market: Optional[str] = None
    target_market: Optional[str] = None
    first_signal_date: Optional[str] = None
    mainstream_date: Optional[str] = None
    observed_delay_months: Optional[float] = None
    source_url: Optional[str] = None
    verified: bool = False
    date_confidence: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("*", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @model_validator(mode="after")
    def _verified_requires_proof(self):
        # RG10 : un cas n'est verifie que s'il a une URL, deux dates et un delai
        if self.verified and not (self.source_url and self.first_signal_date and self.mainstream_date
                                  and self.observed_delay_months is not None):
            self.verified = False
        return self


class KnownEventIn(BaseModel):
    trend_id: str
    market: Optional[str] = None
    event_date: date
    event_label: str
    source_url: Optional[str] = None


class CalendarEventIn(BaseModel):
    """RG23a : evenement calendaire. Une date manquante (TODO) n'est jamais chargee."""
    date_start: date
    date_end: date
    name: str
    market: str = Field(min_length=2, max_length=2)
    kind: str
    source_url: Optional[str] = None


class CsvImportRow(BaseModel):
    """B5 : ligne d'import CSV client (retail_ecommerce). Toute ligne invalide est rejetee."""
    model_config = ConfigDict(extra="forbid")
    concept_id: str = Field(min_length=1)
    market: str = Field(pattern=r"^[A-Z]{2}$")
    week: date
    metric: str
    value: float = Field(ge=0)
    source_name: str = Field(min_length=1, max_length=40)

    @field_validator("week")
    @classmethod
    def _monday(cls, v):
        if v.weekday() != 0:
            raise ValueError("week doit etre un lundi")
        return v

    @field_validator("metric")
    @classmethod
    def _metric(cls, v):
        if v not in ("units", "availability_pct", "rank"):
            raise ValueError("metric doit etre units, availability_pct ou rank")
        return v

    @model_validator(mode="after")
    def _bounds(self):
        if self.metric == "availability_pct" and self.value > 100:
            raise ValueError("availability_pct doit etre entre 0 et 100")
        if self.metric == "rank" and (self.value < 1 or self.value != int(self.value)):
            raise ValueError("rank doit etre un entier superieur ou egal a 1")
        return self


# ---------------------------------------------------------------------------
# Collecte et signaux
# ---------------------------------------------------------------------------


class CollectResult(BaseModel):
    """Structure standard retournee par tout collecteur (JSON-serialisable)."""
    source_name: str
    source_type: SourceType
    trend_id: str
    market: str
    collected_at: datetime
    status: SourceStatus
    error: Optional[str] = None
    source_url: Optional[str] = None
    request_count: int = 0
    payload: dict[str, Any] = Field(default_factory=dict)


class SignalData(BaseModel):
    """Champs communs a tous les signaux."""
    model_config = ConfigDict(extra="forbid")
    data_origin: DataOrigin = DataOrigin.reel
    proxy: Optional[bool] = None
    categories: Optional[list[str]] = None
    # B6 proxy de distribution Open Food Facts et Open Beauty Facts : pays et magasins distincts
    distribution_breadth: Optional[dict[str, int]] = None
    extra: Optional[dict[str, Any]] = None


class FoodSignalData(SignalData):
    menu_penetration: Optional[float] = None
    menu_channel: Optional[str] = None
    product_launch_count: Optional[int] = None
    launch_brand_tier: Optional[str] = None
    ingredient_price_index: Optional[float] = None
    supply_tension_flag: Optional[bool] = None
    claim_type: Optional[str] = None
    regulatory_status: Optional[str] = None


class FragranceSignalData(SignalData):
    olfactive_family: Optional[str] = None
    olfactive_note: Optional[str] = None
    note_position: Optional[str] = None
    launch_count_fine: Optional[int] = None
    launch_count_mass: Optional[int] = None
    launch_segment: Optional[str] = None
    press_mention_count: Optional[int] = None
    ingredient_origin: Optional[str] = None
    raw_material_price_index: Optional[float] = None


class BeautySignalData(SignalData):
    active_ingredient: Optional[str] = None
    inci_name: Optional[str] = None
    routine_context: Optional[str] = None
    benefit_claim: Optional[str] = None
    sku_count: Optional[int] = None
    launch_brand_tier: Optional[str] = None
    review_volume: Optional[int] = None
    review_sentiment: Optional[float] = None
    claim_regulatory_status: Optional[str] = None
    origin_market: Optional[str] = None


SECTOR_SIGNAL_SCHEMAS = {
    Sector.food_beverage: FoodSignalData,
    Sector.fragrance: FragranceSignalData,
    Sector.beauty: BeautySignalData,
}


class WeeklySignalIn(BaseModel):
    """Signal normalise : une ligne par tendance x marche x semaine x source (RG01)."""
    observation_id: int
    trend_id: str
    market: str = Field(min_length=2, max_length=2)
    week: date
    source_type: SourceType
    source_name: str
    source_url: Optional[str] = None
    signal_volume: float = Field(ge=0)
    event_linked: bool = False
    event_label: Optional[str] = None
    sector_data: dict[str, Any] = Field(default_factory=dict)
    # RG01 : hebdomadaire par defaut, mensuelle pour OpenAlex (ramenee au premier lundi du mois)
    granularity: str = "hebdomadaire"
    # B4 ton moyen GDELT, "ton de la presse", jamais utilise dans un score
    tone_mean: Optional[float] = None

    @field_validator("week")
    @classmethod
    def _monday(cls, v):
        if v.weekday() != 0:
            raise ValueError("week doit etre un lundi")
        return v


# ---------------------------------------------------------------------------
# Sorties LLM (RG15)
# ---------------------------------------------------------------------------


class PitchContent(BaseModel):
    """Who to call, why now, what to say. Aucun champ de score."""
    model_config = ConfigDict(extra="forbid")
    who_to_call: str = Field(min_length=3, max_length=600)
    why_now: str = Field(min_length=3, max_length=900)
    what_to_say: str = Field(min_length=3, max_length=1200)
    next_step: str = Field(min_length=3, max_length=400)
    cited_evidence_ids: list[str] = Field(default_factory=list)


class TrendSummaryContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=3, max_length=900)
    durability_explanation: str = Field(min_length=3, max_length=900)
    cited_evidence_ids: list[str] = Field(default_factory=list)


class NarrativeOut(BaseModel):
    origin: Origin
    model: Optional[str] = None
    content: dict[str, Any]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TrendOut(ORMModel):
    id: str
    label: str
    sector: Sector
    category: str
    query_terms: dict[str, Any]
    profile: dict[str, Any]
    first_seen_date: Optional[date] = None
    first_seen_market: Optional[str] = None
    # RG60, RG61 : champs ajoutes, facultatifs
    origine: Optional[str] = None
    detectee_le: Optional[date] = None
    nature: Optional[str] = None


class TrendScoreOut(ORMModel):
    id: int
    run_id: int
    trend_id: str
    market: Optional[str] = None
    as_of_week: date
    durability: Optional[float] = None
    confidence: Optional[float] = None
    classification: Optional[str] = None
    criteria: dict[str, Any]
    missing_criteria: list[str]
    observation_ids: list[int]
    scoring_version: str
    score_low: Optional[float] = None
    score_high: Optional[float] = None
    class_uncertain: Optional[bool] = None
    flags: Optional[list[str]] = None


class TrendListItem(BaseModel):
    trend: TrendOut
    latest_score: Optional[TrendScoreOut] = None
    # RG85 : champs ajoutes, facultatifs. origine : officielle ou decouverte. score_type : ets (score calcule par la
    # chaine officielle, ETS puis durabilite) ou buzz (score de buzz de la decouverte, tant qu'aucun score ETS n'existe)
    origine: Optional[str] = None
    score_type: Optional[str] = None
    score: Optional[float] = None
    # RG85 a RG88 : champs ajoutes, facultatifs, pour les decouvertes seulement
    statut_decouverte: Optional[str] = None     # surveille (suivie, non confirmee), suivi (confirmee), publie
    parent_trend: Optional[str] = None          # concept parent (matcha, ube, pistache...)
    parent_trend_id: Optional[str] = None       # tendance officielle ou de validation du concept, si elle existe
    marque: Optional[str] = None                # marque reconnue dans le terme
    analyse_ia: Optional[str] = None            # prete ou en_attente
    # RG90 : champs ajoutes, facultatifs. Durabilite (ETS) d'une decouverte, a cote du score de buzz qui reste affiche.
    # null quand elle n'est pas calculee ou quand la serie est nulle sur toute la periode (score_ets_flag serie_nulle)
    score_ets: Optional[float] = None
    score_ets_flag: Optional[str] = None


class WeeklyPoint(BaseModel):
    week: date
    market: str
    source_type: SourceType
    source_name: str
    signal_volume: float
    event_linked: bool
    data_origin: Optional[str] = None


class ComparableCaseOut(ORMModel):
    case_id: str
    case_label: str
    sector: Sector
    origin_market: Optional[str] = None
    target_market: Optional[str] = None
    first_signal_date: Optional[str] = None
    mainstream_date: Optional[str] = None
    observed_delay_months: Optional[float] = None
    source_url: Optional[str] = None
    verified: bool
    date_confidence: Optional[str] = None
    notes: Optional[str] = None


class TimingOut(ORMModel):
    id: int
    run_id: int
    trend_id: str
    market: str
    client_id: Optional[str] = None
    maturity_stage: Optional[MaturityStage] = None
    local_growth_rate: Optional[float] = None
    competitor_launch_count: Optional[int] = None
    competitor_first_launch_date: Optional[date] = None
    client_cycle_fit: Optional[float] = None
    channel_stage: Optional[str] = None
    analog_delay_low: Optional[float] = None
    analog_delay_high: Optional[float] = None
    analog_case_count: int
    analog_case_ids: list[str]
    confidence_level: ConfidenceLevel
    timing_score: Optional[float] = None
    criteria: dict[str, Any] = Field(default_factory=dict)
    window_message: Optional[str] = None


class TimingWithCases(BaseModel):
    estimate: TimingOut
    comparable_cases: list[ComparableCaseOut]


class NarrativeRecordOut(ORMModel):
    id: int
    entity_type: str
    entity_id: str
    origin: Origin
    model: Optional[str] = None
    content: dict[str, Any]
    created_at: datetime


class TrendDetailOut(BaseModel):
    trend: TrendOut
    score_history: list[TrendScoreOut]
    weekly_signals: list[WeeklyPoint]
    timing: list[TimingWithCases]
    narrative: Optional[NarrativeRecordOut] = None
    data_origins: dict[str, int]


class ClientOut(ORMModel):
    id: str
    label: str
    sector: Sector
    brand_positioning: Optional[str] = None
    price_tier: Optional[str] = None
    brand_values: list[str]
    target_segments: list[str]
    target_age_range: Optional[list[int]] = None
    product_categories: list[str]
    recent_launches: list[dict[str, Any]]
    active_markets: list[str]
    account_size_tier: Optional[str] = None
    strategic_flag: Optional[bool] = None
    innovation_cycle_months: Optional[int] = None
    innovation_cycle_note: str = "Paramètre réglable, repère 6 à 18 mois"
    next_launch_window: Optional[dict[str, Any]] = None
    relationship_status: Optional[str] = None
    client_data_source: ClientDataSource


class MatchOut(ORMModel):
    id: int
    run_id: int
    trend_id: str
    client_id: str
    market: Optional[str] = None
    fit_score: Optional[float] = None
    fit_level: Optional[str] = None
    fit_criteria: dict[str, Any]
    timing_estimate_id: Optional[int] = None
    durability_score: Optional[float] = None
    timing_score: Optional[float] = None
    opportunity_score: Optional[float] = None
    confidence_score: Optional[float] = None
    level: Optional[str] = None
    missing_inputs: list[str] = Field(default_factory=list)
    # RG30 : libelle distinct, donnees client reelles ou simulees jamais melangees sans libelle
    client_data_source: Optional[str] = None


class AlertOut(ORMModel):
    id: int
    match_id: int
    run_id: int
    trend_id: str
    client_id: str
    market: Optional[str] = None
    status: AlertStatus
    conditions: dict[str, Any]
    created_at: datetime


class RunCreate(BaseModel):
    requested_by: str = "api"
    # RG50 : full (pipeline complet), daily (collecte rapide), digest (composition des editions)
    kind: str = Field(default="full", pattern="^(full|daily|digest|discover|historique)$")
    sources: Optional[list[str]] = None
    trend_ids: Optional[list[str]] = None
    as_of_date: Optional[date] = None


class RunOut(ORMModel):
    id: int
    status: RunStatus
    requested_by: Optional[str] = None
    scoring_version: str
    params: dict[str, Any]
    source_status: dict[str, Any]
    created_at: datetime
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: Optional[str] = None


class DashboardKpis(BaseModel):
    trends_tracked: int
    trends_validated_or_better: int
    active_alerts: int
    watchlist: int
    mean_durability: Optional[float] = None
    last_run_id: Optional[int] = None
    last_run_status: Optional[RunStatus] = None
    last_run_finished_at: Optional[datetime] = None
    # RG85 : champs ajoutes, facultatifs. trends_tracked = trends_official + trends_discovered
    trends_official: Optional[int] = None
    trends_discovered: Optional[int] = None
    # RG87 : concepts distincts parmi les decouvertes suivies
    concepts_discovered: Optional[int] = None


class DashboardOut(BaseModel):
    kpis: DashboardKpis
    top_trends: list[TrendListItem]
    alerts: list[AlertOut]
    source_status: dict[str, Any]
    # RG83 : vrai quand l'API sert le jeu de demonstration fige
    jeu_demo: bool = False


class PitchOut(BaseModel):
    trend_id: str
    client_id: str
    market: Optional[str] = None
    match: MatchOut
    narrative: NarrativeOut
    evidence_ids: list[str]


class HealthOut(BaseModel):
    status: str
    database: bool
    llm: dict[str, Any]
    enabled_sources: list[str]
    scoring_version: str
    # RG50 sante : battement du worker, age du dernier run reussi, derniere edition
    worker_last_seen: Optional[datetime] = None
    last_success_run_age_hours: Optional[float] = None
    last_issue_at: Optional[datetime] = None
    # RG83 : vrai quand l'API sert le jeu de demonstration fige
    jeu_demo: bool = False



# ---------------------------------------------------------------------------
# Phase D : recommandations (RG31 a RG35)
# ---------------------------------------------------------------------------


class Bucket(str, Enum):
    a_proposer = "a_proposer"
    a_surveiller = "a_surveiller"
    ecartees = "ecartees"
    sorti = "sorti"


class WhyItem(BaseModel):
    """Un critere du Client Fit et ses points (valeur x poids)."""
    criterion: str
    value: Optional[float] = None
    weight: float
    points: Optional[float] = None


class BasedOnItem(BaseModel):
    """RG34 : justification tiree de la base, avec un evidence_id existant."""
    source_type: str
    summary: str
    evidence_id: str


class RecoScores(BaseModel):
    durability: Optional[float] = None
    fit: Optional[float] = None
    timing: Optional[float] = None
    opportunity: Optional[float] = None
    confidence: Optional[float] = None
    score_low: Optional[float] = None
    score_high: Optional[float] = None


class Recommendation(BaseModel):
    trend_id: str
    trend_label: Optional[str] = None
    market: str
    client_id: str
    client_data_source: Optional[str] = None
    bucket: Bucket
    rank: int
    why_for_client: list[WhyItem] = Field(default_factory=list)
    based_on: list[BasedOnItem] = Field(default_factory=list)
    analogs: Optional[dict[str, Any]] = None
    timing_window: Optional[dict[str, Any]] = None
    scores: RecoScores = Field(default_factory=RecoScores)
    caveats: list[str] = Field(default_factory=list)
    # RG35 : jamais vide
    counter_evidence: list[str] = Field(min_length=1)
    missing_condition: Optional[str] = None
    reason: Optional[str] = None
    change_vs_last_run: str
    suggested_action: str
    origin: Origin


class RecommendationsOut(BaseModel):
    client_id: str
    client_data_source: Optional[str] = None
    run_id: Optional[int] = None
    market: Optional[str] = None
    a_proposer: list[Recommendation] = Field(default_factory=list)
    a_surveiller: list[Recommendation] = Field(default_factory=list)
    ecartees: list[Recommendation] = Field(default_factory=list)
    sorties: list[dict[str, Any]] = Field(default_factory=list)
    message: Optional[str] = None


class RecommendationRecordOut(ORMModel):
    id: int
    run_id: int
    client_id: str
    trend_id: str
    market: str
    bucket: str
    rank: int
    payload: dict[str, Any]
    created_at: datetime


class ContributionItem(BaseModel):
    criterion: str
    weight: Optional[float] = None
    value: Optional[float] = None
    available: bool = True
    points: float
    # RG31 : persistance v3, ratio et part
    detail: Optional[dict] = None


class EtsContribution(BaseModel):
    """RG42, RG31 : contribution d'un indicateur a l'ETS d'une source (poids x valeur normalisee x 100)."""
    indicator: str
    weight: float
    value: Optional[float] = None
    points: float


class EtsSourceExplain(BaseModel):
    source_name: str
    family: Optional[str] = None
    window_end: Optional[date] = None
    ets: Optional[float] = None
    flags: list[str] = Field(default_factory=list)
    data_origin: Optional[str] = None
    contributions: list[EtsContribution] = Field(default_factory=list)


class ExplainOut(BaseModel):
    """RG31 : la somme des points egale le score."""
    trend_id: str
    market: Optional[str] = None
    scoring_version: str
    score: Optional[float] = None
    classification: Optional[str] = None
    contributions: list[ContributionItem]
    points_total: Optional[float] = None
    indicators_v2: dict[str, Any] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    interval: dict[str, Optional[float]] = Field(default_factory=dict)
    analogs: Optional[dict[str, Any]] = None
    missing_criteria: list[str] = Field(default_factory=list)
    # RG42 : ETS par source, la somme des contributions egale l'ETS de chaque source
    ets_by_source: list[EtsSourceExplain] = Field(default_factory=list)
    status: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Phase E : agent en lecture seule (RG17, RG18)
# ---------------------------------------------------------------------------

AGENT_TOOLS = ["get_dashboard", "list_trends", "get_trend", "get_score_history", "get_timing_window",
               "get_matches", "get_alerts", "compare_trends", "delta_between_runs", "get_evidence",
               "get_explanation", "get_analogs", "get_propagation", "get_recommendations",
               "get_trend_status", "get_forecast", "list_candidates", "get_ideas"]
ToolName = Enum("ToolName", {t: t for t in AGENT_TOOLS}, type=str)


class ToolCall(BaseModel):
    """Choix d'outil propose par le LLM, valide avant execution. Un outil inconnu est refuse."""
    model_config = ConfigDict(extra="forbid")
    tool: ToolName
    args: dict[str, Any] = Field(default_factory=dict)


class AgentContext(BaseModel):
    trend_id: Optional[str] = None
    client_id: Optional[str] = None
    market: Optional[str] = Field(default=None, min_length=2, max_length=2)


class AgentChatIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=80)
    # RG37 : texte conserve RETENTION_DAYS_TEXT jours puis supprime
    message: str = Field(min_length=1, max_length=2000, description="Ne saisissez pas de donnée personnelle")
    context: Optional[AgentContext] = None


class AgentAnswer(BaseModel):
    answer: str
    origin: Origin
    tools_used: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AgentChatOut(AgentAnswer):
    session_id: str


class SynthesisKind(str, Enum):
    trend_brief = "trend_brief"
    client_brief = "client_brief"
    weekly_digest = "weekly_digest"
    dashboard_summary = "dashboard_summary"


class SynthesisIn(BaseModel):
    kind: SynthesisKind
    trend_id: Optional[str] = None
    client_id: Optional[str] = None
    market: Optional[str] = Field(default=None, min_length=2, max_length=2)


class SynthesisOut(AgentAnswer):
    kind: SynthesisKind
    narrative_id: Optional[int] = None


# ---------------------------------------------------------------------------
# Phase G : fonctionnalites commerciales (RG20, RG28, RG30, RG32)
# ---------------------------------------------------------------------------


class FeedbackStatus(str, Enum):
    contacted = "contacted"
    won = "won"
    lost = "lost"


class FeedbackIn(BaseModel):
    """RG20 : retour commercial. Stocke, jamais utilise pour modifier les poids."""
    match_id: int
    status: FeedbackStatus
    # RG37 : note mise a NULL apres RETENTION_DAYS_TEXT jours, le statut est conserve
    note: Optional[str] = Field(default=None, max_length=1000, description="Ne saisissez pas de donnée personnelle")


class FeedbackOut(ORMModel):
    id: int
    match_id: int
    status: FeedbackStatus
    note: Optional[str] = None
    created_at: datetime


class WhatIfIn(BaseModel):
    """Simulation sans persistance : client, marche ou cycle d'innovation modifies."""
    trend_id: str
    client_id: str
    market: Optional[str] = Field(default=None, min_length=2, max_length=2)
    innovation_cycle_months: Optional[int] = Field(default=None, ge=1, le=60)


class ImportOut(BaseModel):
    kind: str
    accepted: int
    rejected: list[dict[str, Any]] = Field(default_factory=list)
    client_data_source: str = "reel"
    file: Optional[str] = None


class TrendCandidateOut(ORMModel):
    """RG44 : candidat du radar. ngram = terme normalise, sources = generateurs."""
    id: int
    ngram: str
    display_term: Optional[str] = None
    sector: Optional[str] = None
    group_label: Optional[str] = None
    recent_count: int
    baseline_count: int
    rise_ratio: Optional[float] = None
    sources: list[str] = Field(default_factory=list)
    status: str
    grouping: str
    created_at: datetime
    # RG79 transparence (ajouts, facultatifs) : familles, signaux bruts, raison de promotion ou de refus, decisions
    first_observed: Optional[date] = None
    last_observed: Optional[date] = None
    buzz_score: Optional[float] = None
    n_sources: Optional[int] = None
    familles: list[str] = Field(default_factory=list)
    signaux: list[dict[str, Any]] = Field(default_factory=list)
    raison: Optional[str] = None
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    # RG87 : concept parent et marque reconnue, facultatifs
    parent_trend: Optional[str] = None
    parent_trend_id: Optional[str] = None
    marque: Optional[str] = None


class CandidatePatch(BaseModel):
    """RG44 : decision admin. approve fait passer a publie, reject a rejete. sector classe un a_classer.
    RG79 : file de relecture, actions ajoutees : rename (nouveau_nom), merge (fusion_avec), sector, note."""
    action: str = Field(pattern="^(approve|reject|rename|merge|sector|note)$")
    sector: Optional[Sector] = None
    nouveau_nom: Optional[str] = Field(default=None, min_length=2, max_length=120)
    fusion_avec: Optional[int] = None
    note: Optional[str] = Field(default=None, max_length=500)
    # RG77 : motif d'un rejet. "marque" alimente data/marques_exclues.txt, sinon radar_stoplist.txt
    motif: Optional[str] = Field(default=None, pattern="^(marque|bruit|personne|lieu|actualite|autre)$")


# ---------------------------------------------------------------------------
# RG47 a RG49 : abonnements et newsletters
# ---------------------------------------------------------------------------

NEWSLETTER_SECTOR_VALUES = ("food_beverage", "fragrance", "beauty", "general")


class SubscriptionPrefs(BaseModel):
    """Champs du formulaire de configuration : secteurs, marches, clients, blocs, frequence."""
    model_config = ConfigDict(extra="forbid")
    first_name: str = Field(min_length=1, max_length=60)
    sectors: list[str] = Field(min_length=1)
    markets: list[str] = Field(default_factory=lambda: ["europe"])
    client_scope: str = Field(default="all", pattern="^(all|selected)$")
    client_ids: list[str] = Field(default_factory=list)
    blocks: list[str] = Field(default_factory=lambda: ["tendances", "opportunites_clients", "inspiration"])
    frequency: str = Field(default="weekly", pattern="^weekly$")
    locale: str = Field(default="fr", pattern="^fr$")

    @field_validator("sectors")
    @classmethod
    def _sectors(cls, v):
        bad = [x for x in v if x not in NEWSLETTER_SECTOR_VALUES]
        if bad:
            raise ValueError("secteurs inconnus : " + ", ".join(bad))
        return sorted(set(v))

    @field_validator("markets")
    @classmethod
    def _markets(cls, v):
        bad = [x for x in v if x not in config.MARKET_GROUPS]
        if bad:
            raise ValueError("marches inconnus : " + ", ".join(bad) + " (attendu : " + ", ".join(config.MARKET_GROUPS) + ")")
        return sorted(set(v))

    @field_validator("blocks")
    @classmethod
    def _blocks(cls, v):
        bad = [x for x in v if x not in config.NEWSLETTER_BLOCKS]
        if bad:
            raise ValueError("blocs inconnus : " + ", ".join(bad))
        return sorted(set(v))


class SubscriptionIn(SubscriptionPrefs):
    """RG48 : POST /api/subscriptions. Le consentement explicite est obligatoire."""
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    consent: bool

    @field_validator("consent")
    @classmethod
    def _consent(cls, v):
        if not v:
            raise ValueError("le consentement est obligatoire")
        return v


class SubscriptionOut(ORMModel):
    id: int
    email: str
    first_name: str
    sectors: list[str]
    markets: list[str]
    client_scope: str
    client_ids: list[str]
    blocks: list[str]
    frequency: str
    locale: str
    consent_at: Optional[datetime] = None
    consent_text_version: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    unsubscribed_at: Optional[datetime] = None


# ===========================================================================
# Section : ex tables.py
# Modele de donnees SQLAlchemy 2.
#
# Les tables d'historique (observations, signaux, scores, timing, matches,
# alertes, narratives) sont append-only (RG14) : le code n'y fait que des INSERT.
# Colonnes JSON en JSONB sous PostgreSQL et en JSON sous SQLite (tests offline).
# ===========================================================================

JSONType = JSON().with_variant(JSONB, "postgresql")


def utcnow():
    return datetime.now(timezone.utc)


def _enum(enum_cls):
    # Enum stocke en VARCHAR avec contrainte, portable SQLite et PostgreSQL
    return SAEnum(enum_cls, native_enum=False, length=40, values_callable=lambda e: [m.value for m in e])


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Referentiels
# ---------------------------------------------------------------------------


class Trend(Base):
    __tablename__ = "trends"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    label: Mapped[str] = mapped_column(String(200))
    sector: Mapped[Sector] = mapped_column(_enum(Sector))
    category: Mapped[str] = mapped_column(String(80))
    query_terms: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    profile: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    first_seen_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    first_seen_market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    to_confirm: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # RG60 : surveillance (liste) ou decouverte (sources), date de detection. RG61 : buzz ou tendance
    origine: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="surveillance")
    detectee_le: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    nature: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)


class Client(Base):
    __tablename__ = "clients"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(200))
    sector: Mapped[Sector] = mapped_column(_enum(Sector))
    brand_positioning: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    price_tier: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    brand_values: Mapped[list] = mapped_column(JSONType, default=list)
    target_segments: Mapped[list] = mapped_column(JSONType, default=list)
    target_age_range: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    product_categories: Mapped[list] = mapped_column(JSONType, default=list)
    recent_launches: Mapped[list] = mapped_column(JSONType, default=list)
    active_markets: Mapped[list] = mapped_column(JSONType, default=list)
    account_size_tier: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    strategic_flag: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    innovation_cycle_months: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    next_launch_window: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    relationship_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    client_data_source: Mapped[ClientDataSource] = mapped_column(_enum(ClientDataSource))
    # RG49 : cle d'API qui a importe ce client (NULL : seed de demonstration ou import admin global)
    owner_key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)


def clients_actifs(session, sector=None):
    """Clients pris en compte : ceux du front (reel). Les clients de demonstration du seed sont ignores sauf CLIENTS_SIMULES=1."""
    q = select(Client).order_by(Client.id)
    if sector is not None:
        q = q.where(Client.sector == sector)
    if not config.CLIENTS_SIMULES_ACTIFS:
        q = q.where(Client.client_data_source == ClientDataSource.reel)
    return list(session.scalars(q))


class ComparableCase(Base):
    __tablename__ = "comparable_cases"
    case_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    case_label: Mapped[str] = mapped_column(String(200))
    sector: Mapped[Sector] = mapped_column(_enum(Sector))
    origin_market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    target_market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    # Dates en texte pour garder la precision reelle (AAAA, AAAA-MM ou AAAA-MM-JJ)
    first_signal_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    mainstream_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    observed_delay_months: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    date_confidence: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class KnownEvent(Base):
    __tablename__ = "known_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    event_date: Mapped[date] = mapped_column(Date)
    event_label: Mapped[str] = mapped_column(String(300))
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    __table_args__ = (UniqueConstraint("trend_id", "market", "event_date", "event_label"),)


class CalendarEvent(Base):
    """RG23a : jours feries (bibliotheque holidays) et evenements mobiles sources."""
    __tablename__ = "calendar_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date_start: Mapped[date] = mapped_column(Date)
    date_end: Mapped[date] = mapped_column(Date)
    name: Mapped[str] = mapped_column(String(200))
    market: Mapped[str] = mapped_column(String(2))
    kind: Mapped[str] = mapped_column(String(40))
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    __table_args__ = (UniqueConstraint("date_start", "name", "market", name="uq_calendar_event"),)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[RunStatus] = mapped_column(_enum(RunStatus), default=RunStatus.QUEUED, index=True)
    requested_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    scoring_version: Mapped[str] = mapped_column(String(20))
    params: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    source_status: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


# ---------------------------------------------------------------------------
# Historique append-only (RG14)
# ---------------------------------------------------------------------------


class SourceObservation(Base):
    __tablename__ = "source_observations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    source_type: Mapped[SourceType] = mapped_column(_enum(SourceType))
    source_name: Mapped[str] = mapped_column(String(60))
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    market: Mapped[str] = mapped_column(String(2))
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[SourceStatus] = mapped_column(_enum(SourceStatus))
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class WeeklySignal(Base):
    __tablename__ = "weekly_signals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    observation_id: Mapped[int] = mapped_column(ForeignKey("source_observations.id"))
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[str] = mapped_column(String(2))
    week: Mapped[date] = mapped_column(Date)
    source_type: Mapped[SourceType] = mapped_column(_enum(SourceType))
    source_name: Mapped[str] = mapped_column(String(60))
    source_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signal_volume: Mapped[float] = mapped_column(Float)
    event_linked: Mapped[bool] = mapped_column(Boolean, default=False)
    event_label: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    sector_data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    granularity: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="hebdomadaire")
    tone_mean: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    __table_args__ = (
        UniqueConstraint("trend_id", "market", "week", "source_name", name="uq_weekly_signal"),
        Index("ix_weekly_trend_market_week", "trend_id", "market", "week"),
    )


class RawPoint(Base):
    """
    Couche brute aplatie pour l'EDA (collect.py, etape flatten). Une ligne par point lu dans
    source_observations.raw_payload, valeur recopiee telle quelle : aucune
    remise a l'echelle, aucune agregation, aucun filtrage de date.
    Entierement reconstructible depuis source_observations.
    """
    __tablename__ = "raw_points"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    observation_id: Mapped[int] = mapped_column(ForeignKey("source_observations.id"), index=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    trend_id: Mapped[str] = mapped_column(String(80))
    source_name: Mapped[str] = mapped_column(String(60))
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Marche du point (payload) sinon de l'observation. ZZ = sans pays
    market: Mapped[str] = mapped_column(String(2))
    # Terme, article, flux, code produit... selon la source
    series: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    # Colonne SQL "date" : jour, semaine ou mois selon la source (attribut renomme pour ne pas masquer le type date)
    point_date: Mapped[Optional[date]] = mapped_column("date", Date, nullable=True)
    metric: Mapped[str] = mapped_column(String(60))
    # None si la source n'a pas donne de valeur (jamais remplace par 0)
    value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    attrs: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    __table_args__ = (
        Index("ix_raw_points_source_trend_date", "source_name", "trend_id", "date"),
    )


class TrendScore(Base):
    __tablename__ = "trend_scores"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    as_of_week: Mapped[date] = mapped_column(Date)
    durability: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    classification: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    criteria: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    missing_criteria: Mapped[list] = mapped_column(JSONType, default=list)
    observation_ids: Mapped[list] = mapped_column(JSONType, default=list)
    scoring_version: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # RG25 intervalle bootstrap (v2), RG24 flags (seasonality_unknown, short_history, peak_recent, class_uncertain)
    score_low: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    score_high: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    class_uncertain: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    flags: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    __table_args__ = (Index("ix_scores_trend_market_week", "trend_id", "market", "as_of_week"),)


class TimingEstimate(Base):
    __tablename__ = "timing_estimates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[str] = mapped_column(String(2))
    # Ajout : null = estimation marche, sinon estimation avec le cycle de ce client
    client_id: Mapped[Optional[str]] = mapped_column(ForeignKey("clients.id"), nullable=True)
    maturity_stage: Mapped[Optional[MaturityStage]] = mapped_column(_enum(MaturityStage), nullable=True)
    local_growth_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    competitor_launch_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    competitor_first_launch_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    client_cycle_fit: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    channel_stage: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    analog_delay_low: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    analog_delay_high: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    analog_case_count: Mapped[int] = mapped_column(Integer, default=0)
    analog_case_ids: Mapped[list] = mapped_column(JSONType, default=list)
    confidence_level: Mapped[ConfidenceLevel] = mapped_column(_enum(ConfidenceLevel))
    timing_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    criteria: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    window_message: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    scoring_version: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # RG26 analogues DTW (distance, semaine alignee, phase) ou statut "non disponible"
    analogs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)


class RecommendationRecord(Base):
    """Recommandations par run, append-only (RG14)."""
    __tablename__ = "recommendations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[str] = mapped_column(String(2))
    bucket: Mapped[str] = mapped_column(String(20))
    rank: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatMessage(Base):
    """Memoire de l'agent : les 6 derniers echanges d'une session sont relus."""
    __tablename__ = "chat_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(80), index=True)
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    origin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    tools_used: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BacktestResult(Base):
    """Resultats de backtest (run.py backtest), lus par /api/trackrecord et le challenger. Append-only."""
    __tablename__ = "backtest_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch: Mapped[str] = mapped_column(String(40), index=True)
    term: Mapped[str] = mapped_column(String(120))
    sector: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    as_of: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    label: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    version: Mapped[str] = mapped_column(String(20))
    durability: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    classification: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    score_low: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    score_high: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    features: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Feedback(Base):
    """RG20 : retours commerciaux, jamais utilises pour modifier les poids."""
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("client_matches.id"), index=True)
    status: Mapped[FeedbackStatus] = mapped_column(_enum(FeedbackStatus))
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    """RG36 : cle d'API par utilisateur. Seul le hash SHA-256 est stocke, la cle n'est affichee qu'a la creation.
    client_ids : perimetre du role commercial (None = tous les clients pour admin et lecture)."""
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    label: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20))
    client_ids: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AccessLog(Base):
    """RG38 : journal d'acces. Jamais le corps de la requete ni le texte du chat.
    key_id : id de api_keys, 0 = cle d'amorcage API_KEY, NULL = aucune cle valide."""
    __tablename__ = "access_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    route: Mapped[str] = mapped_column(String(200))
    method: Mapped[str] = mapped_column(String(10))
    status: Mapped[int] = mapped_column(Integer)
    client_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)


def is_followed(trend):
    """RG64 : liste fixe coupee, seules les tendances d'origine decouverte sont suivies et affichees.
    RG70 : une tendance de la liste de validation n'est jamais suivie."""
    if trend.origine == "validation":
        return False
    return config.WATCHLIST_ENABLED or trend.origine == "decouverte"


class TrendCandidate(Base):
    """RG28 : candidats de concepts emergents, statut "a valider", jamais scores ni alertes."""
    __tablename__ = "trend_candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ngram: Mapped[str] = mapped_column(String(120))
    # RG44 : terme d'origine pour l'affichage (newsletters), ngram reste la forme normalisee
    display_term: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    sector: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    group_label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    recent_count: Mapped[int] = mapped_column(Integer)
    baseline_count: Mapped[int] = mapped_column(Integer)
    rise_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sources: Mapped[list] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(20), default="à valider")
    grouping: Mapped[str] = mapped_column(String(20), default="ngrammes")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # RG60 : etat courant du candidat decouvert (ngram = terme canonique, sector = domaine)
    first_observed: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_observed: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    n_sources: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    buzz_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class TrendMention(Base):
    """RG60 : une apparition d'un candidat dans une source. Ajout seulement (RG14)."""
    __tablename__ = "trend_mentions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(40))
    market: Mapped[str] = mapped_column(String(2))
    observed_on: Mapped[date] = mapped_column(Date, index=True)
    value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rank: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    brand_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)   # RG67, null hors Open Facts
    ref: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Notification(Base):
    """RG32 : journal des envois webhook (ou simulations en dry_run)."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(40))
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CaseSeries(Base):
    """RG26 : historique Google Trends des cas comparables, append-only (RG14)."""
    __tablename__ = "case_series"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("comparable_cases.case_id"), index=True)
    market: Mapped[str] = mapped_column(String(2))
    week: Mapped[date] = mapped_column(Date)
    value: Mapped[float] = mapped_column(Float)
    source_name: Mapped[str] = mapped_column(String(60), default="google_trends")
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("case_id", "market", "week", "source_name", name="uq_case_series"),)


class ClientMatch(Base):
    __tablename__ = "client_matches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"))
    market: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    fit_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fit_level: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    fit_criteria: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    timing_estimate_id: Mapped[Optional[int]] = mapped_column(ForeignKey("timing_estimates.id"), nullable=True)
    trend_score_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trend_scores.id"), nullable=True)
    durability_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    timing_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    opportunity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confidence_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    level: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    missing_inputs: Mapped[list] = mapped_column(JSONType, default=list)
    scoring_version: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("client_matches.id"), index=True)
    conditions: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[AlertStatus] = mapped_column(_enum(AlertStatus))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Narrative(Base):
    __tablename__ = "narratives"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(80))
    origin: Mapped[Origin] = mapped_column(_enum(Origin))
    model: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    content: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (Index("ix_narratives_entity", "entity_type", "entity_id"),)


# ---------------------------------------------------------------------------
# RG42 a RG51 : ETS par source, statuts, prevision, idees, newsletters, sante
# ---------------------------------------------------------------------------


class EtsCalibration(Base):
    """RG42 : parametres figes par source (k par indicateur, poids CRITIC). Ecrits seulement par run.py ets-calibrate."""
    __tablename__ = "ets_calibrations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_name: Mapped[str] = mapped_column(String(60), index=True)
    version: Mapped[str] = mapped_column(String(20))
    params: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    weights: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    window: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    n_windows: Mapped[int] = mapped_column(Integer, default=0)
    default_weights: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EtsScore(Base):
    """RG42 : ETS par source, append-only (RG14). ets NULL si historique insuffisant, jamais 0."""
    __tablename__ = "ets_scores"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[str] = mapped_column(String(2))
    source_name: Mapped[str] = mapped_column(String(60))
    family: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    window_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    indicators: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    ets: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    flags: Mapped[list] = mapped_column(JSONType, default=list)
    data_origin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    scoring_version: Mapped[str] = mapped_column(String(20))
    calibration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (Index("ix_ets_trend_market_run", "trend_id", "market", "run_id"),)


class TrendStatusRow(Base):
    """RG43 : etat courant par tendance et marche (referentiel mis a jour, l'historique est append-only)."""
    __tablename__ = "trend_status"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"), index=True)
    market: Mapped[str] = mapped_column(String(2))
    status: Mapped[str] = mapped_column(String(30))
    ets_intensity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confirmation: Mapped[int] = mapped_column(Integer, default=0)
    families: Mapped[list] = mapped_column(JSONType, default=list)
    confirmed_since: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("trend_id", "market", name="uq_trend_status"),)


class TrendStatusHistory(Base):
    """RG43 : changements de statut, append-only (RG14)."""
    __tablename__ = "trend_status_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"), index=True)
    market: Mapped[str] = mapped_column(String(2))
    from_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30))
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reason: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Forecast(Base):
    """RG45 : projection statistique, append-only. Ne declenche jamais d'alerte."""
    __tablename__ = "forecasts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    trend_id: Mapped[str] = mapped_column(ForeignKey("trends.id"))
    market: Mapped[str] = mapped_column(String(2))
    source_name: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    label: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(30))
    horizons: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    direction: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    peak: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    duration: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    reliability: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    reliability_detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    scoring_version: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CreativeIdea(Base):
    """RG46 : idee exploratoire de l'algorithme genetique. Aucun score officiel, aucune alerte."""
    __tablename__ = "creative_ideas"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    iso_week: Mapped[str] = mapped_column(String(10), index=True)
    sector: Mapped[str] = mapped_column(String(20))
    seed: Mapped[int] = mapped_column(Integer)
    generation: Mapped[int] = mapped_column(Integer)
    rank: Mapped[int] = mapped_column(Integer)
    individual: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    fitness: Mapped[float] = mapped_column(Float)
    fitness_components: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="exploratoire")
    origin: Mapped[str] = mapped_column(String(20), default="genetique")
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    text_origin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NewsletterIssue(Base):
    """RG47 : edition hebdomadaire par secteur. Une recomposition cree une nouvelle version. Aucune adresse email."""
    __tablename__ = "newsletter_issues"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sector: Mapped[str] = mapped_column(String(20))
    iso_week: Mapped[str] = mapped_column(String(10), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    scoring_version: Mapped[str] = mapped_column(String(20))
    content: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    html: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("sector", "iso_week", "version", name="uq_newsletter_issue"),)


class Subscription(Base):
    """RG48 : abonnement avec double opt-in. Jamais lu par l'agent (aucune vue agent_v_*)."""
    __tablename__ = "subscriptions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    first_name: Mapped[str] = mapped_column(String(60))
    sectors: Mapped[list] = mapped_column(JSONType, default=list)
    markets: Mapped[list] = mapped_column(JSONType, default=list)
    client_scope: Mapped[str] = mapped_column(String(20), default="all")
    client_ids: Mapped[list] = mapped_column(JSONType, default=list)
    blocks: Mapped[list] = mapped_column(JSONType, default=list)
    frequency: Mapped[str] = mapped_column(String(20), default="weekly")
    locale: Mapped[str] = mapped_column(String(5), default="fr")
    owner_key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_text_version: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    unsubscribed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Jetons a usage unique, stockes en hash SHA-256 seulement
    confirm_token_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    unsub_token_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NewsletterDelivery(Base):
    """RG47 : envoi d'une edition a un abonnement (sent, dry_run ou failed). Aucune adresse email ici."""
    __tablename__ = "newsletter_deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subscription_id: Mapped[int] = mapped_column(Integer, index=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("newsletter_issues.id"), index=True)
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ImportBatch(Base):
    """RG49 : trace d'un import de fichier client. Le fichier brut n'est jamais conserve."""
    __tablename__ = "import_batches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20))
    valid_rows: Mapped[int] = mapped_column(Integer, default=0)
    rejected_rows: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SystemState(Base):
    """RG50 : etat technique (battement du worker, quota YouTube du jour...)."""
    __tablename__ = "system_state"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)



# ===========================================================================
# Section : ex db.py
# Connexion a la base. Les tables sont creees par create_all au demarrage
# (pas d'Alembic, choix de la stack).
# ===========================================================================

# ===========================================================================
# Section : API v1 pour le front (RG55). Contrat docs/api/contrat_api_front.md
# Scores entiers de 0 a 100 ou None, une donnee absente vaut None, jamais 0 (RG05).
# ===========================================================================

from typing import Annotated, Generic, TypeVar  # noqa: E402

Score = Annotated[int, Field(ge=0, le=100)]


class SecteurFront(str, Enum):
    food = "food"
    fragrance = "fragrance"
    beauty = "beauty"


class Rubrique(str, Enum):
    proposer = "proposer"
    surveiller = "surveiller"
    ailleurs = "ailleurs"


class ClasseV1(str, Enum):
    buzz = "buzz"
    signal_faible = "signal_faible"
    emergente = "emergente"
    confirmee = "confirmee"
    forte_acceleration = "forte_acceleration"


class VerdictTemps(str, Enum):
    go = "go"
    urgence = "urgence"
    trop_tard = "trop_tard"


class ConfianceFenetre(str, Enum):
    forte = "forte"
    moyenne = "moyenne"
    faible = "faible"


class EtatCompat(str, Enum):
    a_proposer = "a_proposer"
    rdv_declare = "rdv_declare"
    trop_tard = "trop_tard"
    preuves_insuffisantes = "preuves_insuffisantes"
    profil_a_completer = "profil_a_completer"


class NiveauCompat(str, Enum):
    forte = "forte"
    bonne = "bonne"
    moyenne = "moyenne"
    faible = "faible"


class ExpertV1(str, Enum):
    aromaticien = "aromaticien"
    parfumeur = "parfumeur"
    formulateur = "formulateur"


class Fenetre(BaseModel):
    min: int
    max: int
    cas: Optional[int] = None
    confiance: Optional[ConfianceFenetre] = None


class Temps(BaseModel):
    verdict: VerdictTemps
    marge_min: int
    marge_max: int
    marge_libelle: str


class TropTard(BaseModel):
    depuis: Optional[date] = None
    retrait_le: Optional[date] = None
    retiree: Optional[bool] = None


class PhotoV1(BaseModel):
    url: Optional[str] = None
    vignette_url: Optional[str] = None
    position: Optional[str] = None
    credit: Optional[str] = None
    licence: Optional[str] = None


_Jour = date  # alias : un champ nomme date masquerait le type date dans le corps de la classe


class SourceV1(BaseModel):
    texte: str
    type: str
    marche: Optional[str] = None
    date: Optional[_Jour] = None


class Critere(BaseModel):
    ordre: int
    nom: str
    poids: Optional[float] = None
    poids_libelle: str
    note: Optional[int] = Field(default=None, ge=-100, le=100)  # la ligne de penalite porte des points retires
    source: Optional[str] = None
    penalite: bool = False


class Confiance(BaseModel):
    score: Optional[Score] = None
    seuil: int
    suffisante: Optional[bool] = None
    details: dict[str, Any] = Field(default_factory=dict)
    libelles: list[str] = Field(default_factory=list)


class TendanceSource(BaseModel):
    nom: str
    secteur: SecteurFront
    lecture: Optional[str] = None
    score_durabilite: Optional[Score] = None
    confiance_score: Optional[Score] = None


class Inspiration(BaseModel):
    """RG46, RG47 : une hypothese, jamais une tendance. Aucun score propre, seulement ceux de la tendance source."""
    id: str
    domaine: SecteurFront
    secteur_origine: SecteurFront
    secteur_cible: SecteurFront
    tendance_id: str
    titre: str = Field(max_length=80)
    accroche: str
    texte: str = Field(max_length=220)
    expert: ExpertV1
    avertissement: str
    profil_aromatique: list[str] = Field(default_factory=list)
    origine_idee: str = "algorithme_genetique"
    statut: str = "hypothese"
    tendance_source: TendanceSource
    semaine_iso: str
    genere_le: date


class TendanceAllegee(BaseModel):
    id: str
    nom: str
    secteur: SecteurFront
    rubrique: Rubrique
    classe: Optional[ClasseV1] = None
    lecture: Optional[str] = None
    score_durabilite: Optional[Score] = None
    confiance_score: Optional[Score] = None
    preuves_suffisantes: Optional[bool] = None
    cible: Optional[str] = None
    fenetre: Optional[Fenetre] = None
    cycle_mois: Optional[int] = None
    temps: Optional[Temps] = None
    verdict_affiche: Optional[VerdictTemps] = None
    croissance_annuelle_pct: Optional[int] = None
    sparkline: list[Optional[float]] = Field(default_factory=list, max_length=60)
    vignette_url: Optional[str] = None
    trop_tard: TropTard = Field(default_factory=TropTard)
    dans_newsletter: bool = False
    # RG63 : "origine" existe deja sur la fiche (pays d'origine), d'ou le nom origine_suivi
    origine_suivi: Optional[str] = None
    nature: Optional[str] = None
    detectee_le: Optional[date] = None


class Decouverte(BaseModel):
    """RG63 : candidat ou promotion recente. score_buzz null = donnees insuffisantes."""
    id: str
    terme: str
    secteur: Optional[str] = None
    statut: str
    nature: Optional[str] = None
    score_buzz: Optional[float] = None
    nb_sources: Optional[int] = None
    marques: Optional[int] = None          # RG67, null hors Open Facts
    sources: list[str] = Field(default_factory=list)
    premiere_observation: Optional[date] = None
    derniere_observation: Optional[date] = None
    tendance_id: Optional[str] = None
    # RG79 transparence (ajouts) : familles, signaux bruts (source, date, valeur, rang, hausse), raison, decisions
    familles: list[str] = Field(default_factory=list)
    signaux: list[dict[str, Any]] = Field(default_factory=list)
    raison: Optional[str] = None
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    # RG87 : concept parent et marque reconnue, facultatifs
    parent_trend: Optional[str] = None
    parent_trend_id: Optional[str] = None
    marque: Optional[str] = None


class TendanceFiche(TendanceAllegee):
    quoi: Optional[str] = None
    pourquoi: Optional[str] = None
    phrase: Optional[str] = None
    stade: Optional[str] = None
    origine: Optional[str] = None
    profil_aromatique: list[str] = Field(default_factory=list)
    photo: Optional[PhotoV1] = None
    visuel_url: Optional[str] = None
    criteres: list[Critere] = Field(default_factory=list)
    confiance: Optional[Confiance] = None
    signaux: Optional[int] = None
    sources: list[SourceV1] = Field(default_factory=list)
    inspiration: Optional[Inspiration] = None


class Etiquette(BaseModel):
    index: int
    texte: str


class Serie(BaseModel):
    tendance_id: str
    pas: str = "semaine"
    debut: Optional[date] = None
    fin: Optional[date] = None
    nb_points: int
    valeurs: list[Optional[float]]
    profil_buzz: Optional[list[float]] = None
    etiquettes: list[Etiquette] = Field(default_factory=list)
    echelle: str = "indice de 0 à 100"
    croissance_annuelle_pct: Optional[int] = None


class CritereCompat(BaseModel):
    nom: str
    poids: int
    note: Optional[Score] = None


class AvisV1(BaseModel):
    cle: str
    texte: str
    rdv_possible: bool


class PreparationRdv(BaseModel):
    quoi: Optional[str] = None
    pourquoi: Optional[str] = None
    raisons: list[str] = Field(default_factory=list)
    sources: list[SourceV1] = Field(default_factory=list)
    temps: Optional[str] = None


class TendanceRef(BaseModel):
    id: str
    nom: str
    vignette_url: Optional[str] = None
    pos: Optional[str] = None


class ClientRef(BaseModel):
    id: str
    nom: str
    type: Optional[str] = None


class RendezVous(BaseModel):
    id: int
    tendance: TendanceRef
    client: ClientRef
    declare: date
    prevu: Optional[date] = None
    marge_libelle: Optional[str] = None
    verdict: Optional[VerdictTemps] = None
    cycle_mois: Optional[int] = None
    preparation: Optional[PreparationRdv] = None


class Compatibilite(BaseModel):
    tendance_id: str
    client_id: str
    opportunity: Optional[Score] = None
    client_fit: Optional[Score] = None
    niveau: Optional[NiveauCompat] = None
    criteres: Optional[list[CritereCompat]] = None
    raisons: Optional[list[str]] = None
    etat: EtatCompat
    avis: Optional[AvisV1] = None
    rendez_vous: Optional[RendezVous] = None


class Piste(BaseModel):
    """Un rapprochement client x tendance (contrat 4.5, TB.rapprochements)."""
    tendance: TendanceAllegee
    opportunity: Optional[Score] = None
    client_fit: Optional[Score] = None
    niveau: Optional[NiveauCompat] = None
    proposable: bool
    rdv_declare: bool = False


class Periode(BaseModel):
    libelle: str
    libelle_action: str


class MeilleurePiste(BaseModel):
    tendance_id: str
    nom: str
    verdict_affiche: Optional[VerdictTemps] = None
    opportunity: Optional[Score] = None


class ClientTableau(BaseModel):
    id: str
    nom: str
    type: Optional[str] = None
    rdv_declare: bool = False
    meilleure_piste: Optional[MeilleurePiste] = None


class PortefeuilleTableau(BaseModel):
    nb_clients: int
    nb_avec_piste: int
    clients: list[ClientTableau]


class NewsletterTableau(BaseModel):
    tendance_principale_id: Optional[str] = None
    trouvaille_id: Optional[str] = None
    prochain_briefing: Optional[date] = None


class RdvTableau(BaseModel):
    nb_mois: int
    dernier: Optional[dict[str, str]] = None


class Tableau(BaseModel):
    prenom: Optional[str] = None
    periode: Periode
    pistes_a_proposer: int
    validees: list[TendanceAllegee]
    emergentes: list[TendanceAllegee]
    portefeuille: PortefeuilleTableau
    newsletter: NewsletterTableau
    rendez_vous: RdvTableau


class ScoresEdition(BaseModel):
    durabilite: Optional[Score] = None
    client_fit: Optional[Score] = None
    opportunity: Optional[Score] = None
    confiance: Optional[Score] = None


class ClientEdition(BaseModel):
    id: str
    nom: str
    type: Optional[str] = None
    monogramme: str
    raisons: list[str]
    action: str
    autres: list[str] = Field(default_factory=list)


class TempsEdition(BaseModel):
    fenetre: Fenetre
    cycle_mois: int
    echelle_mois: int
    marge_libelle: str
    statut: VerdictTemps
    phrase: str


class EditionNewsletter(BaseModel):
    domaine: SecteurFront
    objet: str
    preentete: str
    periode: Periode
    tendance: TendanceFiche
    scores: ScoresEdition
    client: Optional[ClientEdition] = None
    temps: Optional[TempsEdition] = None
    inspiration: Optional[Inspiration] = None
    prochain_briefing: Optional[date] = None


class ClientImporte(BaseModel):
    id: str
    nom: str
    type: Optional[str] = None
    secteur: Optional[SecteurFront] = None
    marches: list[str] = Field(default_factory=list)
    importe: bool = False


class Profil(BaseModel):
    prenom: Optional[str] = None
    fonction: Optional[str] = None
    domaines: list[SecteurFront] = Field(default_factory=list)
    continents: list[str] = Field(default_factory=list)
    marches: list[str] = Field(default_factory=list)
    rythme: Optional[str] = None
    clients: list[str] = Field(default_factory=list)
    importes: list[ClientImporte] = Field(default_factory=list)


class Referentiels(BaseModel):
    secteurs: list[dict[str, Any]]
    continents: list[dict[str, Any]]
    rythmes: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]
    types_sources: list[str]
    poids_durabilite: list[dict[str, Any]]
    poids_client_fit: list[dict[str, Any]]


class RdvIn(BaseModel):
    tendance_id: str
    client_id: str
    prevu: Optional[date] = None


class CycleIn(BaseModel):
    cycle_mois: int = Field(ge=3, le=24)


class AvisInspirationIn(BaseModel):
    avis: str = Field(pattern="^(utile|pas_utile)$")


class LuIn(BaseModel):
    domaine: Optional[SecteurFront] = None


class LigneIgnoree(BaseModel):
    ligne: int
    raison: str


class ImportResultat(BaseModel):
    importes: list[ClientImporte]
    ignorees: list[LigneIgnoree]


class CycleOut(BaseModel):
    tendance_id: str
    cycle_mois: int
    temps: Optional[Temps] = None


class Parcours(BaseModel):
    configure: bool
    newsletter_lue: bool
    rendez_vous_pris: bool


class SanteV1(BaseModel):
    status: str
    database: bool
    donnees_simulees: bool
    version: str


T = TypeVar("T")


class Enveloppe(BaseModel, Generic[T]):
    """Enveloppe de toute reponse /api/v1 (contrat section 2)."""
    donnees_simulees: bool
    maj_le: date
    version: str = "v1"
    data: T


class EnveloppeListe(Enveloppe[T], Generic[T]):
    total: int
    limit: int
    offset: int


# --- Tables utilisateur (RG48 : toutes filtrees sur l'utilisateur connecte). RG14 : avis et journal en ajout seul. ---

class UserProfile(Base):
    __tablename__ = "v1_user_profiles"
    user_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    prenom: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    fonction: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    domaines: Mapped[list] = mapped_column(JSONType, default=list)
    continents: Mapped[list] = mapped_column(JSONType, default=list)
    marches: Mapped[list] = mapped_column(JSONType, default=list)
    rythme: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    clients: Mapped[list] = mapped_column(JSONType, default=list)
    importes: Mapped[list] = mapped_column(JSONType, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserCycle(Base):
    __tablename__ = "v1_user_cycles"
    __table_args__ = (UniqueConstraint("user_id", "tendance_id", name="uq_v1_cycle"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), index=True)
    tendance_id: Mapped[str] = mapped_column(String(80))
    cycle_mois: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserRendezVous(Base):
    __tablename__ = "v1_user_rendez_vous"
    __table_args__ = (UniqueConstraint("user_id", "tendance_id", "client_id", name="uq_v1_rdv"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), index=True)
    tendance_id: Mapped[str] = mapped_column(String(80))
    client_id: Mapped[str] = mapped_column(String(80))
    declare: Mapped[date] = mapped_column(Date)
    prevu: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    marge_libelle: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    verdict: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    cycle_mois: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    preparation: Mapped[dict] = mapped_column(JSONType, default=dict)


class UserTropTard(Base):
    __tablename__ = "v1_user_trop_tard"
    __table_args__ = (UniqueConstraint("user_id", "tendance_id", name="uq_v1_trop_tard"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), index=True)
    tendance_id: Mapped[str] = mapped_column(String(80))
    depuis: Mapped[date] = mapped_column(Date)


class UserNewsletterLu(Base):
    __tablename__ = "v1_user_newsletter_lu"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), index=True)
    domaine: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    lu_le: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InspirationAvis(Base):
    """RG20 : avis stocke seulement, sans effet sur un score, un poids ou un seuil. Ajout seul."""
    __tablename__ = "v1_inspiration_avis"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), index=True)
    inspiration_id: Mapped[str] = mapped_column(String(80), index=True)
    avis: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InspirationJournal(Base):
    """RG14, RG46 : chaque idee publiee est gardee en ajout seul avec ses faits d'entree, sa graine, le modele et les controles."""
    __tablename__ = "v1_inspiration_journal"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inspiration_id: Mapped[str] = mapped_column(String(80), index=True)
    domaine: Mapped[str] = mapped_column(String(20))
    semaine_iso: Mapped[str] = mapped_column(String(10))
    graine: Mapped[int] = mapped_column(Integer)
    faits: Mapped[dict] = mapped_column(JSONType, default=dict)
    modele: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    controles: Mapped[dict] = mapped_column(JSONType, default=dict)
    publiee: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def make_engine(url=None):
    url = url or config.DATABASE_URL
    if url.startswith("sqlite"):
        if url == "sqlite://" or ":memory:" in url:
            # Base en memoire partagee entre threads (tests)
            return create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Path(url.replace("sqlite:///", "")).parent.mkdir(parents=True, exist_ok=True)
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True)


def init_db(engine):
    """Cree tables et vues (dev, SQLite, tests). RG36 : avec DB_AUTO_MIGRATE=false
    (API et worker sous Docker, compte sans DDL), ne fait rien : db-upgrade s'en charge."""
    if not config.DB_AUTO_MIGRATE:
        return engine
    Base.metadata.create_all(engine)
    create_agent_views(engine)
    return engine


# RG17 : vues agregees lues par l'agent. Aucune ecriture, aucun SQL genere par le LLM.
AGENT_VIEWS = {
    "agent_v_trends": "SELECT id, label, sector, category, to_confirm FROM trends",
    "agent_v_clients": "SELECT id, label, sector, client_data_source, active_markets FROM clients",
    "agent_v_runs": "SELECT id, status, finished_at FROM runs",
    "agent_v_scores": ("SELECT id, run_id, trend_id, market, as_of_week, durability, confidence, classification, "
                       "scoring_version, score_low, score_high, class_uncertain, flags, missing_criteria, criteria "
                       "FROM trend_scores"),
    "agent_v_timing": ("SELECT id, run_id, trend_id, market, client_id, maturity_stage, local_growth_rate, "
                       "analog_delay_low, analog_delay_high, window_message, timing_score, analogs FROM timing_estimates"),
    "agent_v_matches": ("SELECT id, run_id, trend_id, client_id, market, fit_score, fit_level, durability_score, "
                        "timing_score, opportunity_score, confidence_score, level FROM client_matches"),
    "agent_v_alerts": ("SELECT a.id, a.status, m.run_id, m.trend_id, m.client_id, m.market, m.opportunity_score "
                       "FROM alerts a JOIN client_matches m ON a.match_id = m.id"),
    "agent_v_recommendations": "SELECT id, run_id, client_id, trend_id, market, bucket, rank, payload FROM recommendations",
    "agent_v_weekly": ("SELECT trend_id, market, week, source_type, COUNT(*) AS n_sources, SUM(signal_volume) AS volume, "
                       "AVG(tone_mean) AS tone_mean FROM weekly_signals GROUP BY trend_id, market, week, source_type"),
    "agent_v_evidence": ("SELECT id, trend_id, market, week, source_type, source_name, signal_volume, tone_mean "
                         "FROM weekly_signals"),
    "agent_v_titles": ("SELECT id, trend_id, source_name, collected_at, raw_payload FROM source_observations "
                       "WHERE status = 'success' AND source_name = 'rss_trade_press'"),
    # RG43 a RG46. Aucune vue sur subscriptions, newsletter_deliveries ni import_batches (RG48).
    "agent_v_status": ("SELECT trend_id, market, status, ets_intensity, confirmation, families, confirmed_since, "
                       "run_id FROM trend_status"),
    "agent_v_status_history": ("SELECT id, trend_id, market, from_status, to_status, run_id, created_at "
                               "FROM trend_status_history"),
    "agent_v_forecasts": ("SELECT id, run_id, trend_id, market, source_name, label, status, horizons, direction, "
                          "peak, duration, reliability FROM forecasts"),
    "agent_v_candidates": ("SELECT id, ngram, sector, status, sources, rise_ratio, created_at FROM trend_candidates "
                           "WHERE status IN ('suivi', 'publie')"),
    "agent_v_ideas": ("SELECT id, iso_week, sector, rank, individual, fitness, fitness_components, status, origin, text "
                      "FROM creative_ideas"),
}


def drop_agent_views(engine):
    """Supprime les vues agent_v_* (nettoyage des tests d'integration avant drop_all)."""
    with engine.begin() as conn:
        for name in AGENT_VIEWS:
            conn.execute(text("DROP VIEW IF EXISTS " + name))


def create_agent_views(engine):
    """Cree les vues agent_v_*. Sous PostgreSQL, cree aussi le role agent_ro si AGENT_DB_PASSWORD est fourni."""
    is_pg = engine.dialect.name == "postgresql"
    with engine.begin() as conn:
        for name, sql in AGENT_VIEWS.items():
            if is_pg:
                conn.execute(text("DROP VIEW IF EXISTS " + name))
                conn.execute(text("CREATE VIEW " + name + " AS " + sql))
            else:
                conn.execute(text("CREATE VIEW IF NOT EXISTS " + name + " AS " + sql))
        if is_pg and config.AGENT_DB_PASSWORD:
            exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'agent_ro'")).scalar()
            if not exists:
                # Mot de passe lu dans l'environnement, jamais dans le code
                pw = config.AGENT_DB_PASSWORD.replace("'", "''")
                conn.execute(text("CREATE ROLE agent_ro LOGIN PASSWORD '" + pw + "'"))
            conn.execute(text("GRANT USAGE ON SCHEMA public TO agent_ro"))
            conn.execute(text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agent_ro"))
            conn.execute(text("GRANT SELECT ON " + ", ".join(AGENT_VIEWS) + " TO agent_ro"))


def make_session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


def upgrade_db(engine):
    """
    Commande db-upgrade, idempotente. Cree les tables manquantes puis ajoute les
    colonnes manquantes. Ne supprime jamais rien (RG14). Sous PostgreSQL :
    ALTER TABLE ... ADD COLUMN IF NOT EXISTS. Sous SQLite (tests), IF NOT EXISTS
    n'existe pas, la colonne n'est ajoutee que si l'inspection ne la trouve pas.
    Les colonnes ajoutees sont nullables car les lignes existantes n'ont pas de valeur.
    """
    Base.metadata.create_all(engine)
    is_pg = engine.dialect.name == "postgresql"
    added = []
    existing_by_table = {t: {c["name"] for c in inspect(engine).get_columns(t)}
                         for t in inspect(engine).get_table_names()}
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = existing_by_table.get(table.name, set())
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl_type = col.type.compile(dialect=engine.dialect)
                guard = "IF NOT EXISTS " if is_pg else ""
                conn.execute(text("ALTER TABLE " + table.name + " ADD COLUMN " + guard + col.name + " " + ddl_type))
                added.append(table.name + "." + col.name)
        # RG60 : les tendances d'avant la decouverte passent a surveillance, les suivis du radar a decouverte
        conn.execute(text("UPDATE trends SET origine = 'decouverte' WHERE origine IS NULL AND substr(id, 1, 5) = 'cand_'"))
        conn.execute(text("UPDATE trends SET origine = 'surveillance' WHERE origine IS NULL"))
    create_agent_views(engine)
    create_app_role(engine)
    return added


def _quote_ident(name):
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name or ""):
        raise ValueError("nom de role invalide : " + repr(name))
    return '"' + name + '"'


def create_app_role(engine):
    """
    RG36 : role applicatif PostgreSQL (API, worker). Lance par db-upgrade avec le
    compte administrateur. NOSUPERUSER, NOCREATEDB, NOCREATEROLE ; DML sur les
    tables, aucun droit CREATE sur le schema : ni DDL, ni DROP (reserve au
    proprietaire des tables, le compte administrateur). Sans APP_DB_PASSWORD : rien.
    """
    if engine.dialect.name != "postgresql" or not config.APP_DB_PASSWORD:
        return False
    role = _quote_ident(config.APP_DB_USER)
    pw = config.APP_DB_PASSWORD.replace("'", "''")   # lu dans l'environnement, jamais dans le code
    with engine.begin() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": config.APP_DB_USER}).scalar()
        verb = "ALTER" if exists else "CREATE"
        conn.execute(text(verb + " ROLE " + role + " LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                          "NOBYPASSRLS PASSWORD '" + pw + "'"))
        db = conn.execute(text("SELECT current_database()")).scalar()
        conn.execute(text('GRANT CONNECT ON DATABASE "' + db.replace('"', '""') + '" TO ' + role))
        conn.execute(text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
        conn.execute(text("REVOKE CREATE ON SCHEMA public FROM " + role))
        conn.execute(text("GRANT USAGE ON SCHEMA public TO " + role))
        conn.execute(text("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + role))
        conn.execute(text("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO " + role))
        # Tables ajoutees plus tard par db-upgrade : memes droits, sans nouvelle commande
        conn.execute(text("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE "
                          "ON TABLES TO " + role))
        conn.execute(text("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO " + role))
    return True



# ===========================================================================
# Section : cles d'API (RG36)
# La cle en clair n'est jamais stockee : SHA-256 en base, affichee une seule
# fois a la creation (python run.py create-key).
# ===========================================================================

API_KEY_PREFIX = "tp_"


def hash_api_key(key):
    import hashlib
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def create_api_key(session, label, role, client_ids=None):
    """Retourne (ApiKey, cle en clair). Le role commercial exige au moins un client_id."""
    import secrets
    if role not in config.API_ROLES:
        raise ValueError("role inconnu : " + str(role) + " (attendu : " + ", ".join(config.API_ROLES) + ")")
    ids = sorted({c.strip() for c in (client_ids or []) if c and c.strip()}) or None
    if role == "commercial" and not ids:
        raise ValueError("le role commercial exige --clients (perimetre de comptes)")
    if ids:
        known = set(session.scalars(select(Client.id).where(Client.id.in_(ids))))
        unknown = sorted(set(ids) - known)
        if unknown:
            raise ValueError("clients inconnus : " + ", ".join(unknown))
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(label=label, role=role, client_ids=ids, key_hash=hash_api_key(key))
    session.add(row)
    session.commit()
    return row, key


def find_api_key(session, key):
    """ApiKey active correspondant a la cle, ou None. Comparaison du hash en temps constant."""
    import secrets
    h = hash_api_key(key)
    row = session.scalar(select(ApiKey).where(ApiKey.key_hash == h, ApiKey.revoked_at.is_(None)))
    if row is None or not secrets.compare_digest(row.key_hash.encode(), h.encode()):
        return None
    return row
