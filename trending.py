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
from collections import Counter, defaultdict
from datetime import date, timedelta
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


def _result(source, items=(), reason=None, state=None):
    """RG72 : state "quota" (quota atteint sans resultat) ou "hors_calendrier" (pipeline B un autre jour), jamais zero."""
    state = state or ("indisponible" if reason and not items else "ok")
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

def _is_429(exc):
    """RG71 : refus pour trop de requetes (pytrends TooManyRequestsError ou code 429 dans le message)."""
    return "429" in str(exc) or type(exc).__name__ in ("TooManyRequestsError", "SourceBlocked")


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
                    if _is_429(exc):          # RG71 : arret au premier 429, aucun nouvel essai
                        rows, reason = [], "arretee au premier 429 : " + type(exc).__name__ + " " + str(exc)[:100]
                        break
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


# --- RG73 extraction des termes : groupes de 1 a 3 mots, compares a leur frequence habituelle ---------------

def ngrams(text):
    """Groupes de 1 a DISCOVERY_NGRAM_MAX mots d'un texte normalise. Aucun groupe ne commence ni ne finit par un
    mot vide, aucun ne contient de chiffre seul."""
    stop = set(config.DISCOVERY_STOPWORDS)
    words = [w for w in analytics.normalize_term(text).split() if w]
    out = set()
    for n in range(1, config.DISCOVERY_NGRAM_MAX + 1):
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if gram[0] in stop or gram[-1] in stop or any(w.isdigit() or len(w) < 2 for w in gram):
                continue
            out.add(" ".join(gram))
    return out


def _ngram_dir(source):
    return Path(config.DISCOVERY_NGRAM_DIR) / source


def _usual_counts(source, today):
    """Moyenne des comptes des collectes des semaines precedentes (fenetre de 7 jours deja ecoulee). (moyennes, nb)."""
    first = today - timedelta(days=7 + 7 * config.DISCOVERY_NGRAM_BASE_WEEKS)
    last = today - timedelta(days=7)
    totals, files = Counter(), 0
    folder = _ngram_dir(source)
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if first <= day <= last:
            try:
                totals.update(json.loads(path.read_text(encoding="utf-8")))
                files += 1
            except (OSError, ValueError):
                continue
    return ({k: v / files for k, v in totals.items()} if files else {}), files


def extract_terms(texts, source, today, market):
    """
    RG73 : texts = [(texte, secteur ou None, reference)]. Compte chaque groupe une fois par texte, garde les
    comptes du jour pour les collectes suivantes, puis retourne les groupes qui montent depuis un niveau bas.
    Sans base suffisante, la hausse n'est pas mesurable : ratio None, jamais un zero. Le LLM n'intervient pas.
    """
    counts, sectors, refs = Counter(), defaultdict(Counter), {}
    for text, sector, ref in texts:
        for gram in ngrams(text):
            counts[gram] += 1
            if sector:
                sectors[gram][sector] += 1
            refs.setdefault(gram, ref)
    folder = _ngram_dir(source)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (today.isoformat() + ".json")).write_text(json.dumps(counts, ensure_ascii=False), encoding="utf-8")
    usual, files = _usual_counts(source, today)
    measured = files >= config.DISCOVERY_NGRAM_MIN_BASE_FILES
    brands = analytics.load_brands()
    kept = []
    for gram, n in counts.items():
        if n < config.DISCOVERY_NGRAM_MIN_COUNT or analytics.contains_any(gram, brands):      # RG77
            continue
        base = usual.get(gram, 0.0)
        ratio = None
        if measured:
            if base > config.DISCOVERY_NGRAM_MAX_BASE:
                continue                      # deja courant : volume eleve, pas une nouveaute
            ratio = (n + 1) / (base + 1)
            if ratio < config.DISCOVERY_NGRAM_MIN_RATIO:
                continue
        kept.append((ratio or 0.0, n, gram))
    # Un groupe contenu dans un groupe plus long au meme compte est retire ("dubai" dans "dubai chocolate")
    longer = {g for _r, _n, g in kept}
    kept = [k for k in kept if not any(o != k[2] and (" " + k[2] + " ") in (" " + o + " ") and counts[o] == k[1]
                                       for o in longer)]
    kept.sort(key=lambda k: (-k[0], -k[1], k[2]))
    items = [_item(gram, source, market, today, rank=i, value=n, ratio=ratio or None, ref=refs[gram],
                   sector_hint=(sectors[gram].most_common(1)[0][0] if sectors[gram] else None))
             for i, (ratio, n, gram) in enumerate(kept[:config.DISCOVERY_MAX_ITEMS], start=1)]
    reason = None if measured else ("base habituelle insuffisante (" + str(files) + " collecte(s) precedente(s)) : "
                                    "hausse non mesurable")
    return items, reason


# --- RG72 YouTube : videos publiees ces 7 derniers jours, titres et tags ---------------------------------

