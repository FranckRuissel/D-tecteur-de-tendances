"""
Analyses statistiques de TrendPulse : series, desaisonnalisation, ETS par source
(RG42), prevision (RG45), radar (RG44) et idees genetiques (RG46, section isolee).

Aucune fonction de ce module ne declenche d'alerte. Les sorties sont des
indicateurs consommes par scoring.py, pipeline.py et l'API. Fonctions pures :
aucune ecriture en base ici. Tous les parametres sont dans config.py.
Ce module n'importe jamais scoring.py (RG20 : les idees genetiques ne touchent
ni aux poids ni aux seuils).
"""

import json
import math
import re
from pathlib import Path
from datetime import date, timedelta

import numpy as np
from scipy import stats

import config


# ===========================================================================
# Section : outils robustes
# ===========================================================================

def mad(values):
    """Ecart absolu median (non mis a l'echelle)."""
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return 0.0
    return float(np.median(np.abs(arr - np.median(arr))))


def robust_z(value, values):
    """z robuste : (x - mediane) / (1,4826 x MAD). None si la MAD est nulle."""
    scale = 1.4826 * mad(values)
    if scale <= 0:
        return None
    return (value - float(np.median(values))) / scale


def _clamp(v, low=0.0, high=1.0):
    return max(low, min(high, v))


_PAIRS = {}


def theil_sen(values):
    """
    Pente de Theil-Sen : mediane des pentes entre toutes les paires de points.
    Ordonnee = mediane(y) - pente x mediane(t), comme scipy.stats.theilslopes,
    en numpy pur pour tenir les BOOTSTRAP_N tirages.
    """
    y = np.asarray(values, dtype=float)
    n = y.size
    if n < 2:
        return 0.0, float(y.mean()) if n else 0.0
    if n not in _PAIRS:
        _PAIRS[n] = np.triu_indices(n, 1)
    i, j = _PAIRS[n]
    slope = float(np.median((y[j] - y[i]) / (j - i)))
    return slope, float(np.median(y)) - slope * (n - 1) / 2


# ===========================================================================
# Section : desaisonnalisation et indicateurs v2 (RG23b, RG24)
# ===========================================================================

def seasonal_acf(values, lag=None):
    """
    RG23b : autocorrelation au lag saisonnier (52 semaines) calculee sur la serie
    detendancee : la droite de Theil-Sen est retiree avant le calcul, pour qu'une
    simple tendance lineaire ne passe pas pour une saison.
    """
    lag = lag or config.SEASONAL_PERIOD
    arr = np.asarray(values, dtype=float)
    if arr.size <= lag + 4:
        return None
    slope, intercept = theil_sen(arr)
    x = arr - (intercept + slope * np.arange(arr.size))
    x = x - x.mean()
    var = float((x ** 2).sum())
    if var == 0:
        return None
    return float((x[lag:] * x[:-lag]).sum()) / var


def _week_start(d):
    return d - timedelta(days=d.weekday())


def weekly_grid(values, weeks):
    """
    RG23b, RG45 : calendrier hebdomadaire complet, du lundi du premier point au
    lundi du dernier. Retourne (grille de lundis, valeur observee par semaine ou
    None si la semaine manque, position de chaque point d'entree dans la grille).
    Plusieurs points d'une meme semaine sont moyennes. Aucune valeur inventee ici.
    """
    starts = [_week_start(w) for w in weeks]
    first = min(starts)
    n = (max(starts) - first).days // 7 + 1
    sums, counts, idx = [0.0] * n, [0] * n, []
    for s, v in zip(starts, values):
        i = (s - first).days // 7
        idx.append(i)
        sums[i] += float(v)
        counts[i] += 1
    grid = [first + timedelta(weeks=i) for i in range(n)]
    return grid, [sums[i] / counts[i] if counts[i] else None for i in range(n)], idx


def deseasonalize(values, weeks=None):
    """
    RG23b : decomposition STL (statsmodels) si le calendrier couvre au moins
    MIN_WEEKS_SEASONAL semaines et si une saisonnalite est detectee
    (autocorrelation a 52 semaines >= SEASONAL_ACF_MIN). Moins de 104 semaines :
    aucune correction et flag seasonality_unknown.
    weeks (dates alignees sur values) : la saison est estimee sur le calendrier
    hebdomadaire complet. Les semaines manquantes sont interpolees lineairement
    pour l'ACF et la STL seulement ; la serie rendue ne contient que les points
    observes (meme longueur et meme ordre que values), corriges de la saison de
    leur semaine. Detail semaines_interpolees = nombre de semaines interpolees.
    Plus de SEASONAL_MAX_GAP_PCT pour cent de semaines manquantes : aucune
    correction et seasonality_unknown. weeks None : semaines supposees consecutives.
    Retourne (serie corrigee, residus STL aux points observes ou None, detail).
    """
    arr = np.asarray(values, dtype=float)
    if weeks is None or arr.size == 0:
        observed, idx = arr.tolist(), list(range(arr.size))
    else:
        if len(weeks) != arr.size:
            raise ValueError("values et weeks doivent avoir la meme longueur")
        _grid, observed, idx = weekly_grid(arr, weeks)
    n_grid = len(observed)
    missing = sum(1 for o in observed if o is None)
    if n_grid < config.MIN_WEEKS_SEASONAL:
        return arr.tolist(), None, {"seasonality_unknown": True, "method": "aucune correction",
                                    "weeks": int(n_grid), "missing_weeks": missing}
    missing_pct = 100.0 * missing / n_grid
    if missing_pct > config.SEASONAL_MAX_GAP_PCT:
        return arr.tolist(), None, {"seasonality_unknown": True,
                                    "method": "aucune correction, trop de semaines manquantes",
                                    "weeks": int(n_grid), "missing_weeks": missing,
                                    "missing_pct": round(missing_pct, 2)}
    known = [i for i, o in enumerate(observed) if o is not None]
    # Interpolation lineaire pour l'estimation de la saison uniquement
    full = np.interp(np.arange(n_grid), known, [observed[i] for i in known])
    info = {"seasonality_unknown": False, "weeks": int(n_grid), "semaines_interpolees": missing}
    acf = seasonal_acf(full)
    if acf is None or acf < config.SEASONAL_ACF_MIN:
        return arr.tolist(), None, {**info, "method": "aucune correction, saisonnalite non detectee",
                                    "acf52": None if acf is None else round(acf, 4)}
    from statsmodels.tsa.seasonal import STL

    res = STL(full, period=config.SEASONAL_PERIOD, robust=True).fit()
    seasonal, resid = np.asarray(res.seasonal), np.asarray(res.resid)
    pos = np.asarray(idx, dtype=int)
    adjusted = arr - seasonal[pos]
    # Force saisonniere mesuree sur les semaines observees seulement
    obs = np.asarray(known, dtype=int)
    var_rs = float(np.var(resid[obs] + seasonal[obs]))
    strength = _clamp(1 - float(np.var(resid[obs])) / var_rs) if var_rs > 0 else 0.0
    return adjusted.tolist(), resid[pos].tolist(), {**info, "method": "STL", "acf52": round(acf, 4),
                                                    "seasonal_strength": round(strength, 4)}


def persistence_split(n):
    """RG24 : longueurs (base, recente, short_history) utilisees par persistence_v2 pour une fenetre de n semaines."""
    p = config.V2
    if n < p["window_weeks"]:
        return n // 2, n - n // 2, True
    return p["base_weeks"], p["recent_weeks"], False


# --- RG24 : ancienne persistence_v2, conservee en commentaire (remplacee par persistence_v3) ---
# def persistence_v2(values):
#     """
#     RG24 persistance : part des 26 dernieres semaines au-dessus de
#     (mediane de la periode de base + 1 MAD). Base = 26 premieres semaines de la
#     fenetre de 52. Moins de 52 semaines : moitie de base, moitie recente, flag short_history.
#     """
#     window = list(values[-config.V2["window_weeks"]:])
#     base_len, recent_len, short = persistence_split(len(window))
#     if base_len < 4 or recent_len < 4:
#         return None, {"reason": "moins de 8 semaines", "short_history": True}
#     base = window[:base_len]
#     recent = window[-recent_len:]
#     threshold = float(np.median(base)) + max(mad(base), config.PERSISTENCE_MAD_FLOOR)
#     share = sum(1 for v in recent if v > threshold) / len(recent)
#     return share, {"threshold": round(threshold, 4), "base_weeks": base_len, "recent_weeks": recent_len,
#                    "weeks_above": sum(1 for v in recent if v > threshold), "short_history": short}


