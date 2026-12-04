"""
Newsletters hebdomadaires (RG47), abonnements et consentement (RG48), import du
fichier client de l'utilisateur (RG49), envoi et desinscription.

Tous les chiffres des editions viennent des tables (RG18) : statuts, ETS,
Durability, projections et idees. Les adresses email ne sont jamais stockees
dans le contenu d'une edition ni ecrites dans les logs. NEWSLETTER_DRY_RUN=true
par defaut : le HTML est ecrit dans data/outbox au lieu d'etre envoye.
"""

import csv
import hashlib
import hmac
import html
import io
import json
import logging
import secrets
import smtplib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import String, cast, delete, func, literal, select

import config
import scoring
from collect import last_closed_week
from models import (
    Client, ClientIn, ClientMatch, CreativeIdea, CsvImportRow, Forecast, ImportBatch, ImportOut, NewsletterDelivery,
    NewsletterIssue, EtsScore, Subscription, TimingEstimate, Trend, TrendCandidate, TrendScore, TrendStatusHistory,
    TrendStatusRow, is_followed, clients_actifs,
)

logger = logging.getLogger("trendpulse.newsletter")

# Statuts presentes dans les sections de tendances (historique insuffisant et sous le seuil : rien a montrer)
SHOWN_STATUSES = ("confirme", "signal_isole", "installe", "en_declin")
MAJOR_CHANGES = ("confirme", "installe", "en_declin")
FAMILY_LABELS = {"recherche": "recherche", "presse": "presse", "science": "science", "produits": "produits",
                 "social_video": "vidéo sociale", "social_visuel": "réseau visuel", "ventes": "ventes",
                 "reference": "référence"}


def utcnow():
    return datetime.now(timezone.utc)


def iso_week_label(d):
    y, w, _ = d.isocalendar()
    return str(y) + "-W" + str(w).zfill(2)


def edition_week(today):
    """Semaine ISO de l'edition : celle qui suit la derniere semaine close."""
    return iso_week_label(last_closed_week(today) + timedelta(days=7))


def _fmt(v, digits=0):
    if v is None:
        return "non disponible"
    return str(int(round(v))) if digits == 0 else str(round(v, digits)).replace(".", ",")


def _aware(d):
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


# ===========================================================================
# Section : composition (RG47)
# ===========================================================================


def _confidence_level(value):
    if value is None:
        return "non disponible"
    return "faible" if value < 50 else "moyen" if value < 70 else "élevé"


def projection_sentence(fc):
    """Phrase de projection avec libelle de fiabilite. Chiffres issus de forecasts, mention obligatoire."""
    if fc is None or fc.status != "ok":
        reason = ((fc.reliability_detail or {}).get("reason") if fc else None) or "aucune projection calculée"
        return config.FORECAST_LABEL + " non disponible : " + str(reason) + "."
    h = (fc.horizons or {}).get(str(config.FORECAST_DIRECTION_HORIZON)) or {}
    rel = config.FORECAST_RELIABILITY_LABELS.get(fc.reliability or "non_disponible", fc.reliability)
    txt = (config.FORECAST_LABEL.capitalize() + " à " + str(config.FORECAST_DIRECTION_HORIZON) + " semaines : "
           + "niveau attendu entre " + _fmt((h.get("p10_relative") or 0) * 100) + " % et "
           + _fmt((h.get("p90_relative") or 0) * 100) + " % du niveau actuel, direction "
           + str(fc.direction or "non déterminée") + " (" + rel + ").")
    peak = fc.peak or {}
    if peak.get("peak_status") == "estime" and peak.get("peak_weeks_range"):
        txt += " Pic estimé entre les semaines du " + peak["peak_weeks_range"][0] + " et du " + peak["peak_weeks_range"][1] + "."
    return txt


def _latest_by(rows, key):
    out = {}
    for r in rows:
        k = key(r)
        if k not in out or r.id > out[k].id:
            out[k] = r
    return out


