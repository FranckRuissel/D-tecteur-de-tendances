# Contrat d'API TrendPulse pour le front

Maquette du 2 décembre 2026. Document pour l'équipe Data et le développeur du front. Il décrit ce que le backend doit servir pour que la maquette fonctionne sans réécrire ses écrans, y compris la section « inspiration inattendue » de la newsletter.

## 1. Ce qui a été lu, ce qui manque

Lu : app.js, donnees-v3.js, donnees-editions.js, donnees-tableau.js, donnees-simulation.js, les pages (index, connexion, configuration, tableau, radar, portefeuille, client, tendance, historique), les trois newsletters (sombre, variante DA, claire), newsletter.css et exemple-portefeuille.csv.

Manque : tableau-commun.js (objet TB). Il contient des règles que le front calcule seul : tendance validée ou émergente, tendance proposable, trop tard et retrait, niveau de compatibilité, avis avant rendez-vous. Les règles de ce document qui en dépendent sont déduites de leur usage dans les pages. Elles portent la mention DEDUIT et doivent être confirmées avec ce fichier.

Les fichiers CSS et les photos ne changent pas le contrat.

## 2. Principes

- Préfixe `/api/v1`, JSON en UTF-8, dates au format ISO 8601 (AAAA-MM-JJ).
- Noms de champs en français, identiques à ceux de la maquette quand c'est possible, pour limiter le travail de mapping.
- Scores en entiers de 0 à 100. Une donnée absente vaut `null`, jamais 0 (RG05). Le front affiche un tiret.
- Chaque réponse est dans une enveloppe : `{ "donnees_simulees": true, "maj_le": "2026-12-02", "version": "v1", "data": ... }`. Les listes ajoutent `total`, `limit`, `offset`.
- Les chiffres viennent de Python. Les textes (quoi, pourquoi, phrase, inspiration) sont rédigés par le LLM à partir de faits structurés et ne contiennent aucun chiffre absent de ces faits (RG17, RG18).
- Identifiants de tendance : slug stable (`osmanthus`, `lait-de-riz`). Clients : identifiant texte.
- Le serveur calcule la fenêtre, la marge et le verdict. Le front ne les recalcule plus, pour garder une seule source de vérité.
- Secteurs du front : `food`, `fragrance`, `beauty`. Correspondance avec le contrat Data to Site : boissons, snacking, confiserie, laitier vers `food`, parfum vers `fragrance`, beauté vers `beauty`, hygiène vers `beauty` (à confirmer).
- Les routes qui touchent au profil, aux clients, aux cycles et aux rendez-vous filtrent toutes sur l'utilisateur connecté. Les clients du portefeuille sont une donnée commerciale confidentielle (RG48).
- Erreurs : `{ "code": "rdv_deja_declare", "message": "..." }` avec le statut HTTP adapté (404, 409, 422).

## 3. Routes

| Méthode | Route | Rôle | Remplace dans la maquette |
|---|---|---|---|
| GET | /referentiels | Secteurs, continents et pays, rythmes avec prochaine date, libellés de verdict, 8 types de sources, poids des critères | SECTEURS, CONTINENTS, NOMS_PAYS, RYTHMES, VERDICTS d'app.js |
| GET | /me | Profil : prénom, fonction, domaines, continents, marchés, rythme, clients | localStorage `tp-config` |
| PUT | /me | Enregistre le profil (même corps) | enregistrerConfig |
| GET | /clients | CRM : id, nom, type, secteur, marchés. Filtres `q`, `secteur`, `pays` | TP.CLIENTS |
| POST | /me/portefeuille/import | Import Excel (.xlsx), CSV ou Markdown (multipart, 500 Ko et 200 lignes au plus, première feuille seulement pour un Excel) | lireFichier de configuration.html |
| GET | /tendances | Liste allégée pour le radar et le tableau | TP.TENDANCES (liste) |
| GET | /tendances/{id} | Fiche complète | TP.TENDANCES[id] et TP_V3 |
| GET | /tendances/{id}/serie | Série hebdomadaire et profil de buzz | TP_V3.tendances[id] |
| PUT | /me/cycles/{tendance_id} | Règle le cycle (3 à 24 mois, 9 par défaut) et renvoie le temps recalculé | localStorage `tp-cycles` |
| GET | /tendances/{id}/clients | Clients du portefeuille classés par compatibilité | TB.compat par client |
| GET | /tendances/{id}/clients/{client_id} | Compatibilité détaillée d'un client quelconque | recherche « Tester un autre client » |
| GET | /clients/{id}/pistes | Tendances rapprochées d'un client | TB.rapprochements |
| GET | /tableau | Agrégat du tableau de bord en un appel | calculs de tableau.html |
| GET | /newsletter/edition?domaine=food | Édition complète d'un domaine | EDITIONS et rendre() des newsletters |
| POST | /newsletter/lu | Marque la newsletter comme lue | TP.marquerLu |
| GET | /inspirations?domaine=food | Inspirations inattendues du moment | bonus de EDITIONS |
| GET | /inspirations/{id} | Détail d'une inspiration | idem |
| POST | /inspirations/{id}/avis | Avis utile ou non, stocké seulement (RG20) | nouveau |
| GET | /rendez-vous | Liste avec contenu de préparation | TP.rendezVous |
| POST | /rendez-vous | Déclare un rendez-vous (201, 409 si déjà déclaré, 422 si trop tard) | TP.ecrireRendezVous |
| GET | /parcours | Avancement : configuré, newsletter lue, rendez-vous pris | TP.avancement |
| GET | /sante | État du service | nouveau |
| GET | /decouvertes | Candidats et promotions récents de la découverte, lecture seule. Filtre `statut` | nouveau |

