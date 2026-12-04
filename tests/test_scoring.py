"""
Tests des scores et du backtest, sans reseau.
"""

import json as _json
from datetime import date, timedelta

import pytest

import collect
import config
import conftest
import run as runner
import scoring


# ===========================================================================
# Section : ex test_scoring.py
# Tests des regles de scoring. Calcul pur, sans reseau.
# ===========================================================================

def _criteria(values):
    """values : nom -> valeur (0 a 1) ou None."""
    return {name: scoring.criterion(values.get(name), w) for name, w in config.DURABILITY_WEIGHTS.items()}


# ---------------------------------------------------------------------------
# RG04 et RG05 renormalisation
# ---------------------------------------------------------------------------


def test_les_cinq_poids_font_95():
    # Poids retenus : 25, 20, 20, 15, 15 (RG04)
    assert config.DURABILITY_WEIGHTS == {"persistance": 25, "regularite": 20, "diversite": 20,
                                         "diffusion": 15, "adoption_precoce": 15}
    assert sum(config.DURABILITY_WEIGHTS.values()) == 95


def test_renormalisation_par_la_somme_des_poids_disponibles():
    crit = _criteria({"persistance": 1.0, "regularite": 0.5, "diversite": None,
                      "diffusion": 0.4, "adoption_precoce": 0.0})
    score, missing, share = scoring.renormalize(crit)
    w = config.DURABILITY_WEIGHTS
    available = sum(w.values()) - w["diversite"]
    assert score == pytest.approx((w["persistance"] * 1 + w["regularite"] * 0.5 + w["diffusion"] * 0.4) / available * 100)
    assert missing == ["diversite"]
    assert share == pytest.approx(available / sum(w.values()))


def test_tous_criteres_disponibles_divise_par_95():
    crit = _criteria({k: 1.0 for k in config.DURABILITY_WEIGHTS})
    score, missing, share = scoring.renormalize(crit)
    assert score == pytest.approx(100)
    assert missing == []
    assert share == pytest.approx(1.0)


def test_critere_manquant_exclu_et_non_compte_comme_zero():
    base = {"persistance": 0.8, "regularite": 0.8, "diffusion": 0.8, "adoption_precoce": 0.8}
    with_none = scoring.durability_score(_criteria({**base, "diversite": None}))
    with_zero = scoring.durability_score(_criteria({**base, "diversite": 0.0}))
    assert with_none["score"] == pytest.approx(80)
    assert "diversite" in with_none["missing"]
    assert with_zero["score"] < with_none["score"]
    assert with_zero["missing"] == []


def test_aucun_critere_calculable_donne_none():
    result = scoring.durability_score(_criteria({}))
    assert result["score"] is None
    assert result["classification"] is None
    assert len(result["missing"]) == 5


# ---------------------------------------------------------------------------
# RG06 penalite
# ---------------------------------------------------------------------------


def test_penalite_soustraite_apres_renormalisation():
    crit = _criteria({"persistance": 1.0, "regularite": 0.5, "diversite": None,
                      "diffusion": 0.4, "adoption_precoce": 0.0})
    result = scoring.durability_score(crit, penalty=15)
    assert result["score"] == pytest.approx(41 / 75 * 100 - 15)
    # Poids 25/20/20/15/15 : 39,67, juste sous le seuil de 40 (avant : 46,33 et Weak Signal)
    assert result["classification"] == "Noise/Buzz"


def test_score_borne_a_zero_par_la_penalite():
    result = scoring.durability_score(_criteria({k: 0.05 for k in config.DURABILITY_WEIGHTS}), penalty=15)
    assert result["score"] == 0.0


def _spike_series():
    return [10.0] * 20 + [100.0] + [12.0] * 6


def test_pic_isole_detecte():
    is_spike, idx, detail = scoring.detect_isolated_spike(_spike_series())
    assert is_spike is True
    assert idx == 20
    assert detail["retention"] < config.EVENT_PENALTY["retention_max"]


def test_pic_suivi_de_retention_non_isole():
    series = [10.0] * 20 + [100.0] + [80.0] * 6
    assert scoring.detect_isolated_spike(series)[0] is False


def test_pic_trop_recent_non_juge():
    series = [10.0] * 20 + [100.0, 12.0]
    is_spike, _, detail = scoring.detect_isolated_spike(series)
    assert is_spike is False
    assert "retention" in detail["reason"]


def test_penalite_15_avec_evenement_5_sans_evenement_0_sans_pic():
    peak = date(2023, 12, 18)
    events = [{"event_date": date(2023, 12, 19), "event_label": "video virale"}]
    assert scoring.event_penalty(True, peak, events)[0] == 15
    assert scoring.event_penalty(True, peak, [])[0] == 5
    far = [{"event_date": peak + timedelta(days=90), "event_label": "autre"}]
    assert scoring.event_penalty(True, peak, far)[0] == 5
    assert scoring.event_penalty(False, peak, events)[0] == 0


# ---------------------------------------------------------------------------
# Seuils de classes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("score,label", [
    (0, "Noise/Buzz"), (39.99, "Noise/Buzz"), (40, "Weak Signal"), (59.99, "Weak Signal"),
    (60, "Emerging Trend"), (74.99, "Emerging Trend"), (75, "Validated Trend"),
    (89.99, "Validated Trend"), (90, "Accelerating Trend"), (100, "Accelerating Trend"),
])
def test_seuils_durability(score, label):
    assert scoring.classify(score, config.DURABILITY_CLASSES) == label


@pytest.mark.parametrize("score,label", [
    (49.99, "Low"), (50, "Potential"), (64.99, "Potential"), (65, "Strong"), (79.99, "Strong"), (80, "Priority"),
])
def test_seuils_fit(score, label):
    assert scoring.fit_level(score) == label


@pytest.mark.parametrize("score,label", [
    (54.99, "Low Priority"), (55, "Watchlist"), (69.99, "Watchlist"), (70, "Recommended"),
    (84.99, "Recommended"), (85, "High Priority"),
])
def test_seuils_opportunity(score, label):
    assert scoring.opportunity_level(score) == label


# ---------------------------------------------------------------------------
# RG11 Opportunity
# ---------------------------------------------------------------------------


def test_exemple_opportunity_78_92_88():
    score, missing = scoring.opportunity_score(78, 92, 88)
    assert score == pytest.approx(85.1)
    assert round(score, 1) == 85.1
    assert missing == []
    assert scoring.opportunity_level(score) == "High Priority"


def test_opportunity_valeur_non_arrondie():
    score, _ = scoring.opportunity_score(77.77, 91.11, 66.66)
    assert score == 0.45 * 77.77 + 0.40 * 91.11 + 0.15 * 66.66


def test_opportunity_timing_indisponible_renormalise():
    score, missing = scoring.opportunity_score(80, 70, None)
    assert missing == ["timing"]
    assert score == pytest.approx((0.45 * 80 + 0.40 * 70) / 0.85)


# ---------------------------------------------------------------------------
# RG13 alerte a quatre conditions
# ---------------------------------------------------------------------------


def test_alerte_si_quatre_conditions():
    status, snap = scoring.alert_decision(60, 65, 70, 70)
    assert status == "ALERT"
    assert all(c["ok"] for c in snap["conditions"].values())


@pytest.mark.parametrize("values", [(59.9, 80, 80, 80), (80, 64.9, 80, 80), (80, 80, 69.9, 80)])
def test_pas_alerte_si_condition_metier_manque(values):
    status, snap = scoring.alert_decision(*values)
    assert status is None


def test_confiance_insuffisante_donne_watchlist_et_message():
    status, snap = scoring.alert_decision(80, 80, 80, 69.9)
    assert status == "WATCHLIST"
    assert snap["message"] == "Opportunité détectée, preuves insuffisantes avant contact client."


def test_valeur_indisponible_ne_valide_pas_une_condition():
    status, _ = scoring.alert_decision(None, 80, 80, 80)
    assert status is None


# ---------------------------------------------------------------------------
# RG12 Confidence
# ---------------------------------------------------------------------------


def test_confiance_cas_bien_documente_environ_89():
    # 4 types, 52 semaines, 3 jours, marche couvert, 4 cas, client simule,
    # 1 critere manquant sur 5 pesant 20 (part disponible 75 sur 95)
    score, parts = scoring.confidence_score(4, 52, 3, True, 4, "simule", 75 / 95)
    assert score == pytest.approx(89, abs=1)


def test_confiance_cas_pauvre_environ_49():
    # 2 types, 20 semaines, 10 jours, marche non couvert, 0 cas, client simule, 40 % du poids manquant
    score, parts = scoring.confidence_score(2, 20, 10, False, 0, "simule", 0.6)
    assert score == pytest.approx(49, abs=1)


def test_fraicheur_decroissance_lineaire():
    assert scoring.freshness(7) == 1.0
    assert scoring.freshness(60) == 0.0
    assert scoring.freshness(33.5) == pytest.approx(0.5)