def trend_cards(session):
    """
    Fiches tendance par portee (marche ou ZZ global) depuis trend_status, ets_scores,
    trend_scores et forecasts. Un candidat n'apparait qu'au statut suivi ou plus,
    avec la mention "nouveau sujet" (RG44).
    """
    cands = {config.CANDIDATE_TREND_PREFIX + str(c.id): c for c in session.scalars(select(TrendCandidate))}
    trends = {t.id: t for t in session.scalars(select(Trend)) if is_followed(t)}      # RG64
    statuses = list(session.scalars(select(TrendStatusRow)))
    last_ets_run = {tid: rid for tid, rid in session.execute(
        select(EtsScore.trend_id, func.max(EtsScore.run_id)).group_by(EtsScore.trend_id))}
    ets_rows = defaultdict(list)
    for r in session.scalars(select(EtsScore).where(EtsScore.ets.is_not(None))):
        if last_ets_run.get(r.trend_id) == r.run_id:
            ets_rows[r.trend_id].append(r)
    scores = _latest_by(session.scalars(select(TrendScore).where(
        TrendScore.scoring_version == config.SCORING_VERSION_V2)), lambda s: (s.trend_id, s.market))
    forecasts = _latest_by(session.scalars(select(Forecast)), lambda f: (f.trend_id, f.market))
    cards = []
    for st in statuses:
        trend = trends.get(st.trend_id)
        if trend is None or st.status not in SHOWN_STATUSES:
            continue
        cand = cands.get(trend.id)
        if cand is not None and cand.status not in ("suivi", "publie"):
            continue
        scope = None if st.market == config.GLOBAL_MARKET else st.market
        ts = scores.get((trend.id, scope)) or scores.get((trend.id, None))
        fc = forecasts.get((trend.id, st.market))
        rows = [r for r in ets_rows.get(trend.id, []) if r.market in (st.market, config.GLOBAL_MARKET)]
        rows.sort(key=lambda r: -r.ets)
        evidence = [{"source": r.source_name, "date": r.window_end.isoformat() if r.window_end else None,
                     "ets": round(r.ets, 1)} for r in rows[:2]]
        retention = ((ts.criteria or {}).get("_penalite", {}).get("detail", {}).get("peak") or {}).get("retention") \
            if ts else None
        flags = list((ts.flags if ts else None) or [])
        counter = scoring.counter_evidence(retention, None, None, None, flags, ())
        if st.status == "signal_isole":
            counter = [c for c in counter if c != config.NO_COUNTER_EVIDENCE] + [
                "confirmé par une seule famille de sources, à surveiller avant tout contact"]
        if any(r.data_origin == "simule" for r in rows):
            counter.append("une partie des données est simulée")
        cards.append({
            # RG44 : un candidat s'affiche sous son terme d'origine (display_term), pas sous sa forme normalisee
            "trend_id": trend.id, "label": (cand.display_term if cand is not None and cand.display_term else trend.label),
            "sector": trend.sector.value, "market": st.market,
            "status": st.status, "status_label": config.STATUS_LABELS.get(st.status, st.status),
            "intensity": None if st.ets_intensity is None else round(max(0.0, min(100.0, st.ets_intensity))),
            "families": [FAMILY_LABELS.get(f, f) for f in (st.families or [])],
            "durability_class": ts.classification if ts else None,
            "confidence": _confidence_level(ts.confidence if ts else None),
            "projection": projection_sentence(fc), "reliability": fc.reliability if fc else None,
            "evidence": evidence, "counter_signal": counter or [config.NO_COUNTER_EVIDENCE],
            "new_subject": cand is not None,
            "data_origins": sorted({r.data_origin for r in rows if r.data_origin}),
        })
    return cards


def select_cards(cards, sector, markets):
    """Une fiche par tendance pour les marches demandes (ou la portee globale), classee par statut puis intensite."""
    scope = set(markets) | {config.GLOBAL_MARKET}
    best = {}
    for c in cards:
        if (sector != "general" and c["sector"] != sector) or c["market"] not in scope:
            continue
        key = scoring.status_sort_key(c["status"], c["intensity"])
        if c["trend_id"] not in best or key < scoring.status_sort_key(best[c["trend_id"]]["status"],
                                                                   best[c["trend_id"]]["intensity"]):
            best[c["trend_id"]] = c
    return sorted(best.values(), key=lambda c: scoring.status_sort_key(c["status"], c["intensity"]) + (c["label"],))


def _status_changes(session, since):
    trends = {t.id: t for t in session.scalars(select(Trend))}
    out = []
    for h in session.scalars(select(TrendStatusHistory).where(TrendStatusHistory.created_at >= since)
                             .order_by(TrendStatusHistory.id)):
        t = trends.get(h.trend_id)
        if t is None or h.to_status not in SHOWN_STATUSES:
            continue
        out.append({"trend_id": t.id, "label": t.label, "sector": t.sector.value, "market": h.market,
                    "from": h.from_status, "to": h.to_status,
                    "to_label": config.STATUS_LABELS.get(h.to_status, h.to_status),
                    "date": _aware(h.created_at).date().isoformat()})
    return out


def _client_opportunities(session):
    """Opportunites clients du dernier run de matching (bas d'edition, 3 au plus apres personnalisation)."""
    run_id = session.scalar(select(func.max(ClientMatch.run_id)))
    if run_id is None:
        return []
    clients = {c.id: c for c in clients_actifs(session)}
    trends = {t.id: t for t in session.scalars(select(Trend))}
    out = []
    for m in session.scalars(select(ClientMatch).where(ClientMatch.run_id == run_id, ClientMatch.level.is_not(None))
                             .order_by(ClientMatch.opportunity_score.desc())):
        c, t = clients.get(m.client_id), trends.get(m.trend_id)
        if c is None or t is None or m.opportunity_score is None:
            continue
        te = session.get(TimingEstimate, m.timing_estimate_id) if m.timing_estimate_id else None
        moment = (("fenêtre observée de " + _fmt(te.analog_delay_low) + " à " + _fmt(te.analog_delay_high) + " mois")
                  if te and te.analog_delay_low is not None else config.INSUFFICIENT_ANALOGS_MESSAGE)
        out.append({"client_id": c.id, "client_label": c.label, "client_data_source": c.client_data_source.value,
                    "owner_key_id": c.owner_key_id, "trend_label": t.label, "sector": t.sector.value,
                    "market": m.market, "level": m.level, "moment": moment})
    return out[:200]