def _youtube_queries(today):
    """Requetes du jour : la liste tourne pour repartir les recherches sur plusieurs jours.
    RG89 : secteurs entrelaces (food, beaute, parfum, food...) pour qu'un budget court couvre chaque secteur."""
    from itertools import zip_longest
    groups = [[(sector, q) for q in qs] for sector, qs in config.DISCOVERY_YOUTUBE_QUERIES.items()]
    pairs = [p for row in zip_longest(*groups) for p in row if p]
    if not pairs:
        return []
    n = min(config.DISCOVERY_YOUTUBE_QUERIES_PER_DAY, len(pairs))
    start = (today.toordinal() * n) % len(pairs)
    return [pairs[(start + i) % len(pairs)] for i in range(n)]


def youtube(today):
    """RG72 : cle absente : indisponible. Quota (90 pour cent de 10 000 unites) : quota, resultats lus gardes."""
    p = config.YOUTUBE
    if not p["api_key"]:
        return _result("youtube", reason="YOUTUBE_API_KEY absente")
    units_file = Path(config.DISCOVERY_CACHE_DIR) / ("youtube_unites_" + today.isoformat() + ".json")
    try:
        used = int(json.loads(units_file.read_text(encoding="utf-8")).get("unites", 0)) if units_file.exists() else 0
    except (OSError, ValueError):
        used = 0
    # Unites deja depensees aujourd'hui reprises : arret avant le plafond meme apres plusieurs calculs
    budget = collect.QuotaBudget(p["daily_units"], used, p["stop_ratio"])
    after = (today - timedelta(days=config.DISCOVERY_YOUTUBE_DAYS)).isoformat() + "T00:00:00Z"
    texts, reason = [], None
    for sector, query in _youtube_queries(today):
        for market in config.DISCOVERY_YOUTUBE_MARKETS:
            try:
                budget.spend(p["search_cost_units"])
                data, _n = collect.http_get_json(p["url"], params={
                    "part": "snippet", "type": "video", "q": query, "publishedAfter": after, "regionCode": market,
                    "maxResults": config.DISCOVERY_YOUTUBE_MAX_RESULTS, "order": "date", "key": p["api_key"]})
                ids = [(it.get("id") or {}).get("videoId") for it in data.get("items") or []]
                ids = [i for i in ids if i]
                tags = {}
                if ids:
                    budget.spend(config.DISCOVERY_YOUTUBE_VIDEOS_COST_UNITS)
                    vids, _n = collect.http_get_json(config.DISCOVERY_YOUTUBE_VIDEOS_URL, params={
                        "part": "snippet", "id": ",".join(ids), "key": p["api_key"]})
                    tags = {v.get("id"): (v.get("snippet") or {}).get("tags") or [] for v in vids.get("items") or []}
                for it in data.get("items") or []:
                    vid = (it.get("id") or {}).get("videoId")
                    title = (it.get("snippet") or {}).get("title") or ""
                    texts.append((title, sector, "youtube " + str(vid)))
                    texts += [(t, sector, "tag youtube " + str(vid)) for t in tags.get(vid, [])]
            except collect.SourceQuota as exc:
                reason = "quota : " + str(exc)
                break
            except collect.SourceBlocked as exc:
                reason = "quota : 403 YouTube, quota probablement depasse : " + str(exc)[:100]
                break
            except Exception as exc:
                reason = (reason + " | " if reason else "") + market + " " + type(exc).__name__ + " " + str(exc)[:100]
            collect._sleep(p["pause_seconds"])
        if reason and reason.startswith("quota"):
            break
    units_file.parent.mkdir(parents=True, exist_ok=True)
    units_file.write_text(json.dumps({"unites": budget.used}), encoding="utf-8")
    if not texts:
        return _result("youtube", reason=reason or "aucune video sur la periode",
                       state="quota" if reason and reason.startswith("quota") else None)
    items, base_reason = extract_terms(texts, "youtube", today, config.GLOBAL_MARKET)
    return _result("youtube", items, " | ".join(r for r in (reason, base_reason) if r) or None)


# --- RG72 presse : flux actives dans data/seed/rss_feeds.json, titre, lien et date seulement --------------

def press(today):
    """RG72 : seuls les flux passes a enabled true par l'equipe. Aucun flux n'est active par le code."""
    feeds = [f for f in collect.load_feeds() if f.get("enabled")]
    if not feeds:
        return _result("press", reason="aucun flux active dans data/seed/rss_feeds.json")
    since = today - timedelta(days=config.DISCOVERY_YOUTUBE_DAYS)
    texts, errors = [], []
    for feed in feeds:
        try:
            body, _n = collect.http_get_text(feed["url"])
            for title, link, published, _summary in collect.parse_feed(body):
                if published is not None and since <= published <= today and title.strip():
                    sector = feed.get("sector") if feed.get("sector") in config.DISCOVERY_SEEDS else None
                    texts.append((title.strip()[:config.RSS["title_max_chars"]], sector, link or feed["name"]))
        except Exception as exc:
            errors.append(feed.get("name", "?") + " " + type(exc).__name__ + " " + str(exc)[:100])
        collect._sleep(config.RSS["pause_seconds"])
    if not texts:
        return _result("press", reason=" | ".join(errors) or "aucun article sur la periode")
    items, base_reason = extract_terms(texts, "press", today, config.GLOBAL_MARKET)
    return _result("press", items, " | ".join([*errors, base_reason] if base_reason else errors) or None)