def test_poids_confiance_font_100():
    assert sum(config.CONFIDENCE_WEIGHTS.values()) == 100


# ---------------------------------------------------------------------------
# Criteres unitaires
# ---------------------------------------------------------------------------


def test_persistance_compte_les_semaines_consecutives_finales():
    values = [50.0] * 10 + [5.0] + [40.0] * 13
    value, detail = scoring.persistence(values, threshold=25, target_weeks=26)
    assert detail["streak_weeks"] == 13
    assert value == pytest.approx(0.5)


def test_regularite_indisponible_sous_12_semaines():
    assert scoring.regularity([10.0] * 11)[0] is None


def test_regularite_pente_positive_meilleure_que_negative():
    up = scoring.regularity([10 + i for i in range(30)])[0]
    down = scoring.regularity([40 - i for i in range(30)])[0]
    assert up > 0.5 > down


def test_diversite_hors_liste_ignoree():
    value, detail = scoring.diversity(["social", "reference_persistance"], ["social", "reference_persistance"])
    assert value == pytest.approx(0.25)
    assert detail["active_types"] == ["social"]


def test_diversite_indisponible_sans_source_comptee():
    assert scoring.diversity([], ["reference_persistance"])[0] is None


def test_diffusion_exclut_zz():
    value, detail = scoring.diffusion(["FR", "US", "ZZ"], None)
    assert detail["markets"] == ["FR", "US"]
    assert value == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# RG10 fenetre de tir toujours en intervalle
# ---------------------------------------------------------------------------



def _case(cid, delay, verified=True, url="https://exemple.org/source", sector="food_beverage", target="US"):
    return {"case_id": cid, "sector": sector, "target_market": target, "verified": verified,
            "source_url": url, "observed_delay_months": delay}


def test_fenetre_toujours_un_intervalle_jamais_une_date():
    for n in range(3, 9):
        cases = [_case("C" + str(i), 10 + 4 * i) for i in range(n)]
        w = scoring.analog_window(cases, "food_beverage")
        assert w["low"] is not None and w["high"] is not None
        assert w["low"] < w["high"]
        assert w["count"] == n
        assert set(w) >= {"low", "high", "count", "case_ids", "confidence_level"}


def test_fenetre_sous_trois_cas_aucun_intervalle_et_message():
    w = scoring.analog_window([_case("A", 12), _case("B", 24)], "food_beverage")
    assert w["low"] is None and w["high"] is None
    assert w["confidence_level"] == "faible"
    assert w["message"] == config.INSUFFICIENT_ANALOGS_MESSAGE


def test_fenetre_ignore_cas_non_verifies_ou_sans_url():
    cases = [_case("A", 12), _case("B", 24), _case("C", 30, verified=False), _case("D", 36, url=None),
             _case("E", 40, sector="beauty")]
    w = scoring.analog_window(cases, "food_beverage")
    assert w["count"] == 2
    assert w["case_ids"] == ["A", "B"]


def test_niveaux_de_confiance_fenetre():
    assert scoring.analog_window([_case(str(i), 10 + i) for i in range(3)], "food_beverage")["confidence_level"] == "moyen"
    assert scoring.analog_window([_case(str(i), 10 + i) for i in range(6)], "food_beverage")["confidence_level"] == "élevé"


def test_fenetre_prefere_le_marche_cible_si_trois_cas():
    cases = [_case("US1", 10), _case("US2", 12), _case("US3", 14), _case("FR1", 40, target="FR")]
    assert scoring.analog_window(cases, "food_beverage", "US")["case_ids"] == ["US1", "US2", "US3"]
    assert scoring.analog_window(cases, "food_beverage", "FR")["count"] == 4


def test_seed_aucun_cas_verifie_sans_preuve():
    from run import load_seed_files
    _, _, cases, _ = load_seed_files()
    for c in cases:
        if c.verified:
            assert c.source_url and c.first_signal_date and c.mainstream_date
            assert c.observed_delay_months is not None


# ---------------------------------------------------------------------------
# RG09 Market Timing
# ---------------------------------------------------------------------------


def test_timing_renormalise_sans_cycle_client():
    score, crit, missing = scoring.timing_score("emergent", 50.0, 0, True, None)
    assert missing == ["cycle_client"]
    assert score == pytest.approx(100)


def test_timing_concurrence_indisponible_hors_calcul():
    _, crit, missing = scoring.timing_score("croissance", 10.0, None, False, 1.0)
    assert "concurrence" in missing
    assert crit["concurrence"]["value"] is None


def test_stades_de_maturite():
    values = [1.0] * 30
    assert scoring.maturity_stage(values[:5], 40, 0) == "signal_faible"
    assert scoring.maturity_stage(values, 40, 0) == "emergent"
    assert scoring.maturity_stage(values, 40, 50) == "croissance"
    assert scoring.maturity_stage(values, 0, 0) == "maturite"
    assert scoring.maturity_stage(values, -30, 0) == "declin"


def test_cycle_client_compare_a_la_fenetre():
    window = {"low": 12, "high": 24}
    assert scoring.client_cycle_fit(10, window) == 1.0
    assert scoring.client_cycle_fit(18, window) == 0.5
    assert scoring.client_cycle_fit(30, window) == 0.0
    assert scoring.client_cycle_fit(10, {"low": None, "high": None}) is None


# ---------------------------------------------------------------------------
# RG07 Client Fit
# ---------------------------------------------------------------------------

TODAY = date(2026, 11, 12)
TREND = {"id": "t", "label": "Yuzu", "category": "agrumes",
         "profile": {"price_tier": "premium", "target_segments": ["foodies"], "target_age_range": [25, 45],
                     "claim_types": ["naturel"]}}
CLIENT = {"price_tier": "premium", "brand_values": ["naturel"], "brand_positioning": "naturel",
          "target_segments": ["foodies"], "target_age_range": [25, 45], "product_categories": ["agrumes"],
          "recent_launches": [{"label": "x", "ingredients": ["peche"]}], "active_markets": ["FR"],
          "account_size_tier": "key", "strategic_flag": True, "innovation_cycle_months": 12,
          "next_launch_window": {"start": "2027-03", "end": "2027-06"}, "relationship_status": "active",
          "client_data_source": "simule"}


def test_fit_parfait_priority():
    res = scoring.client_fit(TREND, CLIENT, "FR", {"low": 12, "high": 24}, TODAY)
    assert res["score"] == pytest.approx(100)
    assert res["level"] == "Priority"
    assert res["missing"] == []


def test_fit_poids_rg07():
    assert config.FIT_WEIGHTS == {"alignement_marque": 25, "cible": 20, "portefeuille": 20,
                                  "marche": 15, "potentiel": 10, "capacite_agir": 10}


def test_fit_marche_inactif_compte_zero():
    res = scoring.client_fit(TREND, CLIENT, "US", {"low": 12, "high": 24}, TODAY)
    assert res["criteria"]["marche"]["value"] == 0.0
    assert res["score"] == pytest.approx(85)


def test_fit_profil_absent_critere_exclu():
    trend = {**TREND, "profile": {}}
    res = scoring.client_fit(trend, CLIENT, "FR", None, TODAY)
    assert "cible" in res["missing"]
    assert res["criteria"]["alignement_marque"]["value"] is None


def test_fit_ingredient_deja_lance_reduit_portefeuille():
    client = {**CLIENT, "recent_launches": [{"label": "x", "ingredients": ["yuzu"]}]}
    res = scoring.client_fit(TREND, client, "FR", None, TODAY)
    assert res["criteria"]["portefeuille"]["value"] == pytest.approx(0.7)



# ===========================================================================
# Section : ex test_backtest.py
# Tests du backtest, sans reseau (Google Trends remplace par une fixture qui
# renvoie volontairement des points posterieurs a as_of_date).
# ===========================================================================

@pytest.fixture
def fake_gt(monkeypatch):
    monkeypatch.setattr(collect.GoogleTrendsCollector, "_fetch", conftest.fake_google_fetch)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)


def test_csv_prerempli_sans_invention():
    import csv as _csv
    cases, skipped = runner.load_cases()
    by_term = {c["term"]: c for c in cases}
    # Dubai Chocolate : date citee par l'equipe, inchangee
    assert by_term["dubai chocolate"]["as_of"] == date(2023, 12, 31) and by_term["dubai chocolate"]["label"] == "buzz"
    # RG84 : les autres dates sont calculees sur Wikipedia, la regle est ecrite dans les notes
    rows = {r["term"]: r for r in _csv.DictReader(open(config.DATA_DIR / "validation_cases.csv", encoding="utf-8"))}
    for term, row in rows.items():
        if term in ("dubai chocolate", "TODO") or not row["as_of_date"]:
            continue
        assert "mediane des 26 semaines precedentes" in row["notes"] and row["as_of_date"] in row["notes"]
    assert rows["k-beauty"]["label"] == "durable" and "a confirmer par l'equipe" in rows["k-beauty"]["notes"]
    assert [s["term"] for s in skipped] == ["TODO"]