def _inspiration(session, sector, week):
    """Idee inspirante d'un autre secteur (ou idee croisee), mention exploratoire obligatoire."""
    rows = list(session.scalars(select(CreativeIdea).where(CreativeIdea.iso_week == week).order_by(
        CreativeIdea.id.desc())))
    for want in (lambda r: r.sector not in (sector, "cross") and sector != "general", lambda r: r.sector == "cross"):
        pick = sorted((r for r in rows if want(r)), key=lambda r: (r.rank, -r.id))
        if pick:
            r = pick[0]
            return {"idea_id": r.id, "sector": r.sector, "sector_label": config.SECTOR_LABELS.get(r.sector, r.sector),
                    "text": r.text, "mention": config.IDEA_MENTION, "individual": r.individual}
    return None


def _discoveries(session, since):
    """RG62 : termes promus depuis la derniere edition (statut suivi ou publie, RG44). Aucun chiffre (RG18)."""
    rows = session.execute(select(Trend, TrendCandidate).join(
        TrendCandidate, Trend.id == literal(config.CANDIDATE_TREND_PREFIX) + cast(TrendCandidate.id, String))
        .where(Trend.origine == "decouverte", Trend.detectee_le >= since.date(),
               TrendCandidate.grouping == "decouverte", TrendCandidate.status.in_(["suivi", "publie"]))
        .order_by(Trend.id)).all()
    return [{"trend_id": t.id, "label": t.label, "sector": t.sector.value, "nature": t.nature,
             "sources": sorted({config.DISCOVERY_SOURCE_LABELS.get(s, s) for s in c.sources or []})} for t, c in rows]


def compose_content(session, sector, week, cards, previous=None):
    """Contenu d'une edition (sans destinataire). Les sections vides sont omises a l'affichage."""
    prev_items = set((previous.content or {}).get("trend_ids") or []) if previous else set()
    since = _aware(previous.created_at) if previous else utcnow() - timedelta(days=7)
    changes = [c for c in _status_changes(session, since) if sector == "general" or c["sector"] == sector]
    if sector == "general":
        changes = [c for c in changes if c["to"] in MAJOR_CHANGES]
    pool = [c for c in cards if sector == "general" or c["sector"] == sector]
    content = {
        "sector": sector, "sector_label": config.SECTOR_LABELS[sector], "iso_week": week,
        "cards": pool, "trend_ids": sorted({c["trend_id"] for c in pool}),
        "new_entries": sorted({c["trend_id"] for c in pool} - prev_items) if previous else [],
        "changes": changes, "inspiration": _inspiration(session, sector, week),
        "clients": [o for o in _client_opportunities(session) if sector == "general" or o["sector"] == sector],
        "dashboard_url": config.DASHBOARD_URL or None,
        "discoveries": [d for d in _discoveries(session, since) if sector == "general" or d["sector"] == sector],
    }
    return content


def compose_all(session, run, today):
    """
    RG47 : quatre editions par semaine ISO (food_beverage, fragrance, beauty, general).
    Une recomposition cree une nouvelle version. Sans aucune fiche tendance, l'edition
    est marquee vide et ne sera jamais envoyee.
    """
    week = edition_week(today)
    cards = trend_cards(session)
    out = {}
    for sector in config.NEWSLETTER_SECTORS:
        previous = session.scalar(select(NewsletterIssue).where(
            NewsletterIssue.sector == sector, NewsletterIssue.iso_week < week, NewsletterIssue.status == "composee")
            .order_by(NewsletterIssue.iso_week.desc(), NewsletterIssue.version.desc()))
        content = compose_content(session, sector, week, cards, previous)
        version = (session.scalar(select(func.max(NewsletterIssue.version)).where(
            NewsletterIssue.sector == sector, NewsletterIssue.iso_week == week)) or 0) + 1
        status = "composee" if content["cards"] else "vide"
        preview = personalize(content, None)
        html_value = render_email(preview, "Bonjour", None)[1] if status == "composee" else None
        session.add(NewsletterIssue(sector=sector, iso_week=week, version=version, run_id=run.id if run else None,
                                    scoring_version=config.ETS_VERSION, content=json.loads(json.dumps(content, default=str)),
                                    html=html_value, status=status))
        if status == "vide":
            logger.info("newsletter | edition %s %s vide : aucune section de tendance, rien ne sera envoye", sector, week)
        out[sector] = {"version": version, "status": status, "cards": len(content["cards"])}
    session.commit()
    return out


def _market_codes(sub):
    if sub is None:
        return list(config.MARKETS)
    codes = []
    for group in sub.markets or []:
        codes += config.MARKET_GROUPS.get(group, [])
    return sorted(set(codes)) or list(config.MARKETS)


def _visible_client(o, sub):
    """RG47.5 et RG49 : clients importes par l'abonne, clients simules seulement si NEWSLETTER_DEMO_CLIENTS."""
    if o["client_data_source"] == "simule":
        if not config.NEWSLETTER_DEMO_CLIENTS:
            return False
    elif sub is None or o.get("owner_key_id") is None or o["owner_key_id"] != sub.owner_key_id:
        return False
    if sub is not None and sub.client_scope == "selected" and o["client_id"] not in (sub.client_ids or []):
        return False
    return True


