"""
API REST TrendPulse.

Toutes les routes sauf /api/health exigent l'en-tete X-API-Key (exposition
ngrok). Sans API_KEY configuree, les routes protegees repondent 503.
RG36 : roles admin, commercial (perimetre client_ids, 403 sinon), lecture (aucune
ecriture). RG38 : chaque requete est journalisee dans access_log, sans corps.
Toutes les reponses sont des modeles Pydantic.

Lancement : uvicorn api:app --host 0.0.0.0 --port 8000
"""

import csv
import io
import json
import logging
import math
import re
import secrets
import unicodedata
import uuid
import zipfile
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional

import numpy as np

from fastapi import APIRouter, Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, select, text

import agent
import analytics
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
    TrendCandidate, TrendMention, TrendCandidateOut, WhatIfIn, CandidatePatch, SubscriptionIn, SubscriptionOut, SubscriptionPrefs,
    AccessLog, find_api_key, clients_actifs,
    Alert, Client, ClientMatch, ComparableCase, EtsScore, Forecast, Narrative, NewsletterIssue, Run, Subscription,
    TimingEstimate, Trend, TrendScore, TrendStatusRow, WeeklySignal,
    # API v1 (RG55)
    AvisInspirationIn, Compatibilite, Decouverte, CycleIn, CycleOut, EditionNewsletter, Enveloppe, EnveloppeListe, ImportResultat, Inspiration,
    InspirationAvis, InspirationJournal, LuIn, Parcours, Piste, Profil, Referentiels, RendezVous, RdvIn, SanteV1, Serie, SecteurFront, Tableau,
    TendanceAllegee, TendanceFiche, UserCycle, UserNewsletterLu, UserProfile, UserRendezVous, UserTropTard, ClientImporte, utcnow,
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


# ===========================================================================
# Section : API v1 pour le front (RG55). Contrat docs/api/contrat_api_front.md.
# Les chiffres viennent de Python (RG17, RG18). Une donnee absente vaut None (RG05).
# Toutes les routes liees a l'utilisateur filtrent sur l'utilisateur connecte (RG48).
# ===========================================================================

def _aujourdhui():
    """Date du jour. Fonction separee pour que les tests puissent la remplacer."""
    return datetime.now(timezone.utc).date()


@lru_cache(maxsize=1)
def _depot_maquette():
    """Mode maquette : les JSON de data/seed/maquette, lus une fois (voir DONNEES_SIMULEES)."""
    dossier = Path(config.MAQUETTE_DIR)
    out = {}
    for nom in ("tendances", "series", "clients", "referentiels", "inspirations", "editions"):
        out[nom] = json.loads((dossier / (nom + ".json")).read_text(encoding="utf-8"))
    out["simule"] = True
    return out


def _serie_composite(lignes):
    """
    Indice composite d'affichage de 0 a 100 (contrat 4.3, A VALIDER) : mediane des series par source, chacune ramenee a 0 a 100
    par son centile 95. lignes : (source, semaine, volume). Retourne (debut, valeurs avec None sans donnee). Ne sert pas au score.
    """
    par_source = defaultdict(lambda: defaultdict(list))
    for source, semaine, volume in lignes:
        par_source[source][semaine].append(volume)
    if not par_source:
        return None, []
    semaines = sorted({w for s in par_source.values() for w in s})
    debut, nb = semaines[0], (semaines[-1] - semaines[0]).days // 7 + 1
    normalisees = []
    for serie in par_source.values():
        moyennes = {w: sum(v) / len(v) for w, v in serie.items()}
        p95 = float(np.percentile(list(moyennes.values()), 95)) or 1.0
        normalisees.append({w: min(100.0, m / p95 * 100) for w, m in moyennes.items()})
    valeurs = []
    for i in range(nb):
        jour = debut + timedelta(weeks=i)
        vus = [n[jour] for n in normalisees if jour in n]
        valeurs.append(round(float(np.median(vus)), 1) if vus else None)
    return debut, valeurs


def _libelles_confiance(inputs):
    """Libelles de confiance prets a afficher, ecrits en Python a partir des faits de confidence_v2 (RG17)."""
    out = []
    if inputs.get("n_source_types") is not None:
        out.append(str(inputs["n_source_types"]) + " types de sources sur 8")
    if inputs.get("observation_weeks") is not None:
        out.append(str(round(inputs["observation_weeks"] / 4.345)) + " mois d'historique")
    if inputs.get("days_since_last") is not None:
        out.append("mise à jour il y a " + str(int(inputs["days_since_last"])) + " jours")
    if inputs.get("verified_cases") is not None:
        out.append(str(inputs["verified_cases"]) + " cas comparables")
    return out


def _base_reelle(trend, score, timing, matchs, recit, poids):
    """Enregistrement de base d'une tendance reelle, meme forme que data/seed/maquette/tendances.json. Champ inconnu : None ou vide."""
    crit = (score.criteria or {}) if score else {}
    criteres, ordre = [], 0
    for cle, nom in CRITERES_NOMS.items():
        ordre += 1
        valeur = (crit.get(cle) or {}).get("value")
        criteres.append({"ordre": ordre, "nom": nom, "poids": poids[cle], "poids_libelle": str(poids[cle]) + " %",
                         "note": None if valeur is None else int(round(valeur * 100)),
                         "source": (crit.get(cle) or {}).get("source"), "penalite": False})
    penalite = int(round((crit.get("_penalite") or {}).get("value") or 0))
    inputs = (crit.get("_confiance") or {}).get("inputs") or {}
    conf = None if score is None or score.confidence is None else int(round(score.confidence))
    fenetre = None
    if timing is not None and timing.analog_delay_low is not None and timing.analog_delay_high is not None:
        niveau = {"faible": "faible", "moyen": "moyenne", "élevé": "forte"}.get(timing.confidence_level.value)
        fenetre = {"min": int(round(timing.analog_delay_low)), "max": int(round(timing.analog_delay_high)),
                   "cas": timing.analog_case_count, "confiance": niveau}
    contenu = (recit.content if recit else None) or {}
    return {
        "id": trend.id, "nom": trend.label, "secteur": config.SECTEUR_BASE_VERS_FRONT.get(trend.sector.value, trend.sector.value),
        "quoi": contenu.get("what"), "pourquoi": contenu.get("why"), "phrase": contenu.get("summary"), "stade": None,
        "origine": trend.first_seen_market, "cible": None, "profil_aromatique": list((trend.profile or {}).get("notes") or []),
        "photo": None, "visuel_url": None, "criteres": criteres, "penalite": penalite,
        "score_stocke": None if score is None or score.durability is None else int(round(score.durability)),
        "confiance": {"score": conf, "seuil": config.CONFIANCE_MIN, "suffisante": scoring.preuves_suffisantes(conf),
                      "details": {"types_sources": inputs.get("n_source_types"), "types_total": 8,
                                  "historique_mois": None if inputs.get("observation_weeks") is None else round(inputs["observation_weeks"] / 4.345),
                                  "maj_jours": inputs.get("days_since_last"), "cas_comparables": inputs.get("verified_cases")},
                      "libelles": _libelles_confiance(inputs)},
        "signaux": None, "sources": [], "fenetre": fenetre, "rubrique_stockee": None,
        "matching": [{"client": m.client_id, "opp": None if m.opportunity_score is None else int(round(m.opportunity_score)),
                      "fit": None if m.fit_score is None else int(round(m.fit_score)), "raisons": []} for m in matchs],
        "simulation": {},
    }


def _depot_base(session):
    """Mode base : meme forme que le depot maquette, a partir des derniers scores, timings, rapprochements et recits (RG14 : lecture seule)."""
    version = pipeline.primary_version()
    sub = select(func.max(TrendScore.id)).where(TrendScore.market.is_(None), TrendScore.scoring_version == version).group_by(TrendScore.trend_id)
    scores = {s.trend_id: s for s in session.scalars(select(TrendScore).where(TrendScore.id.in_(sub)))}
    timings = {}
    for t in session.scalars(select(TimingEstimate).where(TimingEstimate.client_id.is_(None)).order_by(TimingEstimate.id)):
        timings[t.trend_id] = t
    run_id = session.scalar(select(func.max(ClientMatch.run_id)))
    matchs = defaultdict(list)
    actifs = {c.id for c in clients_actifs(session)}
    for m in session.scalars(select(ClientMatch).where(ClientMatch.run_id == run_id)) if run_id else []:
        if m.client_id in actifs:
            matchs[m.trend_id].append(m)
    recits = {}
    for r in session.scalars(select(Narrative).where(Narrative.entity_type == "trend").order_by(Narrative.id)):
        recits[r.entity_id] = r
    poids = config.DURABILITY_WEIGHTS
    tendances, series = {}, {}
    for trend in session.scalars(select(Trend).order_by(Trend.id)):
        if not pipeline.is_followed(trend):      # RG64
            continue
        tendances[trend.id] = _base_reelle(trend, scores.get(trend.id), timings.get(trend.id), matchs.get(trend.id, []), recits.get(trend.id), poids)
        # RG63 : champs de decouverte et plafond RG61
        tendances[trend.id].update(origine_suivi=trend.origine, nature=trend.nature, detectee_le=trend.detectee_le,
                                   plafond_emergente=pipeline.is_capped(trend, _aujourdhui()))
        lignes = [(w.source_name, w.week, w.signal_volume) for w in session.scalars(
            select(WeeklySignal).where(WeeklySignal.trend_id == trend.id)) if w.signal_volume is not None]
        debut, valeurs = _serie_composite(lignes)
        series[trend.id] = {"debut": None if debut is None else debut.isoformat(), "valeurs": valeurs}
    clients = [{"id": c.id, "nom": c.label, "type": c.brand_positioning, "importe": c.owner_key_id is not None,
                "secteur": config.SECTEUR_BASE_VERS_FRONT.get(c.sector.value, c.sector.value), "marches": list(c.active_markets or [])}
               for c in clients_actifs(session)]
    ref = {"secteurs": [{"id": k, "nom": v} for k, v in config.SECTEURS_FRONT.items()], "continents": [],
           "rythmes": [{"id": k, "libelle": v} for k, v in config.RYTHMES_LIBELLES.items()],
           "verdicts": VERDICTS_V1, "types_sources": TYPES_SOURCES,
           "poids_durabilite": [{"nom": CRITERES_NOMS[k], "poids": w} for k, w in poids.items()],
           "poids_client_fit": [{"nom": k, "poids": w} for k, w in config.FIT_WEIGHTS.items()]}
    return {"tendances": tendances, "series": {"series": series, "profil_buzz": PROFIL_BUZZ}, "clients": clients,
            "referentiels": ref, "inspirations": [], "editions": {}, "simule": False}