def test_aucune_fuite_temporelle(fake_gt):
    as_of = date(2025, 6, 30)
    res = runner.score_case({"term": "yuzu", "sector": "food_beverage", "label": "durable", "as_of": as_of})
    assert res["last_signal_week"] <= as_of


def test_troncature_payload():
    payload = {"series": {"x": [{"date": "2025-06-29"}, {"date": "2025-07-06"}]}}
    out = runner.truncate_payload(payload, date(2025, 6, 30))
    assert [p["date"] for p in out["series"]["x"]] == ["2025-06-29"]


def test_calibration_et_evaluation_disjointes(fake_gt):
    cases = [{"term": t, "sector": "food_beverage", "label": lab, "as_of": date(2025, 6, 30)}
             for t, lab in [("yuzu", "durable"), ("matcha", "durable"), ("hojicha", "durable"),
                            ("dubai chocolate", "buzz"), ("snail mucin", "buzz"), ("rice toner", "buzz")]]
    report = runner.run_backtest(cases)
    assert report["status"] == "ok"
    assert not set(report["calibration_terms"]) & set(report["evaluation_terms"])
    total = sum(sum(row.values()) for row in report["confusion_matrix"].values())
    assert total == len(report["evaluation_terms"])
    assert "precision commerciale" in report["warning"]


def test_moins_de_quatre_cas_insuffisant(fake_gt):
    report = runner.run_backtest([{"term": "yuzu", "sector": "food_beverage", "label": "durable",
                                     "as_of": date(2025, 6, 30)}])
    assert report["status"] == "insuffisant"
    assert report["confusion_matrix"] is None


def test_autocorrelation_saisonniere():
    import math
    seasonal = [50 + 40 * math.sin(2 * math.pi * i / 52) for i in range(156)]
    assert runner.autocorrelation(seasonal, 52) > runner.SEASONAL_ACF_MIN
    assert runner.predict({"acf52": 0.9, "durability": 80}, 60) == "seasonal"


# ===========================================================================
# Section : algorithmes v2 (phase C, RG23a, RG23b a RG29)
# ===========================================================================

import math as _math  # noqa: E402

import numpy as _np  # noqa: E402

import analytics  # noqa: E402

_WEEKS = [date(2023, 1, 2) + timedelta(weeks=i) for i in range(156)]


def _others(div=0.5, dif=0.5, early=0.5):
    return {"diversite": (div, {}, "test"), "diffusion": (dif, {}, "test"), "adoption_precoce": (early, {}, "test")}


def _noise(n, scale, seed=7):
    return _np.random.default_rng(seed).normal(0, scale, n)


def test_v2_serie_saisonniere_non_durable():
    values = [50 + 40 * _math.sin(2 * _math.pi * i / 52) for i in range(156)] + _noise(156, 2)
    res = scoring.durability_v2(list(values), _WEEKS, _others(), n_boot=20)
    assert "seasonality_unknown" not in res["flags"]
    assert res["indicators"]["season"]["method"] == "STL"
    assert res["score"] < 75
    assert res["classification"] not in ("Validated Trend", "Accelerating Trend")


def test_rg23b_tendance_lineaire_sans_saison_ne_declenche_pas_stl():
    values = list(_np.linspace(10, 90, 156) + _noise(156, 1.0))
    assert analytics.seasonal_acf(values) < config.SEASONAL_ACF_MIN
    _adj, resid, info = analytics.deseasonalize(values)
    assert info["method"] != "STL" and resid is None and not info["seasonality_unknown"]


def test_v2_pic_viral_retombee_buzz_avec_penalite():
    values = list(10 + _noise(104, 1.0))
    for k, v in enumerate([100, 70, 40, 25, 18, 14]):
        values[70 + k] = v
    res = scoring.durability_v2(values, _WEEKS[:104], _others(div=0.25, dif=0.2, early=0.0), n_boot=20)
    peak = res["indicators"]["peak"]
    assert peak["isolated"] and peak["retention"] < config.RETENTION_LOW
    assert res["indicators"]["penalty"] == config.EVENT_PENALTY["with_known_event"]
    assert res["classification"] == "Noise/Buzz"


def test_v2_penalite_lineaire_entre_retention_mid_et_low():
    mid = (config.RETENTION_MID + config.RETENTION_LOW) / 2
    peak = {"isolated": True, "retention": mid, "peak_week": "2025-01-06"}
    pts, _ = analytics.event_penalty_v2(peak, [])
    assert pts == pytest.approx(10.0)
    assert analytics.event_penalty_v2({**peak, "retention": 0.7}, [])[0] == 0
    # Evenement connu pres du pic : penalite maximale
    ev = [{"event_date": date(2025, 1, 10), "event_label": "video virale"}]
    assert analytics.event_penalty_v2(peak, ev)[0] == 15


def test_v2_croissance_reguliere_bruitee_durable():
    values = list(_np.linspace(20, 80, 104) + _noise(104, 2.0))
    res = scoring.durability_v2(values, _WEEKS[:104], _others(div=1.0, dif=0.8, early=1.0), n_boot=20)
    assert res["indicators"]["penalty"] == 0
    assert res["classification"] in ("Validated Trend", "Accelerating Trend")
    assert res["criteria"]["regularite"]["detail"]["kendall_tau"] > 0.8


def test_v2_serie_courte_flags_et_confiance_reduite():
    values = list(_np.linspace(10, 30, 30))
    res = scoring.durability_v2(values, _WEEKS[:30], _others(), n_boot=10)
    assert "seasonality_unknown" in res["flags"] and "short_history" in res["flags"]
    args = (4, 30, 3, True, 2, "simule", 1.0, res["score_low"], res["score_high"])
    with_flags, _ = scoring.confidence_v2(*args, res["flags"])
    without, _ = scoring.confidence_v2(*args, [])
    assert with_flags == pytest.approx(without - 10)


def test_v2_pic_recent_retention_inconnue():
    values = [10.0] * 48 + [100.0, 60.0, 40.0, 30.0]
    peak = analytics.peak_retention(values, _WEEKS[:52])
    assert peak["peak_recent"] and peak["retention"] is None
    assert analytics.event_penalty_v2(peak, [])[0] == 0


def test_v2_semaine_calendaire_pas_un_pic_organique():
    values = [10.0 + (i % 3) for i in range(52)]
    values[20] = 100.0
    assert analytics.peak_retention(values, _WEEKS[:52])["isolated"]
    excluded = analytics.peak_retention(values, _WEEKS[:52], calendar_weeks={_WEEKS[20]})
    assert excluded["peak_week"] != _WEEKS[20].isoformat() and not excluded["isolated"]


def test_bootstrap_reproductible_et_intervalle_contient_le_centre():
    values = list(_np.linspace(20, 60, 104) + _noise(104, 5.0))
    a = scoring.durability_v2(values, _WEEKS[:104], _others(), n_boot=50, seed=3)
    b = scoring.durability_v2(values, _WEEKS[:104], _others(), n_boot=50, seed=3)
    assert (a["score_low"], a["score_high"]) == (b["score_low"], b["score_high"])
    assert a["score_low"] <= a["score"] <= a["score_high"]
    assert a["class_uncertain"] == analytics.class_uncertain(a["score_low"], a["score_high"])


def test_class_uncertain_si_seuil_chevauche():
    assert analytics.class_uncertain(72, 78)
    assert not analytics.class_uncertain(76, 88)


def test_dtw_distance_nulle_sur_series_identiques():
    s = [float(v) for v in _np.sin(_np.linspace(0, 6, 40))]
    assert analytics.dtw_distance(s, s) == 0
    assert analytics.dtw_distance(s, [v + 1 for v in s]) > 0


def test_dtw_analogues_non_disponibles_sous_trois_cas():
    res = analytics.find_analogs([1.0] * 52, [], n_verified_cases=2)
    assert res["status"] == "non disponible" and res["analog_delay_low"] is None


def test_dtw_trois_analogues_avec_phase_et_delai():
    base = list(_np.concatenate([_np.full(40, 5.0), _np.linspace(5, 80, 120), _np.full(40, 80.0)]))
    weeks = [date(2015, 1, 5) + timedelta(weeks=i) for i in range(200)]
    cases = [{"case_id": "C" + str(k), "label": "cas " + str(k), "weeks": weeks,
              "values": [v + k for v in base], "first_signal_date": weeks[40], "mainstream_date": weeks[160]}
             for k in range(4)]
    query = base[60:112]
    res = analytics.find_analogs(query, cases, n_verified_cases=4)
    assert res["status"] == "ok" and len(res["analogs"]) == 3
    assert res["analogs"][0]["phase"] == "entre premier signal et mainstream"
    assert res["analog_delay_low"] <= res["analog_delay_high"]