def personalize(content, sub):
    """
    Personnalisation par abonne : marches, blocs choisis, clients. Retourne les
    sections a afficher, vides omises. general : tendance de la semaine de chaque
    secteur plus les changements de statut majeurs.
    """
    markets = _market_codes(sub)
    blocks = set(sub.blocks if sub and sub.blocks else config.NEWSLETTER_BLOCKS)
    sector = content["sector"]
    scope = set(markets) | {config.GLOBAL_MARKET}
    sections = {"sector": sector, "sector_label": content["sector_label"], "iso_week": content["iso_week"]}
    if "tendances" in blocks:
        if sector == "general":
            tops = []
            for s in ("food_beverage", "fragrance", "beauty"):
                chosen = select_cards(content["cards"], s, markets)
                if chosen:
                    tops.append(chosen[0])
            sections["top_by_sector"] = tops
        else:
            chosen = select_cards(content["cards"], sector, markets)
            if chosen:
                sections["trend_of_week"] = chosen[0]
                sections["emerging"] = chosen[1:1 + config.NEWSLETTER_MAX_EMERGING]
        changes = [c for c in content.get("changes") or [] if c["market"] in scope]
        new = [c for c in select_cards(content["cards"], sector, markets) if c["trend_id"] in set(content.get("new_entries") or [])]
        if changes or new:
            sections["changes"] = {"status": changes[:8], "new_entries": [{"label": c["label"], "status_label": c["status_label"]}
                                                                         for c in new[:5]]}
    if "tendances" in blocks and content.get("discoveries"):
        sections["discoveries"] = content["discoveries"][:config.DISCOVERY_MAX_NEW_PER_RUN]
    if "inspiration" in blocks and content.get("inspiration"):
        sections["inspiration"] = content["inspiration"]
    if "opportunites_clients" in blocks:
        clients = [o for o in content.get("clients") or [] if o["market"] in scope and _visible_client(o, sub)]
        if clients:
            sections["clients"] = clients[:config.NEWSLETTER_MAX_CLIENTS]
    shown = [c for c in ([sections.get("trend_of_week")] + sections.get("emerging", []) + sections.get("top_by_sector", []))
             if c]
    sections["n_trends"] = len(shown)
    if shown:
        srcs = sorted({e["source"] for c in shown for e in c["evidence"]})
        levels = sorted({c["confidence"] for c in shown})
        sections["sources"] = {"sources": srcs, "confidence_levels": levels}
    if content.get("dashboard_url"):
        sections["dashboard_url"] = content["dashboard_url"]
    sections["empty"] = not shown
    return sections


def subject_for(sections, first_name):
    """Objets RG47.6."""
    if sections["sector"] == "general":
        return first_name + ", la veille TrendPulse de la semaine"
    return (first_name + ", " + str(sections["n_trends"]) + " tendances émergentes en " + sections["sector_label"]
            + " cette semaine")


# ===========================================================================
# Section : rendu email (HTML 600 px, CSS en ligne, sans JavaScript, sans image
# externe, sans pixel de suivi, alternative texte, contrastes accessibles)
# ===========================================================================

_TXT = "color:#1f2933;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;"
_MUTED = "color:#3e4c59;font-family:Arial,Helvetica,sans-serif;font-size:13px;line-height:1.5;"
_H2 = "color:#102a43;font-family:Arial,Helvetica,sans-serif;font-size:18px;margin:24px 0 8px 0;"


def _e(value):
    return html.escape(str(value if value is not None else ""))


def _card_html(c, big=False):
    title = ("Nouveau sujet : " if c.get("new_subject") else "") + c["label"]
    ev = "".join("<li>" + _e(e["source"]) + ", fenêtre close le " + _e(e["date"]) + "</li>" for e in c["evidence"])
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #9fb3c8;'
        'border-radius:6px;margin:0 0 12px 0;"><tr><td style="padding:12px 14px;">'
        '<p style="' + _H2.replace("18px", "20px" if big else "16px").replace("24px 0 8px 0", "0 0 6px 0") + '">'
        + _e(title) + '</p>'
        '<p style="' + _TXT + 'margin:0;"><strong>Statut :</strong> ' + _e(c["status_label"])
        + ' &nbsp;|&nbsp; <strong>Intensité :</strong> ' + _e(_fmt(c["intensity"])) + ' sur 100</p>'
        '<p style="' + _TXT + 'margin:0;"><strong>Familles de sources confirmantes :</strong> '
        + _e(", ".join(c["families"]) or "aucune") + '</p>'
        '<p style="' + _TXT + 'margin:0;"><strong>Durability :</strong> ' + _e(c["durability_class"] or "non disponible")
        + ', confiance ' + _e(c["confidence"]) + '</p>'
        '<p style="' + _TXT + 'margin:0;">' + _e(c["projection"]) + '</p>'
        '<p style="' + _MUTED + 'margin:6px 0 0 0;"><strong>Preuves :</strong></p><ul style="' + _MUTED + 'margin:0;">'
        + (ev or "<li>aucune preuve chiffrée disponible</li>") + '</ul>'
        '<p style="' + _MUTED + 'margin:6px 0 0 0;"><strong>Signal contraire :</strong> '
        + _e(", ".join(c["counter_signal"])) + '</p>'
        '</td></tr></table>')


