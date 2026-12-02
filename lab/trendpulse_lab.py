"""
Laboratoire TrendPulse : comprendre et tester le score de durabilité et l'avis ML.

Outil de test hors application. Ce fichier n'est jamais importé par l'application
et ne modifie ni analytics.py, ni scoring.py, ni config.py.

Bibliothèques : pandas et numpy seulement. matplotlib sert uniquement à tracer.
Lancer : python lab/trendpulse_lab.py
"""

import os
import sys

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# CONFIG : toutes les constantes du laboratoire sont ici
# ---------------------------------------------------------------------------

# Données de démonstration
GRAINE = 42  # graine du hasard, pour retrouver toujours les mêmes séries
DEMO_DEBUT = "2023-01-02"  # premier lundi des séries de démonstration
DEMO_SEMAINES = 156  # trois ans de données
DEMO_BRUIT = 1.0  # écart type du bruit ajouté aux séries, en points sur 0 à 100
ML_TERMES = 60  # nombre de termes aléatoires pour l'avis ML
ML_SEMAINES = 208  # longueur des séries aléatoires du ML

# Fenêtres de calcul (RG24)
WINDOW_WEEKS = 52  # fenêtre de la persistance
HALF_WEEKS = 26  # taille de la base et de la période récente
MIN_WEEKS_PER_HALF = 4  # en dessous, la valeur reste vide (RG05)
SEASON_MIN_WEEKS = 104  # historique minimal pour corriger la saisonnalité
YOY_MIN_WEEKS = 78  # historique minimal pour comparer à l'année précédente

# Persistance v3 (RG24)
MAD_FLOOR = 1.0  # plancher de la MAD dans le seuil, en points sur 0 à 100 (A VALIDER)
LEVEL_FLOOR = 1.0  # plancher de la médiane de base dans le ratio (A VALIDER)
RATIO_ZERO = 0.3  # ratio qui donne une note niveau de 0 (A VALIDER)
RATIO_FULL = 1.3  # ratio qui donne une note niveau de 100 (A VALIDER)
W_LEVEL = 0.6  # poids de la note niveau dans la valeur (A VALIDER)
W_SHARE = 0.4  # poids de la part de semaines au-dessus du seuil (A VALIDER)

# Régularité simplifiée
REG_WEEKS = 26  # nombre de dernières semaines utilisées
REG_MIN_POINTS = 8  # en dessous, la régularité reste vide
REG_SLOPE_SCALE_PCT = 2.0  # pente en % par semaine qui donne la note maximale (A VALIDER)
REG_W_SLOPE = 0.5  # poids de la pente dans la régularité (A VALIDER)
REG_W_TAU = 0.5  # poids du tau de Kendall dans la régularité (A VALIDER)
REG_DISPERSION_FACTOR = 0.5  # force de la pénalité de dispersion (A VALIDER)
REG_DISPERSION_MAX = 0.5  # pénalité maximale, en part de la note (A VALIDER)

# Score final (RG31)
WEIGHTS = {"persistance": 25, "regularite": 20, "diversite": 20, "diffusion": 15, "adoption_precoce": 15}
CLASSES = [(90, "Accelerating Trend"), (75, "Validated Trend"), (60, "Emerging Trend"),
           (40, "Weak Signal"), (0, "Noise/Buzz")]  # seuils de classe (A VALIDER)
CRITERES_MANUELS = {"diversite": 60.0, "diffusion": 50.0, "adoption_precoce": 40.0}  # exemple de saisie à la main

# Avis ML en observation (RG56)
STEP_WEEKS = 13  # pas entre deux dates T
MIN_PAST_WEEKS = 52  # historique minimal avant T
LABEL_FROM = 13  # début de la période future, en semaines après T
LABEL_TO = 39  # fin de la période future, en semaines après T
LABEL_RATIO = 0.8  # étiquette 1 si le niveau futur reste au moins à ce ratio (A VALIDER)
TRAIN_FRACTION = 0.7  # part des dates T anciennes utilisées pour apprendre (A VALIDER)
ML_RATE = 0.1  # pas de la descente de gradient
ML_ITERATIONS = 500  # nombre de pas de la descente de gradient
ML_L2 = 0.05  # force de la régularisation L2 (A VALIDER)
ML_FEATURES = ["ratio", "part", "pente", "tau", "dispersion", "nb_semaines"]  # variables du modèle

TOLERANCE_APP = 5.0  # écart toléré avec l'application, en points


def afficher_valeurs(titre, valeurs):
    """
    Affiche un dictionnaire, une ligne par valeur, pour voir le calcul.
    Exemple : afficher_valeurs("Base", {"mediane": 40.0}) écrit "mediane = 40.0".
    """
    print(titre)
    for nom, valeur in valeurs.items():
        if isinstance(valeur, float):
            valeur = round(valeur, 3)
        print("   ", nom, "=", valeur)


# ---------------------------------------------------------------------------
# ETAPE 1 : données
# ---------------------------------------------------------------------------

def dates_hebdomadaires(nombre_semaines, debut=DEMO_DEBUT):
    """
    Crée une liste de lundis consécutifs.
    Pourquoi : TrendPulse travaille toujours à la semaine.
    Exemple : 3 semaines depuis le 2023-01-02 donnent les 2, 9 et 16 janvier.
    """
    return pd.date_range(start=debut, periods=nombre_semaines, freq="7D")