def _depot(session):
    return _depot_maquette() if config.DONNEES_SIMULEES else _depot_base(session)


CRITERES_NOMS = {"persistance": "Persistance dans le temps", "regularite": "Régularité de croissance", "diversite": "Diversité des sources",
                 "diffusion": "Diffusion géographique et catégorielle", "adoption_precoce": "Adoption précoce crédible"}
VERDICTS_V1 = [{"id": "go", "libelle": "GO", "phrase": "Le temps de créer avant le pic"},
               {"id": "urgence", "libelle": "Urgence", "phrase": "Marge courte : lancer le brief maintenant"},
               {"id": "trop_tard", "libelle": "Trop tard", "phrase": "Le cycle dépasse le délai estimé"}]
TYPES_SOURCES = ["Lancements produits", "Presse professionnelle", "Retail et e-commerce", "Recherche académique", "Brevets",
                 "Réseaux sociaux", "Institutionnel et réglementaire", "Salons professionnels"]
# Profil type d'un buzz (un pic puis un retour au niveau de depart), constant et illustratif (contrat 4.3)
PROFIL_BUZZ = [8.0] * 70 + [round(8 + 83.4 * math.exp(-((i - 14) ** 2) / 18), 1) for i in range(30)] + [8.0] * 56


def _poids_de(base):
    return [c["poids"] for c in base["criteres"] if not c["penalite"]]


def _score_de(base):
    """Score de durabilite entier : moyenne ponderee / somme des poids moins la penalite (RG04, RG31)."""
    notes = [c["note"] for c in base["criteres"] if not c["penalite"]]
    return scoring.score_durabilite(notes, _poids_de(base), base.get("penalite") or 0)


def _criteres_contrat(base):
    """criteres[] du contrat 4.2 : poids numerique et poids_libelle venus de la configuration, ligne de penalite en points retires."""
    out = []
    for c in base["criteres"]:
        ligne = dict(c)
        if c["penalite"]:
            ligne["note"] = -int(base.get("penalite") or 0) if base.get("penalite") else 0
        out.append(ligne)
    return out


def _sparkline(valeurs):
    """Au plus 60 points, un sur trois, None quand la donnee est absente (RG05)."""
    pas = max(1, math.ceil(len(valeurs) / config.SPARKLINE_MAX_POINTS))
    return [None if v is None else round(v, 1) for v in valeurs[::pas]][:config.SPARKLINE_MAX_POINTS]


# --- construction des reponses (fonctions pures sur les dicts du depot) ---------------------------------

def _charger_contexte(session, user):
    """Profil, cycles et rendez-vous de l'utilisateur connecte, rien d'un autre utilisateur (RG48)."""
    row = session.get(UserProfile, user)
    profil = None if row is None else {"prenom": row.prenom, "fonction": row.fonction, "domaines": row.domaines or [],
                                       "continents": row.continents or [], "marches": row.marches or [], "rythme": row.rythme,
                                       "clients": row.clients or [], "importes": row.importes or []}
    cycles = {c.tendance_id: c.cycle_mois for c in session.scalars(select(UserCycle).where(UserCycle.user_id == user))}
    rdvs = list(session.scalars(select(UserRendezVous).where(UserRendezVous.user_id == user).order_by(UserRendezVous.id)))
    return {"profil": profil, "ctx": scoring.contexte_lecteur(profil), "cycles": cycles, "rdvs": rdvs,
            "importes": list((profil or {}).get("importes") or [])}


def _clients_visibles(depot, contexte):
    """CRM plus clients importes par l'utilisateur seul (RG48)."""
    return list(depot["clients"]) + list(contexte["importes"])


def _ids_edition(depot, allegees, edition):
    """(tendance principale, trouvaille) de l'edition. Maquette : editions.json. Base : meilleure validee du secteur, pas de trouvaille."""
    stockee = depot["editions"].get(edition)
    if stockee:
        return stockee["tendance"], stockee["trouvaille"]
    candidats = [a for a in allegees.values() if a["secteur"] == edition and (a["score_durabilite"] or 0) >= config.SCORE_VALIDEE]
    candidats.sort(key=lambda a: -a["score_durabilite"])
    return (candidats[0]["id"] if candidats else None), None


def _rubrique(base, contexte, score):
    """Rubrique contextuelle. Maquette : valeur stockee (donnees-tableau.js). Base : regle du contrat 6.3, A VALIDER avec Gianni."""
    if base.get("rubrique_stockee"):
        return base["rubrique_stockee"]
    portefeuille = set(contexte["ctx"]["portefeuille"])
    concernes = sum(1 for m in base["matching"] if m["client"] in portefeuille)
    return scoring.rubrique_proposee(base["secteur"], contexte["ctx"]["domaines"], score, base["confiance"]["score"], concernes)


def _plafonner(allegee, base):
    """RG61 : une tendance decouverte recente reste au maximum emergente."""
    if base.get("plafond_emergente") and allegee["classe"] in ("confirmee", "forte_acceleration"):
        allegee["classe"], allegee["lecture"] = "emergente", "Tendance émergente"
    return allegee


def _decouvertes(session):
    """RG63 : candidats et promotions recents, lecture seule. Mode maquette : exemples simules."""
    if config.DONNEES_SIMULEES:
        return json.loads((Path(config.SEED_DIR) / "maquette" / "decouvertes.json").read_text(encoding="utf-8"))
    limite = _aujourdhui() - timedelta(weeks=config.DISCOVERY_EXPIRE_WEEKS)
    tendances = {t.id: t for t in session.scalars(select(Trend).where(Trend.origine == "decouverte"))}
    # RG67 : plus grand nombre de marques releve pour un meme ingredient, absent hors Open Facts
    marques = dict(session.execute(select(TrendMention.candidate_id, func.max(TrendMention.brand_count))
                                   .where(TrendMention.observed_on >= limite).group_by(TrendMention.candidate_id)).all())
    sortie = []
    cands = list(session.scalars(select(TrendCandidate).where(TrendCandidate.grouping == "decouverte",
                                                              TrendCandidate.last_observed >= limite)))
    transparence = pipeline.candidate_transparency(session, cands)      # RG79
    for c in cands:
        tendance = tendances.get(pipeline.candidate_trend_id(c.id))
        sortie.append({"id": "dec-" + str(c.id), "terme": c.display_term or c.ngram,
                       "secteur": config.SECTEUR_BASE_VERS_FRONT.get(c.sector, c.sector), "statut": c.status,
                       "nature": tendance.nature if tendance else None, "score_buzz": c.buzz_score,
                       "nb_sources": c.n_sources, "marques": marques.get(c.id), "sources": c.sources or [], "premiere_observation": c.first_observed,
                       "derniere_observation": c.last_observed, "tendance_id": tendance.id if tendance else None,
                       **transparence[c.id]})
    sortie.sort(key=lambda d: (d["score_buzz"] is None, -(d["score_buzz"] or 0), d["terme"]))
    return sortie


def _allegee(base, depot, contexte, principal_id):
    """Tendance allegee du contrat 4.1 pour un lecteur : rubrique, temps et dans_newsletter dependent de son profil et de ses cycles."""
    score = _score_de(base)
    conf = base["confiance"]["score"]
    rubrique = _rubrique(base, contexte, score)
    fenetre = base.get("fenetre")
    cycle = contexte["cycles"].get(base["id"], config.CYCLE_DEFAUT_MOIS)
    temps = None
    if fenetre and rubrique != "ailleurs":
        # RG55 : fenetre absente ou rubrique ailleurs : temps, cycle et marges a None (le cycle ne s'applique pas)
        temps = scoring.fenetre_et_verdict(fenetre["min"], fenetre["max"], cycle)
    serie = depot["series"]["series"].get(base["id"]) or {}
    valeurs = serie.get("valeurs") or []
    photo = base.get("photo") or {}
    return _plafonner({
        "origine_suivi": base.get("origine_suivi"), "nature": base.get("nature"), "detectee_le": base.get("detectee_le"),
        "id": base["id"], "nom": base["nom"], "secteur": base["secteur"], "rubrique": rubrique, "classe": scoring.classe_v1(score),
        "lecture": scoring.lecture(score), "score_durabilite": score, "confiance_score": conf,
        "preuves_suffisantes": scoring.preuves_suffisantes(conf), "cible": base.get("cible"), "fenetre": fenetre,
        "cycle_mois": None if temps is None else cycle,
        "temps": None if temps is None else {k: temps[k] for k in ("verdict", "marge_min", "marge_max", "marge_libelle")},
        "verdict_affiche": scoring.verdict_affiche(score, None if temps is None else temps["verdict"]),
        "croissance_annuelle_pct": scoring.croissance_annuelle_pct(valeurs), "sparkline": _sparkline(valeurs),
        "vignette_url": photo.get("vignette_url"), "trop_tard": {"depuis": None, "retrait_le": None, "retiree": None},
        "dans_newsletter": base["id"] == principal_id,
    }, base)