def _card_text(c):
    lines = [("Nouveau sujet : " if c.get("new_subject") else "") + c["label"],
             "Statut : " + c["status_label"] + " | Intensité : " + _fmt(c["intensity"]) + " sur 100",
             "Familles de sources confirmantes : " + (", ".join(c["families"]) or "aucune"),
             "Durability : " + str(c["durability_class"] or "non disponible") + ", confiance " + c["confidence"],
             c["projection"]]
    lines += ["Preuve : " + e["source"] + ", fenêtre close le " + str(e["date"]) for e in c["evidence"]]
    lines.append("Signal contraire : " + ", ".join(c["counter_signal"]))
    return "\n".join(lines)


def render_email(sections, first_name, unsubscribe_url):
    """Retourne (objet, html, texte). Une section vide n'est jamais affichee (aucun remplissage)."""
    subject = subject_for(sections, first_name)
    body, text = [], [subject, ""]

    def h2(title):
        body.append('<h2 style="' + _H2 + '">' + _e(title) + "</h2>")
        text.extend(["", title.upper()])

    if sections.get("trend_of_week"):
        h2("Tendance de la semaine")
        body.append(_card_html(sections["trend_of_week"], big=True))
        text.append(_card_text(sections["trend_of_week"]))
    if sections.get("top_by_sector"):
        h2("Tendance de la semaine par secteur")
        for c in sections["top_by_sector"]:
            body.append('<p style="' + _MUTED + 'margin:0;">' + _e(config.SECTOR_LABELS[c["sector"]]) + "</p>")
            body.append(_card_html(c))
            text.append(config.SECTOR_LABELS[c["sector"]] + "\n" + _card_text(c))
    if sections.get("emerging"):
        h2("Tendances émergentes du secteur")
        for c in sections["emerging"]:
            body.append(_card_html(c))
            text.append(_card_text(c) + "\n")
    if sections.get("changes"):
        h2("Changements depuis la dernière édition")
        items = ["Nouvelle entrée : " + n["label"] + " (" + n["status_label"] + ")" for n in sections["changes"]["new_entries"]]
        items += [c["label"] + " (" + c["market"] + ") : " + (config.STATUS_LABELS.get(c["from"], c["from"]) if c["from"]
                                                              else "nouveau suivi") + " vers " + c["to_label"]
                  for c in sections["changes"]["status"]]
        body.append('<ul style="' + _TXT + '">' + "".join("<li>" + _e(i) + "</li>" for i in items) + "</ul>")
        text.extend("- " + i for i in items)
    if sections.get("discoveries"):
        h2("Nouvelles tendances et buzz détectés")
        kinds = {"buzz": "buzz", "tendance": "tendance"}
        items = [d["label"] + " (" + kinds.get(d["nature"], "nature à confirmer") + "), repéré par : " + ", ".join(d["sources"])
                 for d in sections["discoveries"]]
        body.append('<ul style="' + _TXT + '">' + "".join("<li>" + _e(i) + "</li>" for i in items) + "</ul>")
        text.extend("- " + i for i in items)
    if sections.get("inspiration"):
        idea = sections["inspiration"]
        h2("Une idée inspirante d'un autre secteur")
        body.append('<p style="' + _TXT + '">' + _e(idea["text"]) + " (" + _e(idea["sector_label"]) + ")</p>"
                    '<p style="' + _MUTED + 'font-style:italic;">' + _e(idea["mention"]) + "</p>")
        text.extend([idea["text"] + " (" + idea["sector_label"] + ")", idea["mention"]])
    if sections.get("clients"):
        clients = sections["clients"]
        title = "Clients potentiels et moment"
        if any(o["client_data_source"] == "simule" for o in clients):
            title += " : clients de démonstration (simulés)"
        body.append('<p style="' + _MUTED + 'margin:24px 0 4px 0;"><strong>' + _e(title) + "</strong></p>")
        text.extend(["", title])
        for o in clients:
            line = (o["client_label"] + " : " + o["trend_label"] + " en " + o["market"] + ", niveau " + o["level"]
                    + ", " + o["moment"])
            body.append('<p style="' + _MUTED + 'margin:0;">' + _e(line) + "</p>")
            text.append("- " + line)
    if sections.get("sources"):
        src = sections["sources"]
        line = ("Sources : " + ", ".join(src["sources"]) + ". Niveau de confiance : " + ", ".join(src["confidence_levels"])
                + ". Chiffres calculés par TrendPulse, aucun chiffre rédigé par un modèle de langage.")
        body.append('<p style="' + _MUTED + 'margin:24px 0 0 0;">' + _e(line) + "</p>")
        text.extend(["", line])
    if sections.get("dashboard_url"):
        body.append('<p style="' + _TXT + '"><a href="' + _e(sections["dashboard_url"]) + '" style="color:#0b4f9c;">'
                    "Ouvrir le tableau de bord</a></p>")
        text.append("Tableau de bord : " + sections["dashboard_url"])
    if unsubscribe_url:
        body.append('<p style="' + _MUTED + 'margin:24px 0 0 0;">Vous recevez cet email car vous êtes abonné à la veille '
                    'TrendPulse. <a href="' + _e(unsubscribe_url) + '" style="color:#0b4f9c;">Se désinscrire en un clic</a>'
                    "</p>")
        text.extend(["", "Se désinscrire en un clic : " + unsubscribe_url])
    page = ('<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>' + _e(subject) + "</title></head>"
            '<body style="margin:0;padding:0;background-color:#f0f4f8;">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f0f4f8;">'
            '<tr><td align="center" style="padding:16px 8px;">'
            '<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:600px;max-width:100%;'
            'background-color:#ffffff;"><tr><td style="padding:20px 24px;">'
            '<p style="' + _H2.replace("24px 0 8px 0", "0 0 4px 0") + '">TrendPulse, veille ' + _e(sections["sector_label"])
            + "</p>"
            '<p style="' + _MUTED + 'margin:0 0 8px 0;">Semaine ' + _e(sections["iso_week"]) + "</p>"
            + "".join(body) + "</td></tr></table></td></tr></table></body></html>")
    return subject, page, "\n".join(text) + "\n"