def bruit_aleatoire(nombre, ecart, graine):
    """
    Tire des petits écarts au hasard (loi normale centrée sur 0).
    Pourquoi : une vraie série n'est jamais parfaitement lisse.
    Exemple : bruit_aleatoire(3, 1.0, 42) donne 3 nombres proches de 0, souvent entre -2 et 2.
    """
    generateur = np.random.default_rng(graine)
    return generateur.normal(0, ecart, nombre)


def serie_en_palier(niveau_avant, niveau_apres, graine, nombre=DEMO_SEMAINES):
    """
    Série qui reste à un niveau puis passe à un autre niveau pour les 26 dernières semaines.
    Pourquoi : c'est le cas le plus simple pour tester la persistance.
    Exemple : serie_en_palier(40, 20, 1) vaut 40 puis 20, soit une chute de 50 %.
    """
    valeurs = np.full(nombre, float(niveau_avant))
    valeurs[nombre - HALF_WEEKS:] = niveau_apres
    valeurs = valeurs + bruit_aleatoire(nombre, DEMO_BRUIT, graine)
    valeurs = np.clip(valeurs, 0, 100)
    return pd.DataFrame({"date": dates_hebdomadaires(nombre), "value": valeurs})


def serie_buzz(graine, nombre=DEMO_SEMAINES):
    """
    Série calme à 20 avec un gros pic à la semaine 135, puis une retombée rapide.
    Pourquoi : c'est le profil d'un effet de mode, utile pour voir les limites du score.
    Exemple : le pic monte vers 100, puis la valeur redescend vers 20 en quelques semaines.
    """
    valeurs = 20 + bruit_aleatoire(nombre, DEMO_BRUIT, graine)
    semaines_apres_pic = np.maximum(np.arange(nombre) - 135, 0)
    forme_du_pic = np.where(np.arange(nombre) >= 135, 80 * np.exp(-semaines_apres_pic / 3), 0)
    valeurs = np.clip(valeurs + forme_du_pic, 0, 100)
    return pd.DataFrame({"date": dates_hebdomadaires(nombre), "value": valeurs})


def serie_saisonniere(graine, nombre=DEMO_SEMAINES):
    """
    Série qui monte et descend chaque année, autour de 50.
    Pourquoi : une saison n'est pas une tendance, l'étape 3 doit la neutraliser.
    Exemple : 50 + 30 x sinus, donc des valeurs entre 20 et 80 qui reviennent tous les ans.
    """
    positions = np.arange(nombre)
    valeurs = 50 + 30 * np.sin(2 * np.pi * positions / 52) + bruit_aleatoire(nombre, DEMO_BRUIT, graine)
    return pd.DataFrame({"date": dates_hebdomadaires(nombre), "value": np.clip(valeurs, 0, 100)})


def creer_series_demo():
    """
    Crée les six séries de démonstration, sous forme de tableaux date et value.
    Pourquoi : on peut tester sans base ni fichier.
    Exemple : le résultat contient "stable", "hausse_30", "chute_50", "chute_70", "buzz", "saisonniere".
    """
    return {
        "stable": serie_en_palier(40, 40, GRAINE),
        "hausse_30": serie_en_palier(40, 52, GRAINE + 1),
        "chute_50": serie_en_palier(40, 20, GRAINE + 2),
        "chute_70": serie_en_palier(40, 12, GRAINE + 3),
        "buzz": serie_buzz(GRAINE + 4),
        "saisonniere": serie_saisonniere(GRAINE + 5),
    }


def charger_csv(chemin):
    """
    Lit un fichier CSV avec les colonnes date et value.
    Pourquoi : tester sa propre série, par exemple Yuzu FR exporté de l'application.
    Exemple : un fichier "date,value" puis "2026-01-05,40" donne un tableau d'une ligne.
    """
    tableau = pd.read_csv(chemin)
    if "date" not in tableau.columns or "value" not in tableau.columns:
        raise ValueError("Le CSV doit avoir les colonnes date et value")
    tableau["date"] = pd.to_datetime(tableau["date"])
    return tableau[["date", "value"]]


def charger_base(terme, marche="FR"):
    """
    Lit une série dans la base en lecture seule, si DATABASE_URL est défini.
    Pourquoi : travailler sur les vraies données sans risque pour elles.
    Simplification : moyenne par semaine de Google Trends et Wikipedia, sans normalisation.
    """
    adresse = os.environ.get("DATABASE_URL")
    if not adresse:
        raise RuntimeError("DATABASE_URL n'est pas défini")
    from sqlalchemy import create_engine, text  # déjà installé avec l'application
    requete = text("SELECT week AS date, AVG(signal_volume) AS value FROM weekly_signals "
                   "WHERE trend_id = :terme AND market = :marche "
                   "AND source_name IN ('google_trends', 'wikipedia_pageviews') GROUP BY week ORDER BY week")
    with create_engine(adresse).connect() as connexion:
        connexion.execute(text("SET TRANSACTION READ ONLY"))  # aucune écriture possible
        return pd.read_sql(requete, connexion, params={"terme": terme, "marche": marche})


def charger_series(source="demo", chemin=None, terme=None, marche="FR"):
    """
    Choisit d'où viennent les séries : "demo" (défaut), "csv" ou "base".
    Pourquoi : une seule porte d'entrée pour les trois sources.
    Exemple : charger_series("csv", chemin="yuzu.csv") rend {"yuzu": tableau}.
    """
    if source == "csv":
        return {os.path.basename(chemin): charger_csv(chemin)}
    if source == "base":
        return {terme: charger_base(terme, marche)}
    return creer_series_demo()