def _vue(session, user, today):
    """Tout ce qu'il faut a une reponse pour un utilisateur. Met a jour le suivi trop_tard de cet utilisateur seulement (RG48)."""
    depot = _depot(session)
    contexte = _charger_contexte(session, user)
    brouillons = {tid: _allegee(b, depot, contexte, None) for tid, b in depot["tendances"].items()}
    principal_id, trouvaille_id = _ids_edition(depot, brouillons, contexte["ctx"]["edition"])
    allegees = {tid: _allegee(b, depot, contexte, principal_id) for tid, b in depot["tendances"].items()}
    lignes = list(session.scalars(select(UserTropTard).where(UserTropTard.user_id == user)))
    vus = {r.tendance_id: r.depuis for r in lignes}
    verdicts = {tid: (a["temps"] or {}).get("verdict") for tid, a in allegees.items()}
    nouveaux, suivi = scoring.suivre_trop_tard(vus, verdicts, today)
    for tid in set(nouveaux) - set(vus):
        session.add(UserTropTard(user_id=user, tendance_id=tid, depuis=nouveaux[tid]))
    for r in lignes:
        if r.tendance_id not in nouveaux:
            session.delete(r)
    session.commit()
    for tid, s in suivi.items():
        allegees[tid]["trop_tard"] = {"depuis": s["depuis"], "retrait_le": s["retrait_le"], "retiree": s["retiree"]}
    return {"depot": depot, "contexte": contexte, "allegees": allegees, "principal_id": principal_id, "trouvaille_id": trouvaille_id,
            "periode": scoring.periode_info(contexte["ctx"]["rythme"], today), "today": today, "user": user}


def _compat_brut(base, client_id):
    """Un rapprochement stocke prime sur la simulation (tableau-commun.js, compat). None sans les deux (profil_a_completer)."""
    stocke = next((m for m in base["matching"] if m["client"] == client_id), None)
    sim = (base.get("simulation") or {}).get(client_id)
    if not stocke and not sim:
        return None
    return {"opp": stocke["opp"] if stocke else sim["opp"], "fit": stocke["fit"] if stocke else sim["fit"],
            "raisons": (stocke["raisons"] if stocke and stocke["raisons"] else (sim or {}).get("raisons")) or [],
            "criteres": sim["criteres"] if sim else None}


def _rdv_de(vue, tendance_id, client_id):
    return next((r for r in vue["contexte"]["rdvs"] if r.tendance_id == tendance_id and r.client_id == client_id), None)


def _client_ref(vue, client_id):
    c = next((x for x in _clients_visibles(vue["depot"], vue["contexte"]) if x["id"] == client_id), None)
    return {"id": client_id, "nom": c["nom"] if c else client_id, "type": c.get("type") if c else None}


def _rdv_sortie(r, vue):
    base = vue["depot"]["tendances"].get(r.tendance_id) or {}
    photo = base.get("photo") or {}
    return {"id": r.id, "tendance": {"id": r.tendance_id, "nom": base.get("nom", r.tendance_id), "vignette_url": photo.get("vignette_url"),
                                     "pos": photo.get("position")},
            "client": _client_ref(vue, r.client_id), "declare": r.declare, "prevu": r.prevu, "marge_libelle": r.marge_libelle,
            "verdict": r.verdict, "cycle_mois": r.cycle_mois, "preparation": r.preparation or None}


def _compat_sortie(base, allegee, client_id, vue):
    """Compatibilite du contrat 4.4. etat : rdv_declare, profil_a_completer, trop_tard, preuves_insuffisantes ou a_proposer."""
    brut = _compat_brut(base, client_id)
    rdv = _rdv_de(vue, base["id"], client_id)
    verdict = (allegee["temps"] or {}).get("verdict")
    niveau = None if brut is None else (scoring.compatibilite(brut["opp"], brut["fit"]) or {}).get("cle")
    if rdv is not None:
        etat = "rdv_declare"
    elif brut is None:
        etat = "profil_a_completer"
    elif verdict == "trop_tard":
        etat = "trop_tard"
    elif allegee["preuves_suffisantes"] is False:
        etat = "preuves_insuffisantes"
    else:
        etat = "a_proposer"
    avis = None
    if brut is not None:
        avis = scoring.avis(allegee["score_durabilite"], allegee["confiance_score"], verdict, allegee["cycle_mois"], brut["opp"], brut["fit"])
    return {"tendance_id": base["id"], "client_id": client_id, "opportunity": None if brut is None else brut["opp"],
            "client_fit": None if brut is None else brut["fit"], "niveau": niveau,
            "criteres": None if brut is None else brut["criteres"], "raisons": None if brut is None else brut["raisons"],
            "etat": etat, "avis": avis, "rendez_vous": None if rdv is None else _rdv_sortie(rdv, vue)}


def _piste(base, allegee, client_id, vue):
    """Une ligne de rapprochement d'un client (TB.rapprochements), avec son indicateur proposable."""
    brut = _compat_brut(base, client_id)
    verdict = (allegee["temps"] or {}).get("verdict")
    return {"tendance": allegee, "opportunity": None if brut is None else brut["opp"], "client_fit": None if brut is None else brut["fit"],
            "niveau": None if brut is None else scoring.compatibilite(brut["opp"], brut["fit"])["cle"],
            "proposable": scoring.proposable(allegee["rubrique"], allegee["confiance_score"], verdict),
            "rdv_declare": _rdv_de(vue, base["id"], client_id) is not None}


def _rapprochements_client(vue, client_id):
    lignes = []
    for tid, base in vue["depot"]["tendances"].items():
        if any(m["client"] == client_id for m in base["matching"]):
            lignes.append(_piste(base, vue["allegees"][tid], client_id, vue))
    return scoring.rapprochements(lignes)


def _fiche(base, vue, inspiration):
    """Fiche tendance du contrat 4.2 : l'allegee plus le detail. inspiration seulement si la rubrique est ailleurs."""
    a = dict(vue["allegees"][base["id"]])
    confiance = base["confiance"]
    a.update({"quoi": base.get("quoi"), "pourquoi": base.get("pourquoi"), "phrase": base.get("phrase"), "stade": base.get("stade"),
              "origine": base.get("origine"), "profil_aromatique": base.get("profil_aromatique") or [], "photo": base.get("photo"),
              "visuel_url": base.get("visuel_url"), "criteres": _criteres_contrat(base),
              "confiance": {**confiance, "suffisante": scoring.preuves_suffisantes(confiance["score"])},
              "signaux": base.get("signaux"), "sources": base.get("sources") or [], "inspiration": inspiration})
    return a


def _tendance_source(base):
    score = _score_de(base)
    return {"nom": base["nom"], "secteur": base["secteur"], "lecture": scoring.lecture(score), "score_durabilite": score,
            "confiance_score": base["confiance"]["score"]}


def _inspiration_complete(brut, depot):
    """Ajoute les scores de la tendance source, jamais un score propre a l'idee (contrat 5.2 regle 1)."""
    base = depot["tendances"].get(brut["tendance_id"])
    return {**brut, "tendance_source": _tendance_source(base) if base else {"nom": brut["tendance_id"], "secteur": brut["secteur_origine"]}}


def _inspiration_du_domaine(session, vue, domaine):
    """Inspiration du moment pour un domaine, ou None (repli sans erreur). Maquette : JSON stocke. Base : choisie, redigee et controlee."""
    depot = vue["depot"]
    if depot["simule"]:
        brut = next((i for i in depot["inspirations"] if i["domaine"] == domaine), None)
        return None if brut is None else _inspiration_complete(brut, depot)
    return _inspiration_reelle(session, vue, domaine)


def _monogramme(nom):
    """Initiales du client : "Maison Ardoise" donne MA, "Client E" donne E."""
    m = re.match(r"^Client (\S+)$", nom or "")
    if m:
        return m.group(1)
    mots = [w for w in (nom or "").split() if w[:1].isalpha()]
    return "".join(w[0].upper() for w in mots[:2])


def _edition(session, vue, domaine):
    """Edition de newsletter du contrat 4.6 pour un domaine (apercu web)."""
    depot, ctx, contexte = vue["depot"], vue["contexte"]["ctx"], vue["contexte"]
    principal, _ = _ids_edition(depot, vue["allegees"], domaine)
    base = depot["tendances"].get(principal) if principal else None
    if base is None:
        raise HTTPException(status_code=404, detail={"code": "edition_introuvable", "message": "Aucune édition pour ce domaine"})
    allegee = vue["allegees"][principal]
    periode = vue["periode"]
    portefeuille = set(ctx["portefeuille"]) if domaine in ctx["domaines"] else {m["client"] for m in base["matching"]}
    matchs = sorted((m for m in base["matching"] if m["client"] in portefeuille), key=lambda m: -(m["opp"] or 0))
    temps = allegee["temps"]
    client = None
    if matchs:
        ref = _client_ref(vue, matchs[0]["client"])
        brut = _compat_brut(base, ref["id"])
        marge = ", tant que la marge le permet" if temps and temps["verdict"] == "urgence" else ""
        client = {**ref, "monogramme": _monogramme(ref["nom"]), "raisons": brut["raisons"][:3],
                  "action": "lancer le brief et présenter la piste à " + ref["nom"] + " " + periode["libelle_action"] + marge,
                  "autres": [_client_ref(vue, m["client"])["nom"] for m in matchs[1:]]}
    accroche = {"urgence": "à proposer maintenant", "go": "le temps de bien faire", "trop_tard": "trop tard pour ce cycle"}
    objet = config.SECTEURS_FRONT[domaine] + " · " + base["nom"] + (", " + accroche[temps["verdict"]] if temps else "")
    opp = None if not matchs else matchs[0]["opp"]
    pre = ("La tendance " + periode["libelle"] + ", et une opportunité à " + str(opp) + "/100 pour " + client["nom"]) if client \
        else "La tendance " + periode["libelle"] + " : " + base["nom"]
    temps_edition = None
    if temps and base.get("fenetre"):
        f = base["fenetre"]
        cycle = allegee["cycle_mois"]
        phrases = {v["id"]: v["phrase"] for v in depot["referentiels"]["verdicts"]}
        temps_edition = {"fenetre": f, "cycle_mois": cycle, "echelle_mois": int(math.ceil((max(f["max"], cycle) + 2) / 6) * 6),
                         "marge_libelle": temps["marge_libelle"], "statut": temps["verdict"], "phrase": phrases.get(temps["verdict"], "")}
    return {"domaine": domaine, "objet": objet, "preentete": pre, "periode": {"libelle": periode["libelle"], "libelle_action": periode["libelle_action"]},
            "tendance": _fiche(base, vue, None),
            "scores": {"durabilite": allegee["score_durabilite"], "client_fit": None if not matchs else matchs[0]["fit"], "opportunity": opp,
                       "confiance": allegee["confiance_score"]},
            "client": client, "temps": temps_edition, "inspiration": _inspiration_du_domaine(session, vue, domaine),
            "prochain_briefing": periode["prochain_briefing"]}