# ===========================================================================
# Section : abonnements et consentement (RG48)
# Double opt-in, jetons a usage unique stockes en hash. L'agent LLM n'a aucun
# acces a subscriptions (aucune vue agent_v_*).
# ===========================================================================


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _secret():
    return (config.SUBSCRIPTION_TOKEN_SECRET or config.API_KEY or "trendpulse-dev").encode("utf-8")


def unsubscribe_token(sub):
    """Jeton stable entre deux emails, propre a ce consentement : HMAC(secret, id et date de consentement)."""
    msg = str(sub.id) + ":" + (_aware(sub.consent_at).isoformat() if sub.consent_at else "")
    return "u" + str(sub.id) + "." + hmac.new(_secret(), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:40]


def unsubscribe_url(sub):
    return config.PUBLIC_API_URL.rstrip("/") + "/api/subscriptions/unsubscribe/" + unsubscribe_token(sub)


def create_subscription(session, data, owner_key_id):
    """
    RG48 : enregistre l'abonnement avec le consentement versionne et envoie
    l'email de confirmation (ecrit dans outbox en dry run). Retourne (abonnement, statut).
    Une adresse deja confirmee et active n'est pas modifiee ici (PUT /api/subscriptions/me).
    """
    email = data.email.strip().lower()
    sub = session.scalar(select(Subscription).where(Subscription.email == email))
    if sub is not None and sub.confirmed_at and not sub.unsubscribed_at:
        return sub, "deja_actif"
    if sub is None:
        sub = Subscription(email=email)
        session.add(sub)
    prefs = data.model_dump(exclude={"email", "consent"})
    for k, v in prefs.items():
        setattr(sub, k, v)
    token = secrets.token_urlsafe(32)
    sub.owner_key_id = owner_key_id
    sub.consent_at, sub.consent_text_version = utcnow(), config.CONSENT_TEXT_VERSION
    sub.confirmed_at = sub.unsubscribed_at = None
    sub.confirm_token_hash, sub.unsub_token_hash = _hash(token), None
    session.commit()
    link = config.PUBLIC_API_URL.rstrip("/") + "/api/subscriptions/confirm/" + token
    text_value = ("Bonjour " + sub.first_name + ",\n\nConfirmez votre abonnement à la veille TrendPulse : " + link
                  + "\n\n" + config.CONSENT_TEXT + "\n")
    html_value = ('<!doctype html><html lang="fr"><head><meta charset="utf-8"><title>Confirmation</title></head><body>'
                  '<p style="' + _TXT + '">Bonjour ' + _e(sub.first_name) + ',</p><p style="' + _TXT + '">'
                  '<a href="' + _e(link) + '" style="color:#0b4f9c;">Confirmer mon abonnement à la veille TrendPulse</a></p>'
                  '<p style="' + _MUTED + '">' + _e(config.CONSENT_TEXT) + "</p></body></html>")
    _deliver(sub, "Confirmez votre abonnement TrendPulse", html_value, text_value, "confirmation_sub" + str(sub.id),
             dry_run=config.NEWSLETTER_DRY_RUN, unsub=None)
    return sub, "confirmation_envoyee"


def confirm_subscription(session, token):
    """Double opt-in : le jeton de confirmation est a usage unique."""
    sub = session.scalar(select(Subscription).where(Subscription.confirm_token_hash == _hash(token)))
    if sub is None:
        return None
    sub.confirmed_at, sub.confirm_token_hash = utcnow(), None
    sub.unsub_token_hash = _hash(unsubscribe_token(sub))
    session.commit()
    logger.info("newsletter | abonnement %s confirme", sub.id)
    return sub