def test_propagation_ordre_correct_sans_causalite():
    weeks = _WEEKS[:60]

    def rising(start):
        return {w: (2.0 + (i % 2)) if i < start else 20.0 + i for i, w in enumerate(weeks)}

    seq = analytics.propagation_sequence({"presse_professionnelle": rising(30), "social": rising(10),
                                          "lancement_produit": rising(45)})
    assert [o["source_type"] for o in seq["order"]] == ["social", "presse_professionnelle", "lancement_produit"]
    assert seq["label"] == "séquence observée" and "causalité" in seq["note"]
    assert all(lag["lag_weeks"] is None or 0 <= lag["lag_weeks"] <= 12 for lag in seq["lagged_correlation"])


def test_cusum_detecte_le_debut():
    values = [10.0 + (i % 2) for i in range(30)] + [10.0 + 3 * k for k in range(1, 23)]
    out = analytics.cusum_start(values, _WEEKS[:52])
    assert out["start_week"] is not None and out["start_week"] >= _WEEKS[28].isoformat()


def test_backtest_compare_v1_v2(fake_gt, tmp_path):
    # RG84 : le vrai fichier porte maintenant des dates, ce test garde son fichier fixe (cas sans date = manquante)
    cases = tmp_path / "validation_cases.csv"
    cases.write_text("term,sector,label,as_of_date,notes,market\n"
                     "yuzu,food_beverage,durable,,sans date,FR\n"
                     "dubai chocolate,food_beverage,buzz,2023-12,date au mois,\n"
                     "k-beauty,beauty,,,sans label ni date,\n", encoding="utf-8")
    report = runner.compare_versions(path=cases)
    by_term = {r["term"]: r for r in report["cases"]}
    assert set(by_term) == {"yuzu", "dubai chocolate", "k-beauty"}
    assert by_term["yuzu"]["market"] == "FR" and "manquante" in by_term["yuzu"]["status"]
    assert "manquante" in by_term["k-beauty"]["status"]
    dubai = by_term["dubai chocolate"]
    assert dubai["status"] == "calcule" and dubai["v1"]["score"] is not None and dubai["v2"]["score"] is not None
    assert "precision" in report["warning"] and "%" not in str(report)


# ===========================================================================
# Section : ETS par source (RG42), valeurs recopiees du PDF ETS V3 (exemple B Google)
# ===========================================================================


def test_ets_pdf_croissance_exemple_b_google():
    # G = (70 - 40) / 40 = 0,75 ; croissance precedente (40 - 25) / 25 = 0,60 ; A = 0,15
    assert analytics.ets_growth(70, 40, 0) == pytest.approx(0.75)
    assert analytics.ets_growth(70, 40, 0) - analytics.ets_growth(40, 25, 0) == pytest.approx(0.15)
    # Pour A sur TikTok, G = (25 000 - 1 300) / 1 300 environ 18,23
    assert analytics.ets_growth(25000, 1300, 0) == pytest.approx(18.23, abs=0.01)


def test_ets_pdf_normalisation_tanh_k_0_9815():
    k = analytics.tanh_k([1.5] * 10)              # Q90(G+) = 1,5
    assert k == pytest.approx(0.9815, abs=1e-4)
    assert analytics.tanh_normalize(0.75, k) == pytest.approx(0.627, abs=1e-3)
    assert analytics.tanh_normalize(-2.0, k) == 0.0   # max(0, X)
    assert analytics.tanh_k([0, -1, -3]) is None      # quantile sur les valeurs strictement positives


def test_ets_pdf_69_385_avec_les_poids_illustratifs_et_somme_des_contributions():
    comps = {"G*": 0.627, "A*": 0.40, "R": 0.857, "Z*": 0.85, "bz": 0.50}
    weights = {"G": 0.25, "A": 0.15, "R": 0.30, "Z": 0.20, "bz": 0.10}
    ets, contrib = analytics.ets_compose(comps, weights)
    assert ets == pytest.approx(69.385, abs=1e-9)
    assert [round(c["points"], 3) for c in contrib] == [15.675, 6.0, 25.71, 17.0, 5.0]
    assert sum(c["points"] for c in contrib) == pytest.approx(ets)
    # bz (jamais B) = 0,4 I* + 0,5 V* + 0,1 C : I* 0,95, V* 0,90, C 0,60 donnent 0,89
    w = config.ETS_BZ_WEIGHTS
    assert w["I"] * 0.95 + w["V"] * 0.90 + w["C"] * 0.60 == pytest.approx(0.89)


def test_ets_pdf_persistance_rupture_concentration():
    # R = 12/14 environ 0,857 si 12 jours sur 14 depassent le seuil historique
    hist = [[10.0] * 14 for _ in range(8)] + [[10.0] * 7 + [20.0] * 7]
    cur = [30.0] * 12 + [5.0, 5.0]
    ind = analytics.ets_indicators(hist + [cur])
    assert ind["R"] == pytest.approx(12 / 14)
    # Z = (70 - 30) / 10 = 4 avec une moyenne historique de 30 et un ecart-type de 10 (eps nul)
    assert (70 - 30) / (10 + 0) == 4
    assert analytics.ets_concentration([0, 0, 0]) == 0.0
    assert analytics.ets_concentration([1, 0, 0, 0]) == pytest.approx(1.0)
    assert analytics.ets_concentration([2, 2, 2, 2]) == pytest.approx(0.0)


def test_ets_references_excluent_la_fenetre_evaluee():
    base = [[10.0, 11.0, 9.0, 10.0] for _ in range(9)]
    spike = [[10.0, 11.0, 9.0, 1000.0]]
    ind = analytics.ets_indicators(base + spike)
    eps = analytics.ets_eps([v for w in base for v in w])
    # La moyenne et l'ecart-type historiques ne contiennent pas le pic de la fenetre evaluee
    hist_pts = _np.asarray([v for w in base for v in w])
    assert ind["I"] == pytest.approx((1000 - hist_pts.mean()) / (hist_pts.std() + eps))
    assert ind["eps"] == pytest.approx(_np.median(hist_pts) * config.ETS_EPS_PCT / 100)


def test_ets_null_et_historique_insuffisant_sous_8_fenetres():
    pts = [(date(2026, 1, 5) + timedelta(weeks=i), 10.0 + i) for i in range(4 * 8)]   # 8 fenetres en tout, 7 d'historique
    res = analytics.ets_for_series(pts, False, pts[-1][0])
    assert res["ets"] is None and res["status"] == "historique_insuffisant"
    assert "historique_insuffisant" in res["flags"]
    pts = [(date(2026, 1, 5) + timedelta(weeks=i), 10.0 + i) for i in range(4 * 9)]
    ok = analytics.ets_for_series(pts, False, pts[-1][0])
    assert ok["ets"] is not None and 0 <= ok["ets"] <= 100
    assert "calibration_par_defaut" in ok["flags"]


def test_ets_jamais_de_zero_pour_une_source_absente():
    assert analytics.ets_series_from_raw("google_trends", []) == {}
    assert analytics.ets_series_from_raw("tiktok_creative_center", [
        {"point_date": date(2026, 1, 1), "value": 3.0, "metric": "hashtag_rank", "market": "FR"}]) == {}
    assert scoring.ets_intensity({"google_trends": None, "gdelt": None}) is None


def test_ets_google_rescaled_prefere_avec_etiquette():
    rows = [{"observation_id": 1, "market": "FR", "series": "yuzu", "point_date": date(2026, 1, 4), "metric": m,
             "value": v, "attrs": {}} for m, v in (("interest_raw", 10.0), ("interest_rescaled", 25.0))]
    out = analytics.ets_series_from_raw("google_trends", rows)
    assert out["FR"]["metric"] == "interest_rescaled" and out["FR"]["points"] == [(date(2026, 1, 5), 25.0)]


def test_ets_adaptive_comparateur_valeurs_du_pdf():
    a, wa = analytics.ets_adaptive({"google": 15, "tiktok": 95}, {"google": 0.5, "tiktok": 0.5}, 6)
    assert a == pytest.approx(21.65, abs=0.01) and wa["google"] == pytest.approx(0.9168, abs=1e-4)
    b, wb = analytics.ets_adaptive({"google": 69.385, "tiktok": 80}, {"google": 0.5, "tiktok": 0.5}, 6)
    assert b == pytest.approx(73.85, abs=0.01) and wb["google"] == pytest.approx(0.5789, abs=1e-4)
    assert config.ETS_ADAPTIVE_GAMMA == 6