def persistence_v3(values, season=None):
    """
    RG24 persistance v3 (remplace persistence_v2, conservee en commentaire ci-dessus).
    values : serie desaisonnalisee, historique complet (la fenetre de 52 semaines est prise a la fin).
    part  = part des semaines recentes au dessus de (mediane de base + 1 MAD), calcul v2 inchange.
    ratio = mediane des semaines recentes / max(mediane de reference, PERSISTENCE_LEVEL_FLOOR).
    Reference = base de 26 semaines ; avec au moins 78 semaines et (seasonality_unknown ou saisonnalite
    detectee, methode STL), les memes semaines un an avant.
    note_niveau = clamp((ratio - ZERO) / (FULL - ZERO), 0, 1) x 100 ;
    valeur = W_LEVEL x note_niveau + W_SHARE x part (sur 0 a 100), rendue sur 0 a 1 comme les autres criteres.
    Moins de 4 semaines par moitie : valeur vide (RG05), jamais zero. season : detail de deseasonalize.
    """
    values = list(values)
    window = values[-config.V2["window_weeks"]:]
    base_len, recent_len, short = persistence_split(len(window))
    if base_len < 4 or recent_len < 4:
        return None, {"reason": "moins de 8 semaines", "short_history": True}
    base = window[:base_len]
    recent = window[-recent_len:]
    threshold = float(np.median(base)) + max(mad(base), config.PERSISTENCE_MAD_FLOOR)
    above = sum(1 for v in recent if v > threshold)
    part = 100.0 * above / len(recent)
    reference, reference_label = base, "base"
    yoy_ok = (len(values) >= config.PERSISTENCE_YOY_MIN_WEEKS and not short and season is not None
              and (season.get("seasonality_unknown") or season.get("method") == "STL"))
    if yoy_ok:
        w = config.V2["window_weeks"]
        year_ago = values[-(w + recent_len):-w]
        if len(year_ago) == recent_len:
            reference, reference_label = year_ago, "meme_periode_an_precedent"
    ref_median = float(np.median(reference))
    recent_median = float(np.median(recent))
    ratio = recent_median / max(ref_median, config.PERSISTENCE_LEVEL_FLOOR)
    span = config.PERSISTENCE_RATIO_FULL - config.PERSISTENCE_RATIO_ZERO
    note = max(0.0, min(1.0, (ratio - config.PERSISTENCE_RATIO_ZERO) / span)) * 100.0
    w_sum = config.PERSISTENCE_W_LEVEL + config.PERSISTENCE_W_SHARE
    value100 = (config.PERSISTENCE_W_LEVEL * note + config.PERSISTENCE_W_SHARE * part) / w_sum
    return value100 / 100.0, {
        "threshold": round(threshold, 4), "base_weeks": base_len, "recent_weeks": recent_len,
        "weeks_above": above, "short_history": short,
        "part": round(part, 2), "ratio": round(ratio, 4), "note_niveau": round(note, 2),
        "valeur_100": round(value100, 2), "mediane_recente": round(recent_median, 4),
        "mediane_reference": round(ref_median, 4), "reference": reference_label}


def regularity_v2(values):
    """
    RG24 regularite : tau de Kendall (scipy) et pente de Theil-Sen sur 12 a 36
    semaines, combines, moins une penalite de dispersion des residus autour de
    la droite. Meme echelle de pente et meme plafond de penalite que la v1.
    """
    d = config.DURABILITY
    window = np.asarray(values[-d["regularity_max_weeks"]:], dtype=float)
    if window.size < d["regularity_min_weeks"]:
        return None, {"weeks": int(window.size), "reason": "moins de 12 semaines"}
    t = np.arange(window.size, dtype=float)
    level = float(np.median(np.abs(window)))
    if level <= 0:
        return 0.0, {"weeks": int(window.size), "reason": "niveau nul"}
    if float(np.ptp(window)) == 0:
        tau = 0.0
    else:
        tau = float(stats.kendalltau(t, window).statistic)
        tau = 0.0 if math.isnan(tau) else tau
    slope, intercept = theil_sen(window)
    slope_pct = float(slope) / level * 100
    slope_score = _clamp(0.5 + slope_pct / (2 * d["regularity_slope_scale_pct"]))
    tau_score = (tau + 1) / 2
    residuals = window - (intercept + slope * t)
    dispersion = 1.4826 * mad(residuals) / level
    penalty = min(dispersion * d["volatility_factor"], d["volatility_max_penalty"])
    value = _clamp((slope_score + tau_score) / 2 - penalty)
    return value, {"weeks": int(window.size), "kendall_tau": round(tau, 4), "theil_sen_slope_pct": round(slope_pct, 4),
                   "residual_dispersion": round(dispersion, 4), "dispersion_penalty": round(penalty, 4)}


def peak_retention(values, weeks, calendar_weeks=()):
    """
    RG24 retention apres pic : moyenne des semaines +4 a +12 apres le pic
    divisee par le niveau du pic. Les semaines du calendrier (RG23a) ne peuvent
    pas etre un pic organique. Moins de 12 semaines apres le pic : retention
    inconnue et flag peak_recent (RG05).
    """
    p = config.V2
    cal = set(calendar_weeks)
    candidates = [i for i in range(len(values)) if weeks[i] not in cal]
    if len(values) < config.EVENT_PENALTY["min_weeks"] or not candidates:
        return {"peak_index": None, "peak_week": None, "z": None, "isolated": False, "retention": None,
                "peak_recent": False, "reason": "serie trop courte"}
    idx = max(candidates, key=lambda i: values[i])
    peak = values[idx]
    z = robust_z(peak, values)
    isolated = z is not None and z > config.PEAK_Z
    after = values[idx + p["retention_from"]: idx + p["retention_to"] + 1]
    peak_recent = len(values) - 1 - idx < p["retention_to"]
    retention = None
    if not peak_recent and peak > 0:
        retention = float(np.mean(after)) / peak
    return {"peak_index": idx, "peak_week": weeks[idx].isoformat(), "z": None if z is None else round(z, 3),
            "isolated": isolated, "retention": None if retention is None else round(retention, 4),
            "peak_recent": peak_recent, "calendar_weeks_excluded": len(cal & set(weeks))}


def event_penalty_v2(peak, events):
    """
    RG06 v2 : pic isole (z robuste > PEAK_Z) et retention < RETENTION_MID.
    Penalite lineaire de 5 a 15 points, maximale sous RETENTION_LOW. Un
    evenement connu date pres du pic (known_events) donne la penalite maximale.
    Retention inconnue (pic recent) : aucune penalite, flag peak_recent.
    """
    ep = config.EVENT_PENALTY
    low_pts, high_pts = ep["without_known_event"], ep["with_known_event"]
    if not peak.get("isolated") or peak.get("retention") is None:
        return 0.0, {"spike": bool(peak.get("isolated")), "reason": "pas de pic isole mesurable"}
    ret = peak["retention"]
    if ret >= config.RETENTION_MID:
        return 0.0, {"spike": True, "retention": ret, "reason": "retention suffisante"}
    peak_week = date.fromisoformat(peak["peak_week"])
    window = timedelta(days=ep["event_match_days"])
    for ev in events or []:
        ev_date = ev["event_date"] if isinstance(ev["event_date"], date) else date.fromisoformat(str(ev["event_date"]))
        if abs(ev_date - peak_week) <= window:
            return float(high_pts), {"spike": True, "retention": ret, "event": ev.get("event_label")}
    if ret <= config.RETENTION_LOW:
        pts = float(high_pts)
    else:
        pts = low_pts + (high_pts - low_pts) * (config.RETENTION_MID - ret) / (config.RETENTION_MID - config.RETENTION_LOW)
    return round(pts, 2), {"spike": True, "retention": ret, "event": None}