def _tableau(session, vue):
    """Agregat du tableau de bord du contrat 4.5, en un appel."""
    ctx, contexte, today = vue["contexte"]["ctx"], vue["contexte"], vue["today"]
    liste = list(vue["allegees"].values())
    vals, emes = scoring.listes_tableau(liste, ctx["domaines"], vue["principal_id"])
    portefeuille = ctx["portefeuille"]
    clients, avec_piste = [], 0
    for cid in portefeuille:
        ref = _client_ref(vue, cid)
        pistes = scoring.pistes(_rapprochements_client(vue, cid))
        meilleure = None
        if pistes:
            avec_piste += 1
            p = pistes[0]
            meilleure = {"tendance_id": p["tendance"]["id"], "nom": scoring_nom(p["tendance"]), "verdict_affiche": p["tendance"]["verdict_affiche"],
                         "opportunity": p["opportunity"]}
        clients.append({**ref, "rdv_declare": any(r.client_id == cid for r in contexte["rdvs"]), "meilleure_piste": meilleure})
    clients.sort(key=lambda c: -((c["meilleure_piste"] or {}).get("opportunity") or 0))
    pour_pistes = [{"proposable": scoring.proposable(a["rubrique"], a["confiance_score"], (a["temps"] or {}).get("verdict")),
                    "clients": [m["client"] for m in vue["depot"]["tendances"][a["id"]]["matching"]]} for a in liste]
    mois = [r for r in contexte["rdvs"] if (r.declare.year, r.declare.month) == (today.year, today.month)]
    dernier = None
    if contexte["rdvs"]:
        d = contexte["rdvs"][-1]
        dernier = {"tendance_nom": (vue["depot"]["tendances"].get(d.tendance_id) or {}).get("nom", d.tendance_id),
                   "client_nom": _client_ref(vue, d.client_id)["nom"]}
    return {"prenom": (contexte["profil"] or {}).get("prenom"),
            "periode": {"libelle": vue["periode"]["libelle"], "libelle_action": vue["periode"]["libelle_action"]},
            "pistes_a_proposer": scoring.pistes_a_proposer(pour_pistes, portefeuille), "validees": vals, "emergentes": emes,
            "portefeuille": {"nb_clients": len(portefeuille), "nb_avec_piste": avec_piste, "clients": clients},
            "newsletter": {"tendance_principale_id": vue["principal_id"], "trouvaille_id": vue["trouvaille_id"],
                           "prochain_briefing": vue["periode"]["prochain_briefing"]},
            "rendez_vous": {"nb_mois": len(mois), "dernier": dernier}}


def scoring_nom(allegee):
    """Nom court d'une tendance pour les cases etroites (RG55)."""
    return scoring.nom_court(allegee["nom"])


# --- import du portefeuille (RG48 : rattache a l'utilisateur seul) -------------------------------------

SECTEURS_IMPORT = {"food": "food", "food & beverage": "food", "food and beverage": "food", "alimentaire": "food", "boissons": "food",
                   "fragrance": "fragrance", "parfum": "fragrance", "parfumerie": "fragrance",
                   "beauty": "beauty", "beaute": "beauty", "hygiene": "beauty"}
COLONNES_IMPORT = ["nom", "type", "secteur", "pays"]


class RefusImport(Exception):
    """Fichier refuse en entier : code et statut HTTP pour la reponse d'erreur du contrat."""

    def __init__(self, statut, code, message):
        super().__init__(message)
        self.statut, self.code, self.message = statut, code, message


def _normaliser(texte):
    """Minuscules sans accents ni espaces autour. Exemple : " Beauté " donne "beaute"."""
    sans = unicodedata.normalize("NFKD", str(texte or "")).encode("ascii", "ignore").decode("ascii")
    return sans.strip().lower()


def _lignes_csv(contenu):
    texte = contenu.decode("utf-8-sig")
    entete = texte.splitlines()[0] if texte.strip() else ""
    delimiteur = ";" if entete.count(";") >= entete.count(",") else ","
    return [list(r) for r in csv.reader(io.StringIO(texte), delimiter=delimiteur)]


def _lignes_markdown(contenu):
    lignes = []
    for brut in contenu.decode("utf-8-sig").splitlines():
        brut = brut.strip()
        if not brut.startswith("|"):
            continue
        cellules = [c.strip() for c in brut.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cellules if c):
            continue  # ligne de separation
        lignes.append(cellules)
    return lignes


def _lignes_xlsx(contenu):
    """Premiere feuille seulement, en lecture seule, formules non evaluees, macros refusees."""
    if not contenu.startswith(b"PK"):
        raise RefusImport(422, "fichier_illisible", "Le fichier n'est pas un classeur .xlsx valide")
    if any("vbaProject" in n for n in zipfile.ZipFile(io.BytesIO(contenu)).namelist()):
        raise RefusImport(422, "xlsm_refuse", "Les classeurs avec macros (.xlsm) sont refusés")
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise RefusImport(503, "openpyxl_absent", "La lecture des fichiers Excel n'est pas installée sur le serveur")
    classeur = load_workbook(io.BytesIO(contenu), read_only=True, data_only=False)
    lignes = [["" if c is None else str(c) for c in row] for row in classeur.worksheets[0].iter_rows(values_only=True)]
    classeur.close()
    return [r for r in lignes if any(c.strip() for c in r)]


def lire_import(nom_fichier, contenu):
    """
    Lit un fichier du portefeuille (.xlsx, .csv, .md). Refus entier : 413 plus de 500 Ko, 422 xlsm, format inconnu, colonnes absentes,
    plus de 200 lignes. Retourne la liste des lignes (dict nom, type, secteur, pays) avec leur numero dans le fichier.
    """
    nom = (nom_fichier or "").lower()
    if len(contenu) > config.IMPORT_MAX_OCTETS:
        raise RefusImport(413, "fichier_trop_gros", "Le fichier dépasse 500 Ko")
    if nom.endswith(".xlsm"):
        raise RefusImport(422, "xlsm_refuse", "Les classeurs avec macros (.xlsm) sont refusés")
    if not nom.endswith(config.IMPORT_EXTENSIONS):
        raise RefusImport(422, "format_non_supporte", "Formats acceptés : .xlsx, .csv, .md")
    try:
        brutes = _lignes_xlsx(contenu) if nom.endswith(".xlsx") else _lignes_markdown(contenu) if nom.endswith(".md") else _lignes_csv(contenu)
    except UnicodeDecodeError:
        raise RefusImport(422, "fichier_illisible", "Le fichier doit être en UTF-8")
    if not brutes:
        raise RefusImport(422, "fichier_vide", "Le fichier ne contient aucune ligne")
    entete = [_normaliser(c) for c in brutes[0]]
    if any(c not in entete for c in COLONNES_IMPORT):
        raise RefusImport(422, "colonnes_manquantes", "Colonnes attendues : nom, type, secteur, pays")
    if len(brutes) - 1 > config.IMPORT_MAX_LIGNES:
        raise RefusImport(422, "trop_de_lignes", "Plus de 200 lignes")
    position = {c: entete.index(c) for c in COLONNES_IMPORT}
    sortie = []
    for numero, cellules in enumerate(brutes[1:], start=2):
        ligne = {c: (cellules[i].strip() if i < len(cellules) else "") for c, i in position.items()}
        sortie.append({"ligne": numero, **ligne})
    return sortie


def _codes_pays(texte):
    """Noms ou codes de pays separes par virgule, point virgule ou barre. Retourne (codes, inconnus)."""
    par_nom = {_normaliser(n): c for c, n in config.PAYS_NOMS.items()}
    codes, inconnus = [], []
    for morceau in re.split(r"[,;/]", texte or ""):
        cle = _normaliser(morceau)
        if not cle:
            continue
        code = par_nom.get(cle) or (cle.upper() if cle.upper() in config.PAYS_NOMS else None)
        (codes if code else inconnus).append(code or morceau.strip())
    return codes, inconnus