def test_critic_poids_somme_un_et_defaut_sous_8_fenetres():
    rng = _np.random.default_rng(1)
    vecs = [{"G*": rng.random(), "A*": rng.random(), "R": rng.random(), "Z*": rng.random(), "bz": rng.random()}
            for _ in range(20)]
    w = analytics.critic_weights(vecs)
    assert sum(w.values()) == pytest.approx(1.0) and all(v >= 0 for v in w.values())
    cal = analytics.calibrate_source([[[1.0, 2.0, 3.0, 4.0]] * 5])
    assert cal["weights"] == config.ETS_DEFAULT_WEIGHTS and "calibration_par_defaut" in cal["flags"]


# ===========================================================================
# Section : confirmation et statuts evolutifs (RG43)
# ===========================================================================


def test_signal_precurseur_non_penalise():
    ets = {"youtube": 92.0, "google_trends": 30.0}
    fams = scoring.confirming_families(ets)
    status, reason, _since = scoring.decide_status(ets, fams)
    assert status == "signal_isole" and fams == ["social_video"]
    # L'ETS du signal isole reste tel quel dans l'intensite (aucune reduction)
    assert scoring.ets_intensity(ets) == pytest.approx(61.0)


def test_passage_signal_isole_confirme_installe():
    w0 = date(2026, 10, 5)
    s1, _r, since1 = scoring.decide_status({"google_trends": 70.0}, ["recherche"], week=w0)
    assert s1 == "signal_isole"
    ets = {"google_trends": 70.0, "gdelt": 60.0}
    s2, _r, since2 = scoring.decide_status(ets, scoring.confirming_families(ets), {"status": s1}, durability=70.0, week=w0)
    assert s2 == "confirme" and since2 == w0
    w4 = w0 + timedelta(weeks=config.STATUS_INSTALLED_WEEKS)
    s3, _r, _s = scoring.decide_status(ets, ["presse", "recherche"], {"status": s2, "confirmed_since": since2},
                                       durability=70.0, week=w4)
    assert s3 == "installe"
    s4, _r, _s = scoring.decide_status(ets, ["presse", "recherche"], {"status": s2, "confirmed_since": since2},
                                       durability=50.0, week=w4)
    assert s4 == "confirme"   # Durability v2 sous 60 : pas encore installe


def test_wikipedia_exclue_du_comptage_et_de_l_intensite():
    ets = {"wikipedia_pageviews": 95.0, "google_trends": 80.0}
    assert scoring.confirming_families(ets) == ["recherche"]
    assert scoring.ets_intensity(ets) == pytest.approx(80.0)


def test_en_declin_et_historique_insuffisant():
    status, _r, _s = scoring.decide_status({"google_trends": 55.0, "gdelt": 52.0}, ["presse", "recherche"],
                                           intensities=[80, 70, 60, 50], retention=0.4)
    assert status == "en_declin"
    status, _r, _s = scoring.decide_status({"google_trends": 55.0, "gdelt": 52.0}, ["presse", "recherche"],
                                           intensities=[80, 70, 60, 50], retention=0.8)
    assert status == "confirme"
    assert scoring.decide_status({"google_trends": None}, [])[0] == "historique_insuffisant"


def test_classement_par_statut_puis_intensite():
    items = [("installe", 90), ("confirme", 60), ("signal_isole", 99), ("confirme", 80)]
    ranked = sorted(items, key=lambda x: scoring.status_sort_key(*x))
    assert ranked == [("confirme", 80), ("confirme", 60), ("signal_isole", 99), ("installe", 90)]


# ===========================================================================
# Section : radar de candidats (RG44)
# ===========================================================================


def test_radar_normalisation():
    # RG71 : l'ancien radar (radar_candidates) est fusionne dans la decouverte, voir tests/test_trending.py
    assert analytics.normalize_term("#Crème_Brûlées") == "creme brulee"
    assert analytics.normalize_term("en:Yuzus") == "yuzu"


def test_radar_stoplist_livree():
    stop = analytics.load_stoplist()
    assert "starbuck" in stop and "vegan" in stop


# ===========================================================================
# Section : prevision (RG45, remplace RG19)
# ===========================================================================


def _weeks(n):
    return [date(2023, 1, 2) + timedelta(weeks=i) for i in range(n)]


def test_prevision_intervalle_present_et_mention():
    values = list(_np.linspace(20, 60, 130) + 5 * _np.sin(_np.arange(130) / 3) + _noise(130, 2.0))
    res = analytics.forecast_series(values, _weeks(130), n_boot=50, seed=1)
    assert res["label"] == "projection statistique" and res["status"] == "ok"
    for h in config.FORECAST_HORIZONS:
        x = res["horizons"][str(h)]
        assert x["p10_relative"] <= x["expected_relative"] <= x["p90_relative"]
    assert res["direction"] in ("hausse", "plateau", "declin")
    assert res["duration"]["label"] == "part des scénarios simulés"
    assert 0 <= res["duration"]["share_of_simulated_scenarios_above_base"] <= 1


def test_pic_non_estimable_sur_croissance_courte():
    values = [50.0] * 40 + [10.0] + [10.0 + 5 * i for i in range(1, 8)]
    peak = analytics.peak_estimate(values, _weeks(len(values)), current_level=40.0)
    assert peak["peak_status"] == "non_estimable" and "plateau_relative" not in peak


def test_libelle_non_fiable_si_la_baseline_est_meilleure():
    assert analytics.reliability_label(1.2, 0.9, 0.8) == "non_fiable"
    assert analytics.reliability_label(0.7, 1.0, 0.8) == "haute"
    assert analytics.reliability_label(0.7, 1.0, 0.5) == "moyenne"
    assert analytics.reliability_label(1.1, 1.5, 0.8) == "faible"
    assert analytics.reliability_label(None, None, None) == "non_disponible"
    # Serie saisonniere parfaite : la baseline naive saisonniere est imbattable
    values = [50 + 40 * _math.sin(2 * _math.pi * i / 52) for i in range(156)]
    bt = analytics.rolling_backtest(values, max_origins=2)
    pooled = analytics.pooled_reliability([bt])
    assert pooled["mase_baseline"] == pytest.approx(0, abs=1e-9) and pooled["label"] == "non_fiable"


def test_prevision_jamais_d_alerte():
    import inspect
    src = inspect.getsource(analytics.forecast_series) + inspect.getsource(analytics.peak_estimate)
    assert "Alert" not in src and "alert_decision" not in src


# ===========================================================================
# Section : idees genetiques creatives (RG46)
# ===========================================================================


def _pools():
    return {"components": ["yuzu", "matcha", "ube", "sesame noir", "Starbucks"], "formats": ["glace", "barre"],
            "claims": ["recette courte", "detox express"], "markets": ["FR", "JP"]}


def _ctx():
    return {"durability": {"yuzu": 70.0, "matcha": 55.0}, "pair_counts": {("matcha", "yuzu"): 25},
            "term_counts": {"yuzu": 3, "matcha": 2, "ube": 1}, "sector_components": {"yuzu", "matcha", "ube"}}


def test_genetique_meme_graine_meme_resultat():
    a = analytics.genetic_ideas("food_beverage", "2026-W49", _pools(), _ctx(), {"starbuck"}, ["detox"])
    b = analytics.genetic_ideas("food_beverage", "2026-W49", _pools(), _ctx(), {"starbuck"}, ["detox"])
    assert a and a == b
    assert a[0]["seed"] == analytics.idea_seed("2026-W49", "food_beverage")
    assert len(a) <= config.GENETIC["top_n"]


def test_genetique_contraintes_marques_et_claims_exclus():
    ideas = analytics.genetic_ideas("food_beverage", "2026-W49", _pools(), _ctx(), {"starbuck"}, ["detox"])
    for i in ideas:
        ind = i["individual"]
        assert "Starbucks" not in (ind["a"], ind["b"]) and ind["claim"] != "detox express"
        # Paire deja frequente exclue
        assert tuple(sorted(c for c in (ind["a"], ind["b"]) if c)) != ("matcha", "yuzu")
        assert i["status"] == "exploratoire" and i["origin"] == "genetique"
        assert i["mention"] == "idée exploratoire non validée par les données"
        assert set(i["components"]) == set(config.FITNESS_WEIGHTS)


def test_genetique_ne_modifie_aucun_poids_ni_seuil_et_n_importe_pas_scoring():
    import inspect
    snapshot = {k: _json.dumps(getattr(config, k), sort_keys=True, default=str) for k in dir(config)
                if k.isupper() and ("WEIGHTS" in k or "THRESHOLD" in k or k.startswith(("ETS_", "STATUS_")))}
    analytics.genetic_ideas("food_beverage", "2026-W49", _pools(), _ctx(), {"starbuck"}, ["detox"])
    after = {k: _json.dumps(getattr(config, k), sort_keys=True, default=str) for k in snapshot}
    assert after == snapshot
    src = inspect.getsource(analytics)
    assert "import scoring" not in src and "from scoring" not in src