def cusum_start(values, weeks):
    """
    Date de debut de tendance par CUSUM maison (numpy) sur la serie
    standardisee par la periode de base.
    """
    p = config.V2
    arr = np.asarray(values, dtype=float)
    if arr.size < 8:
        return {"start_week": None, "method": "cusum", "reason": "serie trop courte"}
    base = arr[: max(4, min(p["base_weeks"], arr.size // 2))]
    scale = 1.4826 * mad(base) or float(np.std(base)) or 1.0
    z = (arr - float(np.median(base))) / scale
    s = 0.0
    onset = None
    start = None
    for i, v in enumerate(z):
        s = max(0.0, s + v - p["cusum_k"])
        if s == 0:
            onset = None
        elif onset is None:
            onset = i
        if s > p["cusum_h"]:
            start = onset
            break
    return {"start_week": weeks[start].isoformat() if start is not None else None, "method": "cusum"}


def indicators_v2(values, weeks, calendar_weeks=(), events=()):
    """
    Indicateurs RG24 sur la serie desaisonnalisee. values et weeks : historique
    complet disponible (jusqu'a 104 semaines et plus), la fenetre de 52 semaines
    est prise a la fin. Retourne un dict avec criteres, penalite, flags et series.
    persistence_periods : dates de debut et de fin de la base et de la periode
    recente lues par persistence_v3 (memes longueurs).
    """
    adjusted, _resid, season = deseasonalize(values, weeks)
    w = config.V2["window_weeks"]
    win_vals = adjusted[-w:]
    win_weeks = list(weeks[-w:])
    # pers, pers_d = persistence_v2(win_vals)  # ancien calcul RG24
    pers, pers_d = persistence_v3(adjusted, season)
    base_len, recent_len, _short = persistence_split(len(win_vals))
    periods = None
    if pers is not None:
        base_w, recent_w = win_weeks[:base_len], win_weeks[-recent_len:]
        periods = {"base_debut": base_w[0].isoformat(), "base_fin": base_w[-1].isoformat(),
                   "recente_debut": recent_w[0].isoformat(), "recente_fin": recent_w[-1].isoformat()}
        pers_d = {**pers_d, "periodes": periods}
    reg, reg_d = regularity_v2(win_vals)
    peak = peak_retention(win_vals, win_weeks, calendar_weeks)
    penalty, pen_d = event_penalty_v2(peak, events)
    flags = []
    if season["seasonality_unknown"]:
        flags.append("seasonality_unknown")
    if len(values) < w:
        flags.append("short_history")
    if peak.get("peak_recent"):
        flags.append("peak_recent")
    if season.get("semaines_interpolees"):
        flags.append("semaines_interpolees")
    return {
        "persistance": (pers, pers_d), "persistence_periods": periods, "regularite": (reg, reg_d), "peak": peak,
        "penalty": penalty, "penalty_detail": pen_d, "season": season, "flags": flags,
        "start": cusum_start(win_vals, win_weeks), "window_values": win_vals, "window_weeks": win_weeks,
    }


# ===========================================================================
# Section : intervalle par bootstrap (RG25)
# ===========================================================================

def block_bootstrap_series(values, n=None, block_len=None, seed=None):
    """
    Series reechantillonnees : droite de Theil-Sen + residus tires par blocs
    circulaires de BLOCK_LEN semaines. Graine fixe pour la reproductibilite.
    """
    n = config.BOOTSTRAP_N if n is None else n
    block_len = block_len or config.BLOCK_LEN
    rng = np.random.default_rng(config.BOOTSTRAP_SEED if seed is None else seed)
    arr = np.asarray(values, dtype=float)
    size = arr.size
    t = np.arange(size, dtype=float)
    slope, intercept = theil_sen(arr)
    fitted = intercept + slope * t
    resid = arr - fitted
    out = []
    for _ in range(n):
        starts = rng.integers(0, size, size=math.ceil(size / block_len))
        idx = np.concatenate([(np.arange(s, s + block_len) % size) for s in starts])[:size]
        out.append((fitted + resid[idx]).tolist())
    return out


def class_uncertain(low, high, classes=None):
    """Vrai si l'intervalle chevauche un seuil de classe (hors seuil 0)."""
    classes = classes or config.DURABILITY_CLASSES
    return any(low < thr <= high for thr, _label in classes if thr > 0)


def interval_from_samples(center, samples):
    """
    Percentiles 10 et 90. L'intervalle affiche contient toujours le score
    central : si un percentile le laisse dehors, la borne est etendue et signalee.
    """
    clean = [s for s in samples if s is not None]
    if center is None or not clean:
        return None, None, {"samples": len(clean)}
    low, high = float(np.percentile(clean, 10)), float(np.percentile(clean, 90))
    extended = center < low or center > high
    low, high = min(low, center), max(high, center)
    return low, high, {"samples": len(clean), "center_outside_percentiles": extended}


# ===========================================================================
# Section : analogues par DTW (RG26)
# ===========================================================================

def znorm(values):
    arr = np.asarray(values, dtype=float)
    sd = float(arr.std())
    if sd == 0:
        return np.zeros_like(arr)
    return (arr - arr.mean()) / sd


def dtw_distance(a, b, window=None):
    """DTW avec bande de Sakoe-Chiba (DTW_WINDOW). Distance 0 pour deux series identiques."""
    window = config.DTW_WINDOW if window is None else window
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    n, m = a.size, b.size
    w = max(window, abs(n - m))
    cost = np.full((n + 1, m + 1), np.inf)
    cost[0, 0] = 0.0
    for i in range(1, n + 1):
        lo, hi = max(1, i - w), min(m, i + w)
        for j in range(lo, hi + 1):
            d = abs(a[i - 1] - b[j - 1])
            cost[i, j] = d + min(cost[i - 1, j], cost[i, j - 1], cost[i - 1, j - 1])
    return float(cost[n, m])


def best_alignment(query, ref, window=None):
    """Meilleure fin de fenetre dans ref (meme longueur que query), series normalisees. Retourne (distance, index_fin)."""
    q = znorm(query)
    n = q.size
    best = (math.inf, None)
    for end in range(n - 1, len(ref)):
        seg = znorm(ref[end - n + 1: end + 1])
        dist = dtw_distance(q, seg, window)
        if dist < best[0]:
            best = (dist, end)
    return best


def _months_between(d1, d2):
    return (d2 - d1).days / 30.4375


def find_analogs(query_values, case_series, n_verified_cases):
    """
    RG26 : les TOP analogues les plus proches parmi les cas verifies du
    secteur, avec distance, semaine alignee et phase. Moins de MIN_ANALOGS cas
    verifies : "non disponible" (RG05). case_series : liste de dicts
    (case_id, label, weeks, values, first_signal_date, mainstream_date).
    """
    if n_verified_cases < config.MIN_ANALOGS or len(case_series) < config.MIN_ANALOGS:
        return {"status": "non disponible", "reason": "moins de " + str(config.MIN_ANALOGS) + " cas verifies avec historique",
                "analogs": [], "analog_delay_low": None, "analog_delay_high": None}
    q = list(query_values)[-config.V2["window_weeks"]:]
    results = []
    for case in case_series:
        if len(case["values"]) < len(q):
            continue
        dist, end = best_alignment(q, case["values"])
        if end is None:
            continue
        aligned = case["weeks"][end]
        first, main = case.get("first_signal_date"), case.get("mainstream_date")
        if main and aligned >= main:
            phase, remaining = "apres mainstream", 0.0
        elif first and aligned < first:
            phase, remaining = "avant premier signal", _months_between(aligned, main) if main else None
        else:
            phase, remaining = "entre premier signal et mainstream", _months_between(aligned, main) if main else None
        results.append({"case_id": case["case_id"], "label": case.get("label"), "distance": round(dist, 4),
                        "aligned_week": aligned.isoformat(), "phase": phase,
                        "months_to_mainstream": None if remaining is None else round(remaining, 1)})
    results.sort(key=lambda r: r["distance"])
    top = results[: config.V2["top_analogs"]]
    delays = [r["months_to_mainstream"] for r in top if r["months_to_mainstream"] is not None]
    if len(top) < config.MIN_ANALOGS or not delays:
        return {"status": "non disponible", "reason": "analogues alignes insuffisants", "analogs": top,
                "analog_delay_low": None, "analog_delay_high": None}
    return {"status": "ok", "analogs": top, "analog_delay_low": min(delays), "analog_delay_high": max(delays)}


# ===========================================================================
# Section : sequence de propagation (RG27)
# ===========================================================================

def propagation_sequence(series_by_type):
    """
    RG27 : premiere semaine ou chaque type de source franchit le seuil RG24
    (mediane de base + 1 MAD), ordre d'apparition et correlation decalee
    (lag borne) avec le premier type. Affichage seulement, jamais dans un
    score. Libelle "sequence observee", aucune causalite.
    series_by_type : {source_type: {semaine: volume}}.
    """
    firsts = {}
    for stype, series in series_by_type.items():
        weeks = sorted(series)
        vals = [series[w] for w in weeks]
        if len(vals) < 8:
            continue
        base = vals[: max(4, min(config.V2["base_weeks"], len(vals) // 2))]
        thr = float(np.median(base)) + mad(base)
        for w, v in zip(weeks, vals):
            if v > thr and v > 0:
                firsts[stype] = w
                break
    order = sorted(firsts, key=lambda k: (firsts[k], k))
    lags = []
    if order:
        ref_type = order[0]
        ref = series_by_type[ref_type]
        for other in order[1:]:
            best = None
            for lag in range(0, config.V2["max_lag_weeks"] + 1):
                pairs = [(ref[w], series_by_type[other].get(w + timedelta(weeks=lag)))
                         for w in sorted(ref)]
                pairs = [(a, b) for a, b in pairs if b is not None]
                if len(pairs) < 6:
                    continue
                xa = np.array([p[0] for p in pairs], dtype=float)
                xb = np.array([p[1] for p in pairs], dtype=float)
                if xa.std() == 0 or xb.std() == 0:
                    continue
                corr = float(np.corrcoef(xa, xb)[0, 1])
                if best is None or corr > best[1]:
                    best = (lag, corr)
            lags.append({"from": ref_type, "to": other, "lag_weeks": None if best is None else best[0],
                         "correlation": None if best is None else round(best[1], 3)})
    return {"label": "séquence observée", "note": "ordre d'apparition observé, aucune causalité",
            "order": [{"source_type": t, "first_week": firsts[t].isoformat()} for t in order],
            "lagged_correlation": lags}


# ===========================================================================
# Section : ETS par source (RG42, exemple ETS V3 de l'equipe)
# Entree : raw_points, la serie la plus fine de chaque source, jamais
# weekly_signals. Chaque source garde son unite, aucune fusion de donnees brutes.
# Les references historiques excluent toujours la fenetre evaluee.
# ===========================================================================

ETS_COMPONENTS = ["G", "A", "R", "Z", "bz"]
ETS_TANH_INDICATORS = ["G", "A", "Z", "I", "V"]


def _latest_by_key(rows, key):
    """Une valeur par cle : celle de l'observation la plus recente (raw_points n'est pas dedoublonne entre runs)."""
    best = {}
    for r in rows:
        k = key(r)
        if k not in best or (r.get("observation_id") or 0) > (best[k].get("observation_id") or 0):
            best[k] = r
    return list(best.values())


def ets_series_from_raw(source_name, rows):
    """
    Serie par marche pour l'ETS d'une source. rows : dicts raw_points (point_date,
    value, metric, series, market, observation_id, attrs). Une valeur absente
    reste absente (RG05). Retourne {marche: {"points": [(date, valeur)], "metric",
    "daily", "data_origin"}}. Une source exclue de l'ETS (TikTok) donne {}.
    """
    if source_name in config.ETS_EXCLUDED_SOURCES:
        return {}
    rows = [r for r in rows if r.get("point_date") is not None]
    by_market = {}
    origin = None

    def add(market, d, v):
        by_market.setdefault(market, {}).setdefault(d, 0.0)
        by_market[market][d] += v

    if source_name == "google_trends":
        rows = [r for r in rows if not (r.get("attrs") or {}).get("partial")]
        rescaled = [r for r in rows if r["metric"] == "interest_rescaled" and r.get("value") is not None]
        metric = "interest_rescaled" if rescaled else "interest_raw"
        chosen = rescaled or [r for r in rows if r["metric"] == "interest_raw" and r.get("value") is not None]
        for r in _latest_by_key(chosen, lambda r: (r["market"], r.get("series"), r["point_date"])):
            # pytrends date les semaines au dimanche : rattachement au lundi suivant
            d = r["point_date"]
            d = d + timedelta(days=1) if d.weekday() == 6 else d - timedelta(days=d.weekday())
            add(r["market"], d, float(r["value"]))
    elif source_name in ("open_food_facts", "open_beauty_facts"):
        # Un point par produit ajoute : comptage par semaine (evenements epars)
        metric = "products_added_per_week"
        for r in _latest_by_key(rows, lambda r: r.get("series")):
            d = r["point_date"] - timedelta(days=r["point_date"].weekday())
            add(r["market"], d, 1.0)
    elif source_name == "rss_trade_press":
        metric = "matched_articles_per_day"
        matched = [r for r in rows if (r.get("attrs") or {}).get("matched")]
        for r in _latest_by_key(matched, lambda r: ((r.get("attrs") or {}).get("link"), r.get("series"))):
            add(r["market"], r["point_date"], 1.0)
    else:
        wanted = {"wikipedia_pageviews": "pageviews", "gdelt": "article_volume", "openalex": "publications",
                  "youtube": "videos_published", "pinterest_trends": "pinterest_interest",
                  "fragrance_seed": "signal_volume", "csv_import": "units"}.get(source_name)
        metric = wanted or "value"
        chosen = [r for r in rows if r["metric"] == metric and r.get("value") is not None]
        for r in _latest_by_key(chosen, lambda r: (r["market"], r.get("series"), r["point_date"])):
            add(r["market"], r["point_date"], float(r["value"]))
    for r in rows:
        origin = (r.get("attrs") or {}).get("data_origin") or origin
    daily = source_name in config.ETS_DAILY_SOURCES
    return {m: {"points": sorted(pts.items()), "metric": metric, "daily": daily, "data_origin": origin or "reel"}
            for m, pts in by_market.items() if pts}


def ets_windows(points, daily, end_date):
    """
    Fenetres consecutives sans chevauchement, de la plus ancienne a la plus
    recente, la derniere se termine a end_date. Quotidien : ETS_WINDOW_DAYS jours
    (un jour sans donnee reste absent, jamais 0). Hebdomadaire (RG42) :
    ETS_WINDOW_POINTS_WEEKLY semaines calendaires, et non N points, pour qu'une
    semaine manquante n'etire pas la fenetre ; une fenetre de moins de
    ETS_WINDOW_MIN_POINTS_WEEKLY points est ignoree.
    Retourne une liste de (fin de fenetre, [valeurs]).
    """
    pts = sorted(((d, v) for d, v in points if d <= end_date and v is not None), key=lambda p: p[0])
    if not pts:
        return []
    if daily:
        span, min_points = config.ETS_WINDOW_DAYS, 1
    else:
        span, min_points = 7 * config.ETS_WINDOW_POINTS_WEEKLY, config.ETS_WINDOW_MIN_POINTS_WEEKLY
    first = pts[0][0]
    out = []
    end = end_date
    while end >= first:
        start = end - timedelta(days=span - 1)
        vals = [v for d, v in pts if start <= d <= end]
        if len(vals) >= min_points:
            out.append((end, vals))
        end = start - timedelta(days=1)
    return out[::-1]


def ets_eps(history_points):
    """eps = ETS_EPS_PCT pour cent de la mediane historique (repli sur la moyenne, puis 1e-6)."""
    arr = np.asarray(history_points, dtype=float)
    base = float(np.median(arr)) if arr.size else 0.0
    if base <= 0 and arr.size:
        base = float(np.mean(np.abs(arr)))
    return max(base * config.ETS_EPS_PCT / 100.0, 1e-6)


def ets_growth(p_now, p_before, eps):
    """G = (P_t - P_t-1) / (P_t-1 + eps). Exemple B Google du PDF : (70 - 40) / 40 = 0,75."""
    return (p_now - p_before) / (p_before + eps)


def ets_concentration(values):
    """C = (N x somme(q^2) - 1) / (N - 1), q = x / somme(x). C = 0 si tout est nul ou N < 2."""
    arr = np.asarray(values, dtype=float)
    total = float(arr.sum())
    n = arr.size
    if n < 2 or total == 0:
        return 0.0
    q = arr / total
    return float((n * float((q ** 2).sum()) - 1) / (n - 1))


def ets_indicators(windows, eps=None):
    """
    Indicateurs bruts de la derniere fenetre. windows : listes de valeurs, de la
    plus ancienne a la plus recente (au moins 3). Historique = toutes les fenetres
    precedentes, la fenetre evaluee en est exclue.
    """
    cur, prev = list(windows[-1]), list(windows[-2])
    hist_windows = windows[:-1]
    hist_points = [v for w in hist_windows for v in w]
    eps = ets_eps(hist_points) if eps is None else eps
    means = [float(np.mean(w)) for w in windows]
    p_t, p_1, p_2 = means[-1], means[-2], means[-3]
    g = ets_growth(p_t, p_1, eps)
    g_prev = ets_growth(p_1, p_2, eps)
    q75 = float(np.percentile(hist_points, config.ETS_R_QUANTILE))
    r = sum(1 for v in cur if v > q75) / len(cur)
    hist_means = np.asarray(means[:-1], dtype=float)
    z = (p_t - float(hist_means.mean())) / (float(hist_means.std()) + eps)
    hp = np.asarray(hist_points, dtype=float)
    i = (max(cur) - float(hp.mean())) / (float(hp.std()) + eps)
    seq = [prev[-1]] + cur
    v = max([0.0] + [(b - a) / (a + eps) for a, b in zip(seq[:-1], seq[1:])])
    return {"G": g, "A": g - g_prev, "R": r, "Z": z, "I": i, "V": v, "C": ets_concentration(cur),
            "P": p_t, "P_prev": p_1, "eps": eps, "n_points": len(cur)}


def tanh_k(positive_values):
    """k = arctanh(0,9) / Q90(X+), quantile sur les valeurs strictement positives. None si aucune."""
    pos = [float(x) for x in positive_values if x is not None and x > 0]
    if not pos:
        return None
    q = float(np.percentile(pos, config.ETS_TANH_QUANTILE))
    return math.atanh(config.ETS_TANH_TARGET) / q if q > 0 else None


def tanh_normalize(x, k):
    """X* = tanh(k x max(0, X)). Exemple du PDF : Q90 = 1,5, k = 0,9815, G = 0,75 donne G* = 0,627."""
    if x is None or k is None:
        return None
    return math.tanh(k * max(0.0, x))


def ets_normalized(raw, ks):
    """Indicateurs normalises et bz = 0,4 I* + 0,5 V* + 0,1 C (jamais nomme B)."""
    norm = {x + "*": tanh_normalize(raw[x], ks.get(x)) for x in ETS_TANH_INDICATORS}
    w = config.ETS_BZ_WEIGHTS
    parts = [norm["I*"], norm["V*"], raw["C"]]
    bz = None if any(p is None for p in parts) else w["I"] * parts[0] + w["V"] * parts[1] + w["C"] * parts[2]
    return {"G*": norm["G*"], "A*": norm["A*"], "R": raw["R"], "Z*": norm["Z*"], "I*": norm["I*"], "V*": norm["V*"],
            "C": raw["C"], "bz": bz}


def ets_compose(components, weights):
    """
    ETS = 100 x (w1 G* + w2 A* + w3 R + w4 Z* + w5 bz). Retourne (ets, contributions)
    ou la somme des contributions egale l'ETS (RG31). Exemple du PDF : 69,385.
    """
    keys = {"G": "G*", "A": "A*", "R": "R", "Z": "Z*", "bz": "bz"}
    contrib = []
    for name in ETS_COMPONENTS:
        value = components.get(keys[name])
        if value is None:
            return None, []
        contrib.append({"indicator": keys[name], "weight": float(weights[name]), "value": float(value),
                        "points": 100.0 * float(weights[name]) * float(value)})
    return sum(c["points"] for c in contrib), contrib


def critic_weights(vectors):
    """
    CRITIC : C_j = sigma_j x somme_l (1 - rho_jl), w_j = C_j / somme C. vectors :
    liste de dicts G*, A*, R, Z*, bz. None si la dispersion est nulle partout.
    """
    keys = ["G*", "A*", "R", "Z*", "bz"]
    mat = np.asarray([[v[k] for k in keys] for v in vectors], dtype=float)
    sd = mat.std(axis=0)
    if mat.shape[0] < 2 or float(sd.sum()) == 0:
        return None
    with np.errstate(invalid="ignore", divide="ignore"):
        rho = np.corrcoef(mat, rowvar=False)
    rho = np.nan_to_num(rho, nan=0.0)
    c = sd * (1 - rho).sum(axis=1)
    if float(c.sum()) <= 0:
        return None
    return {name: float(x) for name, x in zip(ETS_COMPONENTS, c / c.sum())}


def ets_history_vectors(windows):
    """Indicateurs bruts calcules a chaque fenetre de l'historique ayant au moins 3 fenetres precedentes."""
    out = []
    for t in range(3, len(windows)):
        out.append(ets_indicators(windows[:t + 1]))
    return out


def calibrate_source(series_windows):
    """
    run.py ets-calibrate : k par indicateur et poids CRITIC d'une source, sur
    toutes ses series (tendances x marches). Sous ETS_MIN_WINDOWS fenetres :
    poids par defaut et flag calibration_par_defaut.
    """
    raws = [r for wins in series_windows for r in ets_history_vectors(wins)]
    ks = {x: tanh_k([r[x] for r in raws]) for x in ETS_TANH_INDICATORS}
    vectors = []
    for r in raws:
        n = ets_normalized(r, ks)
        if all(n[k] is not None for k in ("G*", "A*", "R", "Z*", "bz")):
            vectors.append(n)
    weights = critic_weights(vectors) if len(vectors) >= config.ETS_MIN_WINDOWS else None
    flags = [] if weights else ["calibration_par_defaut"]
    return {"k": ks, "weights": weights or dict(config.ETS_DEFAULT_WEIGHTS), "n_windows": len(vectors),
            "flags": flags}


def ets_for_series(points, daily, end_date, calibration=None, deseasonalize_weekly=True):
    """
    ETS d'une serie (une source, une tendance, un marche) a la fenetre finissant
    a end_date. calibration : {"k", "weights"} fige par ets-calibrate, sinon k sur
    l'historique de la serie et poids par defaut (flags). Moins de ETS_MIN_WINDOWS
    fenetres d'historique : ets None et historique_insuffisant, jamais 0 (RG05).
    """
    flags = []
    values = [(d, v) for d, v in points if d <= end_date and v is not None]
    interpolated = 0
    if not daily and deseasonalize_weekly and values:
        # RG23b : saison estimee sur le calendrier hebdomadaire complet, seuls les points observes sont corriges
        adjusted, _resid, season = deseasonalize([v for _d, v in values], [d for d, _v in values])
        interpolated = season.get("semaines_interpolees") or 0
        if season.get("method") == "STL":
            values = [(d, max(0.0, a)) for (d, _v), a in zip(values, adjusted)]
            flags.append("desaisonnalise")
        elif season.get("seasonality_unknown"):
            flags.append("seasonality_unknown")
        if interpolated:
            flags.append("semaines_interpolees")
    else:
        flags.append("seasonality_unknown")
    wins = ets_windows(values, daily, end_date)
    if len(wins) - 1 < config.ETS_MIN_WINDOWS:
        return {"ets": None, "status": "historique_insuffisant", "flags": flags + ["historique_insuffisant"],
                "indicators": {"n_windows_history": max(0, len(wins) - 1), "semaines_interpolees": interpolated},
                "contributions": [], "window_end": None}
    lists = [w for _end, w in wins]
    raw = ets_indicators(lists)
    if calibration and calibration.get("k"):
        ks = calibration["k"]
        weights = calibration.get("weights") or dict(config.ETS_DEFAULT_WEIGHTS)
        if calibration.get("default_weights"):
            flags.append("calibration_par_defaut")
    else:
        hist = ets_history_vectors(lists[:-1])
        ks = {x: tanh_k([h[x] for h in hist]) for x in ETS_TANH_INDICATORS}
        weights = dict(config.ETS_DEFAULT_WEIGHTS)
        flags += ["calibration_par_defaut", "k_historique_serie"]
    # Indicateur sans valeur positive dans l'historique : k inconnu, l'indicateur vaut 0 et le flag le dit
    for x in ETS_TANH_INDICATORS:
        if ks.get(x) is None:
            ks = {**ks, x: math.atanh(config.ETS_TANH_TARGET)}
            flags.append("k_par_defaut_" + x)
    norm = ets_normalized(raw, ks)
    ets, contrib = ets_compose(norm, weights)
    return {"ets": ets, "status": "ok", "flags": sorted(set(flags)), "window_end": wins[-1][0],
            "indicators": {"raw": raw, "normalized": norm, "k": ks, "weights": weights,
                           "n_windows_history": len(wins) - 1, "semaines_interpolees": interpolated},
            "contributions": contrib}


def ets_adaptive(ets_by_source, theta=None, gamma=None):
    """
    Comparateur ets_adaptive (run.py backtest seulement, jamais pour le classement, RG42.7).
    w_s = theta_s exp(-gamma D_s) / somme, D_s = max(0, x_s - mediane(x)), x = ETS / 100.
    Exemple du PDF : 15 et 95 donnent 21,65, 69,385 et 80 donnent 73,85.
    """
    items = [(s, v) for s, v in ets_by_source.items() if v is not None]
    if not items:
        return None, {}
    gamma = config.ETS_ADAPTIVE_GAMMA if gamma is None else gamma
    theta = theta or {s: 1.0 / len(items) for s, _v in items}
    xs = np.asarray([v / 100.0 for _s, v in items], dtype=float)
    med = float(np.median(xs))
    raw = {s: theta[s] * math.exp(-gamma * max(0.0, x - med)) for (s, _v), x in zip(items, xs)}
    total = sum(raw.values())
    weights = {s: w / total for s, w in raw.items()}
    return sum(weights[s] * v for s, v in items), weights


# ===========================================================================
# Section : prevision (RG45, remplace RG19)
# Lissage exponentiel amorti (statsmodels), intervalle P10 a P90 par bootstrap
# des residus, pic logistique (scipy) en fourchette, duree en part des scenarios
# simules, fiabilite par backtest a origine glissante contre la baseline naive
# saisonniere (MASE). Mention obligatoire "projection statistique". Une
# projection ne declenche jamais d'alerte.
# ===========================================================================


def weekly_series(points):
    """Points (date, valeur) vers une serie hebdomadaire (lundi, somme). Une semaine sans point reste absente."""
    by_week = {}
    for d, v in points:
        if v is None:
            continue
        w = d - timedelta(days=d.weekday())
        by_week[w] = by_week.get(w, 0.0) + float(v)
    weeks = sorted(by_week)
    return weeks, [by_week[w] for w in weeks]


def _damped_fit(values):
    """Lissage exponentiel a tendance amortie. Retourne (fonction de prevision, residus)."""
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    import warnings

    arr = np.asarray(values, dtype=float)
    if arr.size < 10 or float(np.ptp(arr)) == 0:
        level = float(arr[-1]) if arr.size else 0.0
        return (lambda h: np.full(h, level)), np.zeros(max(arr.size, 1))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fit = ExponentialSmoothing(arr, trend="add", damped_trend=True, initialization_method="estimated").fit()
    return (lambda h: np.asarray(fit.forecast(h), dtype=float)), np.asarray(fit.resid, dtype=float)


def simulate_paths(values, horizon, n=None, seed=None):
    """Scenarios : prevision centrale plus erreurs tirees dans les residus et cumulees (bootstrap des residus)."""
    n = config.FORECAST_BOOTSTRAP_N if n is None else n
    forecast, resid = _damped_fit(values)
    center = forecast(horizon)
    rng = np.random.default_rng(config.FORECAST_SEED if seed is None else seed)
    resid = resid[np.isfinite(resid)]
    if resid.size == 0:
        resid = np.zeros(1)
    draws = rng.choice(resid, size=(n, horizon), replace=True).cumsum(axis=1)
    return center, np.maximum(center + draws, 0.0)


def naive_seasonal(values, horizon, period=None):
    """Baseline naive saisonniere : meme semaine un an plus tot, sinon derniere valeur."""
    period = period or config.SEASONAL_PERIOD
    if len(values) >= period:
        return np.array([values[len(values) - period + (k % period)] for k in range(horizon)], dtype=float)
    return np.full(horizon, float(values[-1]))


def _mase_scale(train, period=None):
    """Echelle du MASE : erreur moyenne de la baseline naive saisonniere sur l'apprentissage, repli sur l'ordre 1."""
    period = period or config.SEASONAL_PERIOD
    arr = np.asarray(train, dtype=float)
    for m in ([period] if arr.size > period else []) + [1]:
        diffs = np.abs(arr[m:] - arr[:-m])
        scale = float(diffs.mean()) if diffs.size else 0.0
        if scale > 1e-9:
            return scale
    return None


def rolling_backtest(values, horizons=None, max_origins=None):
    """
    Origines hebdomadaires glissantes. Pour chaque horizon : MASE du modele, MASE
    de la baseline naive saisonniere et couverture de l'intervalle a 80 pour cent.
    """
    horizons = horizons or config.FORECAST_BACKTEST_HORIZONS
    max_origins = max_origins or config.FORECAST_BACKTEST_MAX_ORIGINS
    out = {}
    for h in horizons:
        model, base, cover = [], [], []
        last_cut = len(values) - h
        for cut in range(max(config.FORECAST_MIN_WEEKS, last_cut - max_origins + 1), last_cut + 1):
            train, future = values[:cut], np.asarray(values[cut:cut + h], dtype=float)
            scale = _mase_scale(train)
            if scale is None:
                continue
            forecast, resid = _damped_fit(train)
            fc = forecast(h)
            sd = float(np.std(resid)) if resid.size else 0.0
            half = 1.2816 * sd * np.sqrt(np.arange(1, h + 1))
            model.append(float(np.mean(np.abs(fc - future))) / scale)
            base.append(float(np.mean(np.abs(naive_seasonal(train, h) - future))) / scale)
            cover.extend(((future >= fc - half) & (future <= fc + half)).tolist())
        out[str(h)] = {"origins": len(model),
                       "mase": float(np.median(model)) if model else None,
                       "mase_baseline": float(np.median(base)) if base else None,
                       "coverage_80": float(np.mean(cover)) if cover else None}
    return out


def reliability_label(mase, mase_baseline, coverage):
    """
    RG45 : non_fiable si la projection ne bat pas la baseline, haute si MASE <= 0,8
    et couverture entre 70 et 90 pour cent, moyenne si MASE <= 1, faible sinon.
    """
    p = config.FORECAST_RELIABILITY
    if mase is None or mase_baseline is None:
        return "non_disponible"
    if mase >= mase_baseline:
        return "non_fiable"
    if mase <= p["haute_mase"] and coverage is not None and p["coverage_min"] <= coverage <= p["coverage_max"]:
        return "haute"
    if mase <= p["moyenne_mase"]:
        return "moyenne"
    return "faible"


def pooled_reliability(backtests):
    """Fiabilite sur toutes les series disponibles : medianes des MASE et des couvertures."""
    mases, bases, covs = [], [], []
    for bt in backtests:
        for h in bt.values():
            if h["mase"] is not None:
                mases.append(h["mase"])
                bases.append(h["mase_baseline"])
            if h["coverage_80"] is not None:
                covs.append(h["coverage_80"])
    mase = float(np.median(mases)) if mases else None
    base = float(np.median(bases)) if bases else None
    cov = float(np.median(covs)) if covs else None
    return {"label": reliability_label(mase, base, cov), "mase": mase, "mase_baseline": base, "coverage_80": cov,
            "series": len(backtests)}


def _logistic(t, top, rate, mid, floor):
    return floor + top / (1 + np.exp(-rate * (t - mid)))


def growth_phase(values):
    """Phase de croissance : du minimum de l'historique a la fin, si la serie monte depuis."""
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return np.asarray([]), 0
    start = int(np.argmin(arr))
    return arr[start:], start


def peak_estimate(values, weeks, current_level, n_boot=None, seed=None):
    """
    Pic par ajustement logistique sur la phase de croissance. Plateau et date de
    pic (95 pour cent du plateau) en fourchettes par bootstrap, jamais une date
    unique. non_estimable : moins de PEAK_MIN_GROWTH_WEEKS semaines de croissance,
    ajustement non convergent, ou borne haute du plateau au-dela de PEAK_MAX_RATIO
    fois le niveau actuel. Dans ce cas aucun chiffre de pic.
    """
    from scipy.optimize import curve_fit
    import warnings

    phase, start = growth_phase(values)
    if phase.size < config.PEAK_MIN_GROWTH_WEEKS:
        return {"peak_status": "non_estimable", "reason": "moins de " + str(config.PEAK_MIN_GROWTH_WEEKS)
                + " semaines de croissance"}
    t = np.arange(phase.size, dtype=float)
    floor = float(phase.min())
    p0 = [max(float(phase.max()) - floor, 1e-3), 0.2, float(phase.size) / 2]

    def fit(y):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            params, _cov = curve_fit(lambda x, a, b, c: _logistic(x, a, b, c, floor), t, y, p0=p0, maxfev=4000,
                                     bounds=([0, 1e-4, -5 * phase.size], [np.inf, 5, 10 * phase.size]))
        return params

    try:
        top, rate, mid = fit(phase)
    except (RuntimeError, ValueError):
        return {"peak_status": "non_estimable", "reason": "ajustement logistique non convergent"}
    fitted = _logistic(t, top, rate, mid, floor)
    resid = phase - fitted
    rng = np.random.default_rng(config.FORECAST_SEED if seed is None else seed)
    plateaus, peak_t = [], []
    for _ in range(n_boot or max(20, config.FORECAST_BOOTSTRAP_N // 4)):
        try:
            a, b, c = fit(fitted + rng.choice(resid, size=resid.size, replace=True))
        except (RuntimeError, ValueError):
            continue
        plateaus.append(floor + a)
        peak_t.append(c + math.log(19) / b)
    if len(plateaus) < 5:
        return {"peak_status": "non_estimable", "reason": "ajustement logistique non convergent"}
    lo, hi = (float(np.percentile(plateaus, q)) for q in config.FORECAST_PERCENTILES)
    if current_level and hi > config.PEAK_MAX_RATIO * current_level:
        return {"peak_status": "non_estimable", "reason": "borne haute du plateau au-dela de "
                + str(config.PEAK_MAX_RATIO) + " fois le niveau actuel"}
    t_lo, t_hi = (float(np.percentile(peak_t, q)) for q in config.FORECAST_PERCENTILES)
    origin = weeks[start]
    return {"peak_status": "estime",
            "plateau_relative": {"low": lo / current_level if current_level else None,
                                 "high": hi / current_level if current_level else None},
            "peak_weeks_range": [(origin + timedelta(weeks=int(round(t_lo)))).isoformat(),
                                 (origin + timedelta(weeks=int(round(t_hi)))).isoformat()]}


def forecast_series(values, weeks, n_boot=None, seed=None):
    """
    RG45 : projection d'une serie hebdomadaire (deja choisie et desaisonnalisee si
    applicable). Niveaux attendus relatifs au niveau actuel (moyenne des 4
    dernieres semaines), horizons FORECAST_HORIZONS, direction d'apres
    l'intervalle a FORECAST_DIRECTION_HORIZON semaines, duree en part des
    scenarios simules au-dessus du niveau de base historique plus 1 MAD.
    Saison estimee sur le calendrier hebdomadaire complet (RG23b) : les semaines
    interpolees ne servent qu'a la STL et ne sont jamais projetees comme donnees.
    """
    label = config.FORECAST_LABEL
    if len(values) < config.FORECAST_MIN_WEEKS:
        return {"label": label, "status": "non_disponible",
                "reason": "moins de " + str(config.FORECAST_MIN_WEEKS) + " semaines d'historique"}
    adjusted, _resid, season = deseasonalize(values, weeks)
    flags = []
    if season.get("seasonality_unknown"):
        flags.append("seasonality_unknown")
    if season.get("semaines_interpolees"):
        flags.append("semaines_interpolees")
    series = [max(0.0, v) for v in adjusted]
    current = float(np.mean(series[-4:]))
    horizon = max(config.FORECAST_HORIZONS)
    center, paths = simulate_paths(series, horizon, n_boot, seed)
    lo_q, hi_q = config.FORECAST_PERCENTILES
    horizons = {}
    for h in config.FORECAST_HORIZONS:
        col = paths[:, h - 1]
        rel = (lambda x: None if current <= 0 else round(float(x) / current, 4))
        horizons[str(h)] = {"expected_relative": rel(np.median(col)), "p10_relative": rel(np.percentile(col, lo_q)),
                            "p90_relative": rel(np.percentile(col, hi_q))}
    d = horizons[str(config.FORECAST_DIRECTION_HORIZON)]
    if d["p10_relative"] is None:
        direction = None
    elif d["p10_relative"] > 1:
        direction = "hausse"
    elif d["p90_relative"] < 1:
        direction = "declin"
    else:
        direction = "plateau"
    base = float(np.median(series)) + mad(series)
    share = float(np.mean(paths[:, config.FORECAST_DIRECTION_HORIZON - 1] > base))
    return {"label": label, "status": "ok", "current_level": current, "seasonality": season.get("method"),
            "flags": flags, "semaines_interpolees": season.get("semaines_interpolees") or 0,
            "horizons": horizons, "direction": direction,
            "duration": {"share_of_simulated_scenarios_above_base": round(share, 4),
                         "horizon_weeks": config.FORECAST_DIRECTION_HORIZON,
                         "label": "part des scénarios simulés", "base_level": round(base, 4)},
            "peak": peak_estimate(series, weeks, current, seed=seed),
            "backtest": rolling_backtest(series)}


# ===========================================================================
# Section : radar de candidats (RG44, remplace RG28)
# Generateurs : requetes montantes Google Trends, croissance du nombre de
# produits par ingredient, label et categorie (Open Food Facts, Open Beauty
# Facts), mots-cles en croissance Pinterest, hashtags new_to_top100 TikTok.
# Un candidat est ensuite score par exactement les memes calculs qu'une tendance.
# ===========================================================================


def load_stoplist(path=None):
    """Marques et mots generiques exclus du radar (data/seed/radar_stoplist.txt, une entree par ligne)."""
    from pathlib import Path

    p = Path(path or config.RADAR_STOPLIST_PATH)
    if not p.exists():
        return set()
    out = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(normalize_term(line))
    return out


def _singular(word):
    """Pluriel simple : retire un s ou un x final (mots de plus de 3 lettres, hors ss)."""
    if len(word) > 3 and word[-1] in "sx" and not word.endswith("ss"):
        return word[:-1]
    return word


def normalize_term(term):
    """Minuscules, accents et # retires, prefixe de langue Open Facts retire, pluriel simple."""
    import unicodedata

    text_value = str(term or "")
    if re.match(r"^[a-z]{2}:", text_value):
        text_value = text_value[3:]
    text_value = unicodedata.normalize("NFKD", text_value).encode("ascii", "ignore").decode("ascii").lower()
    text_value = re.sub(r"[#_\-]+", " ", text_value)
    text_value = re.sub(r"[^a-z0-9 ]+", " ", text_value)
    return " ".join(_singular(w) for w in text_value.split())


def facts_growth_candidates(products, as_of, sector):
    """
    Croissance du nombre de produits par ingredient, label et categorie : 26
    dernieres semaines contre les 26 precedentes. products : dicts (date,
    labels_tags, categories_tags, ingredients_tags). Retourne des candidats bruts.
    """
    n = config.RADAR_FACTS_WEEKS
    recent_start = as_of - timedelta(weeks=n)
    base_start = recent_start - timedelta(weeks=n)
    recent, base = {}, {}
    for p in products:
        d = p.get("date")
        if d is None or d <= base_start or d > as_of:
            continue
        target = recent if d > recent_start else base
        tags = set()
        for key in ("labels_tags", "categories_tags", "ingredients_tags"):
            tags |= {normalize_term(t) for t in (p.get(key) or [])}
        for t in tags:
            if t:
                target[t] = target.get(t, 0) + 1
    out = []
    for term, count in recent.items():
        before = base.get(term, 0)
        if count < config.RADAR_FACTS_MIN_PRODUCTS:
            continue
        growth = (count - before) / before if before else None
        if growth is not None and growth < config.RADAR_FACTS_MIN_GROWTH:
            continue
        out.append({"term": term, "sector": sector, "generator": "open_facts_croissance", "recent": count,
                    "baseline": before, "growth": growth})
    return out


def display_term(term):
    """RG44 : terme d'origine pour l'affichage (prefixe de langue Open Facts, # et _ retires ; casse et accents gardes)."""
    text_value = str(term or "").strip()
    if re.match(r"^[a-z]{2}:", text_value):
        text_value = text_value[3:]
    return " ".join(text_value.lstrip("#").replace("_", " ").split())


def _radar_rank(c):
    """
    RG44 : 1) nouveautes (pas de base, croissance inconnue) avec un volume recent
    d'au moins RADAR_NEW_MIN_RECENT, par volume ; 2) termes a croissance mesuree,
    par croissance ; 3) nouveautes a faible volume.
    """
    if c["growth"] is None:
        if c["recent"] >= config.RADAR_NEW_MIN_RECENT:
            return (0, -c["recent"], 0, c["term"])
        return (2, -c["recent"], 0, c["term"])
    return (1, -c["growth"], -c["recent"], c["term"])


def is_noise_query(term):
    """RG58 : requetes de lieu, de service et d'alerte, sport et politique (terme normalise)."""
    padded = " " + term + " "
    if any(re.search(p, term) for p in config.DISCOVERY_EXCLUDE_PATTERNS):
        return True
    return any(" " + normalize_term(w) + " " in padded for w in config.DISCOVERY_EXCLUDE_TERMS)


def load_excluded_ingredients(path=None):
    """RG66 : (termes normalises, motifs) a ne jamais proposer, lus dans un fichier modifiable."""
    p = Path(path or config.DISCOVERY_EXCLUDED_INGREDIENTS_PATH)
    if not p.exists():
        return set(), []
    data = json.loads(p.read_text(encoding="utf-8"))
    terms = {normalize_term(t) for group in data.get("termes", {}).values() for t in group}
    return terms - {""}, [re.compile(m) for m in data.get("motifs", [])]


def is_excluded_ingredient(term, rules):
    """RG66 : comparaison sur le terme normalise entier, jamais sur un morceau."""
    terms, patterns = rules
    return term in terms or any(p.fullmatch(term) for p in patterns)


def is_other_subject(context):
    """RG58 : la description designe une personne, une oeuvre, une organisation ou un lieu."""
    text_value = normalize_term(context)
    return any(re.search(p, text_value) for p in config.DISCOVERY_CONTEXT_EXCLUDE_PATTERNS)


def radar_candidates(raw_candidates, known_terms, stoplist):
    """
    Normalisation, exclusion (stoplist), dedoublonnage contre les tendances
    suivies et entre candidats. Secteur venu de la source, sinon a_classer.
    term = forme normalisee (dedoublonnage), display_term = terme d'origine de la
    premiere occurrence, a afficher (newsletters). Ordre : voir _radar_rank ;
    nouveau = vrai pour un terme sans base classe en tete.
    """
    known = {normalize_term(k) for k in known_terms if k}
    merged = {}
    for c in raw_candidates:
        term = normalize_term(c.get("term"))
        if not term or len(term) < 3 or term in stoplist or any(w in stoplist for w in term.split()):
            continue
        if term in known or is_noise_query(term):
            continue
        sector = c.get("sector") or config.RADAR_UNCLASSIFIED
        cur = merged.get(term)
        if cur is None:
            merged[term] = {"term": term, "display_term": display_term(c.get("term")) or term,
                            "sector": sector, "generators": {c.get("generator")},
                            "recent": c.get("recent") or 0, "baseline": c.get("baseline") or 0,
                            "growth": c.get("growth")}
        else:
            cur["generators"].add(c.get("generator"))
            if cur["sector"] == config.RADAR_UNCLASSIFIED:
                cur["sector"] = sector
            cur["recent"] = max(cur["recent"], c.get("recent") or 0)
            if c.get("growth") is not None and (cur["growth"] is None or c["growth"] > cur["growth"]):
                cur["growth"] = c["growth"]
    out = [{**c, "generators": sorted(g for g in c["generators"] if g),
            "nouveau": c["growth"] is None and c["recent"] >= config.RADAR_NEW_MIN_RECENT} for c in merged.values()]
    out.sort(key=_radar_rank)
    return out


# ===========================================================================
# Section : idees genetiques creatives (RG46). SECTION ISOLEE.
# Objectif : proposer des combinaisons exploratoires qui elargissent l'horizon
# des commerciaux. Cet algorithme ne detecte pas les tendances, ne calibre
# aucun poids ni seuil (RG20), ne produit aucun score officiel ni alerte.
# Aucun import de scoring.py ici. Graine deterministe : semaine ISO + secteur.
# Chaque idee porte la mention IDEA_MENTION.
# ===========================================================================

GENE_KEYS = ["a", "b", "format", "claim", "market"]


def load_components(path=None):
    """Catalogue data/seed/components.json : ingredients, notes, formats et claims neutres par secteur."""
    import json
    from pathlib import Path

    p = Path(path or config.COMPONENTS_PATH)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"sectors": {}, "forbidden_claims": []}


def idea_seed(iso_week, sector):
    """Graine deterministe derivee de la semaine ISO et du secteur (rejouable)."""
    import hashlib

    return int(hashlib.sha256((iso_week + "|" + sector).encode("utf-8")).hexdigest()[:8], 16)


def allowed_pools(pools, stoplist, forbidden_claims):
    """Retire une seule fois les marques (stoplist) et les claims reglementes ou de sante des listes de genes."""
    forbidden = [normalize_term(f) for f in forbidden_claims]
    return {"components": {c for c in pools["components"] if normalize_term(c) not in stoplist},
            "formats": set(pools["formats"]),
            "claims": {c for c in pools["claims"] if not any(f and f in normalize_term(c) for f in forbidden)},
            "markets": set(pools["markets"])}


def idea_constraints_ok(ind, allowed):
    """Contraintes strictes avant toute fitness : composants connus et distincts, marques et claims interdits exclus."""
    if ind["a"] is None or ind["a"] == ind["b"]:
        return False
    if ind["a"] not in allowed["components"] or (ind["b"] is not None and ind["b"] not in allowed["components"]):
        return False
    if ind["format"] not in allowed["formats"] or ind["market"] not in allowed["markets"]:
        return False
    return ind["claim"] is None or ind["claim"] in allowed["claims"]


def idea_fitness(ind, ctx):
    """
    Fitness multicritere ponderee par FITNESS_WEIGHTS : durabilite moyenne des
    composants (trend_scores), nouveaute (rarete de la paire dans Open Food et
    Beauty Facts, paire frequente exclue), coherence (co-occurrence minimale
    dans le secteur), adequation au secteur. None si la paire est deja frequente.
    Durabilite inconnue pour tous les composants : composante exclue (valeur
    None), poids restants renormalises (RG05) et flag durabilite_inconnue, jamais 0.
    Retourne (fitness, composantes, flags).
    """
    g = config.GENETIC
    comps = [c for c in (ind["a"], ind["b"]) if c is not None]
    dur = [ctx["durability"].get(c) for c in comps]
    known = [d / 100.0 for d in dur if d is not None]
    durab = float(np.mean(known)) if known else None
    pair = tuple(sorted(comps))
    pair_count = ctx["pair_counts"].get(pair, 0) if len(pair) == 2 else 0
    if pair_count >= g["pair_frequent_min"]:
        return None, {}, []
    novelty = 1.0 - pair_count / g["pair_frequent_min"] if len(pair) == 2 else 0.5
    occ = [ctx["term_counts"].get(c, 0) for c in comps]
    coherence = sum(1 for o in occ if o >= g["cooccurrence_min"]) / len(comps) if comps else 0.0
    in_sector = [c in ctx["sector_components"] for c in comps]
    fit = (sum(in_sector) / len(in_sector)) if in_sector else 0.0
    parts = {"durabilite": None if durab is None else round(durab, 4), "nouveaute": round(novelty, 4),
             "coherence": round(coherence, 4), "adequation": round(fit, 4)}
    flags = ["durabilite_inconnue"] if durab is None else []
    w = {k: v for k, v in config.FITNESS_WEIGHTS.items() if parts[k] is not None}
    return sum(w[k] * parts[k] for k in w) / sum(w.values()), parts, flags


def _distance(x, y):
    return sum(1 for k in GENE_KEYS if x[k] != y[k]) / len(GENE_KEYS)


def genetic_ideas(sector, iso_week, pools, ctx, stoplist=frozenset(), forbidden_claims=()):
    """
    Population GENETIC["population"], GENETIC["generations"] generations,
    selection par tournoi, croisement uniforme, mutation, elitisme et partage de
    fitness (diversite). Retourne le top GENETIC["top_n"] avec graine, generation,
    composantes de fitness, statut exploratoire et origine genetique.
    pools : components, formats, claims, markets (listes). ctx : durability,
    pair_counts, term_counts, sector_components.
    """
    import random

    g = config.GENETIC
    seed = idea_seed(iso_week, sector)
    rnd = random.Random(seed)
    allowed = allowed_pools(pools, stoplist, forbidden_claims)
    comps, formats = sorted(allowed["components"]), sorted(allowed["formats"])
    claims, markets = sorted(allowed["claims"]), sorted(allowed["markets"])
    if len(comps) < 2 or not formats or not markets:
        return []

    def gene(key):
        if key in ("a", "b"):
            return rnd.choice(comps + ([None] if key == "b" else []))
        if key == "format":
            return rnd.choice(formats)
        if key == "claim":
            return rnd.choice(claims + [None])
        return rnd.choice(markets)

    def random_ind():
        for _ in range(50):
            ind = {k: gene(k) for k in GENE_KEYS}
            if idea_constraints_ok(ind, allowed):
                return ind
        return None

    def evaluate(ind):
        if not idea_constraints_ok(ind, allowed):
            return None, {}, []
        return idea_fitness(ind, ctx)

    population = [i for i in (random_ind() for _ in range(g["population"])) if i]
    best = {}
    for generation in range(g["generations"]):
        scored = []
        for ind in population:
            fit, parts, fit_flags = evaluate(ind)
            if fit is None:
                continue
            key = tuple(ind[k] for k in GENE_KEYS)
            if key not in best or fit > best[key]["fitness"]:
                best[key] = {"individual": dict(ind), "fitness": fit, "components": parts, "flags": fit_flags,
                             "generation": generation}
            scored.append((ind, fit))
        if not scored:
            break
        # Partage de fitness : un individu entoure de voisins proches est penalise (diversite)
        shared = []
        for ind, fit in scored:
            niche = sum(max(0.0, 1 - _distance(ind, other) / g["sharing_radius"]) for other, _f in scored)
            shared.append((ind, fit / max(niche, 1.0)))
        shared.sort(key=lambda x: -x[1])
        nxt = [dict(ind) for ind, _f in shared[:g["elitism"]]]
        while len(nxt) < g["population"]:
            a = max(rnd.sample(shared, min(g["tournament"], len(shared))), key=lambda x: x[1])[0]
            b = max(rnd.sample(shared, min(g["tournament"], len(shared))), key=lambda x: x[1])[0]
            child = {k: (a[k] if rnd.random() < 0.5 else b[k]) for k in GENE_KEYS}
            for k in GENE_KEYS:
                if rnd.random() < g["mutation"]:
                    child[k] = gene(k)
            if idea_constraints_ok(child, allowed):
                nxt.append(child)
            else:
                repl = random_ind()
                if repl:
                    nxt.append(repl)
        population = nxt
    ranked = sorted(best.values(), key=lambda x: (-x["fitness"], str(sorted(x["individual"].items(), key=str))))
    out, kept = [], []
    for item in ranked:
        # Diversite du top : une idee qui ne differe que d'un gene d'une idee retenue est ecartee
        if any(_distance(item["individual"], k) <= 1 / len(GENE_KEYS) for k in kept):
            continue
        kept.append(item["individual"])
        out.append({**item, "seed": seed, "sector": sector, "iso_week": iso_week, "status": "exploratoire",
                    "origin": "genetique", "mention": config.IDEA_MENTION})
        if len(out) >= g["top_n"]:
            break
    return out


# ===========================================================================
# Section : inspiration inattendue (RG46, RG47), contrat 5. Ne depend pas de scoring.py.
# ===========================================================================

def choisir_inspiration(domaine, semaine_iso, candidats):
    """
    RG46, RG47 : choisit une piste creative venue d'un autre secteur que le domaine du lecteur. Graine deterministe : semaine ISO et domaine
    (idea_seed), donc le meme appel dans la meme semaine renvoie la meme idee. Utilise genetic_ideas, idea_fitness et idea_constraints_ok sans
    les modifier. candidats : dicts id, nom, secteur, lecture, score, confiance, notes, lieux, deja filtres (autre secteur, emergente ou plus,
    confiance au moins 50, non retiree). Retourne les faits de l'idee (jamais un score propre a l'idee) ou None.
    """
    import random

    donnees = load_components()
    catalogue = (donnees.get("sectors") or {}).get(config.SECTEUR_FRONT_VERS_BASE.get(domaine, domaine))
    if not candidats or not catalogue:
        return None
    graine = idea_seed(semaine_iso, domaine)
    ordre = sorted(candidats, key=lambda c: c["id"])
    depart = random.Random(graine).randrange(len(ordre))
    stoplist, interdits = load_stoplist(), donnees.get("forbidden_claims") or []
    for decalage in range(len(ordre)):
        c = ordre[(depart + decalage) % len(ordre)]
        # Contrat 5.2 regle 3 : on croise le profil aromatique de la tendance source avec les formats du secteur cible
        notes = [n for n in (c.get("notes") or []) if n]
        if len(notes) < 2:
            notes = notes + [c["nom"].lower()]
        pools = {"components": sorted(set(notes)), "formats": catalogue["formats"], "claims": catalogue.get("claims", []),
                 "markets": list(config.MARKETS)}
        ctx = {"durability": {n: c["score"] for n in notes}, "pair_counts": {}, "sector_components": set(notes),
               "term_counts": {x: config.GENETIC["cooccurrence_min"] for x in notes}}
        for idee in genetic_ideas(domaine, semaine_iso, pools, ctx, stoplist, interdits):
            ind = idee["individual"]
            utilisees = [x for x in (ind["a"], ind["b"]) if x]
            return {"domaine": domaine, "secteur_origine": c["secteur"], "tendance": {"id": c["id"], "nom": c["nom"], "secteur": c["secteur"]},
                    "notes": utilisees, "format": ind["format"], "graine": graine, "fitness": idee["fitness"],
                    "lieux_autorises": list(c.get("lieux") or [])}
    return None