def valider_import(lignes, existants):
    """
    Valide les lignes une a une. Ignorees avec raison : formule non evaluee, nom vide, doublon, secteur inconnu, pays inconnu.
    existants : noms deja connus de l'utilisateur. Identifiant : "imp-" et six caracteres uniques, importe a true.
    """
    vus = {_normaliser(n) for n in existants}
    importes, ignorees = [], []
    for ligne in lignes:
        raison = None
        codes = []
        if any(str(v).startswith("=") for v in ligne.values()):
            raison = "formule non évaluée"
        elif not ligne["nom"]:
            raison = "nom vide"
        elif _normaliser(ligne["nom"]) in vus:
            raison = "doublon"
        elif _normaliser(ligne["secteur"]) not in SECTEURS_IMPORT:
            raison = "secteur inconnu"
        else:
            codes, inconnus = _codes_pays(ligne["pays"])
            raison = "pays inconnu" if inconnus else None
        if raison:
            ignorees.append({"ligne": ligne["ligne"], "raison": raison})
            continue
        vus.add(_normaliser(ligne["nom"]))
        importes.append({"id": "imp-" + uuid.uuid4().hex[:6], "nom": ligne["nom"], "type": ligne["type"] or None,
                         "secteur": SECTEURS_IMPORT[_normaliser(ligne["secteur"])], "marches": codes, "importe": True})
    return importes, ignorees


# --- inspiration reelle (RG46, RG47) : choix, redaction par le LLM local, controles, journal en ajout seul ---

def _candidats_inspiration(vue, domaine):
    """Tendances d'un autre secteur, emergentes ou plus, confiance au moins 50, non retirees (contrat 5.2 regle 2)."""
    sortie = []
    for tid, a in vue["allegees"].items():
        base = vue["depot"]["tendances"][tid]
        if a["secteur"] == domaine or (a["score_durabilite"] or 0) < config.SCORE_EMERGENTE:
            continue
        if (a["confiance_score"] or 0) < config.INSPIRATION_CONFIANCE_MIN or a["trop_tard"]["retiree"]:
            continue
        lieux = sorted({s["marche"] for s in base.get("sources") or [] if s.get("marche")} | {x for x in (base.get("origine"), base.get("cible")) if x})
        sortie.append({"id": tid, "nom": base["nom"], "secteur": a["secteur"], "lecture": a["lecture"], "score": a["score_durabilite"],
                       "confiance": a["confiance_score"], "notes": base.get("profil_aromatique") or [], "lieux": lieux})
    return sortie


def _inspiration_reelle(session, vue, domaine):
    """Mode base : meme idee la meme semaine (journal), sinon choix deterministe, redaction (2 essais) et controles. Repli : None."""
    semaine = "%d-W%02d" % vue["today"].isocalendar()[:2]
    deja = session.scalar(select(InspirationJournal).where(InspirationJournal.domaine == domaine, InspirationJournal.semaine_iso == semaine,
                                                           InspirationJournal.publiee.is_(True)).order_by(InspirationJournal.id.desc()))
    if deja is not None:
        return _inspiration_complete(deja.controles["inspiration"], vue["depot"])
    faits = analytics.choisir_inspiration(domaine, semaine, _candidats_inspiration(vue, domaine))
    if faits is None:
        return None
    for _essai in range(config.INSPIRATION_ESSAIS):
        texte = agent.rediger_inspiration(faits)
        if texte is None:
            continue
        ok, raisons = agent.controler_inspiration(texte, faits, faits["lieux_autorises"])
        if ok:
            expert = config.EXPERTS[domaine]
            brut = {"id": "insp-" + semaine.lower().replace("-", "") + "-" + domaine, "domaine": domaine, "secteur_origine": faits["secteur_origine"],
                    "secteur_cible": domaine, "tendance_id": faits["tendance"]["id"], "titre": texte["titre"], "accroche": config.INSPIRATION_ACCROCHE,
                    "texte": texte["texte"], "expert": expert, "avertissement": config.INSPIRATION_AVERTISSEMENT.format(expert=expert),
                    "profil_aromatique": faits["notes"], "origine_idee": "algorithme_genetique", "statut": "hypothese",
                    "semaine_iso": semaine, "genere_le": vue["today"]}
            session.add(InspirationJournal(inspiration_id=brut["id"], domaine=domaine, semaine_iso=semaine, graine=faits["graine"] % (2 ** 31),
                                           faits=faits, modele=config.LLM_MODEL, publiee=True,
                                           controles={"resultats": raisons, "inspiration": json.loads(json.dumps(brut, default=str))}))
            session.commit()
            return _inspiration_complete(brut, vue["depot"])
    return None


# --- routes /api/v1 -------------------------------------------------------------------------------------------

def erreur(statut, code, message):
    """Erreur du contrat (section 2) : {code, message} avec le statut HTTP adapte."""
    return HTTPException(status_code=statut, detail={"code": code, "message": message})