# ===========================================================================
# Section : statuts et radar en base (RG43, RG44)
# ===========================================================================

import newsletter  # noqa: E402
import pipeline  # noqa: E402
from models import EtsScore, Run, RunStatus, Trend, TrendCandidate, TrendStatusHistory, TrendStatusRow  # noqa: E402


def _ets_run(session, trend_id, values):
    run = Run(status=RunStatus.RUNNING, requested_by="test", scoring_version="t", params={}, source_status={})
    session.add(run)
    session.flush()
    for source, ets in values.items():
        session.add(EtsScore(run_id=run.id, trend_id=trend_id, market="ZZ", source_name=source,
                             family=scoring.family_of(source), window_end=date(2026, 11, 8), ets=ets,
                             indicators={"n_windows_history": 12}, flags=[], data_origin="reel",
                             scoring_version=config.ETS_VERSION))
    session.commit()
    return run


def test_historique_des_statuts_append_only(session):
    r1 = _ets_run(session, "food_yuzu", {"google_trends": 80.0, "gdelt": 20.0})
    pipeline.step_status(session, r1, conftest.TODAY)
    first = [(h.id, h.from_status, h.to_status) for h in session.scalars(select_hist("food_yuzu"))]
    assert first == [(first[0][0], None, "signal_isole")]
    r2 = _ets_run(session, "food_yuzu", {"google_trends": 80.0, "gdelt": 70.0})
    pipeline.step_status(session, r2, conftest.TODAY + timedelta(days=7))
    rows = [(h.id, h.from_status, h.to_status) for h in session.scalars(select_hist("food_yuzu"))]
    assert rows[:1] == first and rows[1][1:] == ("signal_isole", "confirme")
    current = session.scalar(_select(TrendStatusRow).where(TrendStatusRow.trend_id == "food_yuzu",
                                                           TrendStatusRow.market == "ZZ"))
    assert current.status == "confirme" and current.families == ["presse", "recherche"]


def select_hist(trend_id):
    return _select(TrendStatusHistory).where(TrendStatusHistory.trend_id == trend_id, TrendStatusHistory.market == "ZZ") \
        .order_by(TrendStatusHistory.id)


def test_candidat_passe_a_suivi_et_absent_de_la_newsletter_avant(session):
    cand = TrendCandidate(ngram="ube", sector="food_beverage", recent_count=8, baseline_count=2, rise_ratio=3.0,
                          sources=["open_facts_croissance"], status="candidat", grouping="radar")
    session.add(cand)
    session.flush()
    tid = pipeline.candidate_trend_id(cand.id)
    session.add(Trend(id=tid, label="ube", sector="food_beverage", category="radar", query_terms={}, profile={}))
    session.commit()
    r1 = _ets_run(session, tid, {"google_trends": 80.0})
    pipeline.step_status(session, r1, conftest.TODAY)
    assert session.get(TrendCandidate, cand.id).status == "candidat"          # une seule famille
    assert not [c for c in newsletter.trend_cards(session) if c["trend_id"] == tid]
    r2 = _ets_run(session, tid, {"google_trends": 80.0, "gdelt": 75.0})
    pipeline.step_status(session, r2, conftest.TODAY)
    assert session.get(TrendCandidate, cand.id).status == "suivi"
    cards = [c for c in newsletter.trend_cards(session) if c["trend_id"] == tid]
    assert cards and all(c["new_subject"] for c in cards)


def test_candidat_score_par_les_memes_calculs_et_sans_alerte(session):
    import inspect
    src = inspect.getsource(pipeline.step_score_ets) + inspect.getsource(pipeline.step_score_durability)
    assert "CANDIDATE_TREND_PREFIX" not in src and "cand_" not in src        # aucun traitement de faveur
    assert "publie" in inspect.getsource(pipeline.step_match_clients)          # jamais propose avant publication


from sqlalchemy import select as _select  # noqa: E402


# ===========================================================================
# Section : corrections analytics (RG23b, RG45, RG42, RG44, RG46, RG24)
# ===========================================================================


def _seasonal_series(n=156):
    return [50 + 30 * _math.sin(2 * _math.pi * i / 52) + x for i, x in enumerate(_noise(n, 1.0))]


def test_rg23b_rg45_calendrier_complet_interpolation_jamais_ecrite_comme_donnee():
    values, weeks = _seasonal_series(), _WEEKS
    holes = set(range(5, 150, 10))                                   # 15 semaines manquantes sur 156, bords gardes
    obs_v = [v for i, v in enumerate(values) if i not in holes]
    obs_w = [w for i, w in enumerate(weeks) if i not in holes]
    adj, resid, info = analytics.deseasonalize(obs_v, obs_w)
    assert info["method"] == "STL" and info["semaines_interpolees"] == len(holes) and info["weeks"] == 156
    assert len(adj) == len(resid) == len(obs_v)                      # aucun point interpole rendu
    # La saison retiree est celle de la semaine calendaire, pas du rang du point
    full_adj, _r, _i = analytics.deseasonalize(values, weeks)
    ref = _np.asarray([a for i, a in enumerate(full_adj) if i not in holes])
    err_calendar = float(_np.mean(_np.abs(_np.asarray(adj) - ref)))
    err_by_rank = float(_np.mean(_np.abs(_np.asarray(analytics.deseasonalize(obs_v)[0]) - ref)))
    assert err_calendar < 2 and err_calendar < err_by_rank
    fc = analytics.forecast_series(obs_v, obs_w, n_boot=30, seed=1)
    assert "semaines_interpolees" in fc["flags"] and fc["semaines_interpolees"] == len(holes)
    ets = analytics.ets_for_series(list(zip(obs_w, obs_v)), False, obs_w[-1])
    assert "semaines_interpolees" in ets["flags"] and ets["indicators"]["semaines_interpolees"] == len(holes)
    # Plus de SEASONAL_MAX_GAP_PCT pour cent de trous : aucune correction et seasonality_unknown
    keep = [i for i in range(156) if i % 4 != 0]                     # 25 % manquants
    sparse_v = [values[i] for i in keep]
    adj2, resid2, info2 = analytics.deseasonalize(sparse_v, [weeks[i] for i in keep])
    assert info2["seasonality_unknown"] and resid2 is None and adj2 == sparse_v
    assert info2["missing_pct"] > config.SEASONAL_MAX_GAP_PCT


def test_rg42_fenetres_ets_hebdo_en_semaines_calendaires():
    start = date(2026, 1, 5)
    pts = [(start + timedelta(weeks=i), float(i)) for i in range(12) if i not in (5, 6, 7)]
    wins = analytics.ets_windows(pts, False, start + timedelta(weeks=11))
    # [S8..S11] 4 points ; [S4..S7] 1 seul point, ignoree ; [S0..S3] 4 points
    assert [w for _e, w in wins] == [[0.0, 1.0, 2.0, 3.0], [8.0, 9.0, 10.0, 11.0]]
    assert wins[-1][0] == start + timedelta(weeks=11)
    assert wins[0][0] == start + timedelta(weeks=3)                          # fin calendaire de la fenetre de S0..S3


def test_rg44_terme_d_origine_affiche(session):
    # La newsletter affiche le terme d'origine
    cand = TrendCandidate(ngram="creme brulee", display_term="Crème Brûlée", sector="food_beverage",
                          recent_count=8, baseline_count=0, rise_ratio=None, sources=["c"], status="suivi",
                          grouping="radar")
    session.add(cand)
    session.flush()
    tid = pipeline._ensure_candidate_trend(session, cand)
    session.commit()
    assert session.get(Trend, tid).label == "Crème Brûlée"
    pipeline.step_status(session, _ets_run(session, tid, {"google_trends": 80.0, "gdelt": 75.0}), conftest.TODAY)
    cards = [c for c in newsletter.trend_cards(session) if c["trend_id"] == tid]
    assert cards and {c["label"] for c in cards} == {"Crème Brûlée"}


def test_rg46_durabilite_inconnue_exclue_jamais_zero():
    ctx = {**_ctx(), "durability": {}}
    ind = {"a": "ube", "b": None, "format": "glace", "claim": None, "market": "FR"}
    fit, parts, flags = analytics.idea_fitness(ind, ctx)
    assert parts["durabilite"] is None and flags == ["durabilite_inconnue"]
    w = {k: v for k, v in config.FITNESS_WEIGHTS.items() if k != "durabilite"}
    assert fit == pytest.approx(sum(w[k] * parts[k] for k in w) / sum(w.values()))
    # Une durabilite connue a 0 reste bien 0 (et non exclue)
    fit0, parts0, flags0 = analytics.idea_fitness(ind, {**_ctx(), "durability": {"ube": 0.0}})
    assert parts0["durabilite"] == 0.0 and flags0 == [] and fit0 < fit
    ideas = analytics.genetic_ideas("food_beverage", "2026-W49", _pools(), ctx, {"starbuck"}, ["detox"])
    assert ideas and all(i["flags"] == ["durabilite_inconnue"] and i["components"]["durabilite"] is None for i in ideas)