# ---------------------------------------------------------------------------
# ETAPE 2 : nettoyage
# ---------------------------------------------------------------------------

def nettoyer_serie(tableau, afficher=False):
    """
    Met la série sur une grille d'un lundi par semaine. Les trous restent NaN (RG05).
    Pourquoi : les calculs supposent une semaine après l'autre, et 0 voudrait dire "pas d'intérêt".
    Exemple : des valeurs aux semaines 1, 2 et 4 donnent 4 lignes, la semaine 3 vaut NaN.
    """
    dates = pd.to_datetime(tableau["date"])
    lundis = (dates - pd.to_timedelta(dates.dt.dayofweek, unit="D")).dt.normalize()
    valeurs = pd.Series(tableau["value"].astype(float).values, index=lundis)
    par_semaine = valeurs.groupby(level=0).mean()
    grille = pd.date_range(par_semaine.index.min(), par_semaine.index.max(), freq="7D")
    serie = par_semaine.reindex(grille)
    if afficher:
        afficher_valeurs("Nettoyage", {"semaines": len(serie), "observees": int(serie.notna().sum()),
                                        "manquantes": int(serie.isna().sum())})
    return serie


# ---------------------------------------------------------------------------
# ETAPE 3 : désaisonnalisation simplifiée
# L'application utilise STL (statsmodels). Ceci est une version simplifiée :
# la médiane de chaque semaine de l'année divisée par la médiane globale.
# ---------------------------------------------------------------------------

def calculer_indice_saisonnier(serie):
    """
    Pour chaque semaine de l'année : médiane de cette semaine / médiane de toute la série.
    Pourquoi : un indice de 1,5 veut dire que cette semaine est d'habitude 50 % au-dessus de la moyenne.
    Exemple : médiane de la semaine 30 égale à 60 et médiane globale égale à 40 donnent 1,5.
    """
    semaines_annee = serie.index.isocalendar().week.astype(int).values
    mediane_par_semaine = serie.groupby(semaines_annee).median()
    indice = mediane_par_semaine / serie.median()
    indice_par_date = pd.Series(indice.reindex(semaines_annee).values, index=serie.index)
    # un indice absent ou négatif ne corrige rien
    return indice_par_date.where(indice_par_date > 0, 1.0)


def desaisonnaliser(serie, afficher=False):
    """
    Divise la série par l'indice saisonnier si elle a au moins 104 semaines.
    Sinon ne fait rien et lève le flag seasonality_unknown.
    Exemple : 156 semaines donnent une série corrigée, 60 semaines donnent le flag.
    """
    flags = []
    if len(serie) < SEASON_MIN_WEEKS or not serie.median() > 0:
        flags.append("seasonality_unknown")
        if afficher:
            print("Saisonnalité : série trop courte ou nulle, aucune correction", flags)
        return serie, flags
    indice = calculer_indice_saisonnier(serie)
    if afficher:
        afficher_valeurs("Saisonnalité", {"indice_min": float(indice.min()), "indice_max": float(indice.max())})
    return serie / indice, flags


# ---------------------------------------------------------------------------
# ETAPE 4 : persistance v3 (RG24)
# ---------------------------------------------------------------------------

def mediane_et_mad(valeurs):
    """
    Calcule la médiane et la MAD (écart absolu médian, non mis à l'échelle).
    Pourquoi : ces mesures ne sont pas faussées par un pic isolé.
    Exemple : [1, 2, 3, 4, 100] donne médiane 3, écarts [2, 1, 0, 1, 97], MAD 1.
    """
    mediane = float(np.median(valeurs))
    mad = float(np.median(np.abs(valeurs - mediane)))
    return mediane, mad


def calculer_note_niveau(ratio):
    """
    Transforme le ratio de niveau en note de 0 à 100, bornée.
    Pourquoi : un ratio de 0,3 ou moins est une disparition, 1,3 ou plus est une vraie hausse.
    Exemple : ratio 0,8 donne (0,8 - 0,3) / (1,3 - 0,3) = 0,5 soit 50.
    """
    position = (ratio - RATIO_ZERO) / (RATIO_FULL - RATIO_ZERO)
    return min(1.0, max(0.0, position)) * 100


def decouper_base_et_recent(serie):
    """
    Prend les 52 dernières semaines : 26 de base puis 26 récentes.
    Sous 52 semaines : moitié base, moitié récent, et on note que l'historique est court.
    Exemple : 30 semaines donnent 15 de base, 15 récentes, court = True.
    """
    fenetre = serie.iloc[-WINDOW_WEEKS:]
    if len(fenetre) < WINDOW_WEEKS:
        moitie = len(fenetre) // 2
        return fenetre.iloc[:moitie], fenetre.iloc[moitie:], True
    return fenetre.iloc[:HALF_WEEKS], fenetre.iloc[-HALF_WEEKS:], False


def choisir_reference(serie, base_vue, flags, comparer_annee_precedente):
    """
    Choisit avec quoi comparer le niveau récent : la base, ou les mêmes semaines un an avant.
    Pourquoi : si la saisonnalité est inconnue, comparer à la même saison évite une fausse chute.
    Exemple : 100 semaines et flag seasonality_unknown donnent les semaines 22 à 48 en référence.
    """
    ancienne = serie.iloc[-(WINDOW_WEEKS + HALF_WEEKS):-WINDOW_WEEKS].dropna()
    assez_long = len(serie) >= YOY_MIN_WEEKS and len(ancienne) >= MIN_WEEKS_PER_HALF
    if comparer_annee_precedente and "seasonality_unknown" in flags and assez_long:
        return ancienne, "annee_precedente"
    return base_vue, "base"


