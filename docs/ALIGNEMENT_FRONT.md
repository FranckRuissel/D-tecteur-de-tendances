# Alignement data / front (3 décembre 2026)

Pour l'équipe data. Ce que le front affiche aujourd'hui, ce qui a changé côté data, et ce qu'il manque pour que « Arrivée estimée en France » sorte du modèle.

## Ce qui a changé dans ce dépôt

- Les clients de démonstration du seed (`client_data_source = simule`) ne sont plus rapprochés ni listés. Seuls comptent les clients envoyés par le front (`POST /api/clients/import?kind=clients`, `client_data_source = reel`).
  - Helper : `models.clients_actifs(session, sector=None)`.
  - Utilisé par `pipeline.step_match_clients`, `/api/clients`, `/api/matches`, `/api/v1` en mode base et la synthèse newsletter.
  - `CLIENTS_SIMULES=1` (variable d'environnement) rétablit l'ancien comportement. Les tests l'activent, car ils s'appuient sur le seed.
- Les lignes de `data/seed/clients.json` restent en base (rien n'est supprimé) mais sont ignorées.
- Un client du front n'a besoin que de `id`, `label`, `sector`. Les autres champs de `ClientIn` sont facultatifs : un critère absent est « non disponible » et le score est renormalisé (RG05).

## Pourquoi « Arrivée estimée » reste vide

Ce n'est pas un bug de calcul. `scoring.analog_window` exige au moins 3 cas comparables vérifiés par secteur (`config.ANALOG["min_cases"]`), et `analytics.find_analogs` (alignement DTW) exige en plus l'historique Google Trends de ces cas (`case_series`).

État de `data/seed/comparable_cases.csv` :

| Secteur | Cas vérifiés utilisables | Manque |
|---|---|---|
| food_beverage | 2 (CC-FB-001, CC-FB-002) | 1 cas au moins |
| beauty | 0 | 3 cas |
| fragrance | 0 | 3 cas |

Cas déjà ébauchés, à trancher à la source :

- CC-FB-003 Dubai Chocolate : date du premier signal contradictoire (déc. 2023 ou 2024).
- CC-FB-004 White Claw : mois de lancement 2016 manquant (`parse_partial_date` refuse l'année seule).
- CC-BE-001 Cushion : année seule pour le premier signal (2008). Le communiqué Amorepacific donnerait mars 2008.
- CC-BE-002 BB cream : premier signal non tranché.
- CC-FB-005, CC-FB-006, CC-BE-003, CC-FR-001, CC-FR-002 : aucune date sourcée.

Pour chaque cas : `first_signal_date` (AAAA-MM-JJ ou AAAA-MM), `mainstream_date`, `observed_delay_months`, `source_url` lisible, `verified=true`. Aucun cas n'a été inventé ici : la règle RG10 l'interdit.

Ensuite, relancer le workflow `calcul-data`. Le front n'a rien à changer : il lit `analog_delay_low` et `analog_delay_high` et affiche la fenêtre dès qu'elle existe.

Point de méthode à trancher : les cas food actuels sont US vers US. Appliqués à des tendances japonaises vers la France, ils donneraient un délai de 36 à 50 mois, sans rapport avec un yuzu déjà mûr en France (`maturity_stage = maturite`, 14 lancements concurrents). Il faudrait des cas JP vers FR / DE (CC-FB-005 et 006 vont dans ce sens).

## Ce que le front consomme déjà

- `/api/trends` et `/api/trends/{id}` : score, confiance, séries hebdomadaires, narration, fenêtre (quand elle existe).
- `/api/predict/{id}` : direction et fiabilité de la projection statistique, affichées sur la fiche tendance (mode réel). Les valeurs `expected_relative` ne sont pas affichées : leur référence (niveau actuel ou pic) n'est pas documentée.

## Pour brancher les vrais clients

1. Le front envoie son portefeuille à `POST /api/clients/import?kind=clients` (JSON). Le relais Node `/data-api` ne fait que du GET : il faut lui ajouter le POST.
2. Le workflow `calcul-data` produit les rapprochements à la prochaine exécution.
3. Le front lit `/api/matches?client_id=...` et affiche `opportunity_score`, `fit_score` et les critères.

## Textes

`LLM_ENABLED=false` sur GitHub Actions : la narration reste en gabarit technique (« Matcha (food_beverage), observé sur 52 semaines. Classe Weak Signal. Types de sources actifs : … »). Un gabarit en français lisible dans `newsletter.py` / `agent.py` éviterait de montrer ces identifiants.