def test_rg24_periodes_de_persistance_exposees_sans_changer_le_calcul():
    values = list(10 + _noise(104, 1.0))
    ind = analytics.indicators_v2(values, _WEEKS[:104])
    p = ind["persistence_periods"]
    win = _WEEKS[52:104]
    assert p == {"base_debut": win[0].isoformat(), "base_fin": win[25].isoformat(),
                 "recente_debut": win[26].isoformat(), "recente_fin": win[51].isoformat()}
    assert ind["persistance"][1]["periodes"] == p
    # RG24 : persistence_v2 est commentee, la valeur vient de persistence_v3
    assert ind["persistance"][0] == analytics.persistence_v3(ind["window_values"])[0]
    short = analytics.indicators_v2(values[:30], _WEEKS[:30])["persistence_periods"]
    assert short["base_fin"] == _WEEKS[14].isoformat() and short["recente_debut"] == _WEEKS[15].isoformat()


# ---------------------------------------------------------------------------
# RG24 persistence_v3 (ratio de niveau et part), RG05, RG31
# ---------------------------------------------------------------------------


def _pers100(values, season=None):
    """Valeur de persistance v3 sur 0 a 100 et detail."""
    v, d = analytics.persistence_v3(values, season)
    return (None if v is None else v * 100), d


def _step(level_base, level_recent, n=52, noise=1.0):
    return list(level_base + _noise(26, noise)) + list(level_recent + _noise(n - 26, noise, seed=11))


def test_rg24_v3_serie_plate_entre_45_et_60():
    v, d = _pers100(_step(40, 40))
    assert 45 <= v <= 60 and d["ratio"] == pytest.approx(1.0, abs=0.1)


def test_rg24_v3_chute_de_50_pour_cent_entre_5_et_20():
    v, d = _pers100(_step(40, 20))
    assert 5 <= v <= 20 and d["ratio"] == pytest.approx(0.5, abs=0.1)


def test_rg24_v3_chute_de_70_pour_cent_ou_plus_sous_3():
    for recent in (12, 8, 2):
        v, _d = _pers100(_step(40, recent))
        assert v < 3


def test_rg24_v3_hausse_de_30_pour_cent_au_dessus_de_80():
    v, d = _pers100(_step(40, 52))
    assert v > 80 and d["part"] > 90


def test_rg24_v3_serie_courte_flag_et_valeur_vide_sous_4_semaines_par_moitie():
    v, d = _pers100(list(30 + _noise(30, 1.0)))
    assert v is not None and d["short_history"] is True
    assert d["base_weeks"] == 15 and d["recent_weeks"] == 15
    # 7 semaines : moitie de 3 et 4, valeur vide et jamais zero (RG05)
    v7, d7 = analytics.persistence_v3([10.0] * 7)
    assert v7 is None and d7["short_history"] is True
    # 8 semaines : 4 par moitie, calculable
    assert analytics.persistence_v3([10.0] * 8)[0] is not None
    # le flag remonte aussi par indicators_v2
    assert "short_history" in analytics.indicators_v2(list(30 + _noise(30, 1.0)), _WEEKS[:30])["flags"]


def test_rg24_v3_mediane_de_base_nulle_sans_division_par_zero():
    values = [0.0] * 26 + [0.0] * 20 + [5.0] * 6
    v, d = analytics.persistence_v3(values)
    assert v is not None and 0 <= v <= 1
    assert d["mediane_reference"] == 0.0 and d["ratio"] == 0.0
    assert analytics.persistence_v3([0.0] * 52)[0] is not None


def test_rg24_v3_comparaison_a_l_annee_precedente_si_historique_78_semaines():
    # 78 semaines : an -1 a 40, base de la fenetre a 70, recent a 40. Contre la base le ratio est 0,57 ; contre l'an -1 il est 1.
    values = list(40 + _noise(26, 0.5)) + list(70 + _noise(26, 0.5, 3)) + list(40 + _noise(26, 0.5, 5))
    unknown = {"seasonality_unknown": True}
    _v, d = analytics.persistence_v3(values, unknown)
    assert d["reference"] == "meme_periode_an_precedent" and d["ratio"] == pytest.approx(1.0, abs=0.05)
    _v2, d2 = analytics.persistence_v3(values, {"seasonality_unknown": False, "method": "aucune correction"})
    assert d2["reference"] == "base" and d2["ratio"] < 0.7
    assert analytics.persistence_v3(values[-77:], unknown)[1]["reference"] == "base"


def test_rg31_somme_des_contributions_egale_le_score_et_expose_ratio_et_part():
    values = list(40 + _noise(104, 1.0))
    res = scoring.durability_v2(values, _WEEKS[:104], _others(), n_boot=5)
    items = scoring.explain_contributions(res["criteria"], res["penalty"], res["score"])
    assert sum(i["points"] for i in items) == pytest.approx(res["score"])
    pers = next(i for i in items if i["criterion"] == "persistance")
    assert {"ratio", "part"} <= set(pers["detail"])
    # Un critere manquant ne casse pas la somme (diviseur = poids disponibles)
    crit = {k: scoring.criterion(0.6, w) for k, w in config.DURABILITY_WEIGHTS.items()}
    crit["diversite"] = scoring.criterion(None, config.DURABILITY_WEIGHTS["diversite"])
    r = scoring.durability_score(crit, 5)
    assert sum(i["points"] for i in scoring.explain_contributions(crit, 5, r["score"])) == pytest.approx(r["score"])


# ---------------------------------------------------------------------------
# API v1 (RG55) : regles serveur du contrat docs/api/contrat_api_front.md, reprises de tableau-commun.js
# ---------------------------------------------------------------------------

from datetime import date as _date, timedelta as _timedelta  # noqa: E402

POIDS_MAQUETTE = [30, 20, 20, 15, 10]  # poids de la maquette (division par 95), ceux du contrat 6.2


@pytest.mark.parametrize("nom,mini,maxi,verdict,marge", [
    ("osmanthus", 10, 18, "urgence", "+1 à +9 mois"), ("yuzu", 8, 14, "urgence", "−1 à +5 mois"), ("tremella", 14, 22, "go", "+5 à +13 mois"),
    ("centella", 6, 12, "trop_tard", "−3 à +3 mois"), ("black-garlic", 12, 20, "go", "+3 à +11 mois"),
    ("matcha-sale", 14, 22, "go", "+5 à +13 mois"), ("hojicha", 18, 30, "go", "+9 à +21 mois"), ("lait-de-riz", 12, 26, "go", "+3 à +17 mois"),
])
def test_rg55_vecteurs_de_fenetre_cycle_9(nom, mini, maxi, verdict, marge):
    t = scoring.fenetre_et_verdict(mini, maxi, 9)
    assert t["verdict"] == verdict and t["marge_libelle"] == marge


def test_rg55_vecteurs_de_fenetre_cycle_12():
    assert scoring.fenetre_et_verdict(8, 14, 12)["verdict"] == "trop_tard"
    assert scoring.fenetre_et_verdict(10, 18, 12)["verdict"] == "urgence"
    assert scoring.fenetre_et_verdict(14, 22, 12)["verdict"] == "urgence"
    assert scoring.fenetre_et_verdict(12, 20, 12)["verdict"] == "urgence"


def test_rg55_fenetre_nulle_donne_temps_nul_sans_erreur():
    assert scoring.fenetre_et_verdict(None, None, 9) is None
    assert scoring.fenetre_et_verdict(8, 14, None) is None


def test_rg55_durabilite_moyenne_ponderee_sur_somme_des_poids():
    assert scoring.score_durabilite((78, 76, 100, 70, 72), POIDS_MAQUETTE) == 80
    assert scoring.score_durabilite((84, 80, 100, 72, 70), POIDS_MAQUETTE) == 83
    # Sans poids fournis : la somme de WEIGHTS de config sert de diviseur
    attendu = sum(n * w for n, w in zip((84, 80, 100, 72, 70), config.DURABILITY_WEIGHTS.values())) / sum(config.DURABILITY_WEIGHTS.values())
    assert scoring.score_durabilite((84, 80, 100, 72, 70), None) == int(attendu + 0.5)
    assert scoring.score_durabilite((80, None, 80, 80, 80), POIDS_MAQUETTE) == 80  # note absente : sort du calcul (RG05)
    assert scoring.score_durabilite((80, 80, 80, 80, 80), POIDS_MAQUETTE, penalite=10) == 70


@pytest.mark.parametrize("opp,fit,cle", [(70, 65, "forte"), (70, 64, "moyenne"), (69, 80, "moyenne"), (55, 50, "moyenne"),
                                         (54, 90, "faible"), (80, 49, "faible")])
