"""
Decouverte de ce qui monte maintenant (RG57), normalisation, regroupement et secteur (RG58),
score de buzz (RG59). Aucune ecriture en base ici (voir pipeline.step_trending) et aucun appel
au LLM generatif : seuls des embeddings servent a comparer des termes (RG18).

Chaque source retourne {"source", "state": "ok" | "indisponible", "reason", "items"}.
Chaque item : term, source, market, rank, value, ratio (valeur du jour contre moyenne recente),
date, ref (titre ou identifiant), sector_hint, context. Une source en panne ou sans cle est
"indisponible", jamais zero, et n'arrete pas le run (RG16, RG53).
"""

import hashlib
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote

import requests

import analytics
import collect
import config

logger = logging.getLogger("trendpulse.trending")


def _item(term, source, market, today, rank=None, value=None, ratio=None, ref="", sector_hint=None, context="",
          brands=None):
    # RG67 brands : nombre de marques differentes, None pour les sources sans marque
    return {"term": term, "source": source, "market": market, "rank": rank, "value": value, "ratio": ratio,
            "date": today.isoformat(), "ref": str(ref)[:200], "sector_hint": sector_hint, "context": context[:200],
            "brands": brands}


def _result(source, items=(), reason=None):
    state = "indisponible" if reason and not items else "ok"
    return {"source": source, "state": state, "reason": reason, "items": list(items)}


# --- RG57 cache journalier : une seule collecte par source et par jour ----------------------------------

def _cache_path(source, today):
    suffix = ""
    if source.startswith("facts_"):
        # RG66, RG67 : un changement de liste ou de seuil de marques provoque une nouvelle collecte le jour meme
        rules = Path(config.DISCOVERY_EXCLUDED_INGREDIENTS_PATH)
        text_value = (rules.read_text(encoding="utf-8") if rules.exists() else "") + str(config.DISCOVERY_FACTS_MIN_BRANDS)
        suffix = "_" + hashlib.sha256(text_value.encode()).hexdigest()[:8]
    return Path(config.DISCOVERY_CACHE_DIR) / (source + "_" + today.isoformat() + suffix + ".json")