def calculer_valeurs_persistance(base_vue, recent_vu, reference):
    """
    Fait le calcul de la persistance à partir des valeurs observées.
    Exemple : base à 40, récent à 20 donnent ratio 0,5, note niveau 20, valeur proche de 12.
    """
    mediane_base, mad_base = mediane_et_mad(base_vue.values)
    seuil = mediane_base + max(mad_base, MAD_FLOOR)
    mediane_recente = float(recent_vu.median())
    ratio = mediane_recente / max(float(reference.median()), LEVEL_FLOOR)
    part = 100.0 * float((recent_vu > seuil).mean())
    note_niveau = calculer_note_niveau(ratio)
    return {"mediane_base": mediane_base, "mad_base": mad_base, "seuil": seuil,
            "mediane_recente": mediane_recente, "ratio": ratio, "part": part,
            "note_niveau": note_niveau, "valeur": W_LEVEL * note_niveau + W_SHARE * part}


def calculer_persistance(serie, flags=None, comparer_annee_precedente=True, afficher=False):
    """
    Persistance v3 (RG24) : valeur de 0 à 100 faite du niveau (ratio) et de la part au-dessus du seuil.
    Moins de 4 semaines observées par moitié : valeur NaN et flag short_history.
    Exemple : série plate à 40 donne ratio 1, note niveau 70, part 15, valeur 0,6 x 70 + 0,4 x 15 = 48.
    """
    flags = list(flags or [])
    base, recent, court = decouper_base_et_recent(serie)
    base_vue, recent_vu = base.dropna(), recent.dropna()
    manque = len(base_vue) < MIN_WEEKS_PER_HALF or len(recent_vu) < MIN_WEEKS_PER_HALF
    if court or manque:
        flags.append("short_history")
    resultat = {"valeur": np.nan, "flags": flags}
    if manque:
        return resultat
    reference, nom_reference = choisir_reference(serie, base_vue, flags, comparer_annee_precedente)
    resultat.update(calculer_valeurs_persistance(base_vue, recent_vu, reference))
    resultat.update({"reference": nom_reference, "debut_base": base.index[0], "fin_base": base.index[-1],
                     "debut_recent": recent.index[0], "fin_recent": recent.index[-1]})
    if afficher:
        afficher_valeurs("Persistance v3", resultat)
    return resultat


# ---------------------------------------------------------------------------
# ETAPE 5 : régularité simplifiée
# ---------------------------------------------------------------------------

def pente_theil_sen(positions, valeurs):
    """
    Pente de Theil-Sen : médiane des pentes entre toutes les paires de points.
    Pourquoi : un point aberrant change peu cette pente, contrairement à une droite classique.
    Exemple : points (0, 10), (1, 12), (2, 14) donnent des pentes 2, 2, 2, donc 2.
    """
    premier, second = np.triu_indices(len(valeurs), k=1)  # toutes les paires i < j
    pentes = (valeurs[second] - valeurs[premier]) / (positions[second] - positions[premier])
    return float(np.median(pentes))


def tau_kendall(positions, valeurs):
    """
    Tau de Kendall : 1 si la série monte toujours, -1 si elle descend toujours, 0 si elle est mêlée.
    Pandas le calcule pour nous (en interne, avec scipy). Série constante : 0, pas de sens de marche.
    Exemple : 10, 12, 14, 16 donne 1.
    """
    tau = pd.Series(valeurs).corr(pd.Series(positions), method="kendall")
    return 0.0 if pd.isna(tau) else float(tau)


def calculer_dispersion(positions, valeurs, pente, niveau):
    """
    Dispersion : MAD des écarts à la droite de Theil-Sen, divisée par le niveau moyen.
    Pourquoi : deux séries de même pente ne sont pas aussi régulières si l'une zigzague.
    Exemple : écarts à la droite de plus ou moins 2 sur un niveau de 40 donnent 0,05.
    """
    ordonnee = float(np.median(valeurs - pente * positions))
    ecarts = valeurs - (pente * positions + ordonnee)
    return mediane_et_mad(ecarts)[1] / max(niveau, LEVEL_FLOOR)


def calculer_regularite(serie, afficher=False):
    """
    Régularité de 0 à 100 sur les 26 dernières semaines : pente et tau, moins une pénalité de dispersion.
    Exemple : série plate sans bruit donne pente 0 (note 0,5), tau 0 (note 0,5), donc 50.
    """
    fenetre = serie.iloc[-REG_WEEKS:]
    positions = np.arange(len(fenetre))[fenetre.notna().values].astype(float)
    valeurs = fenetre.dropna().values
    if len(valeurs) < REG_MIN_POINTS:
        return {"valeur": np.nan}
    niveau = float(np.median(valeurs))
    pente = pente_theil_sen(positions, valeurs)
    pente_pct = pente / max(niveau, LEVEL_FLOOR) * 100  # pente en % du niveau par semaine
    tau = tau_kendall(positions, valeurs)
    note_pente = min(1.0, max(0.0, (pente_pct + REG_SLOPE_SCALE_PCT) / (2 * REG_SLOPE_SCALE_PCT)))
    dispersion = calculer_dispersion(positions, valeurs, pente, niveau)
    penalite = min(REG_DISPERSION_MAX, REG_DISPERSION_FACTOR * dispersion)
    note = REG_W_SLOPE * note_pente + REG_W_TAU * (tau + 1) / 2 - penalite
    resultat = {"valeur": min(1.0, max(0.0, note)) * 100, "pente": pente_pct, "tau": tau,
                "dispersion": dispersion, "penalite": penalite}
    if afficher:
        afficher_valeurs("Régularité", resultat)
    return resultat