def unsubscribe(session, token):
    """Desinscription en un clic, sans cle d'API. Jeton a usage unique : son hash est efface."""
    sub = session.scalar(select(Subscription).where(Subscription.unsub_token_hash == _hash(token)))
    if sub is None:
        return None
    sub.unsubscribed_at, sub.unsub_token_hash = utcnow(), None
    session.commit()
    logger.info("newsletter | abonnement %s desinscrit", sub.id)
    return sub


def update_subscription(sub, prefs):
    for k, v in prefs.model_dump().items():
        setattr(sub, k, v)


def purge_unsubscribed(session, now=None):
    """RG48 : ligne supprimee SUBSCRIPTION_RETENTION_DAYS_AFTER_UNSUB jours apres la desinscription."""
    now = now or utcnow()
    cutoff = now - timedelta(days=config.SUBSCRIPTION_RETENTION_DAYS_AFTER_UNSUB)
    n = session.execute(delete(Subscription).where(Subscription.unsubscribed_at.is_not(None),
                                                   Subscription.unsubscribed_at < cutoff)).rowcount
    session.commit()
    return n


# ===========================================================================
# Section : envoi (smtplib) ou dry run dans data/outbox
# ===========================================================================


def _deliver(sub, subject, html_value, text_value, name, dry_run, unsub):
    """Envoie ou ecrit dans outbox. Retourne (statut, erreur). Aucune adresse dans les logs ni dans outbox."""
    if dry_run:
        out = Path(config.OUTBOX_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / (name + ".html")).write_text(html_value, encoding="utf-8")
        (out / (name + ".txt")).write_text(subject + "\n\n" + text_value, encoding="utf-8")
        return "dry_run", None
    if not config.SMTP_HOST or not config.SMTP_FROM:
        return "failed", "SMTP_HOST ou SMTP_FROM absent"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, config.SMTP_FROM, sub.email
    if unsub:
        msg["List-Unsubscribe"] = "<" + unsub + ">"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(text_value)
    msg.add_alternative(html_value, subtype="html")
    try:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as smtp:
            smtp.starttls()
            if config.SMTP_USER:
                smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
            smtp.send_message(msg)
        return "sent", None
    except Exception as exc:
        return "failed", type(exc).__name__ + " " + str(exc)[:200]


def latest_issues(session, week):
    out = {}
    for issue in session.scalars(select(NewsletterIssue).where(NewsletterIssue.iso_week == week)
                                 .order_by(NewsletterIssue.version)):
        out[issue.sector] = issue
    return out


def active_subscriptions(session):
    """Seuls les abonnements confirmes et non desinscrits recoivent une edition."""
    return list(session.scalars(select(Subscription).where(Subscription.confirmed_at.is_not(None),
                                                           Subscription.unsubscribed_at.is_(None))
                                .order_by(Subscription.id)))


def build_email(issue, sub):
    sections = personalize(issue.content or {}, sub)
    unsub = unsubscribe_url(sub) if sub is not None and sub.id is not None else None
    subject, html_value, text_value = render_email(sections, sub.first_name if sub else "Bonjour", unsub)
    return sections, subject, html_value, text_value, unsub


def send_week(session, dry_run=True, today=None):
    """
    RG47 : envoie la derniere version de chaque edition de la semaine aux abonnes
    confirmes. Une edition vide n'est jamais envoyee. Jamais deux envois de la meme
    edition au meme abonnement.
    """
    today = today or utcnow().date()
    week = edition_week(today)
    issues = latest_issues(session, week)
    stats = defaultdict(int)
    for sub in active_subscriptions(session):
        for sector in sub.sectors or []:
            issue = issues.get(sector)
            if issue is None:
                stats["sans_edition"] += 1
                continue
            if issue.status != "composee":
                logger.info("newsletter | edition %s %s vide, aucun envoi", sector, week)
                stats["edition_vide"] += 1
                continue
            done = session.scalar(select(func.count(NewsletterDelivery.id)).where(
                NewsletterDelivery.subscription_id == sub.id, NewsletterDelivery.issue_id == issue.id,
                NewsletterDelivery.status.in_(["sent", "dry_run"])))
            if done:
                stats["deja_envoye"] += 1
                continue
            sections, subject, html_value, text_value, unsub = build_email(issue, sub)
            if sections["empty"]:
                logger.info("newsletter | abonnement %s, edition %s %s : aucune tendance sur ses marches, rien envoye",
                            sub.id, sector, week)
                stats["vide_pour_abonne"] += 1
                continue
            status, error = _deliver(sub, subject, html_value, text_value,
                                     week + "_" + sector + "_v" + str(issue.version) + "_sub" + str(sub.id),
                                     dry_run, unsub)
            session.add(NewsletterDelivery(subscription_id=sub.id, issue_id=issue.id, status=status, error=error))
            logger.info("newsletter | abonnement %s, edition %s %s : %s", sub.id, sector, week, status)
            stats[status] += 1
    session.commit()
    return {"week": week, **dict(stats)}


# ===========================================================================
# Section : import du fichier client de l'utilisateur (RG49)
# UTF-8, 5 Mo et 5000 lignes au plus, colonnes documentees dans
# data/import/format_attendu.csv.exemple, rejet ligne par ligne avec la raison,
# valeurs commencant par = + - ou @ refusees (formules). Le fichier brut n'est
# jamais conserve : seules les lignes valides sont gardees.
# ===========================================================================