Pagination des listes : `limit` (50 par défaut) et `offset`.

## 4. Formes des réponses

### 4.1 Tendance allégée (radar, tableau, newsletter)

Elle dépend de l'utilisateur : `rubrique`, `temps`, `dans_newsletter` et `trop_tard` varient selon son profil et ses cycles.

```json
{
  "id": "yuzu",
  "nom": "Yuzu",
  "secteur": "food",
  "rubrique": "proposer",
  "classe": "confirmee",
  "lecture": "Tendance validée",
  "score_durabilite": 83,
  "confiance_score": 92,
  "preuves_suffisantes": true,
  "cible": "France",
  "fenetre": { "min": 8, "max": 14, "cas": 9, "confiance": "forte" },
  "cycle_mois": 9,
  "temps": {
    "verdict": "urgence",
    "marge_min": -1,
    "marge_max": 5,
    "marge_libelle": "−1 à +5 mois"
  },
  "verdict_affiche": "urgence",
  "croissance_annuelle_pct": 37,
  "sparkline": [10.9, 11.5, null, 14.4],
  "vignette_url": "https://.../yuzu-120.jpg",
  "trop_tard": { "depuis": null, "retrait_le": null },
  "dans_newsletter": true,
  "origine_suivi": "surveillance",
  "nature": "tendance",
  "detectee_le": null
}
```

Valeurs possibles :
- `rubrique` : `proposer`, `surveiller`, `ailleurs`.
- `classe` : `buzz`, `signal_faible`, `emergente`, `confirmee`, `forte_acceleration`.
- `verdict_affiche` (DEDUIT) : `go`, `urgence`, `trop_tard`, `surveiller`, `ailleurs`.
- `fenetre.confiance` : `forte`, `moyenne`, `faible`.
- `fenetre` vaut `null` si la fenêtre n'est pas estimable. Dans ce cas `temps`, `cycle_mois` et `marge_*` valent aussi `null`.
- `sparkline` : au plus 60 points, `null` quand la donnée est absente.