# ---------------------------------------------------------------------------
# ETAPE 6 : les trois autres critères, saisis à la main
# ---------------------------------------------------------------------------

def saisir_criteres_manuels(diversite=None, diffusion=None, adoption_precoce=None):
    """
    Prend diversité, diffusion et adoption précoce (0 à 100) saisies à la main.
    Pourquoi : on ne peut pas les calculer avec une seule série, mais on veut tester les poids.
    Exemple : saisir_criteres_manuels(60, None, 40) garde NaN pour la diffusion (RG05).
    """
    valeurs = {"diversite": diversite, "diffusion": diffusion, "adoption_precoce": adoption_precoce}
    for nom in valeurs:
        if valeurs[nom] is None:
            valeurs[nom] = np.nan  # absent reste NaN, jamais 0
    return valeurs


# ---------------------------------------------------------------------------
# ETAPE 7 : score final (RG31)
# ---------------------------------------------------------------------------

def tableau_contributions(criteres):
    """
    Tableau des contributions : points = valeur x poids / somme des poids disponibles.
    Un critère NaN sort du calcul et son poids sort du diviseur (RG05, RG31).
    Exemple : poids 25 et 20 avec valeurs 80 et 50 donnent 80 x 25 / 45 + 50 x 20 / 45 = 66,7.
    """
    diviseur = 0
    for nom, poids in WEIGHTS.items():
        if not pd.isna(criteres[nom]):
            diviseur += poids
    lignes = []
    for nom, poids in WEIGHTS.items():
        valeur = criteres[nom]
        points = 0.0 if pd.isna(valeur) else valeur * poids / diviseur
        lignes.append({"critere": nom, "poids": poids, "valeur": valeur, "points": points})
    return pd.DataFrame(lignes)


def classer(score):
    """
    Donne le nom de la classe du score avec les seuils 0-39, 40-59, 60-74, 75-89, 90+.
    Exemple : 62,7 donne "Emerging Trend".
    """
    if pd.isna(score):
        return None
    for seuil, nom in CLASSES:
        if score >= seuil:
            return nom
    return CLASSES[-1][1]


def calculer_score(criteres, afficher=False):
    """
    Score final = somme des points du tableau de contributions (RG31).
    Exemple : si le tableau donne 12,5 + 8 + 9,5, le score vaut 30.
    """
    tableau = tableau_contributions(criteres)
    score = float(tableau["points"].sum())
    if afficher:
        print(tableau.round(2).to_string(index=False))
        print("Somme des contributions =", round(score, 3), "| classe :", classer(score))
    return score, tableau


def analyser_serie(tableau_brut, manuels=None, afficher=False):
    """
    Enchaîne les étapes 2 à 7 pour une série : nettoyage, saisonnalité, persistance, régularité, score.
    Exemple : analyser_serie(tableau)["score"] donne le score sur 100 avec les critères manuels par défaut.
    """
    manuels = manuels or CRITERES_MANUELS
    serie = nettoyer_serie(tableau_brut, afficher)
    corrigee, flags = desaisonnaliser(serie, afficher)
    persistance = calculer_persistance(corrigee, flags, afficher=afficher)
    regularite = calculer_regularite(corrigee, afficher)
    criteres = saisir_criteres_manuels(**manuels)
    criteres.update({"persistance": persistance["valeur"], "regularite": regularite["valeur"]})
    score, tableau = calculer_score(criteres, afficher)
    return {"serie": corrigee, "persistance": persistance, "regularite": regularite, "criteres": criteres,
            "tableau": tableau, "score": score, "classe": classer(score), "flags": persistance["flags"]}


# ---------------------------------------------------------------------------
# ETAPE 8 : tests rapides
# ---------------------------------------------------------------------------

def afficher_verdict(nom, reussi, valeur):
    """
    Écrit OK ou ECHEC avec la valeur obtenue.
    Exemple : afficher_verdict("plate", True, 48.2) écrit "OK     plate : 48.2".
    """
    etat = "OK    " if reussi else "ECHEC "
    print(etat, nom, ":", valeur)
    return reussi


def verifier_persistance(demo):
    """
    Vérifie les quatre séries de démonstration contre les plages attendues.
    Exemple : la série plate doit donner une persistance entre 45 et 60.
    """
    plages = [("stable", "plate", 45, 60), ("chute_50", "chute de 50 %", 5, 20),
              ("chute_70", "chute de 70 %", 0, 3), ("hausse_30", "hausse de 30 %", 80, 100.1)]
    resultats = []
    for cle, libelle, bas, haut in plages:
        valeur = analyser_serie(demo[cle])["persistance"]["valeur"]
        attendu = "au dessus de " + str(bas) if haut > 100 else "entre " + str(bas) + " et " + str(haut)
        resultats.append(afficher_verdict("persistance " + libelle + " " + attendu, bas <= valeur < haut, round(valeur, 2)))
    return resultats