FORMULA_PREFIXES = ("=", "+", "-", "@")
CLIENT_LIST_FIELDS = ("brand_values", "target_segments", "product_categories", "active_markets")


class ImportRefused(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def parse_upload(raw, content_type):
    """Octets du corps vers une liste de lignes. Taille, encodage et nombre de lignes controles."""
    if len(raw) > config.IMPORT_MAX_BYTES:
        raise ImportRefused(413, "fichier trop gros : " + str(config.IMPORT_MAX_BYTES // (1024 * 1024)) + " Mo au plus")
    try:
        body = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportRefused(422, "fichier non UTF-8")
    is_csv = "csv" in (content_type or "")
    try:
        rows = list(csv.DictReader(io.StringIO(body))) if is_csv else json.loads(body or "[]")
    except (ValueError, csv.Error):
        raise ImportRefused(422, "Corps illisible : JSON (liste) ou CSV attendu")
    if not isinstance(rows, list):
        raise ImportRefused(422, "Une liste de lignes est attendue")
    if len(rows) > config.IMPORT_MAX_ROWS:
        raise ImportRefused(413, "trop de lignes : " + str(config.IMPORT_MAX_ROWS) + " au plus")
    return rows, is_csv


def has_formula(value):
    if isinstance(value, (list, tuple)):
        return any(has_formula(v) for v in value)
    return isinstance(value, str) and value.strip().startswith(FORMULA_PREFIXES)


def import_clients(session, rows, is_csv, owner_key_id):
    accepted, rejected = 0, []
    for i, row in enumerate(rows, start=2 if is_csv else 0):
        try:
            if is_csv:
                row = {k: v for k, v in row.items() if v not in (None, "")}
                for key in CLIENT_LIST_FIELDS:
                    if key in row:
                        row[key] = [x.strip() for x in row[key].split("|") if x.strip()]
            bad = [k for k, v in (row or {}).items() if k != "innovation_cycle_months" and has_formula(v)]
            if bad:
                rejected.append({"line": i, "reason": "valeur commencant par = + - ou @ refusee : " + ", ".join(bad)})
                continue
            data = ClientIn.model_validate({**row, "client_data_source": "reel"})
        except (ValidationError, AttributeError, TypeError) as exc:
            rejected.append({"line": i, "reason": str(exc)[:200]})
            continue
        existing = session.get(Client, data.id)
        if existing is not None and existing.client_data_source.value != "reel":
            # Jamais de melange : un identifiant de demo ne devient pas un client reel
            rejected.append({"line": i, "reason": "identifiant deja utilise par un client simule"})
            continue
        if existing is not None and existing.owner_key_id not in (None, owner_key_id) and owner_key_id is not None:
            rejected.append({"line": i, "reason": "identifiant deja importe par une autre cle"})
            continue
        values = data.model_dump(mode="json")
        if existing is None:
            session.add(Client(**values, owner_key_id=owner_key_id))
        else:
            for k, v in values.items():
                setattr(existing, k, v)
            existing.owner_key_id = owner_key_id if existing.owner_key_id is None else existing.owner_key_id
        accepted += 1
    session.add(ImportBatch(owner_key_id=owner_key_id, kind="clients", valid_rows=accepted, rejected_rows=len(rejected)))
    session.commit()
    return ImportOut(kind="clients", accepted=accepted, rejected=rejected)


def import_sales(session, rows, client_id, owner_key_id):
    import re

    trend_ids = set(session.scalars(select(Trend.id)))
    accepted, rejected = [], []
    for i, row in enumerate(rows, start=2):
        try:
            row = {k: (str(v).strip() if v is not None else "") for k, v in row.items()}
            bad = [k for k, v in row.items() if k != "value" and has_formula(v)]
            if bad:
                rejected.append({"line": i, "reason": "valeur commencant par = + - ou @ refusee : " + ", ".join(bad)})
                continue
            data = CsvImportRow.model_validate(row)
        except (ValidationError, AttributeError) as exc:
            rejected.append({"line": i, "reason": str(exc)[:200]})
            continue
        if data.concept_id not in trend_ids:
            rejected.append({"line": i, "reason": "concept_id inconnu"})
            continue
        accepted.append(data)
    name = None
    if accepted:
        folder = Path(config.CSV_IMPORT_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        name = "client_" + re.sub(r"[^A-Za-z0-9_-]", "_", client_id) + "_" + utcnow().strftime("%Y%m%dT%H%M%S") + ".csv"
        with open(folder / name, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["concept_id", "market", "week", "metric", "value", "source_name"])
            for d in accepted:
                writer.writerow([d.concept_id, d.market, d.week.isoformat(), d.metric, d.value, d.source_name])
    session.add(ImportBatch(owner_key_id=owner_key_id, kind="sales", valid_rows=len(accepted),
                            rejected_rows=len(rejected)))
    session.commit()
    return ImportOut(kind="sales", accepted=len(accepted), rejected=rejected, file=name)
