# Conformité des sources de données

Ce tableau sert à préparer un usage commercial. Il ne remplace pas un avis juridique. Chaque ligne marquée « à vérifier » doit être relue avec les conditions en vigueur avant une mise en production payante.

| Source | Accès utilisé | Usage commercial | Conditions principales | Statut |
|---|---|---|---|---|
| Google Trends | bibliothèque pytrends, non officielle | Non prévu par Google pour un accès automatisé | Conditions d'utilisation Google. Pas d'API publique officielle. Blocages 429 fréquents | à vérifier |
| Wikipedia (vues de pages) | API Wikimedia REST | Oui | Données publiques. User-Agent identifiable obligatoire. Limite de débit raisonnable | à vérifier |
| GDELT | API DOC 2.0 | Oui selon GDELT, avec citation de la source | Citation « GDELT Project ». Débit limité (429 au-delà) | à vérifier |
| Open Food Facts | API publique | Oui | Licence ODbL : citation et partage à l'identique de la base dérivée | à vérifier |
| Open Beauty Facts | API publique | Oui | Licence ODbL, comme Open Food Facts | à vérifier |
| OpenAlex | API publique | Oui | Données CC0. Source reportée dans cette version | à vérifier |
| Presse professionnelle (RSS) | flux RSS, aucun activé | Non établi | Vérification du 2026-12-04 : aucun des 10 flux n'est clairement autorisé. Food Dive interdit le data mining, Personal Care Magazine et Premium Beauty News interdisent l'usage commercial et les bases de données, Cosmetics Business exige une licence, FoodNavigator, BeverageDaily, Food Business News et Perfumer & Flavorist n'ont pas de conditions lisibles. Détail dans `data/seed/rss_feeds.json` | refusés, licence à demander |
| YouTube | YouTube Data API v3, clé du client | Oui dans le cadre des conditions de l'API | Quota de 10 000 unités par jour. Règles d'affichage et de conservation des données de l'API | à vérifier |
| Pinterest Trends | API Pinterest, jeton d'application approuvée | Selon l'accord de l'application | Accès soumis à validation par Pinterest | à vérifier |
| TikTok Creative Center | aucun, source désactivée | Non | Pas d'API ouverte. Le scraping n'est pas utilisé | désactivée |
| Graines parfum (fragrance_seed) | fichier interne | Oui | Liste rédigée pour le projet | interne |
| Import CSV | fichiers fournis par le client | Selon le client | Données du client, à ne pas réutiliser ailleurs | contrat client |
| Modèle de langue local (Ollama, qwen2.5:1.5b) | exécution locale | Oui | Licence Apache 2.0 du modèle. Aucune donnée envoyée à l'extérieur | à vérifier |

Règles appliquées dans le code : aucune source payante, aucun proxy, aucun navigateur automatisé. Une source bloquée (403, 429, robots.txt) est arrêtée pour le calcul et notée « bloquee ». Une donnée absente n'est jamais remplacée par zéro.