def test_rg55_compatibilite(opp, fit, cle):
    assert scoring.compatibilite(opp, fit)["cle"] == cle


def test_rg55_compatibilite_sans_scores_donne_none():
    assert scoring.compatibilite(None, 80) is None and scoring.compatibilite(80, None) is None


def test_rg55_avis_trop_tard_bloque_le_rendez_vous():
    a = scoring.avis(83, 92, "trop_tard", 12, 86, 94)
    assert a["cle"] == "non" and a["rdv_possible"] is False


def test_rg55_avis_confiance_65():
    a = scoring.avis(83, 65, "go", 9, 86, 94)
    assert a["cle"] == "moyen" and a["rdv_possible"] is True
    assert "Preuves insuffisantes : confiance de 65 sur 100, pour un seuil de 70." in a["texte"]


def test_rg55_avis_opportunity_72_fit_60():
    a = scoring.avis(80, 90, "go", 9, 72, 60)
    assert a["cle"] == "moyen" and "Client Fit sous 65" in a["texte"] and "Opportunity sous" not in a["texte"]


def test_rg55_avis_tous_seuils_atteints_et_emergente():
    assert scoring.avis(80, 90, "urgence", 9, 82, 92)["cle"] == "oui"
    a = scoring.avis(68, 90, "go", 9, 82, 92)
    assert "Tendance émergente, pas encore validée : durabilité de 68 sur 100, pour un seuil de 75." in a["texte"]


def test_rg55_pastille_verdict_affiche():
    assert scoring.verdict_affiche(68, "go") is None
    assert scoring.verdict_affiche(68, "trop_tard") == "trop_tard"
    assert scoring.verdict_affiche(80, "urgence") == "urgence"
    assert scoring.verdict_affiche(80, None) is None


def _t(id, secteur, score, verdict):
    return {"id": id, "secteur": secteur, "score_durabilite": score, "temps": None if verdict is None else {"verdict": verdict}}


def test_rg55_tri_domaine_puis_verdict_puis_score():
    liste = [_t("autre-haut", "food", 95, "urgence"), _t("mien-bas", "fragrance", 76, "go"), _t("mien-urgence", "fragrance", 77, "urgence"),
             _t("mien-go-haut", "fragrance", 90, "go")]
    ordre = [t["id"] for t in scoring.validees(liste, ["fragrance"])]
    assert ordre == ["mien-urgence", "mien-go-haut", "mien-bas", "autre-haut"]


def test_rg55_listes_tableau_excluent_trop_tard_et_remontent_la_principale():
    liste = [_t("a", "fragrance", 90, "urgence"), _t("b", "fragrance", 80, "go"), _t("c", "fragrance", 85, "trop_tard"), _t("e", "fragrance", 65, "go")]
    vals, emes = scoring.listes_tableau(liste, ["fragrance"], principale_id="b")
    assert [t["id"] for t in vals] == ["b", "a"] and [t["id"] for t in emes] == ["e"]


def test_rg55_lecture_proposable_et_preuves():
    assert scoring.lecture(75) == "Tendance validée" and scoring.lecture(74) == "Tendance émergente" and scoring.lecture(59) is None
    assert scoring.preuves_suffisantes(70) is True and scoring.preuves_suffisantes(69) is False and scoring.preuves_suffisantes(None) is None
    assert scoring.proposable("proposer", 70, "go") and not scoring.proposable("proposer", 69, "go")
    assert not scoring.proposable("proposer", 90, "trop_tard") and not scoring.proposable("surveiller", 90, "go")


def test_rg55_rapprochements_proposables_d_abord_puis_opportunity():
    lignes = [{"id": 1, "proposable": False, "opportunity": 90}, {"id": 2, "proposable": True, "opportunity": 70}, {"id": 3, "proposable": True, "opportunity": 80}]
    assert [r["id"] for r in scoring.rapprochements(lignes)] == [3, 2, 1]
    assert [r["id"] for r in scoring.pistes(lignes)] == [3, 2]
    assert scoring.pistes_a_proposer([{"proposable": True, "clients": ["A"]}, {"proposable": True, "clients": ["Z"]}, {"proposable": False, "clients": ["A"]}], ["A"]) == 1


def test_rg55_trop_tard_date_enregistree_retrait_a_21_jours_et_suppression():
    jour0 = _date(2026, 12, 2)
    vus, suivi = scoring.suivre_trop_tard({}, {"centella": "trop_tard"}, jour0)
    assert vus == {"centella": jour0} and suivi["centella"]["retiree"] is False
    _v, s20 = scoring.suivre_trop_tard(vus, {"centella": "trop_tard"}, jour0 + _timedelta(days=20))
    _v, s21 = scoring.suivre_trop_tard(vus, {"centella": "trop_tard"}, jour0 + _timedelta(days=21))
    assert s20["centella"]["retiree"] is False and s21["centella"]["retiree"] is True
    assert s21["centella"]["retrait_le"] == jour0 + _timedelta(days=21)
    vus2, suivi2 = scoring.suivre_trop_tard(vus, {"centella": "go"}, jour0 + _timedelta(days=5))
    assert vus2 == {} and suivi2 == {}


def test_rg55_croissance_annuelle_et_serie_courte():
    assert scoring.croissance_annuelle_pct([10.0] * 52 + [12.5] * 12) == 25
    assert scoring.croissance_annuelle_pct([10.0] * 63) is None
    assert scoring.croissance_annuelle_pct([None] * 20 + [10.0] * 60) is None  # moins de 64 semaines depuis la premiere valeur


def test_rg55_contexte_par_defaut_et_periodes():
    ctx = scoring.contexte_lecteur(None)
    assert ctx["domaines"] == ["fragrance"] and ctx["rythme"] == "quinzaine" and ctx["portefeuille"] == ["E", "G", "H"]
    assert scoring.periode_info("hebdo", _date(2026, 12, 2))["prochain_briefing"] == _date(2026, 12, 8)
    assert scoring.periode_info("quinzaine", _date(2026, 12, 2))["prochain_briefing"] == _date(2026, 12, 15)
    assert scoring.periode_info("mois", _date(2026, 12, 2))["prochain_briefing"] == _date(2026, 12, 29)
    assert scoring.nom_court("Hojicha, le thé vert torréfié") == "Hojicha"


def test_rg55_etiquettes_calculees_depuis_la_date_de_debut():
    et = scoring.etiquettes_serie(_date(2023, 11, 27), 156)
    assert [(e["index"], e["texte"]) for e in et] == [(0, "nov. 2023"), (78, "mai 2025"), (155, "nov. 2026")]


# --- RG84 : backtest avec Wikipedia comme seule source d'historique ------------------------------

def test_rg84_backtest_wikipedia_tronque_et_signale_la_source(monkeypatch):
    as_of = date(2020, 6, 28)
    seen = []

    def fake_json(url, params=None, **kw):
        seen.append(url)
        if "api.php" in url:
            return {"query": {"pages": {"1": {"title": "Oat milk"}}}}, 1
        start, day, items = date(2017, 7, 3), None, []
        for i in range(7 * 200):
            day = start + timedelta(days=i)
            items.append({"timestamp": day.strftime("%Y%m%d") + "00", "views": 100 + i // 7})
        return {"items": items}, 1
    monkeypatch.setattr(collect, "http_get_json", fake_json)
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    case = {"term": "oat milk", "sector": "food_beverage", "label": "durable", "as_of": as_of}
    out = runner.score_case(case, "wikipedia_pageviews")
    assert out["source"] == "wikipedia_pageviews" and out["article"] == "Oat milk"
    assert out["last_signal_week"] <= as_of
    payload = runner.truncate_wikipedia({"series": [{"points": [{"date": "2020-06-28", "views": 1},
                                                                 {"date": "2020-06-29", "views": 9}]}]}, as_of)
    assert [p["date"] for p in payload["series"][0]["points"]] == ["2020-06-28"]
    report = runner.run_backtest([case], "wikipedia_pageviews")
    assert report["source_historique"] == "wikipedia_pageviews" and "une seule source" in report["avertissement_source"]
    assert "avertissement_source" not in runner.run_backtest([], "google_trends")


def test_rg84_cas_non_mesurable_sans_chiffre(monkeypatch, capsys):
    monkeypatch.setattr(runner, "wiki_article", lambda term: "Dubai chocolate")
    old = {"term": "dubai chocolate", "sector": "food_beverage", "label": "buzz", "as_of": date(2015, 1, 31)}
    out = runner.score_case(old, "wikipedia_pageviews")
    assert out["durability"] is None and "avant le debut" in out["error"]
    runner.print_cases([{**out, "as_of": out["as_of"].isoformat()}])
    line = capsys.readouterr().out.splitlines()[1]
    assert "non mesurable" in line and not any(ch.isdigit() for ch in line.split("non mesurable")[1])