def verifier_cas_limites():
    """
    Vérifie la série courte, la médiane de base nulle et la somme des contributions.
    Exemple : 7 semaines de données donnent une persistance NaN avec le flag short_history.
    """
    courte = serie_en_palier(40, 40, 1, nombre=30)
    pers = calculer_persistance(nettoyer_serie(courte))
    sept = calculer_persistance(nettoyer_serie(serie_en_palier(40, 40, 1, nombre=7)))
    nulle = serie_en_palier(0, 5, 1)
    nulle["value"] = np.where(np.arange(len(nulle)) < 130, 0.0, 5.0)
    pers_nulle = analyser_serie(nulle)["persistance"]
    analyse = analyser_serie(creer_series_demo()["stable"])
    attendu = sum(analyse["criteres"][n] * w for n, w in WEIGHTS.items()) / sum(WEIGHTS.values())
    return [afficher_verdict("serie courte : flag short_history", "short_history" in pers["flags"], pers["flags"]),
            afficher_verdict("moins de 4 semaines par moitie : valeur vide", pd.isna(sept["valeur"]), sept["valeur"]),
            afficher_verdict("mediane de base nulle sans division par zero", pers_nulle["valeur"] >= 0,
                             round(pers_nulle["valeur"], 2)),
            afficher_verdict("somme des contributions egale le score", abs(analyse["score"] - attendu) < 1e-9,
                             round(analyse["score"], 3))]


def verifier_cas():
    """
    Lance tous les tests rapides et affiche OK ou ECHEC pour chacun.
    Exemple : la dernière ligne indique "8 tests sur 8 OK" si tout va bien.
    """
    print("Tests rapides")
    demo = creer_series_demo()
    resultats = verifier_persistance(demo) + verifier_cas_limites()
    series_ml = preparer_series_ml(demo)
    resultats.append(afficher_verdict("test de non fuite des variables", verifier_non_fuite(series_ml["stable"]), ""))
    print(sum(resultats), "tests sur", len(resultats), "OK")
    return all(resultats)


# ---------------------------------------------------------------------------
# ETAPE 9 : avis ML en mode observation (RG56)
# Le ML ne modifie jamais le score ni la classe et n'est pas envoyé au site (RG20).
# C'est seulement un deuxième regard, à comparer aux règles.
# ---------------------------------------------------------------------------

def preparer_series_ml(series_brutes):
    """
    Nettoie plusieurs tableaux bruts en séries hebdomadaires.
    Exemple : preparer_series_ml({"a": tableau}) donne {"a": série à grille régulière}.
    """
    propres = {}
    for nom, tableau in series_brutes.items():
        propres[nom] = nettoyer_serie(tableau)
    return propres


def creer_series_aleatoires(nombre_termes=ML_TERMES, nombre_semaines=ML_SEMAINES):
    """
    Crée des séries aléatoires : marche aléatoire avec une pente qui change parfois.
    Pourquoi : 6 séries ne suffisent pas pour apprendre, il en faut des dizaines.
    Exemple : une série à 25, pente +1 % par semaine, puis pente -1 % après la semaine 120.
    """
    generateur = np.random.default_rng(GRAINE)
    tableaux = {}
    for numero in range(nombre_termes):
        pente_1 = generateur.normal(0, 0.01)
        pente_2 = pente_1 if generateur.random() < 0.6 else generateur.normal(0, 0.01)
        coupure = generateur.integers(80, nombre_semaines - 40)
        pentes = np.where(np.arange(nombre_semaines) < coupure, pente_1, pente_2)
        pas = pentes + generateur.normal(0, 0.01, nombre_semaines)
        valeurs = generateur.uniform(15, 40) * np.exp(np.cumsum(pas))
        valeurs = np.clip(valeurs + generateur.normal(0, 1.0, nombre_semaines), 0, 100)
        tableaux["terme_" + str(numero)] = pd.DataFrame(
            {"date": dates_hebdomadaires(nombre_semaines), "value": valeurs})
    return tableaux


def calculer_variables(serie_avant_t):
    """
    Variables du modèle, calculées avec les données AVANT la date T seulement.
    Exemple : sur 80 semaines avant T, rend ratio, part, pente, tau, dispersion, nb_semaines et note_regles.
    """
    corrigee, flags = desaisonnaliser(serie_avant_t)
    persistance = calculer_persistance(corrigee, flags)
    regularite = calculer_regularite(corrigee)
    fenetre = corrigee.iloc[-WINDOW_WEEKS:]
    if pd.isna(persistance["valeur"]) or pd.isna(regularite["valeur"]):
        return None
    return {"ratio": persistance["ratio"], "part": persistance["part"], "pente": regularite["pente"],
            "tau": regularite["tau"], "dispersion": regularite["dispersion"],
            "nb_semaines": int(fenetre.notna().sum()), "note_regles": persistance["valeur"]}


def calculer_etiquette(serie, position):
    """
    Étiquette = 1 si le niveau des semaines T+13 à T+39 reste au moins à 80 % des 13 semaines avant T.
    Exemple : avant T médiane 40, après T médiane 36 donnent 36 / 40 = 0,9 donc 1. Après 20, donne 0.
    """
    passe = serie.iloc[position - STEP_WEEKS:position].median()
    futur = serie.iloc[position + LABEL_FROM:position + LABEL_TO].median()
    if pd.isna(passe) or pd.isna(futur) or passe <= LEVEL_FLOOR:
        return np.nan
    return 1.0 if futur / passe >= LABEL_RATIO else 0.0