- `origine_suivi` (facultatif) : `surveillance` (liste suivie par l'équipe) ou `decouverte` (trouvée par les sources, RG60). Le champ `origine` de la fiche reste le pays d'origine.
- `nature` (facultatif) : `buzz` ou `tendance`, `null` tant que la durabilité n'est pas calculée (RG61).
- `detectee_le` (facultatif) : date de détection d'une tendance découverte.
- Une tendance découverte observée depuis moins de 8 semaines est servie au maximum en classe `emergente` (RG61). Le score ne change pas.

Le paramètre `origine=decouverte` ou `origine=surveillance` filtre la liste. Une tendance découverte récente a souvent un score sous la classe `emergente` : ajouter `inclure=signal_faible` pour la voir.

Par défaut la liste ne contient que les classes `emergente` et au-dessus. Le paramètre `inclure=signal_faible` ajoute les autres.

### 4.1 bis Découvertes (GET /decouvertes, RG63)

Liste paginée, triée par score de buzz décroissant, scores absents en dernier.

```json
{
  "id": "dec-3",
  "terme": "Cloud perfume",
  "secteur": "fragrance",
  "statut": "suivi",
  "nature": "buzz",
  "score_buzz": 61.2,
  "nb_sources": 2,
  "marques": null,
  "sources": ["google_daily", "pinterest"],
  "premiere_observation": "2026-11-24",
  "derniere_observation": "2026-12-02",
  "tendance_id": "cand_3",
  "familles": ["google", "pinterest"],
  "signaux": [
    {"source": "pinterest", "famille": "pinterest", "date": "2026-12-02", "marche": "FR",
     "valeur_brute": null, "rang": 12, "hausse": 3.4, "marques": null, "reference": "cloud perfume"}
  ],
  "raison": "Promu : signal de recherche ou de contenu (pinterest) confirmé par 2 familles de sources (google, pinterest), en attente de relecture.",
  "decisions": [
    {"date": "2026-12-03T09:12:00+00:00", "action": "rename", "ancien_nom": "cloud perfum", "nouveau_nom": "Cloud perfume"}
  ]
}
```

Champs ajoutés (RG79, transparence, tous facultatifs pour le front) :

- `familles` : familles de sources distinctes. Deux familles au moins sont exigées pour une promotion.
- `signaux` : observations brutes les plus récentes (20 au plus) avec source, date, marché et valeur. Une valeur absente vaut `null`, jamais 0.
- `raison` : phrase qui explique le statut (promotion, attente, refus, retrait, fusion).
- `decisions` : décisions de relecture datées (`approve`, `reject` avec `motif`, `rename`, `merge`, `sector`, `note`).

- `statut` : `candidat` (observé), `suivi` (promu, historique et scores calculés), `publie` (validé par un administrateur), `rejete`.
- `score_buzz` : de 0 à 100, `null` si les données sont insuffisantes. Le front affiche un tiret, jamais 0.
- `sources` : `google_daily`, `google_rising`, `wikipedia_top`, `facts_food`, `facts_beauty`, `pinterest`, `youtube`, `press`, `gdelt`.
- `statut` peut aussi valoir `retire` (sans signal depuis 6 semaines, historique conservé) ou `fusionne` (regroupé avec un autre terme en relecture).
- `tendance_id` : `null` tant que le terme n'est pas promu.
- `marques` : nombre de marques différentes parmi les produits récents (Open Facts), `null` pour les autres sources.

Champs à afficher côté front : `terme`, `secteur`, `statut`, `nature`, `score_buzz`, `nb_sources`, `premiere_observation`. Sur les tendances : un repère « découverte » quand `origine_suivi` vaut `decouverte`, avec `detectee_le` et `nature`.

### 4.1 ter Relecture, exports et rapport (routes d'administration, préfixe `/api`, hors `/api/v1`)

Ajouts sans changement des routes existantes.

| Méthode | Route | Rôle |
|---|---|---|
| GET | /api/candidates | File de relecture. Chaque candidat porte aussi `first_observed`, `last_observed`, `buzz_score`, `n_sources`, `familles`, `signaux`, `raison`, `decisions` |
| PATCH | /api/candidates/{id} | Décision de relecture, rôle admin (voir le corps ci-dessous) |
| GET | /api/exports/{etape}.csv | Export CSV, séparateur point-virgule. `etape` : `collecte`, `normalisation`, `candidats`, `scores` |
| GET | /api/runs/{id}/rapport | Rapport du calcul en français simple (texte) : état des sources, termes extraits, candidats, refus, anomalies |

Découvertes suivies (RG85), champs facultatifs ajoutés sans rien changer aux champs existants :

- Chaque élément de `GET /api/trends` et de `top_trends` dans `GET /api/dashboard` porte `origine` (`officielle` ou `decouverte`), `score` (0 à 100, `null` si inconnu) et `score_type` (`ets` : score calculé par la chaîne officielle, ETS puis durabilité, ou `buzz` : score de buzz, toujours utilisé pour une découverte depuis RG90, sa durabilité étant dans `score_ets`). Le champ existant `trend.origine` garde ses valeurs (`surveillance`, `decouverte`).
- `kpis` de `GET /api/dashboard` porte `trends_official` et `trends_discovered`, avec `trends_tracked = trends_official + trends_discovered`.
- Une découverte dont le score de buzz dépasse 30 passe au statut `surveille` dans `GET /api/candidates` et entre dans les tendances suivies, au plus 10 nouvelles par nuit et 40 en tout. À 30 ou moins, elle reste au statut `candidat`, comme avant. La confirmation (`suivi`) exige toujours plus de 60 et 2 familles de sources.
- « À surveiller » désigne les tendances classées `Weak Signal` (score de 40 à 59). `kpis.watchlist` compte les couples client et tendance en veille, affichés « pistes client en veille ».

Concept, marque, statut et analyse des découvertes (RG86 à RG88), champs facultatifs :

- Éléments de `GET /api/trends` d'origine `decouverte` : `statut_decouverte` (`surveille` affiché « Suivie, non confirmée », `suivi` confirmée, `publie`), `parent_trend` (concept parent, par exemple « Ube »), `parent_trend_id` (tendance officielle ou de validation du concept, `null` sinon), `marque` (marque reconnue dans le terme, `null` sinon), `analyse_ia` (`prete` ou `en_attente`, affiché « Analyse IA en attente »).
- Score d'une découverte (RG90) : `score` reste le score de buzz et `score_type` vaut `buzz`. La durabilité calculée est dans `score_ets`, à côté. Quand la série hebdomadaire vaut zéro sur toute la période, `score_ets` est `null` et `score_ets_flag` vaut `serie_nulle`. Le front affiche alors « Pas assez de signal », jamais 0 (RG05). Les tendances officielles ne changent pas.
- `GET /api/candidates` et `GET /api/v1/decouvertes` : `parent_trend`, `parent_trend_id`, `marque`. Le champ existant `marques` (nombre de marques Open Facts) ne change pas.
- `kpis.concepts_discovered` de `GET /api/dashboard` : concepts distincts parmi les découvertes suivies (« dont N concepts distincts »).
- L'analyse IA d'une découverte est lue dans le champ existant `narrative` de `GET /api/trends/{id}`. Elle est rédigée à chaque calcul pour 5 découvertes au plus, sans chiffre inventé (RG18), avec le modèle de repli si le LLM échoue.
- Une tendance qui a moins de 8 semaines de signal est ignorée par la prévision, le bon moment et le résumé IA. Elle est listée dans `source_status._historique_insuffisant` du calcul.

Champ `jeu_demo` (booléen, RG83) ajouté à `GET /api/dashboard` et `GET /api/health` : `true` quand l'API sert le jeu de démonstration figé. Le front affiche alors « Données de démonstration ».

Corps de `PATCH /api/candidates/{id}` :

```json
{"action": "reject", "motif": "marque", "note": "nom commercial"}
```

- `action` : `approve`, `reject`, `rename` (avec `nouveau_nom`), `merge` (avec `fusion_avec`, identifiant du candidat cible), `sector` (avec `sector`), `note` (avec `note`).
- `motif` (pour `reject`) : `marque` ajoute le terme à `data/marques_exclues.txt`, toute autre valeur l'ajoute à la liste d'exclusion de mots.
- Chaque décision est écrite avec sa date et la clé qui l'a prise dans `data/suivi/journal_relecture.jsonl`.

### 4.2 Fiche tendance

Tous les champs de 4.1, plus :

```json
{
  "quoi": "L'agrume japonais s'installe dans les boissons premium et la confiserie.",
  "pourquoi": "Il reste de quoi développer avant son arrivée en France, mais la marge est courte.",
  "phrase": "L'intérêt progresse régulièrement depuis trois ans au Japon, sans retomber après ses hausses.",
  "stade": "Accélération",
  "origine": "Japon",
  "profil_aromatique": ["agrume", "zesté", "floral", "acidulé"],
  "photo": {
    "url": "https://.../yuzu-1600.jpg",
    "vignette_url": "https://.../yuzu-120.jpg",
    "position": "50% 35%",
    "credit": "Nom de l'auteur, banque d'images",
    "licence": "Unsplash"
  },
  "visuel_url": null,
  "criteres": [
    { "ordre": 1, "nom": "Persistance dans le temps", "poids": 30, "poids_libelle": "30 %", "note": 84, "source": "Mentions sociales et volume de recherche, 36 mois d'historique", "penalite": false },
    { "ordre": 2, "nom": "Régularité de croissance", "poids": 20, "poids_libelle": "20 %", "note": 80, "source": "Courbe hebdomadaire", "penalite": false },
    { "ordre": 3, "nom": "Diversité des sources", "poids": 20, "poids_libelle": "20 %", "note": 100, "source": "6 types de sources distincts sur 8, 134 signaux", "penalite": false },
    { "ordre": 4, "nom": "Diffusion géographique et catégorielle", "poids": 15, "poids_libelle": "15 %", "note": 72, "source": "Pays et catégories où le signal apparaît", "penalite": false },
    { "ordre": 5, "nom": "Adoption précoce crédible", "poids": 10, "poids_libelle": "10 %", "note": 70, "source": "Lancements de marques de niche, chefs, salons", "penalite": false },
    { "ordre": 6, "nom": "Pénalité pic événementiel", "poids": null, "poids_libelle": "−5 à −15", "note": 0, "source": "Détection de pic : hausse brutale puis retour au niveau de départ", "penalite": true }
  ],
  "confiance": {
    "score": 92,
    "seuil": 70,
    "suffisante": true,
    "details": {
      "types_sources": 6,
      "types_total": 8,
      "historique_mois": 36,
      "maj_jours": 3,
      "part_marche_cible_pct": 72,
      "cas_comparables": 9
    },
    "libelles": [
      "6 types de sources sur 8",
      "36 mois d'historique",
      "mise à jour il y a 3 jours",
      "72 % des signaux sur le marché visé",
      "9 cas comparables"
    ]
  },
  "signaux": 134,
  "sources": [
    { "texte": "Boisson pétillante agrumes lancée par une marque régionale", "type": "Lancements produits", "marche": "France", "date": "2026-11-14" }
  ],
  "inspiration": null
}
```

Précisions :
- `criteres[].poids` est numérique et vient de la configuration du backend. Le front affiche `poids_libelle`. Un changement de poids ne demande donc aucune modification du front.
- La ligne de pénalité porte `note` en points retirés, de 0 à −15, et `poids` à `null`.
- `confiance.details` est structuré et `libelles` est prêt à afficher, pour ne pas obliger le front à reformuler.
- `sources[].date` est une vraie date. La maquette affiche aujourd'hui « date simulée ».
- `visuel_url` : voir la section 7, point 10.
- `inspiration` est rempli seulement quand `rubrique` vaut `ailleurs` (section 5).

### 4.3 Série

```json
{
  "tendance_id": "yuzu",
  "pas": "semaine",
  "debut": "2023-12-04",
  "fin": "2026-11-30",
  "nb_points": 156,
  "valeurs": [null, 10.9, 14.2, 85.7],
  "profil_buzz": [8, 8, 8, 91.4, 8],
  "etiquettes": [
    { "index": 0, "texte": "nov. 2023" },
    { "index": 78, "texte": "mai 2025" },
    { "index": 155, "texte": "nov. 2026" }
  ],
  "echelle": "indice de 0 à 100",
  "croissance_annuelle_pct": 37
}
```

- `valeurs` est un indice composite d'affichage, de 0 à 100, avec `null` quand aucune source n'a de donnée. Proposition à valider : médiane des séries par source, chacune ramenée à 0 à 100 par son centile 95 sur la période. Cette série sert à la courbe. Elle n'est pas celle du score, qui utilise les séries désaisonnalisées par source.
- `profil_buzz` est un profil type constant (un pic puis un retour au niveau de départ). Il est illustratif et doit être étiqueté comme tel dans l'écran.
- `etiquettes` sont calculées par l'API à partir de `debut`. Le front ne les écrit plus en dur.

### 4.4 Compatibilité tendance et client

```json
{
  "tendance_id": "yuzu",
  "client_id": "A",
  "opportunity": 86,
  "client_fit": 94,
  "niveau": "forte",
  "criteres": [
    { "nom": "Alignement de marque", "poids": 25, "note": 100 },
    { "nom": "Compatibilité avec la cible", "poids": 20, "note": 100 },
    { "nom": "Compatibilité portefeuille", "poids": 20, "note": 100 },
    { "nom": "Pertinence marché", "poids": 15, "note": 90 },
    { "nom": "Potentiel commercial", "poids": 10, "note": 80 },
    { "nom": "Capacité à agir maintenant", "poids": 10, "note": 70 }
  ],
  "raisons": [
    "Même positionnement : premium, naturel et audace",
    "Même cible : 25-40 ans et CSP+",
    "Les boissons sont sa catégorie principale",
    "La France fait partie de ses marchés actifs"
  ],
  "etat": "a_proposer",
  "avis": { "cle": "proposer", "texte": "...", "rdv_possible": true },
  "rendez_vous": null
}
```

- `etat` : `a_proposer`, `rdv_declare`, `trop_tard`, `preuves_insuffisantes`, `profil_a_completer`.
- `profil_a_completer` : `opportunity`, `client_fit` et `criteres` valent `null`. Le front affiche déjà le message correspondant.
- `niveau` (DEDUIT) : `forte`, `bonne`, `moyenne`, `faible`. Il sert au tri et à la jauge. Les seuils sont dans TB.compatibilite, à reprendre côté serveur.
- `avis.rdv_possible` : faux seulement si le verdict est `trop_tard` (règle écrite dans tendance.html). Les preuves insuffisantes n'empêchent pas le rendez-vous.
- Le calcul : Opportunity = 0,45 x durabilité + 0,40 x Client Fit + 0,15 x timing marché. Les clients restent simulés.

### 4.5 Tableau de bord

```json
{
  "prenom": "Franck",
  "periode": { "libelle": "de la quinzaine", "libelle_action": "cette quinzaine" },
  "pistes_a_proposer": 3,
  "validees": [ { "...": "tendance allégée, la principale de la newsletter en premier" } ],
  "emergentes": [ { "...": "tendance allégée" } ],
  "portefeuille": {
    "nb_clients": 3,
    "nb_avec_piste": 3,
    "clients": [
      { "id": "E", "nom": "Maison Ardoise", "type": "Maison de parfumerie premium", "rdv_declare": false,
        "meilleure_piste": { "tendance_id": "osmanthus", "nom": "Osmanthus", "verdict_affiche": "urgence", "opportunity": 82 } }
    ]
  },
  "newsletter": { "tendance_principale_id": "osmanthus", "trouvaille_id": "hojicha", "prochain_briefing": "2026-12-15" },
  "rendez_vous": { "nb_mois": 2, "dernier": { "tendance_nom": "Osmanthus", "client_nom": "Maison Ardoise" } }
}
```

Le serveur exclut les tendances « trop tard » des listes `validees` et `emergentes`, comme le fait le tableau aujourd'hui. Les clients du portefeuille sont triés par opportunité décroissante. Le widget n'en affiche que 3, c'est le front qui tronque.

### 4.6 Édition de newsletter

```json
{
  "domaine": "food",
  "objet": "Food & Beverage · Yuzu, à proposer maintenant",
  "preentete": "La tendance de la quinzaine, et une opportunité à 86/100 pour Maison Clairval",
  "periode": { "libelle": "de la quinzaine", "libelle_action": "cette quinzaine" },
  "tendance": { "...": "fiche tendance 4.2" },
  "scores": { "durabilite": 83, "client_fit": 94, "opportunity": 86, "confiance": 92 },
  "client": {
    "id": "A", "nom": "Maison Clairval", "type": "Boissons premium", "monogramme": "MC",
    "raisons": ["...", "...", "..."],
    "action": "lancer le brief et présenter la piste à Maison Clairval cette quinzaine, tant que la marge le permet",
    "autres": ["Atelier Berlingot", "Sel & Sillon"]
  },
  "temps": {
    "fenetre": { "min": 8, "max": 14, "cas": 9, "confiance": "forte" },
    "cycle_mois": 9,
    "echelle_mois": 18,
    "marge_libelle": "−1 à +5 mois",
    "statut": "urgence",
    "phrase": "Marge courte : lancer le brief maintenant"
  },
  "inspiration": { "...": "voir section 5" },
  "prochain_briefing": "2026-12-15"
}
```

- `client` vaut `null` si aucun client du portefeuille n'est concerné. Les `scores.client_fit` et `scores.opportunity` valent alors `null`.
- Le personnage guide (Basil, Aura, Glow) et ses phrases de conseil restent côté front, ils sont éditoriaux. L'API fournit le verdict.
- Cette réponse sert l'aperçu web. L'email envoyé est un rendu HTML séparé (section 7, point 11).

### 4.7 Rendez-vous

Création :

```json
{ "tendance_id": "yuzu", "client_id": "A", "prevu": "2026-12-10" }
```

Réponse et éléments de la liste :

```json
{
  "id": 12,
  "tendance": { "id": "yuzu", "nom": "Yuzu", "vignette_url": "...", "pos": "50% 35%" },
  "client": { "id": "A", "nom": "Maison Clairval", "type": "Boissons premium" },
  "declare": "2026-12-02",
  "prevu": "2026-12-10",
  "marge_libelle": "−1 à +5 mois",
  "verdict": "urgence",
  "cycle_mois": 9,
  "preparation": {
    "quoi": "...", "pourquoi": "...",
    "raisons": ["...", "..."],
    "sources": [ { "texte": "...", "type": "...", "marche": "...", "date": "2026-11-14" } ],
    "temps": "Arrivée estimée en France dans 8 à 14 mois, d'après 9 cas comparables (confiance forte)."
  }
}
```

Le serveur fige la marge, le verdict et le cycle au moment de la déclaration, comme la maquette. Un rendez-vous est unique pour un couple tendance et client.

### 4.8 Profil et référentiels

```json
{
  "prenom": "Franck",
  "fonction": "Commercial",
  "domaines": ["food"],
  "continents": ["europe"],
  "marches": ["FR"],
  "rythme": "quinzaine",
  "clients": ["A", "B"],
  "importes": [
    { "id": "imp-7f3a", "nom": "Atelier Mèche", "type": "Bougies parfumées", "secteur": "fragrance", "marches": ["FR", "BE"], "importe": true }
  ]
}
```

`/referentiels` renvoie `secteurs`, `continents` (avec pays), `rythmes` (libellé et prochaine date), `verdicts` (libellé et phrase), `types_sources` (les 8 types : lancements produits, presse professionnelle, retail et e-commerce, recherche académique, brevets, réseaux sociaux, institutionnel et réglementaire, salons professionnels), `poids_durabilite` et `poids_client_fit`.

## 5. Inspiration inattendue

C'est la section 04 des newsletters, la « trouvaille » du tableau de bord et la rubrique `ailleurs` du radar. Elle montre une piste créative qui vient d'un autre secteur que celui du lecteur : l'osmanthus (parfum) proposé en infusion pour un lecteur Food, le hojicha (thé) comme accord boisé pour un lecteur Fragrance, le yuzu en soin éclat pour un lecteur Beauty.

### 5.1 Forme

```json
{
  "id": "insp-2026w49-food",
  "domaine": "food",
  "secteur_origine": "fragrance",
  "secteur_cible": "food",
  "tendance_id": "osmanthus",
  "titre": "Et si l'osmanthus passait en tasse ?",
  "accroche": "Piste à explorer :",
  "texte": "une infusion ou un sirop aux notes d'abricot et de thé.",
  "expert": "aromaticien",
  "avertissement": "À valider avec des données et un aromaticien.",
  "profil_aromatique": ["abricot", "cuir doux", "floral", "thé"],
  "origine_idee": "algorithme_genetique",
  "statut": "hypothese",
  "tendance_source": {
    "nom": "Osmanthus", "secteur": "fragrance",
    "lecture": "Tendance validée", "score_durabilite": 80, "confiance_score": 90
  },
  "semaine_iso": "2026-W49",
  "genere_le": "2026-12-01"
}
```

Correspondance avec la maquette :
- `bonusSecteurs` : le front compose « secteur d'origine, flèche, secteur cible » à partir de `secteur_origine` et `secteur_cible`.
- `bonusTitre` : `titre`. Le front gère le retour à la ligne, l'API ne renvoie pas de balise HTML.
- `bonusTexte` : le front met `accroche` en gras, puis `texte`, puis `avertissement`.
- Le lien « Explorer cette piste » ouvre `tendance.html?t=` suivi de `tendance_id`.

`expert` : `aromaticien` pour Food, `parfumeur` pour Fragrance, `formulateur` pour Beauty.

### 5.2 Règles

1. **Une hypothèse, pas une tendance.** Une inspiration n'a aucun score propre. Le front n'affiche jamais de note pour l'idée. Les scores montrés sont ceux de la tendance source, avec son nom.
2. **Choix des candidats.** Tendances d'un autre secteur que le domaine du lecteur, de classe `emergente` ou au-dessus (durabilité d'au moins 60), avec une confiance d'au moins 50 et non retirées. Le seuil de 50 est volontairement plus bas que les 70 d'une tendance proposée à un client, parce que l'idée est exploratoire (A VALIDER).
3. **Génération.** `genetic_ideas` (RG46) croise le profil aromatique et les ingrédients de la tendance source avec les formats du secteur cible (infusion, sirop, accord boisé, soin éclat). `idea_fitness` classe et `idea_constraints_ok` écarte. La graine est déterministe, calculée avec la semaine ISO et le domaine : le même appel dans la même semaine renvoie la même idée.
4. **Rédaction.** Le LLM local écrit titre et texte à partir de faits JSON uniquement (notes, secteurs, formats, nom de la tendance). Avant publication, des contrôles automatiques vérifient :
   - aucun chiffre absent des faits,
   - aucun pays ou lieu absent des `sources` de la tendance source. La maquette dit « comme on en trouve déjà en Chine » : cette phrase n'est permise que si une source de cette tendance porte la Chine,
   - aucune allégation de santé ni d'efficacité (« anti-âge », « booste ») : « soin éclat » est possible, une promesse mesurable ne l'est pas,
   - longueurs maximales : titre 80 caractères, texte 220 caractères,
   - `avertissement` produit par gabarit fixe avec l'expert, jamais par le LLM.