# --- RG78 GDELT : titres d'articles des 7 derniers jours ----------------------------------------------

def gdelt(today):
    """RG78 : une requete ArtList par secteur, titres seulement. 429 : arret sans nouvel essai."""
    texts, errors = [], []
    for sector, query in config.DISCOVERY_GDELT_QUERIES.items():
        try:
            data, _n = collect.http_get_json(config.GDELT["url"], params={
                "query": query, "mode": "ArtList", "format": "json", "timespan": "7d",
                "maxrecords": config.DISCOVERY_GDELT_MAX_RECORDS, "sort": "DateDesc"})
            for art in (data or {}).get("articles") or []:
                title = (art.get("title") or "").strip()
                if title:
                    texts.append((title[:config.RSS["title_max_chars"]], sector, art.get("url") or "gdelt"))
        except Exception as exc:
            errors.append(sector + " " + type(exc).__name__ + " " + str(exc)[:100])
            if _is_429(exc):
                break
        collect._sleep(config.GDELT["pause_seconds"])
    if not texts:
        return _result("gdelt", reason=" | ".join(errors) or "aucun article sur la periode")
    items, base_reason = extract_terms(texts, "gdelt", today, config.GLOBAL_MARKET)
    return _result("gdelt", items, " | ".join([*errors, base_reason] if base_reason else errors) or None)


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
    "press": ("rss_trade_press", press),
    "openalex": ("openalex", _later("openalex")),
    "youtube": ("youtube", youtube),
    "gdelt": ("gdelt", gdelt),
}
# RG71 pipeline B : catalogue produits (Open Food Facts et Open Beauty Facts), une fois par semaine
CATALOGUE_SOURCES = ("facts_food", "facts_beauty")


def collect_all(today, catalogue=None):
    """
    RG71 : pipeline A (detection, chaque jour) et pipeline B (catalogue, CATALOGUE_WEEKDAY ou catalogue=True).
    Le catalogue ne cree aucun candidat : il enrichit et classe des termes deja detectes (RG65, RG71).
    """
    if catalogue is None:
        catalogue = today.weekday() == config.CATALOGUE_WEEKDAY
    out = []
    for name, (setting, fn) in SOURCES.items():
        if setting not in config.ENABLED_SOURCES:
            out.append(_result(name, reason="source absente de ENABLED_SOURCES"))
            continue
        if name in CATALOGUE_SOURCES and not catalogue:
            out.append(_result(name, reason="pipeline B hebdomadaire, prochain passage le jour CATALOGUE_WEEKDAY",
                               state="hors_calendrier"))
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


def group(terms, ingredients=()):
    """
    RG58 : {terme normalise: terme canonique}. Embeddings si disponibles, sinon distance de chaines.
    terms : liste ordonnee par importance, le premier d'un groupe donne le nom.
    RG71 : deux ingredients Open Facts distincts (ingredients) restent separes. La ressemblance sert
    seulement a rapprocher un terme de recherche ou de contenu d'un ingredient.
    """
    vectors = embed(list(terms))
    ingredients = set(ingredients)
    heads, out = [], {}
    for i, term in enumerate(terms):
        match = None
        for j in heads:
            if term in ingredients and terms[j] in ingredients:
                continue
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
    places = analytics.place_names()
    brands = analytics.load_brands()      # RG77
    for res in results:
        for item in res["items"]:
            term = analytics.normalize_term(item["term"])
            if len(term) < 3 or len(term.split()) > config.DISCOVERY_MAX_WORDS or term in known:
                continue
            # RG71 : lieux rejetes (pays, continents), en plus des listes d'exclusion
            if (term in stoplist or analytics.is_noise_query(term) or analytics.is_excluded_ingredient(term, basics)
                    or analytics.is_place(term, places) or analytics.contains_any(term, brands)):
                excluded += 1
                continue
            by_term.setdefault(term, []).append(item)
    # RG65 : un terme venu d'une source creatrice donne le nom du groupe
    ordered = sorted(by_term, key=lambda t: (not creators & {i["source"] for i in by_term[t]},
                                             -len({i["source"] for i in by_term[t]}), -len(by_term[t]), len(t), t))
    catalogue = set(CATALOGUE_SOURCES)
    heads, method = group(ordered, [t for t in ordered if {i["source"] for i in by_term[t]} <= catalogue])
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