def construire_jeu_entrainement(series_par_terme):
    """
    Voyage dans le temps : pour chaque terme et chaque date T (pas de 13 semaines), variables du passé et étiquette du futur.
    Exemple : 10 termes de 208 semaines donnent 10 x 10 = 100 lignes, avec la colonne position (date T).
    """
    lignes = []
    for terme, serie in series_par_terme.items():
        for position in range(MIN_PAST_WEEKS, len(serie) - LABEL_TO + 1, STEP_WEEKS):
            variables = calculer_variables(serie.iloc[:position])  # jamais de données après T
            etiquette = calculer_etiquette(serie, position)
            if variables is not None and not pd.isna(etiquette):
                lignes.append({"terme": terme, "position": position, "etiquette": etiquette, **variables})
    return pd.DataFrame(lignes)


def decouper_dans_le_temps(jeu):
    """
    Entraînement sur les dates T anciennes, test sur les récentes, jamais un mélange au hasard.
    On retire de l'entraînement les dates dont le futur déborde sur le test (sinon on triche).
    Exemple : dates T 52, 65, ..., 169 avec 70 % donnent un test à partir de 143.
    """
    dates = sorted(jeu["position"].unique())
    debut_test = dates[int(len(dates) * TRAIN_FRACTION)]
    entrainement = jeu[jeu["position"] + LABEL_TO <= debut_test]
    test = jeu[jeu["position"] >= debut_test]
    print("Découpage : entraînement", len(entrainement), "lignes, test", len(test), "lignes, test dès la semaine", debut_test)
    return entrainement, test


def sigmoide(z):
    """
    Transforme un nombre quelconque en probabilité entre 0 et 1.
    Exemple : sigmoide(0) = 0,5 et sigmoide(4) = 0,98.
    """
    return 1.0 / (1.0 + np.exp(-z))


def regression_logistique_numpy(variables, etiquettes):
    """
    Apprend une régression logistique par descente de gradient avec régularisation L2.
    Exemple : sur 330 lignes et 6 variables, rend les 6 poids, le biais, les moyennes et les écarts types.
    """
    moyennes = variables.mean(axis=0)
    ecarts = variables.std(axis=0)
    ecarts[ecarts == 0] = 1.0  # une variable constante ne divise pas par zéro
    standard = (variables - moyennes) / ecarts  # on met toutes les variables à la même échelle
    poids = np.zeros(standard.shape[1])
    biais = 0.0
    for etape in range(ML_ITERATIONS):
        erreur = sigmoide(standard @ poids + biais) - etiquettes  # probabilité moins vérité
        gradient = standard.T @ erreur / len(etiquettes) + ML_L2 * poids  # la pénalité L2 freine les poids
        poids = poids - ML_RATE * gradient
        biais = biais - ML_RATE * float(erreur.mean())
    return {"poids": poids, "biais": biais, "moyennes": moyennes, "ecarts": ecarts}


def predire_probabilites(modele, variables):
    """
    Probabilité que la tendance garde son niveau, pour chaque ligne.
    Exemple : une ligne proche de la moyenne d'apprentissage donne une probabilité proche du biais.
    """
    standard = (variables - modele["moyennes"]) / modele["ecarts"]
    return sigmoide(standard @ modele["poids"] + modele["biais"])


def calculer_auc(etiquettes, scores):
    """
    AUC par les rangs : chance qu'un cas positif ait un meilleur score qu'un cas négatif (0,5 = hasard).
    Exemple : positifs aux rangs 3 et 4 sur 4 cas : (7 - 3) / (2 x 2) = 1,0.
    """
    rangs = pd.Series(scores).rank().values  # rang moyen en cas d'égalité
    positifs = etiquettes == 1
    nb_pos = int(positifs.sum())
    nb_neg = len(etiquettes) - nb_pos
    if nb_pos == 0 or nb_neg == 0:
        return np.nan
    return float((rangs[positifs].sum() - nb_pos * (nb_pos + 1) / 2) / (nb_pos * nb_neg))


def calculer_brier(etiquettes, probabilites):
    """
    Score de Brier : moyenne des carrés des écarts entre probabilité et vérité (0 = parfait, 0,25 = hasard).
    Exemple : probabilité 0,8 quand la vérité est 1 donne (0,8 - 1)^2 = 0,04.
    """
    return float(np.mean((probabilites - etiquettes) ** 2))


def verifier_non_fuite(serie, position=100):
    """
    Test de non-fuite : changer les valeurs après T ne doit pas changer les variables.
    Exemple : on multiplie par 10 tout ce qui suit T, les variables restent identiques.
    """
    avant = calculer_variables(serie.iloc[:position])
    modifiee = serie.copy()
    modifiee.iloc[position:] = modifiee.iloc[position:] * 10 + 50
    apres = calculer_variables(modifiee.iloc[:position])
    return avant == apres


def tendances_en_desaccord(test, probabilites, nombre=10):
    """
    Les tendances où le rang du ML et le rang des règles s'écartent le plus.
    Exemple : rang ML 0,9 contre rang règles 0,2 donne un écart de 0,7.
    """
    resultat = test[["terme", "position", "etiquette", "note_regles"]].copy()
    resultat["proba_ml"] = probabilites
    resultat["rang_ml"] = resultat["proba_ml"].rank(pct=True)
    resultat["rang_regles"] = resultat["note_regles"].rank(pct=True)
    resultat["ecart"] = (resultat["rang_ml"] - resultat["rang_regles"]).abs()
    return resultat.sort_values("ecart", ascending=False).head(nombre)