5. **Repli.** Si aucun candidat ne passe les contrôles, `inspiration` vaut `null`. Le front masque alors la section 04. Aujourd'hui les pages plantent sur `b.id`, voir la section 7.
6. **Cohérence avec la fiche tendance.** Quand `rubrique` vaut `ailleurs`, la fiche renvoie l'`inspiration` du domaine du lecteur. Elle renvoie `cycle_mois`, `temps.marge_*` et le classement clients à `null` ou vides : la maquette dit déjà que le cycle et la marge ne s'appliquent pas.
7. **La rubrique est contextuelle.** Le yuzu est `proposer` pour un lecteur Food et `ailleurs` pour un lecteur Beauty. La rubrique ne se stocke donc pas dans la tendance, elle se calcule pour chaque lecteur.
8. **Tableau de bord.** La ligne « La trouvaille » du widget newsletter utilise la même inspiration (même `id`, même secteur d'origine pour le titre « Trouvaille venue du ... »).
9. **Avis.** `POST /inspirations/{id}/avis` stocke un « utile » ou « pas utile ». Aucun effet sur les scores, les poids, les seuils (RG20). Il peut servir plus tard à régler l'aptitude des idées à la main.
10. **Traçabilité.** Chaque idée publiée est conservée en ajout seul (RG14), avec les faits d'entrée, la graine, la version du modèle de langage et le résultat des contrôles. On peut ainsi expliquer pourquoi une idée est apparue.

## 6. Règles calculées par le serveur

### 6.1 Fenêtre, marge et verdict

Règle de `fenetre()` dans app.js, reprise à l'identique :

- `centre = (min + max) / 2 - cycle`
- `go` si `centre > 6`, `urgence` si `centre >= 1`, sinon `trop_tard`
- `marge_min = min - cycle` et `marge_max = max - cycle`
- libellé : `+` pour un nombre positif, `−` pour un négatif, `0` sinon, puis « mois ». Exemple : « −1 à +5 mois ».

Vecteurs de test, cycle de 9 mois :

| Tendance | min | max | centre | Verdict | Marge |
|---|---|---|---|---|---|
| osmanthus | 10 | 18 | 5 | urgence | +1 à +9 |
| yuzu | 8 | 14 | 2 | urgence | −1 à +5 |
| tremella | 14 | 22 | 9 | go | +5 à +13 |
| centella | 6 | 12 | 0 | trop_tard | −3 à +3 |
| black-garlic | 12 | 20 | 7 | go | +3 à +11 |
| matcha-sale | 14 | 22 | 9 | go | +5 à +13 |
| hojicha | 18 | 30 | 15 | go | +9 à +21 |
| lait-de-riz | 12 | 26 | 10 | go | +3 à +17 |

Cycle de 12 mois : yuzu devient `trop_tard` (centre −1), osmanthus reste `urgence` (centre 2), tremella passe à `urgence` (centre 6), black-garlic à `urgence` (centre 4).

### 6.2 Durabilité, lecture et classes

- Score de durabilité = moyenne pondérée des cinq notes divisée par la somme des poids, moins la pénalité. Vérifié sur les huit tendances de la maquette : division par 95, résultat arrondi, par exemple osmanthus 80,32 affiché 80, yuzu 83,16 affiché 83, centella 82,53 affiché 83. La maquette vient du prototype v3, pas de `scoring.py`, mais la bulle d'aide du front dit « ramenée sur 100, moins une pénalité ».
- `lecture` (DEDUIT des données) : score d'au moins 75 pour « Tendance validée », de 60 à 74 pour « Tendance émergente ». En dessous de 60, la tendance n'apparaît pas dans les listes par défaut.
- Correspondance avec nos classes : 0 à 39 `buzz`, 40 à 59 `signal_faible`, 60 à 74 `emergente`, 75 à 89 `confirmee`, 90 et plus `forte_acceleration`. Ces seuils restent à valider.
- Preuves suffisantes : confiance d'au moins 70.

### 6.3 Rubrique et verdict affiché (DEDUIT)

- `proposer` : tendance validée, preuves suffisantes, au moins un client du portefeuille concerné.
- `surveiller` : tendance émergente, ou preuves insuffisantes.
- `ailleurs` : secteur hors des domaines du lecteur, retenue comme inspiration.
- `verdict_affiche` : `ailleurs` si la rubrique l'est. `trop_tard` si le verdict de temps l'est. Pour une tendance validée, le verdict de temps. Sinon `surveiller`.

### 6.4 Trop tard

Quand le verdict d'une tendance devient `trop_tard` pour un utilisateur, le serveur enregistre `trop_tard.depuis`. La tendance reste visible à part, puis elle est retirée du radar trois semaines après (`retrait_le`, DEDUIT de `suiviTropTard`).

### 6.5 Croissance annuelle

Moyenne des 12 dernières semaines contre les 12 mêmes semaines un an plus tôt, en pourcentage arrondi. Cette définition reproduit 7 tendances sur 8 de la maquette. L'écart de lait-de-riz (51 au lieu de 45) vient probablement de son historique de 14 mois. Valeur `null` si l'historique fait moins de 64 semaines.

## 7. Adaptations côté front

1. **Retirer les données embarquées** : TENDANCES et CLIENTS d'app.js, donnees-v3.js, donnees-editions.js, donnees-tableau.js, donnees-simulation.js. Tout vient de l'API.
2. **Remplacer le stockage local** : `tp-config`, `tp-rdv`, `tp-cycles`, `tp-trop-tard`, `tp-lu` deviennent des appels API. La connexion simulée de la session devient une vraie authentification (section 9).
3. **Gérer les valeurs nulles.** Aujourd'hui `f.min` plante si `fenetre` est nul (tendance.html, tableau.html, radar.html). Même risque pour `inspiration` dans les trois newsletters, pour un client sans profil, pour une série absente.
4. **Titre de l'inspiration** : plus de balise `<br>` dans les données.
5. **Poids des critères** : afficher `poids_libelle` à la place de `c.poids` dans tendance.html.
6. **Photos** : donnees-tableau.js force des URL Unsplash et Pexels en dur. Elles passent dans `photo`, avec crédit et licence. En production, les images sont hébergées chez nous.
7. **Dates des sources** : afficher les dates ISO formatées, plus « date simulée ».
8. **Fonctions TB à remplacer** par des champs de l'API : `verdict_affiche`, `rubrique`, `etat`, `niveau`, `avis`, `trop_tard`.
9. **Clients importés** : configuration.html reconnaît un import par `id.startsWith('IMP')`. Utiliser le champ `importe`.
10. **Illustration de la newsletter** : l'objet illustré est un SVG dessiné pour une tendance précise (yuzu, osmanthus, tremella). Quand la tendance de la semaine change, il faut un visuel par tendance. Soit l'API fournit `visuel_url` (SVG ou PNG à fond transparent), soit le front utilise un visuel générique par domaine quand `visuel_url` vaut `null`.
11. **Email** : le rendu envoyé par mail est un gabarit HTML à part. Les animations, le flou de fond (`backdrop-filter`) et la police Google Fonts de newsletter.css ne passent pas dans beaucoup de messageries. L'aperçu web actuel reste valable.
12. **Textes** : les phrases de conseil (CONSEIL) et les libellés de statut restent côté front. Le texte « La courbe monte sans retomber, à l'inverse d'un buzz » dépend du score, à garder côté front ou à passer dans l'API.
13. **Indicateur de simulation** : afficher la pastille « Données simulées » quand `donnees_simulees` vaut `true`, la retirer sinon.
14. **Pagination** sur le radar et le portefeuille.

## 8. Correspondance avec le pipeline

| Champ du front | Origine côté pipeline |
|---|---|
| score_durabilite, criteres, penalite | score_durability, RG06 v2, explication RG31 |
| confiance | indicateurs de confiance, drapeaux, intervalle (RG24, RG25) |
| fenetre, cas comparables | forecast_series et peak_estimate (RG45) |
| valeurs de la série, croissance | séries normalisées par source (RG42), affichage composite |
| stade, classe | statuts et confirmation (RG43) |
| sources | collect et normalize, avec vraies dates (RG53) |
| profil_aromatique | faits issus de normalize |
| quoi, pourquoi, phrase | narrate, LLM sous contrôle (RG17, RG18) |
| opportunity, client_fit, criteres client, raisons | match_clients (RG49) et score_timing |
| inspiration | ideate (genetic_ideas, RG46), puis narrate |
| édition de newsletter | digest (RG47) |
| profil, cycles, rendez-vous, avis | tables utilisateur (RG48) |
| export de secours vers le site | RG55 |

## 9. Décisions retenues et questions encore ouvertes

Les décisions ci-dessous sont celles retenues par Data pour avancer. Elles sont provisoires et modifiables dans config.py, sans changer le contrat.

| N° | Sujet | Décision retenue | Raison |
|---|---|---|---|
| 2 | Seuils de classes | 60 émergente, 75 validée, confiance minimale 70 | 75 et 70 sont déjà ceux du front (Validée, Preuves insuffisantes) |
| 3 | Hygiène | Rattachée à Beauty, pas de quatrième domaine | Le front a trois domaines (food, fragrance, beauty) |
| 4 | Série de la courbe | Indice composite de 0 à 100 (médiane des sources, chacune ramenée par son centile 95), réservé à l'affichage | Le score garde ses séries désaisonnalisées par source, la courbe ne le contredit pas |
| 5 | Cycle | 9 mois par défaut, réglable de 3 à 24 | C'est la valeur et la plage de la maquette |
| 6 | Confiance minimale d'une inspiration | 50, contre 70 pour une tendance proposée à un client | L'idée est exploratoire et porte toujours l'avertissement d'expert |
| 7 | Retrait « trop tard » | 3 semaines après le passage en trop tard | Valeur de la maquette |
| 8 | Authentification | Jeton simple pour le prototype, SSO d'entreprise plus tard | Hors périmètre du challenge |
| 9 | Photos | Banques libres (Unsplash, Pexels) avec crédit et licence, images hébergées chez nous, aucune photo de personne | Évite les droits d'image et les données personnelles |
| 10 | Visuel de newsletter | Visuel générique par domaine, `visuel_url` facultatif par tendance | Un visuel par tendance est trop coûteux pour le prototype |
| 11 | Clients | Simulés pour le challenge, aucune donnée réelle | Pas de consentement ni de format réel disponibles |
| 12 | Email | Hors périmètre du challenge, aperçu web seulement | Le gabarit HTML d'email est une étape ultérieure |

Reste ouverte, car Data ne peut pas la trancher seule :

1. **tableau-commun.js.** Les règles marquées DEDUIT (validée, proposable, trop tard, niveau de compatibilité, avis avant rendez-vous) sont implémentées telles que déduites. Elles seront comparées à ce fichier dès qu'il sera fourni, et corrigées si elles diffèrent.

### Import du portefeuille

- Formats acceptés : .xlsx, .csv, .md. Colonnes attendues : nom, type, secteur, pays (même format que exemple-portefeuille.csv).
- Pour un .xlsx, seule la première feuille est lue, les formules ne sont pas évaluées et les macros sont ignorées. Un fichier .xlsm est refusé.
- La réponse liste les clients importés et les lignes ignorées avec la raison (secteur inconnu, pays inconnu, nom vide, doublon).
- Les clients importés sont rattachés à l'utilisateur seul (RG48) et marqués `importe: true`.
- Côté front, l'attribut `accept` du champ fichier doit ajouter .xlsx, et le fichier est envoyé à l'API au lieu d'être lu dans le navigateur.
