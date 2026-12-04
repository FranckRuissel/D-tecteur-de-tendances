"""
Demonstration du Swagger : execute chaque fonctionnalite dans /docs avec de vraies entrees, enregistre la video
et ecrit les resultats observes dans resultats.md.

    pip install playwright && playwright install ffmpeg      # Google Chrome doit etre installe
    API_URL=http://localhost:8001 API_KEY=<cle> OUTBOX=<dossier data/outbox de l'API> python docs/demo/demo_swagger.py

A lancer sur une base de demonstration : plusieurs routes ecrivent des donnees.
"""
import json
import os
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

API = os.environ.get("API_URL", "http://localhost:8001").rstrip("/")
CLE = os.environ["API_KEY"]
OUTBOX = Path(os.environ.get("OUTBOX", "data/outbox"))
SORTIE = Path(os.environ.get("SORTIE", Path(__file__).resolve().parent))
PAUSE = float(os.environ.get("PAUSE", "1.6"))


def lire(chemin):
    req = urllib.request.Request(API + chemin, headers={"X-API-Key": CLE})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def jeton(motif):
    """Jeton le plus recent ecrit dans l'outbox (envoi en dry run)."""
    for f in sorted(OUTBOX.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        trouve = re.search(motif, f.read_text(encoding="utf-8", errors="ignore"))
        if trouve:
            return trouve.group(1)
    return None


match = lire("/api/matches?limit=1")[0]
candidats = lire("/api/candidates?limit=1")
dernier_run = lire("/api/dashboard")["kpis"]["last_run_id"]
memo = {}


def abonnement():
    return memo.get("abonnement") or lire("/api/subscriptions")[-1]["id"]


# (fonctionnalite, methode, chemin, parametres, corps, statuts attendus). Une valeur appelable est calculee au dernier moment.
CAS = [
    ("Etat de l'API, base, worker et IA", "get", "/api/health", {}, None, [200]),
    ("Chiffres cles et sources", "get", "/api/dashboard", {}, None, [200]),
    ("Suivi d'un calcul", "get", "/api/runs/{run_id}", {"run_id": dernier_run}, None, [200]),
    ("Lancer un calcul (editions)", "post", "/api/runs", {}, {"requested_by": "demo", "kind": "digest"}, [202]),
    ("Liste des tendances", "get", "/api/trends", {"sector": "food_beverage"}, None, [200]),
    ("Fiche d'une tendance", "get", "/api/trends/{trend_id}", {"trend_id": "food_yuzu", "market": "FR"}, None, [200]),
    ("Explication du score", "get", "/api/trend/{trend_id}/explain", {"trend_id": "food_yuzu", "market": "FR"}, None, [200]),
    ("Projection statistique", "get", "/api/predict/{trend_id}", {"trend_id": "food_yuzu", "market": "FR"}, None, [200]),
    ("Retro-test", "get", "/api/trackrecord", {}, None, [200]),
    ("Clients", "get", "/api/clients", {}, None, [200]),
    ("Matches tendance x client", "get", "/api/matches", {"limit": 5}, None, [200]),
    ("Alertes", "get", "/api/alerts", {}, None, [200]),
    ("Recommandations d'un client", "get", "/api/recommendations/{client_id}", {"client_id": match["client_id"]}, None, [200]),
    ("Historique des recommandations", "get", "/api/recommendations/{client_id}/history", {"client_id": match["client_id"]}, None, [200]),
    ("Pitch commercial", "get", "/api/pitch/{trend_id}/{client_id}", {"trend_id": match["trend_id"], "client_id": match["client_id"], "market": match["market"]}, None, [200]),
    ("Brief exportable", "get", "/api/brief/{match_id}", {"match_id": match["id"], "format": "markdown"}, None, [200]),
    ("Simulation what-if", "post", "/api/whatif", {}, {"trend_id": "food_yuzu", "client_id": "CLI-FB-01", "market": "US", "innovation_cycle_months": 6}, [200]),
    ("Retour commercial", "post", "/api/feedback", {}, {"match_id": match["id"], "status": "contacted", "note": "Appel prevu jeudi"}, [201]),
    ("Import de clients", "post", "/api/clients/import", {"kind": "clients"}, [{"id": "CLI-TEST-01", "label": "Client de test", "sector": "food_beverage", "active_markets": ["FR"], "innovation_cycle_months": 12}], [200]),
    ("Agent IA : question", "post", "/api/agent/chat", {}, {"session_id": "demo", "message": "Pourquoi le yuzu a ce score ?", "context": {"trend_id": "food_yuzu", "market": "FR"}}, [200]),
    ("Agent IA : synthese", "post", "/api/agent/synthesis", {}, {"kind": "trend_brief", "trend_id": "food_yuzu", "market": "FR"}, [200]),
    ("Radar de nouveaux sujets", "get", "/api/candidates", {"limit": 5}, None, [200]),
    ("Validation d'un candidat", "patch", "/api/candidates/{candidate_id}", {"candidate_id": candidats[0]["id"] if candidats else 1}, {"action": "reject"}, [200]),
    ("Abonnement a la newsletter", "post", "/api/subscriptions", {}, {"email": "demo.%d@exemple.org" % time.time(), "first_name": "Camille", "sectors": ["food_beverage"], "markets": ["europe"], "consent": True}, [202]),
    ("Confirmation (double opt-in)", "get", "/api/subscriptions/confirm/{token}", {"token": lambda: jeton(r"/confirm/([A-Za-z0-9_\-]+)")}, None, [200]),
    ("Mon abonnement", "get", "/api/subscriptions/me", {}, None, [200]),
    ("Modifier mon abonnement", "put", "/api/subscriptions/me", {}, {"first_name": "Camille", "sectors": ["food_beverage", "beauty"], "markets": ["europe"]}, [200]),
    ("Liste des abonnements", "get", "/api/subscriptions", {}, None, [200]),
    ("Apercu d'une edition", "get", "/api/newsletters/preview", {"sector": "general"}, None, [200]),
    ("Envoi des editions (dry run)", "post", "/api/newsletters/send", {"dry_run": "true"}, None, [200]),
    ("Desinscription en un clic", "get", "/api/subscriptions/unsubscribe/{token}", {"token": lambda: jeton(r"/api/subscriptions/unsubscribe/([A-Za-z0-9_.\-]+)")}, None, [200]),
    ("Suppression d'un abonnement", "delete", "/api/subscriptions/{subscription_id}", {"subscription_id": abonnement}, None, [204]),
    ("v1 : sante", "get", "/api/v1/sante", {}, None, [200]),
    ("v1 : referentiels", "get", "/api/v1/referentiels", {}, None, [200]),
    ("v1 : enregistrer le profil", "put", "/api/v1/me", {}, {"prenom": "Camille", "domaines": ["food"], "rythme": "hebdo", "clients": ["CLI-FB-01"]}, [200]),
    ("v1 : profil", "get", "/api/v1/me", {}, None, [200]),
    ("v1 : clients", "get", "/api/v1/clients", {"limit": 5}, None, [200]),
    ("v1 : import de portefeuille", "post", "/api/v1/me/portefeuille/import", {}, "FICHIER", [200]),
    ("v1 : tendances", "get", "/api/v1/tendances", {"limit": 3}, None, [200]),
    ("v1 : fiche tendance", "get", "/api/v1/tendances/{tendance_id}", {"tendance_id": "food_yuzu"}, None, [200]),
    ("v1 : serie temporelle", "get", "/api/v1/tendances/{tendance_id}/serie", {"tendance_id": "food_yuzu"}, None, [200]),
    ("v1 : regler le cycle", "put", "/api/v1/me/cycles/{tendance_id}", {"tendance_id": "food_yuzu"}, {"cycle_mois": 9}, [200]),
    ("v1 : clients d'une tendance", "get", "/api/v1/tendances/{tendance_id}/clients", {"tendance_id": "food_yuzu"}, None, [200]),
    ("v1 : compatibilite client", "get", "/api/v1/tendances/{tendance_id}/clients/{client_id}", {"tendance_id": "food_yuzu", "client_id": "CLI-FB-01"}, None, [200]),
    ("v1 : pistes d'un client", "get", "/api/v1/clients/{client_id}/pistes", {"client_id": "CLI-FB-01", "inclure_non_proposables": "true"}, None, [200]),
    ("v1 : tableau de bord", "get", "/api/v1/tableau", {}, None, [200]),
    ("v1 : newsletter", "get", "/api/v1/newsletter/edition", {"domaine": "food"}, None, [200]),
    ("v1 : newsletter lue", "post", "/api/v1/newsletter/lu", {}, {"domaine": "food"}, [200]),
    ("v1 : inspirations", "get", "/api/v1/inspirations", {"domaine": "food"}, None, [200]),
    ("v1 : fiche inspiration", "get", "/api/v1/inspirations/{inspiration_id}", {"inspiration_id": lambda: memo.get("inspiration")}, None, [200]),
    ("v1 : avis sur l'inspiration", "post", "/api/v1/inspirations/{inspiration_id}/avis", {"inspiration_id": lambda: memo.get("inspiration")}, {"avis": "utile"}, [201]),
    ("v1 : declarer un rendez-vous", "post", "/api/v1/rendez-vous", {}, {"tendance_id": "food_yuzu", "client_id": "CLI-FB-01"}, [201]),
    ("v1 : rendez-vous", "get", "/api/v1/rendez-vous", {}, None, [200]),
    ("v1 : parcours", "get", "/api/v1/parcours", {}, None, [200]),
]

BANDEAU = """(t) => { let b = document.getElementById('demo-bandeau'); if (!b) { b = document.createElement('div'); b.id = 'demo-bandeau';
  b.style = 'position:fixed;left:0;right:0;bottom:0;z-index:99999;background:#0f172a;color:#fff;font:600 18px system-ui;padding:12px 20px';
  document.body.appendChild(b); } b.textContent = t; }"""


def executer(page, methode, chemin, params, corps):
    bloc = page.locator('.opblock-%s:has(.opblock-summary-path[data-path="%s"])' % (methode, chemin)).first
    bloc.locator(".opblock-summary-control").click()
    bloc.locator(".execute").wait_for(timeout=15000)
    for nom, valeur in params.items():
        ligne = bloc.locator('tr[data-param-name="%s"]' % nom)
        if ligne.locator("select").count():
            ligne.locator("select").select_option(str(valeur))
        else:
            ligne.locator("input").first.fill(str(valeur))
    if corps == "FICHIER":
        contenu = "nom,type,secteur,pays\nMaison Exemple,naturel,food,France\n,vide,food,France\n"
        bloc.locator('input[type="file"]').set_input_files({"name": "portefeuille.csv", "mimeType": "text/csv", "buffer": contenu.encode()})
    elif corps is not None:
        bloc.locator("textarea.body-param__text").fill(json.dumps(corps, indent=2, ensure_ascii=False))
    gabarit = re.sub(r"\\\{[^}]+\\\}", "[^/?]+", re.escape(chemin))
    bouton = bloc.locator(".execute")
    bouton.scroll_into_view_if_needed()
    time.sleep(PAUSE / 2)
    with page.expect_response(lambda r: r.request.method == methode.upper() and re.search(gabarit + r"($|\?)", r.url), timeout=150000) as attente:
        bouton.click()
    reponse = attente.value
    try:
        texte = reponse.text()
    except Exception:
        texte = ""
    bloc.locator(".live-responses-table").first.wait_for(timeout=15000)
    bloc.locator(".live-responses-table").first.evaluate("e => e.scrollIntoView({block: 'start'})")
    return bloc, reponse.status, texte


def main():
    resultats = []
    videos = SORTIE / "video"
    videos.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        navigateur = p.chromium.launch(channel="chrome")
        contexte = navigateur.new_context(viewport={"width": 1280, "height": 800}, record_video_dir=str(videos), record_video_size={"width": 1280, "height": 800})
        page = contexte.new_page()
        page.goto(API + "/docs")
        page.locator(".btn.authorize").first.wait_for(timeout=60000)
        page.evaluate(BANDEAU, "TrendPulse : demonstration du Swagger avec de vraies requetes")
        time.sleep(PAUSE * 2)
        page.locator(".btn.authorize").first.click()
        formulaire = page.locator(".modal-ux .auth-container").first
        formulaire.locator("input").first.fill(CLE)
        formulaire.locator("button.authorize").click()
        time.sleep(PAUSE)
        page.locator(".modal-ux .close-modal").click()
        for numero, (nom, methode, chemin, params, corps, attendus) in enumerate(CAS, start=1):
            titre = "%d/%d  %s  (%s %s)" % (numero, len(CAS), nom, methode.upper(), chemin)
            page.evaluate(BANDEAU, titre)
            try:
                valeurs = {k: (v() if callable(v) else v) for k, v in params.items()}
                if any(v is None for v in valeurs.values()):
                    raise RuntimeError("entree introuvable : " + ", ".join(k for k, v in valeurs.items() if v is None))
                bloc, statut, texte = executer(page, methode, chemin, valeurs, corps)
                ok = statut in attendus
                if chemin == "/api/v1/inspirations" and ok:
                    donnees = json.loads(texte)["data"]
                    memo["inspiration"] = donnees[0]["id"] if donnees else None
                if chemin == "/api/subscriptions" and methode == "get" and ok:
                    memo["abonnement"] = json.loads(texte)[-1]["id"]
                extrait = re.sub(r"\s+", " ", texte)[:220]
                page.evaluate(BANDEAU, titre + "  ->  " + str(statut) + (" OK" if ok else " ECHEC"))
                time.sleep(PAUSE)
                bloc.locator(".opblock-summary-control").click()
            except Exception as exc:
                statut, ok, extrait = "-", False, str(exc).splitlines()[0][:220]
                page.evaluate(BANDEAU, titre + "  ->  ECHEC")
                time.sleep(PAUSE)
                page.reload()
                page.locator(".btn.authorize").first.wait_for(timeout=60000)
            resultats.append((numero, nom, methode.upper(), chemin, statut, ok, extrait))
            print(numero, "OK " if ok else "KO ", statut, methode.upper(), chemin, "" if ok else extrait, flush=True)
        reussis = sum(r[5] for r in resultats)
        page.evaluate(BANDEAU, "Termine : %d reussis sur %d" % (reussis, len(resultats)))
        time.sleep(PAUSE * 3)
        video = page.video
        contexte.close()
        video.save_as(str(SORTIE / "demo_swagger.webm"))
        video.delete()
        navigateur.close()
    videos.rmdir()
    lignes = ["# Demonstration du Swagger : resultats observes", "",
              "Executee le %s sur %s. %d reussis sur %d." % (datetime.now().strftime("%Y-%m-%d %H:%M"), API, reussis, len(resultats)), "",
              "| # | Fonctionnalite | Route | Statut HTTP | Resultat | Debut de la reponse |", "|---|---|---|---|---|---|"]
    for n, nom, m, c, s, ok, x in resultats:
        lignes.append("| %d | %s | `%s %s` | %s | %s | %s |" % (n, nom, m, c, s, "OK" if ok else "**ECHEC**", x.replace("|", "\\|").replace("`", "'")))
    (SORTIE / "resultats.md").write_text("\n".join(lignes) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