def lancer_avis_ml(series_par_terme, afficher=True):
    """
    Construit le jeu, apprend, teste dans le temps et compare le ML aux règles (note de persistance).
    Exemple : affiche l'AUC et le Brier du ML et des règles sur les dates récentes.
    """
    jeu = construire_jeu_entrainement(series_par_terme)
    entrainement, test = decouper_dans_le_temps(jeu)
    modele = regression_logistique_numpy(entrainement[ML_FEATURES].values, entrainement["etiquette"].values)
    proba = predire_probabilites(modele, test[ML_FEATURES].values)
    y = test["etiquette"].values
    notes = test["note_regles"].values / 100  # la note des règles lue comme une probabilité
    metriques = {"auc_ml": calculer_auc(y, proba), "auc_regles": calculer_auc(y, notes),
                 "brier_ml": calculer_brier(y, proba), "brier_regles": calculer_brier(y, notes),
                 "part_positifs_test": float(y.mean())}
    desaccords = tendances_en_desaccord(test, proba)
    if afficher:
        afficher_valeurs("Métriques sur le test", metriques)
        afficher_valeurs("Coefficients (variables standardisées, + veut dire plus de chance de tenir)",
                         dict(zip(ML_FEATURES, modele["poids"])))
        print("Les 10 plus gros désaccords ML contre règles")
        print(desaccords.round(3).to_string(index=False))
    return {"jeu": jeu, "modele": modele, "metriques": metriques, "desaccords": desaccords}


# ---------------------------------------------------------------------------
# Outils de tracé et de comparaison, utilisés par le notebook
# ---------------------------------------------------------------------------

def tracer_serie(serie, persistance, titre="Série"):
    """
    Trace la série, la médiane de base, le seuil et la zone récente.
    Exemple : tracer_serie(serie, resultat_persistance, "Yuzu FR").
    """
    import matplotlib.pyplot as plt
    figure, axe = plt.subplots(figsize=(9, 3.2))
    axe.plot(serie.index, serie.values, color="tab:blue", label="série")
    if not pd.isna(persistance["valeur"]):
        axe.axhline(persistance["mediane_base"], color="tab:green", linestyle="--", label="médiane de base")
        axe.axhline(persistance["seuil"], color="tab:red", linestyle=":", label="seuil")
        axe.axvspan(persistance["debut_base"], persistance["fin_base"], color="tab:green", alpha=0.08)
        axe.axvspan(persistance["debut_recent"], persistance["fin_recent"], color="tab:orange", alpha=0.15)
    axe.set_title(titre + " : persistance " + str(round(persistance["valeur"], 1)))
    axe.legend(loc="upper left", fontsize=8)
    plt.show()


def tracer_contributions(tableau):
    """
    Trace les points apportés par chaque critère au score.
    Exemple : cinq barres dont la somme est le score.
    """
    import matplotlib.pyplot as plt
    figure, axe = plt.subplots(figsize=(6, 2.6))
    axe.barh(tableau["critere"], tableau["points"], color="tab:blue")
    axe.set_title("Contributions (somme = " + str(round(tableau["points"].sum(), 1)) + ")")
    plt.show()


def persistance_application(analytics, serie):
    """
    Persistance de l'application (analytics.py) sur une série, de 0 à 100. NaN si le calcul est impossible ici.
    Exemple : une série plate à 40 donne environ 47.
    """
    try:
        dates = [jour.date() for jour in serie.index]
        corrigee, _residus, saison = analytics.deseasonalize(serie.values, dates)
        return analytics.persistence_v3(corrigee, saison)[0] * 100
    except Exception as erreur:
        print("application non calculable ici (", type(erreur).__name__, ")")
        return np.nan


def comparer_avec_application(series_brutes):
    """
    Compare la persistance du laboratoire à celle de analytics.py sur les mêmes séries.
    Écarts attendus : STL contre indice simplifié. Tolérance de 5 points.
    Exemple : lab 48,2 et application 46,5 donnent un écart de 1,7, donc OK.
    """
    racine = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, racine)
    try:
        import analytics
    except Exception as erreur:
        print("analytics.py n'est pas importable ici :", erreur)
        return None
    lignes = []
    for nom, tableau in series_brutes.items():
        lab = analyser_serie(tableau)["persistance"]["valeur"]
        appli = persistance_application(analytics, nettoyer_serie(tableau).dropna())
        lignes.append({"serie": nom, "lab": lab, "application": appli, "ecart": abs(lab - appli),
                       "ok": abs(lab - appli) <= TOLERANCE_APP})
    return pd.DataFrame(lignes).round(2)


# ---------------------------------------------------------------------------
# ETAPE 10 : démonstration complète
# ---------------------------------------------------------------------------

def demo():
    """
    Enchaîne toutes les étapes sur les séries de démonstration et affiche un résumé.
    Exemple : python lab/trendpulse_lab.py
    """
    series = creer_series_demo()
    resume = []
    for nom, tableau in series.items():
        print("\n=== Série", nom, "===")
        analyse = analyser_serie(tableau, afficher=True)
        resume.append({"serie": nom, "persistance": analyse["persistance"]["valeur"],
                       "regularite": analyse["regularite"]["valeur"], "score": analyse["score"],
                       "classe": analyse["classe"]})
    print("\n=== Résumé ===")
    print(pd.DataFrame(resume).round(1).to_string(index=False))
    print("\n=== Avis ML en observation (ne change jamais le score, RG20) ===")
    lancer_avis_ml(preparer_series_ml(creer_series_aleatoires()))
    print()
    return verifier_cas()


if __name__ == "__main__":
    sys.exit(0 if demo() else 1)