def _cached(source, today, build):
    path = _cache_path(source, today)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    out = build(today)
    # Un resultat partiel ou indisponible n'est pas mis en cache : le run suivant reessaie
    if out["state"] == "ok" and not out["reason"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


# --- RG57 a) tendances du jour de Google, flux RSS propose par la page Trending now ----------------------

def google_daily(today):
    """
    Export "RSS feed" de la page Trending now (aide Google 3076011). L'adresse et le format ne sont
    pas specifies par Google : ils ont ete releves sur le flux reel, et peuvent changer.
    """
    ns = {"ht": config.DISCOVERY_GOOGLE_RSS_NAMESPACE}
    items, errors = [], []
    for market in config.MARKETS:
        try:
            body, _n = collect.http_get_text(config.DISCOVERY_GOOGLE_RSS_URL, params={"geo": market})
            for rank, node in enumerate(ET.fromstring(body.encode("utf-8")).iter("item"), start=1):
                traffic = re.sub(r"\D", "", node.findtext("ht:approx_traffic", default="", namespaces=ns))
                title = (node.findtext("title") or "").strip()
                if title:
                    items.append(_item(title, "google_daily", market, today, rank=rank,
                                       value=int(traffic) if traffic else None, ref=title))
        except Exception as exc:
            errors.append(market + " " + type(exc).__name__ + " " + str(exc)[:100])
        collect._sleep(config.DISCOVERY_PAUSE_SECONDS)
    return _result("google_daily", items, " | ".join(errors) or None)


# --- RG57 a) requetes associees en hausse, graines precises (pytrends, non officiel) ---------------------

def google_rising(today):
    """429 : delai croissant, puis source arretee pour le run. Les resultats deja lus sont gardes."""
    items, reason = [], None
    backend = collect.google_trends_backend()
    for sector, seeds in config.DISCOVERY_SEEDS.items():
        cat = config.GOOGLE_TRENDS["category_by_sector"].get(sector, 0)
        for seed in seeds[:config.DISCOVERY_SEEDS_PER_SECTOR]:
            if reason:
                break
            for attempt in range(config.DISCOVERY_GOOGLE_RETRIES + 1):
                try:
                    rows = backend.rising_queries(seed, "", cat)
                    break
                except Exception as exc:
                    if attempt == config.DISCOVERY_GOOGLE_RETRIES:
                        rows, reason = [], "arretee apres " + str(attempt + 1) + " essais : " + type(exc).__name__ + " " + str(exc)[:100]
                    else:
                        collect._sleep(config.DISCOVERY_GOOGLE_BACKOFF_SECONDS * (2 ** attempt))
            for rank, (query, growth) in enumerate(rows, start=1):
                items.append(_item(query, "google_rising", config.GLOBAL_MARKET, today, rank=rank, value=growth,
                                   ratio=1 + growth / 100.0, ref="requete associee a " + seed, sector_hint=sector))
            # RG65 : requetes plus espacees que la collecte des series
            # collect._sleep(config.GOOGLE_TRENDS["pause_seconds"])
            if not reason:                    # plus aucune requete a venir apres un arret
                collect._sleep(config.DISCOVERY_GOOGLE_PAUSE_SECONDS)
    return _result("google_rising", items, reason)


# --- RG57 b) Wikipedia, pages les plus vues contre la moyenne des 30 jours precedents --------------------

def _wiki_top(project, day):
    url = config.DISCOVERY_WIKI_TOP_URL + "/" + project + "/all-access/" + day.strftime("%Y/%m/%d")
    data, _n = collect.http_get_json(url)
    return (data.get("items") or [{}])[0].get("articles") or []


def _wiki_ratio(project, article, day):
    """Vues du jour contre la moyenne des jours precedents. None si l'historique est insuffisant."""
    start = day - timedelta(days=config.DISCOVERY_WIKI_BASE_DAYS)
    url = (config.WIKI_PAGEVIEWS["url"] + "/" + project + "/all-access/user/" + quote(article, safe="") + "/daily/"
           + start.strftime("%Y%m%d") + "00/" + day.strftime("%Y%m%d") + "00")
    data, _n = collect.http_get_json(url)
    views = {i["timestamp"][:8]: i["views"] for i in data.get("items", [])}
    today_views = views.pop(day.strftime("%Y%m%d"), None)
    if today_views is None or len(views) < config.DISCOVERY_WIKI_MIN_BASE_DAYS:
        return None
    mean = sum(views.values()) / len(views)
    return today_views / mean if mean else None


def _wiki_context(project, article):
    """Description courte de la page, pour classer le secteur sur autre chose que le seul titre."""
    try:
        data, _n = collect.http_get_json("https://" + project + ".org/api/rest_v1/page/summary/" + quote(article, safe=""))
        return str(data.get("description") or "")
    except Exception:
        return ""


def wikipedia(today):
    items, errors = [], []
    pause = config.WIKI_PAGEVIEWS["pause_seconds"] if config.PROJECT_URL else 6.5
    for project, market in config.DISCOVERY_WIKI_PROJECTS.items():
        try:
            day = today - timedelta(days=1)
            try:
                top = _wiki_top(project, day)
            except collect.SourceNotFound:
                # Le classement d'hier n'est pas encore publie
                day = today - timedelta(days=2)
                top = _wiki_top(project, day)
            pages = [a for a in top if ":" not in a["article"] and a["article"] not in config.DISCOVERY_WIKI_SKIP]
            # Preselection sur le titre avant de demander l'historique : les requetes sont limitees
            titles = [a["article"].replace("_", " ") for a in pages]
            keep = set(plausible_domain_titles(titles))
            checked = [a for a in pages if a["article"].replace("_", " ") in keep][:config.DISCOVERY_WIKI_MAX_CHECK]
            for a in checked:
                try:
                    ratio = _wiki_ratio(project, a["article"], day)
                    collect._sleep(pause)
                    if ratio is None or ratio < config.DISCOVERY_WIKI_MIN_RATIO:
                        continue
                    title = a["article"].replace("_", " ")
                    items.append(_item(title, "wikipedia_top", market, day, rank=a["rank"], value=a["views"], ratio=ratio,
                                       ref=project + "/" + a["article"], context=_wiki_context(project, a["article"])))
                    collect._sleep(pause)
                except Exception as exc:
                    errors.append(a["article"][:40] + " " + type(exc).__name__)
        except Exception as exc:
            errors.append(project + " " + type(exc).__name__ + " " + str(exc)[:100])
    return _result("wikipedia_top", items, " | ".join(errors[:5]) or None)


# --- RG57 d) produits : ingredients en hausse parmi les produits ajoutes recemment ------------------------

def _facts_sample(url, pages):
    """Produits tries par date d'ajout (parametre deja utilise par les collecteurs), tous termes confondus."""
    products = []
    for page in pages:
        # Ancien appel : cgi/search.pl sans filtre, quelques produits sur cent seulement avaient des ingredients
        # data, _n = collect.http_get_json(settings["search_url"], params={"action": "process", "json": 1, ...})
        data, _n = collect.http_get_json(url, params={
            "states_tags": config.DISCOVERY_FACTS_STATE, "sort_by": "created_t",
            "page_size": config.DISCOVERY_FACTS_PAGE_SIZE, "page": page, "fields": "code,created_t,ingredients_tags,brands_tags"})
        products += data.get("products", [])
        # Limite documentee : 10 recherches par minute et par adresse IP
        collect._sleep(config.DISCOVERY_FACTS_PAUSE_SECONDS)
    return [p for p in products if p.get("ingredients_tags")]


def ingredient_rises(recent, base, today, source, sector):
    """Part des produits recents contenant l'ingredient contre sa part dans des ajouts plus anciens."""
    if min(len(recent), len(base)) < config.DISCOVERY_FACTS_MIN_SAMPLE:
        return _result(source, reason="echantillon insuffisant : " + str(len(recent)) + " produits recents et "
                       + str(len(base)) + " anciens avec ingredients")

    def count(products):
        out = {}
        for p in products:
            for tag in {t for t in p["ingredients_tags"] if str(t).startswith("en:")}:
                out.setdefault(tag, []).append(p.get("code"))
        return out

    now, before = count(recent), count(base)
    # RG67 : premiere marque de chaque produit. Un produit sans marque ne compte pour aucune.
    brand_of = {p.get("code"): p["brands_tags"][0] for p in recent if p.get("brands_tags")}
    excluded = analytics.load_excluded_ingredients()
    rises = []
    for tag, codes in now.items():
        if len(codes) < config.DISCOVERY_FACTS_MIN_PRODUCTS:
            continue
        # Absent de la reference : compte comme un produit, pour ne pas diviser par zero
        ratio = (len(codes) / len(recent)) / (max(len(before.get(tag, [])), 1) / len(base))
        brands = len({brand_of[c] for c in codes if c in brand_of})
        # RG66 ingredient de base ecarte, RG67 hausse portee par trop peu de marques
        if analytics.is_excluded_ingredient(analytics.normalize_term(tag), excluded):
            continue
        if ratio >= config.DISCOVERY_FACTS_MIN_RATIO and brands >= config.DISCOVERY_FACTS_MIN_BRANDS:
            rises.append((ratio, tag, codes, brands))
    rises.sort(key=lambda r: (-r[0], r[1]))
    return _result(source, [_item(analytics.display_term(tag).replace("-", " "), source, config.GLOBAL_MARKET, today,
                                  rank=i, value=len(codes), ratio=ratio, ref="produit " + str(codes[0]), sector_hint=sector,
                                  brands=brands)
                            for i, (ratio, tag, codes, brands) in enumerate(rises[:config.DISCOVERY_MAX_ITEMS], start=1)])


def _facts(source, sector, today):
    url = config.DISCOVERY_FACTS_SEARCH_URLS[source]
    recent = _facts_sample(url, range(1, config.DISCOVERY_FACTS_PAGES + 1))
    first = config.DISCOVERY_FACTS_BASE_PAGE
    base = _facts_sample(url, range(first, first + config.DISCOVERY_FACTS_PAGES))
    return ingredient_rises(recent, base, today, source, sector)


def open_food_facts(today):
    return _facts("facts_food", "food_beverage", today)


def open_beauty_facts(today):
    return _facts("facts_beauty", "beauty", today)


# --- RG57 f) Pinterest, seulement avec un jeton ----------------------------------------------------------

def pinterest(today):
    if not config.PINTEREST["access_token"]:
        return _result("pinterest", reason="PINTEREST_ACCESS_TOKEN absent")
    client, items, errors = collect.PinterestTrendsCollector(), [], []
    for market in config.MARKETS:
        try:
            for rank, k in enumerate(client.growing_keywords(market), start=1):
                growth = k.get("pct_growth_mom")
                items.append(_item(k["keyword"], "pinterest", market, today, rank=rank, value=growth,
                                   ratio=None if growth is None else 1 + float(growth) / 100.0, ref=k["keyword"]))
        except Exception as exc:
            errors.append(market + " " + type(exc).__name__ + " " + str(exc)[:100])
    return _result("pinterest", items, " | ".join(errors) or None)


def _later(name):
    return lambda today: _result(name, reason="source reportee a une prochaine version")


# nom de la decouverte -> (source d'ENABLED_SOURCES, fonction). RG57 : priorite de l'equipe.
SOURCES = {
    "wikipedia_top": ("wikipedia_pageviews", wikipedia),
    "google_daily": ("google_trends", google_daily),
    "facts_food": ("open_food_facts", open_food_facts),
    "facts_beauty": ("open_beauty_facts", open_beauty_facts),
    "pinterest": ("pinterest_trends", pinterest),
    "google_rising": ("google_trends", google_rising),
    "press": ("rss_trade_press", _later("press")),
    "openalex": ("openalex", _later("openalex")),
    "youtube": ("youtube", _later("youtube")),
}


def collect_all(today):
    out = []
    for name, (setting, fn) in SOURCES.items():
        if setting not in config.ENABLED_SOURCES:
            out.append(_result(name, reason="source absente de ENABLED_SOURCES"))
            continue
        try:
            out.append(_cached(name, today, fn))
        except Exception as exc:
            out.append(_result(name, reason=type(exc).__name__ + " " + str(exc)[:150]))
        logger.info("decouverte | %s | %s | %s termes", name, out[-1]["state"], len(out[-1]["items"]))
    return out


# --- RG58 embeddings (Ollama, POST /api/embed), repli textuel --------------------------------------------

def embed(texts):
    """Vecteurs normes, ou None si Ollama est indisponible ou desactive."""
    if not texts or not config.DISCOVERY_EMBEDDINGS:
        return None
    out = []
    try:
        for i in range(0, len(texts), config.DISCOVERY_EMBED_BATCH):
            r = requests.post(config.OLLAMA_HOST.rstrip("/") + "/api/embed",
                              json={"model": config.EMBED_MODEL, "input": texts[i:i + config.DISCOVERY_EMBED_BATCH]},
                              timeout=config.LLM_TIMEOUT)
            r.raise_for_status()
            out += r.json()["embeddings"]
    except (requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("decouverte | embeddings indisponibles, repli textuel : %s", exc)
        return None
    return [[x / (math.sqrt(sum(y * y for y in v)) or 1.0) for x in v] for v in out]


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def lexicon():
    """Termes de domaine connus : catalogue RG46, graines RG57 et mots de domaine."""
    words = {}
    for sector, block in (analytics.load_components().get("sectors") or {}).items():
        for c in block.get("components") or []:
            words.setdefault(analytics.normalize_term(c), sector)
    for source in (config.DISCOVERY_SEEDS, config.DISCOVERY_DOMAIN_WORDS):
        for sector, terms in source.items():
            for t in terms:
                words.setdefault(analytics.normalize_term(t), sector)
    words.pop("", None)
    return words


def _lexical_sector(term, words):
    padded = " " + term + " "
    # Le mot de domaine le plus long gagne ("huile parfumee" avant "huile")
    hits = sorted((w for w in words if " " + w + " " in padded), key=len, reverse=True)
    return words[hits[0]] if hits else None


def _prototype_scores(texts):
    """Pour chaque texte : (secteur le plus proche, score, score du meilleur theme exclu). None sans embeddings."""
    keys = [("secteur", s, t) for s, ts in config.DISCOVERY_SECTOR_PROTOTYPES.items() for t in ts]
    keys += [("exclu", "", t) for t in config.DISCOVERY_EXCLUDED_PROTOTYPES]
    vectors = embed(["classification: " + k[2] for k in keys] + ["classification: " + t for t in texts])
    if vectors is None:
        return None
    protos, out = vectors[:len(keys)], []
    for v in vectors[len(keys):]:
        scores = [(_cos(v, p), kind, sector) for p, (kind, sector, _t) in zip(protos, keys)]
        score, _k, sector = max(s for s in scores if s[1] == "secteur")
        out.append((sector, score, max((s[0] for s in scores if s[1] == "exclu"), default=0.0)))
    return out


def plausible_domain_titles(titles):
    """Preselection large (Wikipedia) : lexique, ou titre assez proche d'un secteur."""
    words = lexicon()
    if not config.DISCOVERY_DOMAIN_FILTER:
        return titles
    scores = _prototype_scores(titles)
    keep = []
    for i, title in enumerate(titles):
        if _lexical_sector(analytics.normalize_term(title), words):
            keep.append((2.0, title))
        elif scores and scores[i][1] >= config.DISCOVERY_PREFILTER_MIN:
            keep.append((scores[i][1] - scores[i][2], title))
    # Les plus nettement dans le domaine d'abord : le nombre de pages verifiees est limite
    return [t for _s, t in sorted(keep, key=lambda k: -k[0])]


def classify(clusters):
    """RG58 : secteur de chaque groupe, ou None. Ordre : source, lexique, embeddings."""
    words, pending = lexicon(), []
    for c in clusters:
        if not c.get("sector_hint") and analytics.is_other_subject(c["context"]):
            c["sector"] = None          # personne, oeuvre, organisation ou lieu : jamais classe
            continue
        c["sector"] = c.get("sector_hint") or _lexical_sector(c["term"], words)
        if c["sector"] is None and set(c.get("sources") or []) - set(config.DISCOVERY_LEXICON_ONLY_SOURCES):
            pending.append(c)
    scores = _prototype_scores([(c["display"] + " " + c["context"]).strip() for c in pending]) if pending else None
    for c, found in zip(pending, scores or []):
        sector, score, excluded = found
        if score >= config.DISCOVERY_DOMAIN_MIN and score > excluded:
            c["sector"] = sector
    return clusters


def group(terms):
    """
    RG58 : {terme normalise: terme canonique}. Embeddings si disponibles, sinon distance de chaines.
    terms : liste ordonnee par importance, le premier d'un groupe donne le nom.
    """
    vectors = embed(list(terms))
    heads, out = [], {}
    for i, term in enumerate(terms):
        match = None
        for j in heads:
            if vectors is not None:
                similar = _cos(vectors[i], vectors[j]) >= config.DISCOVERY_MERGE_THRESHOLD
            else:
                similar = SequenceMatcher(None, term, terms[j]).ratio() >= config.DISCOVERY_TEXT_MERGE_RATIO
            if similar:
                match = j
                break
        if match is None:
            heads.append(i)
            out[term] = term
        else:
            out[term] = terms[match]
    return out, "embeddings" if vectors is not None else "textuel"


def build_candidates(results, known_terms, stoplist, existing=None):
    """
    RG58 : normalisation, exclusions, regroupement et secteur. Retourne (candidats, journal).
    Un terme sans secteur est rejete, sauf filtre de domaine desactive (alors jamais promu).
    RG65 : seul un groupe contenant une source creatrice peut devenir un nouveau candidat. Les autres ne
    sont gardes que s'ils confirment un candidat deja enregistre (existing : {terme normalise: secteur}).
    """
    existing, creators = existing or {}, set(config.DISCOVERY_CREATOR_SOURCES)
    known = {analytics.normalize_term(k) for k in known_terms if k}
    by_term, excluded = {}, 0
    basics = analytics.load_excluded_ingredients()
    for res in results:
        for item in res["items"]:
            term = analytics.normalize_term(item["term"])
            if len(term) < 3 or len(term.split()) > config.DISCOVERY_MAX_WORDS or term in known:
                continue
            if term in stoplist or analytics.is_noise_query(term) or analytics.is_excluded_ingredient(term, basics):
                excluded += 1
                continue
            by_term.setdefault(term, []).append(item)
    # RG65 : un terme venu d'une source creatrice donne le nom du groupe
    ordered = sorted(by_term, key=lambda t: (not creators & {i["source"] for i in by_term[t]},
                                             -len({i["source"] for i in by_term[t]}), -len(by_term[t]), len(t), t))
    heads, method = group(ordered)
    grouped = {}
    for term in ordered:
        grouped.setdefault(heads[term], []).extend(by_term[term])
    clusters = []
    for term, mentions in grouped.items():
        first = by_term[term][0]
        ranks = [m["rank"] for m in mentions if m["rank"]]
        ratios = [m["ratio"] for m in mentions if m["ratio"] is not None]
        clusters.append({"term": term, "display": analytics.display_term(first["term"]), "mentions": mentions,
                         "sources": sorted({m["source"] for m in mentions}),
                         "best_rank": min(ranks) if ranks else None, "ratio": max(ratios) if ratios else None,
                         "sector_hint": next((m["sector_hint"] for m in mentions if m["sector_hint"]), None),
                         "context": next((m["context"] for m in mentions if m["context"]), "")})
    # RG65 : nouveaux candidats (source creatrice) separes des confirmations de candidats connus
    created, confirmed, alone = [], [], 0
    for c in clusters:
        keys = [c["term"]] + [analytics.normalize_term(m["term"]) for m in c["mentions"]]
        known_key = next((k for k in keys if k in existing), None)
        if known_key is not None:
            c["sector"] = existing[known_key]
            confirmed.append(c)
        elif creators & set(c["sources"]):
            created.append(c)
        else:
            alone += 1
    clusters = classify(created)
    without = [c for c in clusters if c["sector"] is None]
    if config.DISCOVERY_DOMAIN_FILTER:
        clusters = [c for c in clusters if c["sector"] is not None]
    else:
        for c in without:
            c["sector"] = config.RADAR_UNCLASSIFIED
    journal = {"regroupement": method, "termes_exclus": excluded, "termes_sans_secteur": len(without),
               "confirmations_sans_candidat": alone}
    return confirmed + clusters, journal


# --- RG59 score de buzz, formule fixe de 0 a 100 ---------------------------------------------------------

def buzz_score(n_sources, best_rank=None, ratio=None, new=None):
    """
    RG59 : moyenne ponderee (DISCOVERY_WEIGHTS) des composantes disponibles, de 0 a 100.
    sources : min(n, DISCOVERY_SOURCES_FULL) / DISCOVERY_SOURCES_FULL
    rang    : 1 au rang 1, 0 a partir du rang DISCOVERY_RANK_MAX + 1
    vitesse : (ratio - 1) / (DISCOVERY_RATIO_FULL - 1), borne entre 0 et 1
    nouveaute : 1 si absent de la base des 90 derniers jours, 0 sinon
    None si aucune source, ou si ni le rang ni la vitesse ne sont connus (jamais zero par defaut).
    """
    if not n_sources or (best_rank is None and ratio is None):
        return None
    parts = {"sources": min(n_sources, config.DISCOVERY_SOURCES_FULL) / config.DISCOVERY_SOURCES_FULL}
    if best_rank is not None:
        parts["rang"] = max(0.0, 1 - (best_rank - 1) / config.DISCOVERY_RANK_MAX)
    if ratio is not None:
        parts["vitesse"] = min(1.0, max(0.0, (ratio - 1) / (config.DISCOVERY_RATIO_FULL - 1)))
    if new is not None:
        parts["nouveaute"] = 1.0 if new else 0.0
    weights = config.DISCOVERY_WEIGHTS
    total = sum(weights[k] for k in parts)
    return round(100 * sum(weights[k] * v for k, v in parts.items()) / total, 1)


# --- RG61 nature : buzz ou tendance ----------------------------------------------------------------------

def nature(durability, penalty, flags):
    """
    RG61 : buzz si la serie montre un pic concentre (penalite de pic isole RG24, ou pic recent) et que
    la durabilite reste sous le seuil emergent existant. Sinon tendance. None sans durabilite.
    """
    if durability is None:
        return None
    peak = bool(penalty) or "peak_recent" in (flags or [])
    return "buzz" if peak and durability < config.SCORE_EMERGENTE else "tendance"