def creer_routeur_v1(state, current_principal):
    """RG55 : routeur /api/v1. L'authentification est un jeton de test en mode maquette, a remplacer par le SSO (decision 8 du contrat)."""
    routeur = APIRouter(prefix="/api/v1", tags=["v1"])

    def get_session():
        with state["factory"]() as s:
            yield s

    def utilisateur(request: Request, authorization: Optional[str] = Header(default=None), x_api_key: Optional[str] = Header(default=None)):
        """Utilisateur connecte. Maquette : jeton Bearer MAQUETTE_TOKEN (utilisateur "maquette") ou "test-<nom>". Base : cle API (RG36)."""
        jeton = (authorization or "").removeprefix("Bearer ").strip()
        if config.DONNEES_SIMULEES:
            if jeton == config.MAQUETTE_TOKEN:
                return "maquette"
            if jeton.startswith("test-") and len(jeton) > 5:
                return jeton
            raise erreur(401, "non_authentifie", "Jeton absent ou invalide")
        try:
            principal = current_principal(request, x_api_key or jeton or None)
        except HTTPException:
            raise erreur(401, "non_authentifie", "Clé API absente ou invalide")
        return "cle-" + str(principal.key_id)

    def vue_de(session, user):
        return _vue(session, user, _aujourdhui())

    def env(data, session=None, **extra):
        return {"donnees_simulees": bool(config.DONNEES_SIMULEES), "maj_le": _aujourdhui(), "version": config.API_V1_VERSION, "data": data, **extra}

    def page(items, limit, offset):
        return items[offset:offset + limit], {"total": len(items), "limit": limit, "offset": offset}

    def tendance_ou_404(vue, tendance_id):
        base = vue["depot"]["tendances"].get(tendance_id)
        if base is None:
            raise erreur(404, "tendance_inconnue", "Tendance inconnue")
        return base

    def client_ou_404(vue, client_id):
        if not any(c["id"] == client_id for c in _clients_visibles(vue["depot"], vue["contexte"])):
            raise erreur(404, "client_inconnu", "Client inconnu")

    auth = Depends(utilisateur)

    @routeur.get("/sante", response_model=Enveloppe[SanteV1])
    def sante(session=Depends(get_session)):
        """Etat du service, public."""
        try:
            session.execute(text("SELECT 1"))
            base_ok = True
        except Exception:
            base_ok = False
        return env({"status": "ok" if base_ok else "degrade", "database": base_ok, "donnees_simulees": bool(config.DONNEES_SIMULEES),
                    "version": config.API_V1_VERSION})

    @routeur.get("/referentiels", response_model=Enveloppe[Referentiels])
    def referentiels(session=Depends(get_session), user=auth):
        ref = dict(_depot(session)["referentiels"])
        ref["continents"] = [{"id": k, "nom": v["nom"], "pays": [{"code": c, "nom": n} for c, n in v["pays"].items()]}
                             for k, v in config.CONTINENTS_V1.items()]
        ref["rythmes"] = [{"id": k, "libelle": config.RYTHMES_LIBELLES[k], "prochaine": scoring.periode_info(k, _aujourdhui())["prochain_briefing"].isoformat()}
                          for k in config.PERIODES]
        return env(ref)

    @routeur.get("/me", response_model=Enveloppe[Profil])
    def lire_profil(session=Depends(get_session), user=auth):
        return env((_charger_contexte(session, user)["profil"]) or {})

    @routeur.put("/me", response_model=Enveloppe[Profil])
    def ecrire_profil(corps: Profil, session=Depends(get_session), user=auth):
        """Enregistre le profil. Les clients importes ne se changent que par l'import. Un client inconnu de l'utilisateur est refuse."""
        vue = vue_de(session, user)
        if corps.rythme is not None and corps.rythme not in config.PERIODES:
            raise erreur(422, "rythme_inconnu", "Rythme inconnu")
        connus = {c["id"] for c in _clients_visibles(vue["depot"], vue["contexte"])}
        if any(c not in connus for c in corps.clients):
            raise erreur(422, "client_inconnu", "Un client du portefeuille est inconnu")
        row = session.get(UserProfile, user) or UserProfile(user_id=user, importes=[])
        row.prenom, row.fonction, row.rythme = corps.prenom, corps.fonction, corps.rythme
        row.domaines, row.continents = [d.value for d in corps.domaines], list(corps.continents)
        row.marches, row.clients, row.updated_at = list(corps.marches), list(corps.clients), utcnow()
        session.merge(row)
        session.commit()
        return env(_charger_contexte(session, user)["profil"])

    @routeur.get("/clients", response_model=EnveloppeListe[list[ClientImporte]])
    def liste_clients(q: Optional[str] = None, secteur: Optional[str] = None, pays: Optional[str] = None,
                      limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        items = _clients_visibles(vue["depot"], vue["contexte"])
        if q:
            items = [c for c in items if _normaliser(q) in _normaliser(c["nom"])]
        if secteur:
            items = [c for c in items if c.get("secteur") == secteur]
        if pays:
            items = [c for c in items if pays.upper() in (c.get("marches") or [])]
        morceau, meta = page(items, limit, offset)
        return env(morceau, **meta)

    @routeur.post("/me/portefeuille/import", response_model=Enveloppe[ImportResultat])
    async def importer(fichier: UploadFile = File(...), session=Depends(get_session), user=auth):
        """Import .xlsx, .csv ou .md (500 Ko et 200 lignes au plus). Aucune donnee client n'est journalisee."""
        contenu = await fichier.read(config.IMPORT_MAX_OCTETS + 1)
        try:
            lignes = lire_import(fichier.filename, contenu)
        except RefusImport as exc:
            raise erreur(exc.statut, exc.code, exc.message)
        vue = vue_de(session, user)
        existants = [c["nom"] for c in _clients_visibles(vue["depot"], vue["contexte"])]
        importes, ignorees = valider_import(lignes, existants)
        row = session.get(UserProfile, user) or UserProfile(user_id=user, domaines=[], continents=[], marches=[], clients=[], importes=[])
        row.importes = list(row.importes or []) + importes
        row.clients = list(row.clients or []) + [c["id"] for c in importes]
        row.updated_at = utcnow()
        session.merge(row)
        session.commit()
        return env({"importes": importes, "ignorees": ignorees})

    @routeur.get("/tendances", response_model=EnveloppeListe[list[TendanceAllegee]])
    def liste_tendances(inclure: Optional[str] = None, secteur: Optional[str] = None, rubrique: Optional[str] = None, q: Optional[str] = None,
                        origine: Optional[str] = Query(None, pattern="^(surveillance|decouverte)$"),
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), session=Depends(get_session), user=auth):
        """Radar : emergentes et au dessus par defaut, inclure=signal_faible ajoute les autres. Les trop_tard retirees sont masquees."""
        vue = vue_de(session, user)
        items = [a for a in vue["allegees"].values() if not a["trop_tard"]["retiree"]]
        if inclure != "signal_faible":
            items = [a for a in items if (a["score_durabilite"] or 0) >= config.SCORE_EMERGENTE]
        if secteur:
            items = [a for a in items if a["secteur"] == secteur]
        if rubrique:
            items = [a for a in items if a["rubrique"] == rubrique]
        if origine:
            items = [a for a in items if (a.get("origine_suivi") or "surveillance") == origine]
        if q:
            items = [a for a in items if _normaliser(q) in _normaliser(a["nom"])]
        ordre = {"proposer": 0, "surveiller": 1, "ailleurs": 2}
        items.sort(key=lambda a: (ordre[a["rubrique"]], scoring.RANG_VERDICT.get((a["temps"] or {}).get("verdict"), 3), -(a["score_durabilite"] or 0)))
        morceau, meta = page(items, limit, offset)
        return env(morceau, **meta)

    @routeur.get("/tendances/{tendance_id}", response_model=Enveloppe[TendanceFiche])
    def fiche(tendance_id: str, session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        base = tendance_ou_404(vue, tendance_id)
        # Rubrique ailleurs : l'inspiration du domaine du lecteur, cycle et marges a None (contrat 5.2 regle 6)
        inspiration = None
        if vue["allegees"][tendance_id]["rubrique"] == "ailleurs":
            inspiration = _inspiration_du_domaine(session, vue, vue["contexte"]["ctx"]["edition"])
        return env(_fiche(base, vue, inspiration))

    @routeur.get("/tendances/{tendance_id}/serie", response_model=Enveloppe[Serie])
    def serie(tendance_id: str, session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        tendance_ou_404(vue, tendance_id)
        s = vue["depot"]["series"]["series"].get(tendance_id) or {}
        valeurs = s.get("valeurs") or []
        debut = date.fromisoformat(s["debut"]) if s.get("debut") else None
        return env({"tendance_id": tendance_id, "pas": "semaine", "debut": debut,
                    "fin": None if debut is None else debut + timedelta(weeks=len(valeurs) - 1), "nb_points": len(valeurs), "valeurs": valeurs,
                    "profil_buzz": vue["depot"]["series"].get("profil_buzz"), "etiquettes": scoring.etiquettes_serie(debut, len(valeurs)),
                    "echelle": "indice de 0 à 100", "croissance_annuelle_pct": scoring.croissance_annuelle_pct(valeurs)})

    @routeur.put("/me/cycles/{tendance_id}", response_model=Enveloppe[CycleOut])
    def regler_cycle(tendance_id: str, corps: CycleIn, session=Depends(get_session), user=auth):
        """Cycle de 3 a 24 mois pour cette tendance. Renvoie le temps recalcule (None si la fenetre n'est pas estimable)."""
        vue = vue_de(session, user)
        base = tendance_ou_404(vue, tendance_id)
        row = session.scalar(select(UserCycle).where(UserCycle.user_id == user, UserCycle.tendance_id == tendance_id))
        if row is None:
            row = UserCycle(user_id=user, tendance_id=tendance_id, cycle_mois=corps.cycle_mois)
            session.add(row)
        row.cycle_mois, row.updated_at = corps.cycle_mois, utcnow()
        session.commit()
        f = base.get("fenetre")
        temps = scoring.fenetre_et_verdict(f["min"], f["max"], corps.cycle_mois) if f else None
        return env({"tendance_id": tendance_id, "cycle_mois": corps.cycle_mois,
                    "temps": None if temps is None else {k: temps[k] for k in ("verdict", "marge_min", "marge_max", "marge_libelle")}})

    @routeur.get("/tendances/{tendance_id}/clients", response_model=EnveloppeListe[list[Compatibilite]])
    def clients_de_tendance(tendance_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                            session=Depends(get_session), user=auth):
        """Clients du portefeuille classes par compatibilite. Rubrique ailleurs : liste vide (le classement ne s'applique pas)."""
        vue = vue_de(session, user)
        base = tendance_ou_404(vue, tendance_id)
        allegee = vue["allegees"][tendance_id]
        if allegee["rubrique"] == "ailleurs":
            return env([], total=0, limit=limit, offset=offset)
        items = [_compat_sortie(base, allegee, cid, vue) for cid in vue["contexte"]["ctx"]["portefeuille"]]
        items.sort(key=lambda c: -(c["opportunity"] if c["opportunity"] is not None else -1))
        morceau, meta = page(items, limit, offset)
        return env(morceau, **meta)

    @routeur.get("/tendances/{tendance_id}/clients/{client_id}", response_model=Enveloppe[Compatibilite])
    def compat_client(tendance_id: str, client_id: str, session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        base = tendance_ou_404(vue, tendance_id)
        client_ou_404(vue, client_id)
        return env(_compat_sortie(base, vue["allegees"][tendance_id], client_id, vue))

    @routeur.get("/clients/{client_id}/pistes", response_model=EnveloppeListe[list[Piste]])
    def pistes_client(client_id: str, inclure_non_proposables: bool = False, limit: int = Query(50, ge=1, le=200),
                      offset: int = Query(0, ge=0), session=Depends(get_session), user=auth):
        """Tendances rapprochees d'un client : les proposables seulement, ou tous les rapprochements si demande."""
        vue = vue_de(session, user)
        client_ou_404(vue, client_id)
        lignes = _rapprochements_client(vue, client_id)
        if not inclure_non_proposables:
            lignes = scoring.pistes(lignes)
        morceau, meta = page(lignes, limit, offset)
        return env(morceau, **meta)

    @routeur.get("/decouvertes", response_model=EnveloppeListe[list[Decouverte]])
    def decouvertes(statut: Optional[str] = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                    session=Depends(get_session), user=auth):
        """RG63 : candidats et promotions recents avec score de buzz, sources, nature et statut. Lecture seule."""
        items = [d for d in _decouvertes(session) if not statut or d["statut"] == statut]
        morceau, meta = page(items, limit, offset)
        return env(morceau, **meta)

    @routeur.get("/tableau", response_model=Enveloppe[Tableau])
    def tableau(session=Depends(get_session), user=auth):
        return env(_tableau(session, vue_de(session, user)))

    @routeur.get("/newsletter/edition", response_model=Enveloppe[EditionNewsletter])
    def edition(domaine: Optional[SecteurFront] = None, session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        return env(_edition(session, vue, domaine.value if domaine else vue["contexte"]["ctx"]["edition"]))

    @routeur.post("/newsletter/lu", response_model=Enveloppe[dict[str, bool]])
    def newsletter_lue(corps: Optional[LuIn] = None, session=Depends(get_session), user=auth):
        session.add(UserNewsletterLu(user_id=user, domaine=corps.domaine.value if corps and corps.domaine else None))
        session.commit()
        return env({"lu": True})

    @routeur.get("/inspirations", response_model=EnveloppeListe[list[Inspiration]])
    def inspirations(domaine: Optional[SecteurFront] = None, session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        domaines = [domaine.value] if domaine else vue["contexte"]["ctx"]["domaines"]
        items = [i for i in (_inspiration_du_domaine(session, vue, d) for d in domaines) if i is not None]
        return env(items, total=len(items), limit=len(items) or 1, offset=0)

    def trouver_inspiration(session, vue, inspiration_id):
        for d in config.SECTEURS_FRONT:
            i = _inspiration_du_domaine(session, vue, d)
            if i is not None and i["id"] == inspiration_id:
                return i
        raise erreur(404, "inspiration_inconnue", "Inspiration inconnue")

    @routeur.get("/inspirations/{inspiration_id}", response_model=Enveloppe[Inspiration])
    def inspiration(inspiration_id: str, session=Depends(get_session), user=auth):
        return env(trouver_inspiration(session, vue_de(session, user), inspiration_id))

    @routeur.post("/inspirations/{inspiration_id}/avis", status_code=201, response_model=Enveloppe[dict[str, str]])
    def avis_inspiration(inspiration_id: str, corps: AvisInspirationIn, session=Depends(get_session), user=auth):
        """RG20 : l'avis est stocke seulement. Aucun score, poids ni seuil n'est lu ni modifie ici."""
        trouver_inspiration(session, vue_de(session, user), inspiration_id)
        session.add(InspirationAvis(user_id=user, inspiration_id=inspiration_id, avis=corps.avis))
        session.commit()
        return env({"inspiration_id": inspiration_id, "avis": corps.avis})

    @routeur.get("/rendez-vous", response_model=EnveloppeListe[list[RendezVous]])
    def liste_rdv(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), session=Depends(get_session), user=auth):
        vue = vue_de(session, user)
        items = [_rdv_sortie(r, vue) for r in reversed(vue["contexte"]["rdvs"])]
        morceau, meta = page(items, limit, offset)
        return env(morceau, **meta)

    @routeur.post("/rendez-vous", status_code=201, response_model=Enveloppe[RendezVous])
    def declarer_rdv(corps: RdvIn, session=Depends(get_session), user=auth):
        """201. 409 si deja declare, 422 si trop tard. La marge, le verdict et le cycle sont figes a la declaration."""
        vue = vue_de(session, user)
        base = tendance_ou_404(vue, corps.tendance_id)
        client_ou_404(vue, corps.client_id)
        if _rdv_de(vue, corps.tendance_id, corps.client_id) is not None:
            raise erreur(409, "rdv_deja_declare", "Un rendez-vous est déjà déclaré pour ce couple tendance et client")
        allegee = vue["allegees"][corps.tendance_id]
        temps = allegee["temps"]
        if temps is not None and temps["verdict"] == "trop_tard":
            raise erreur(422, "trop_tard", "Trop tard pour cette tendance avec ce cycle : pas de rendez-vous")
        brut = _compat_brut(base, corps.client_id)
        f = base.get("fenetre")
        prep = {"quoi": base.get("quoi"), "pourquoi": base.get("pourquoi"), "raisons": (brut or {}).get("raisons") or [],
                "sources": [{**s, "date": s.get("date")} for s in base.get("sources") or []],
                "temps": None if not f else "Arrivée estimée en " + str(base.get("cible") or "le marché visé") + " dans " + str(f["min"]) + " à "
                         + str(f["max"]) + " mois, d'après " + str(f.get("cas")) + " cas comparables (confiance " + str(f.get("confiance")) + ")."}
        row = UserRendezVous(user_id=user, tendance_id=corps.tendance_id, client_id=corps.client_id, declare=vue["today"], prevu=corps.prevu,
                             marge_libelle=None if temps is None else temps["marge_libelle"], verdict=None if temps is None else temps["verdict"],
                             cycle_mois=allegee["cycle_mois"], preparation=json.loads(json.dumps(prep, default=str)))
        session.add(row)
        session.commit()
        return env(_rdv_sortie(row, vue_de(session, user)))

    @routeur.get("/parcours", response_model=Enveloppe[Parcours])
    def parcours(session=Depends(get_session), user=auth):
        contexte = _charger_contexte(session, user)
        lue = session.scalar(select(func.count(UserNewsletterLu.id)).where(UserNewsletterLu.user_id == user)) or 0
        return env({"configure": contexte["profil"] is not None, "newsletter_lue": lue > 0, "rendez_vous_pris": bool(contexte["rdvs"])})

    return routeur


# --- Swagger (/docs) : groupes par fonctionnalite, bouton Authorize et valeurs de test pre-remplies ------------

SWAGGER_UI = {"persistAuthorization": True, "tryItOutEnabled": True, "filter": True, "displayRequestDuration": True,
              "docExpansion": "list", "defaultModelsExpandDepth": -1}
SWAGGER_INTRO = """
**Tester en 3 etapes**

1. Cliquer sur **Authorize** et saisir la cle d'API (`X-API-Key`). En mode maquette, les routes `/api/v1` acceptent aussi un jeton `Bearer`.
2. Ouvrir une route : les valeurs de test sont deja remplies.
3. Cliquer sur **Execute** et lire la reponse.

Les identifiants numeriques (match, run, candidat, abonnement) dependent de la base : les lire d'abord dans la route de liste correspondante.
Les routes POST, PUT, PATCH et DELETE ecrivent dans la base, sauf `/api/whatif`.
"""
SWAGGER_GROUPES = [
    ("1. Monitoring", "Etat de l'API, de la base, du worker, de l'IA et des calculs.", ("/api/health", "/api/dashboard", "/api/runs", "/api/v1/sante")),
    ("2. Tendances et scores", "Scores de durabilite, explication, projection et retro-test.", ("/api/trends", "/api/trend/", "/api/predict", "/api/trackrecord")),
    ("3. Clients et opportunites", "Matches, alertes, recommandations, pitch, brief, simulation, retours et import.",
     ("/api/clients", "/api/matches", "/api/alerts", "/api/recommendations", "/api/pitch", "/api/brief", "/api/whatif", "/api/feedback")),
    ("4. Agent IA", "Question en francais et syntheses, avec outils consultes et preuves.", ("/api/agent",)),
    ("5. Radar de nouveaux sujets", "Candidats reperes dans les sources et validation.", ("/api/candidates",)),
    ("6. Newsletters et abonnements", "Abonnement, apercu et envoi (dry run par defaut).", ("/api/subscriptions", "/api/newsletters")),
    ("7. Espace commercial (v1)", "Routes /api/v1 du front : tableau, newsletter, inspiration, rendez-vous, portefeuille.", ("/api/v1/",)),
]
SWAGGER_PARAMETRES = {"trend_id": "food_yuzu", "tendance_id": "food_yuzu", "client_id": "CLI-FB-01", "match_id": 1, "run_id": 1,
                      "kind": "clients", "sector": "general"}
# Parametre facultatif pre-rempli seulement pour ces routes (ailleurs il filtrerait la liste sans le vouloir)
SWAGGER_FACULTATIFS = {
    "/api/predict/{trend_id}": {"market": "FR"}, "/api/pitch/{trend_id}/{client_id}": {"market": "FR"},
    "/api/recommendations/{client_id}": {"market": "FR"},
}
SWAGGER_CORPS = {
    ("post", "/api/clients/import"): [{"id": "CLI-TEST-01", "label": "Client de test", "sector": "food_beverage",
                                       "active_markets": ["FR"], "innovation_cycle_months": 12}],
    ("post", "/api/runs"): {"requested_by": "swagger", "kind": "digest"},
    ("post", "/api/agent/chat"): {"session_id": "demo-swagger", "message": "Pourquoi le yuzu a ce score ?",
                                  "context": {"trend_id": "food_yuzu", "market": "FR"}},
    ("post", "/api/agent/synthesis"): {"kind": "trend_brief", "trend_id": "food_yuzu", "market": "FR"},
    ("post", "/api/whatif"): {"trend_id": "food_yuzu", "client_id": "CLI-FB-01", "market": "US", "innovation_cycle_months": 6},
    ("post", "/api/feedback"): {"match_id": 1, "status": "contacted", "note": "Appel prevu jeudi"},
    ("patch", "/api/candidates/{candidate_id}"): {"action": "reject"},
    ("post", "/api/subscriptions"): {"email": "prenom.nom@exemple.org", "first_name": "Camille", "sectors": ["food_beverage"],
                                     "markets": ["europe"], "consent": True},
    ("put", "/api/subscriptions/me"): {"first_name": "Camille", "sectors": ["beauty"], "markets": ["europe"]},
    ("put", "/api/v1/me"): {"prenom": "Camille", "domaines": ["food"], "rythme": "hebdo", "clients": ["CLI-FB-01"]},
    ("put", "/api/v1/me/cycles/{tendance_id}"): {"cycle_mois": 9},
    ("post", "/api/v1/newsletter/lu"): {"domaine": "food"},
    ("post", "/api/v1/inspirations/{inspiration_id}/avis"): {"avis": "utile"},
    ("post", "/api/v1/rendez-vous"): {"tendance_id": "food_yuzu", "client_id": "CLI-FB-01"},
}


def documenter_openapi(app):
    """Complete le schema OpenAPI pour les tests dans Swagger. Presentation seulement : aucune route ni regle d'acces ne change."""
    generer = app.openapi

    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = generer()
        schema["info"]["description"] = SWAGGER_INTRO
        schema["tags"] = [{"name": nom, "description": desc} for nom, desc, _ in SWAGGER_GROUPES]
        schema.setdefault("components", {})["securitySchemes"] = {
            "CleApi": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            "JetonMaquette": {"type": "http", "scheme": "bearer"},
        }
        for chemin, operations in schema["paths"].items():
            # Le groupe v1 passe en premier : "/api/v1/clients" ne doit pas tomber dans un autre groupe
            groupes = sorted(SWAGGER_GROUPES, key=lambda g: "/api/v1/" not in g[2])
            groupe = next((nom for nom, _, prefixes in groupes if chemin.startswith(prefixes)), None)
            for methode, op in operations.items():
                if groupe:
                    op["tags"] = [groupe]
                parametres = op.get("parameters", [])
                entetes = {p["name"].lower() for p in parametres if p["in"] == "header"}
                if entetes & {"x-api-key", "authorization"}:
                    op["security"] = [{"CleApi": []}] + ([{"JetonMaquette": []}] if "authorization" in entetes else [])
                    op["parameters"] = [p for p in parametres if p["name"].lower() not in ("x-api-key", "authorization")]
                for p in op.get("parameters", []):
                    valeurs = {**(SWAGGER_PARAMETRES if p.get("required") else {}), **SWAGGER_FACULTATIFS.get(chemin, {})}
                    if p["name"] in valeurs:
                        p["example"] = valeurs[p["name"]]
                corps = SWAGGER_CORPS.get((methode, chemin))
                if corps:
                    # setdefault : /api/clients/import lit le corps brut, FastAPI ne le declare pas de lui-meme
                    contenu = op.setdefault("requestBody", {"required": True, "content": {}})["content"]
                    contenu.setdefault("application/json", {})["example"] = corps
        return schema

    app.openapi = openapi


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

    app = FastAPI(title="TrendPulse API", version=config.SCORING_VERSION, docs_url="/docs", lifespan=lifespan,
                  swagger_ui_parameters=SWAGGER_UI)
    # app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])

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

    def list_item(t, s, buzz):
        """RG85 : element de liste avec origine, score et type de score.
        RG86 a RG88 : statut, concept parent, marque et etat de l'analyse IA des decouvertes.
        RG90 : pour une decouverte, le score de buzz reste le score affiche et l'ETS va dans score_ets. Une serie
        entierement a zero donne score_ets null et le flag serie_nulle, jamais 0 (RG05)."""
        durability = s.durability if s is not None else None
        decouverte = t.origine == "decouverte"
        info = buzz.get(t.id) or {}
        if decouverte:
            score, kind = info.get("buzz"), "buzz"
        else:
            score, kind = durability, ("ets" if durability is not None else None)
        extra = {k: info.get(k) for k in ("statut_decouverte", "parent_trend", "parent_trend_id", "marque", "analyse_ia")} \
            if decouverte else {}
        if decouverte:
            nulle = info.get("serie_nulle", False)
            extra.update(score_ets=None if nulle else durability, score_ets_flag="serie_nulle" if nulle else None)
        return TrendListItem(trend=TrendOut.model_validate(t), latest_score=TrendScoreOut.model_validate(s) if s else None,
                             origine="decouverte" if decouverte else "officielle",
                             score=score, score_type=kind if score is not None else None, **extra)

    def buzz_scores(session):
        """RG85, RG87, RG88 : {cand_<id>: score de buzz, statut, concept, marque, analyse} des decouvertes.
        RG90 : serie_nulle vaut vrai quand la serie hebdomadaire existe et vaut zero sur toute la periode."""
        cands = list(session.scalars(select(TrendCandidate).where(TrendCandidate.grouping == "decouverte")))
        index, brands = pipeline.concept_index(session), pipeline.known_brands()
        tracked = [pipeline.candidate_trend_id(c.id) for c in cands if c.status in pipeline.TRACKED_STATUSES]
        ready = pipeline.analysis_ready(session, tracked)
        maxima = dict(session.execute(
            select(WeeklySignal.trend_id, func.max(WeeklySignal.signal_volume))
            .where(WeeklySignal.trend_id.in_(tracked), WeeklySignal.signal_volume.is_not(None))
            .group_by(WeeklySignal.trend_id)).all()) if tracked else {}
        out = {}
        for c in cands:
            tid = pipeline.candidate_trend_id(c.id)
            out[tid] = {"buzz": c.buzz_score, "statut_decouverte": c.status,
                        "analyse_ia": "prete" if tid in ready else "en_attente",
                        "serie_nulle": tid in maxima and maxima[tid] == 0,
                        **pipeline.discovery_meta(c.display_term or c.ngram, c.sector, index, brands)}
        return out

    def hidden_candidates(session):
        """RG44 : un candidat au statut candidat ou rejete n'est pas encore une tendance a montrer."""
        # RG76 : un candidat retire du suivi (aucun signal) n'est plus montre, son historique reste en base
        return {t for t, st in pipeline.candidate_statuses(session).items()
                if st in ("candidat", "rejete", "retire", "fusionne")}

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
        return HealthOut(status="ok" if db_ok else "degraded", database=db_ok, llm=llm, jeu_demo=config.JEU_DEMO,
                         enabled_sources=config.ENABLED_SOURCES, scoring_version=config.SCORING_VERSION, **snap)

    @app.get("/api/dashboard", response_model=DashboardOut)
    def dashboard(session=Depends(get_session), principal: Principal = Depends(current_principal)):
        hidden = hidden_candidates(session)
        scores = {k: v for k, v in latest_scores(session).items() if k not in hidden}
        trends = {t.id: t for t in session.scalars(select(Trend)) if t.id not in hidden and pipeline.is_followed(t)}
        scores = {k: v for k, v in scores.items() if k in trends}      # RG64
        values = [s.durability for s in scores.values() if s.durability is not None]
        alerts = [a for a in run_alerts(session) if principal.sees(a.client_id)]   # RG36
        last_run = session.scalar(select(Run).order_by(Run.id.desc()).limit(1))
        top = sorted(scores.values(), key=lambda s: (s.durability is not None, s.durability or 0), reverse=True)[:5]
        buzz = buzz_scores(session)
        found = [t for t in trends.values() if t.origine == "decouverte"]
        discovered = len(found)      # RG85
        # RG87 : un concept par parent reconnu, sinon le terme lui-meme
        concepts = len({(buzz.get(t.id) or {}).get("parent_trend") or t.label.lower() for t in found})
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
                trends_official=len(trends) - discovered,
                trends_discovered=discovered,
                concepts_discovered=concepts,
            ),
            top_trends=[list_item(trends[s.trend_id], s, buzz) for s in top],
            alerts=alerts[:5],
            source_status=(last_run.source_status if last_run else {}),
            jeu_demo=config.JEU_DEMO,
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
        buzz = buzz_scores(session)
        for t in session.scalars(q):
            if t.id in hidden or not pipeline.is_followed(t):      # RG64
                continue
            s = scores.get(t.id)
            if classification and (s is None or s.classification != classification):
                continue
            if market and s is None:
                continue
            items.append(list_item(t, s, buzz))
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
        actifs = {c.id for c in clients_actifs(session)}
        rows = sorted((m for m in session.scalars(q) if m.client_id in actifs and principal.sees(m.client_id)),   # RG36
                      key=lambda m: m.opportunity_score or 0, reverse=True)[:limit]
        sources = client_sources(session)
        return [match_out(m, sources) for m in rows]

    @app.get("/api/alerts", response_model=list[AlertOut])
    def alerts(status: Optional[AlertStatus] = None, session=Depends(get_session),
               principal: Principal = Depends(current_principal)):
        return [a for a in run_alerts(session, status) if principal.sees(a.client_id)]   # RG36

    @app.get("/api/clients", response_model=list[ClientOut])
    def clients(session=Depends(get_session), principal: Principal = Depends(current_principal)):
        return [ClientOut.model_validate(c) for c in clients_actifs(session) if principal.sees(c.id)]   # RG36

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

    @app.get("/api/runs/{run_id}/rapport", dependencies=auth, response_class=PlainTextResponse)
    def get_run_report(run_id: int, session=Depends(get_session)):
        """RG82 : rapport en francais simple d'un calcul (sources, termes, candidats, rejets, anomalies)."""
        if session.get(Run, run_id) is None:
            raise HTTPException(status_code=404, detail="Run inconnu")
        return PlainTextResponse(pipeline.run_report(session, run_id))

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

    @app.get("/api/exports/{etape}.csv", dependencies=auth, response_class=PlainTextResponse)
    def export_etape(etape: str, session=Depends(get_session)):
        """RG80 : export CSV d'une etape (collecte, normalisation, candidats, scores), separateur point-virgule."""
        if etape not in pipeline.EXPORT_STEPS:
            raise HTTPException(status_code=404, detail="Etape inconnue : " + ", ".join(pipeline.EXPORT_STEPS))
        return PlainTextResponse(pipeline.export_csv(session, etape), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": 'attachment; filename="' + etape + '.csv"'})

    @app.get("/api/candidates", response_model=list[TrendCandidateOut], dependencies=auth)
    def candidates(status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), session=Depends(get_session)):
        """Candidats du radar (candidat, suivi, publie, rejete). Jamais d'alerte sur un candidat non publie."""
        q = select(TrendCandidate).order_by(TrendCandidate.id.desc()).limit(limit)
        if status:
            q = q.where(TrendCandidate.status == status)
        rows = list(session.scalars(q))
        extra = pipeline.candidate_transparency(session, rows)      # RG79
        return [TrendCandidateOut.model_validate(c).model_copy(update=extra[c.id]) for c in rows]

    @app.patch("/api/candidates/{candidate_id}", response_model=TrendCandidateOut, dependencies=admin_auth)
    def patch_candidate(candidate_id: int, body: CandidatePatch, request: Request, session=Depends(get_session)):
        """RG44 : approve (publie) ou reject (rejete). sector classe un candidat a_classer."""
        cand = session.get(TrendCandidate, candidate_id)
        if cand is None:
            raise HTTPException(status_code=404, detail="Candidat inconnu")
        key_id = getattr(request.state, "key_id", None)
        if body.action in ("rename", "merge", "sector", "note"):      # RG79 file de relecture
            if body.action == "rename" and not body.nouveau_nom:
                raise HTTPException(status_code=422, detail="nouveau_nom requis pour renommer")
            try:
                pipeline.apply_review(session, cand, body, key_id)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            session.commit()
            return TrendCandidateOut.model_validate(cand).model_copy(
                update=pipeline.candidate_transparency(session, [cand])[cand.id])
        if body.sector is not None:
            cand.sector = body.sector.value
        if body.action == "approve":
            if cand.sector not in ("food_beverage", "fragrance", "beauty"):
                raise HTTPException(status_code=422, detail="Secteur requis pour publier un candidat a_classer")
            cand.status = "publie"
            pipeline.record_review(cand, "approve", key_id, secteur=cand.sector, note=body.note)      # RG79
        else:
            cand.status = "rejete"
            # RG75 : un rejet retire la tendance du fichier des decouvertes et alimente la liste d'exclusion
            pipeline.reject_discovered(cand, body.motif)
            pipeline.record_review(cand, "reject", key_id, motif=body.motif, note=body.note)      # RG79
        session.commit()
        return TrendCandidateOut.model_validate(cand).model_copy(
            update=pipeline.candidate_transparency(session, [cand])[cand.id])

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

    # RG55 : erreurs du contrat {code, message} pour toutes les routes, comportement FastAPI inchange pour les autres
    @app.exception_handler(HTTPException)
    async def erreurs_v1(request: Request, exc: HTTPException):
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        return await http_exception_handler(request, exc)

    app.include_router(creer_routeur_v1(state, current_principal))
    documenter_openapi(app)
    return app


app = create_app()
