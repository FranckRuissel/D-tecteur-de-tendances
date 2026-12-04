"""
Tests des newsletters (RG47), abonnements (RG48), fichier client (RG49) et
lancement (RG50, RG51), sans reseau, SQLite en memoire, envoi en dry run.
"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import collect
import config
import conftest
import newsletter
import pipeline
import run as runner
from api import create_app
from models import (
    Client, ImportBatch, NewsletterDelivery, NewsletterIssue, Run, RunStatus, Subscription, SubscriptionIn,
    SystemState, create_api_key,
)

H = {"X-API-Key": "test-key"}
EMAIL = "alice.test@exemple.org"


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(collect, "_transport", conftest.make_transport())
    monkeypatch.setattr(collect, "_sleep", lambda s: None)
    monkeypatch.setattr(collect.GoogleTrendsCollector, "_fetch", conftest.fake_google_fetch)


@pytest.fixture
def client(session, session_factory, offline):
    with TestClient(create_app(session_factory)) as c:
        yield c


@pytest.fixture
def composed(session, offline):
    run = pipeline.run_now(session, requested_by="test", as_of_date=conftest.TODAY.isoformat(),
                           trend_ids=["food_yuzu", "food_matcha", "beauty_centella"])
    assert run.status == RunStatus.SUCCESS, run.error
    return run


def _outbox():
    return Path(config.OUTBOX_DIR)


def _subscribe(session, sectors=("food_beverage",), owner=0, email=EMAIL, markets=("europe",), **extra):
    data = SubscriptionIn(email=email, first_name="Alice", sectors=list(sectors), markets=list(markets), consent=True,
                          **extra)
    sub, _state = newsletter.create_subscription(session, data, owner)
    token = re.search(r"/confirm/([A-Za-z0-9_\-]+)", (_outbox() / ("confirmation_sub" + str(sub.id) + ".txt"))
                      .read_text(encoding="utf-8")).group(1)
    return sub, token


def _send(session):
    return newsletter.send_week(session, dry_run=True, today=conftest.TODAY)


# ---------------------------------------------------------------------------
# RG47 editions
# ---------------------------------------------------------------------------


def test_quatre_editions_et_version_a_la_recomposition(session, composed):
    week = newsletter.edition_week(conftest.TODAY)
    issues = newsletter.latest_issues(session, week)
    assert set(issues) == {"food_beverage", "fragrance", "beauty", "general"}
    newsletter.compose_all(session, composed, conftest.TODAY)
    assert newsletter.latest_issues(session, week)["food_beverage"].version == issues["food_beverage"].version + 1


def test_sections_vides_omises(session, composed):
    issue = newsletter.latest_issues(session, newsletter.edition_week(conftest.TODAY))["food_beverage"]
    sub = Subscription(id=99, email="x@y.z", first_name="Alice", sectors=["food_beverage"], markets=["europe"],
                       blocks=["tendances"], client_scope="all", client_ids=[], owner_key_id=0,
                       consent_at=datetime.now(timezone.utc))
    sections, _subject, html_value, text_value, _u = newsletter.build_email(issue, sub)
    assert "inspiration" not in sections and "clients" not in sections
    assert "Une idée inspirante" not in html_value and "Clients potentiels" not in html_value
    # Aucune section de remplissage : pas de titre de section sans contenu
    assert "aucune tendance" not in text_value.lower()


def test_edition_vide_non_envoyee(session, caplog):
    caplog.set_level(logging.INFO, logger="trendpulse.newsletter")
    out = newsletter.compose_all(session, None, conftest.TODAY)
    assert all(v["status"] == "vide" for v in out.values())
    assert any("vide" in r.message for r in caplog.records)
    sub, token = _subscribe(session)
    newsletter.confirm_subscription(session, token)
    stats = _send(session)
    assert stats.get("edition_vide") == 1 and not stats.get("dry_run")
    assert session.scalar(select(func.count(NewsletterDelivery.id))) == 0


def test_objets_des_editions(session):
    food = {"sector": "food_beverage", "sector_label": "Food & Beverage", "n_trends": 3}
    assert newsletter.subject_for(food, "Alice") == "Alice, 3 tendances émergentes en Food & Beverage cette semaine"
    general = {"sector": "general", "sector_label": "toutes catégories", "n_trends": 2}
    assert newsletter.subject_for(general, "Alice") == "Alice, la veille TrendPulse de la semaine"


def test_fiche_tendance_complete_et_signal_contraire_jamais_vide(session, composed):
    cards = newsletter.trend_cards(session)
    assert cards
    for c in cards:
        assert c["counter_signal"] and all(x for x in c["counter_signal"])
        assert c["status_label"] and "projection statistique" in c["projection"].lower()
        assert c["intensity"] is None or 0 <= c["intensity"] <= 100
        assert len(c["evidence"]) <= 2 and all(e["source"] and e["date"] for e in c["evidence"])


def test_client_simule_etiquete_et_section_absente_sans_client(session, composed, monkeypatch):
    issue = newsletter.latest_issues(session, newsletter.edition_week(conftest.TODAY))["food_beverage"]
    sub = Subscription(id=98, email="x@y.z", first_name="Alice", sectors=["food_beverage"], markets=["europe"],
                       blocks=config.NEWSLETTER_BLOCKS, client_scope="all", client_ids=[], owner_key_id=7,
                       consent_at=datetime.now(timezone.utc))
    sections, *_rest = newsletter.build_email(issue, sub)
    assert "clients" not in sections        # aucun client importe par la cle 7, demo desactivee
    monkeypatch.setattr(config, "NEWSLETTER_DEMO_CLIENTS", True)
    issue.content = newsletter.compose_content(session, "food_beverage", issue.iso_week, newsletter.trend_cards(session))
    sections, _s, html_value, _t, _u = newsletter.build_email(issue, sub)
    if sections.get("clients"):
        assert len(sections["clients"]) <= config.NEWSLETTER_MAX_CLIENTS
        assert "clients de démonstration (simulés)" in html_value


def test_dry_run_outbox_lien_de_desinscription_et_aucun_email_dans_l_edition(session, composed, caplog):
    caplog.set_level(logging.INFO)
    sub, token = _subscribe(session, sectors=("food_beverage", "general"))
    newsletter.confirm_subscription(session, token)
    stats = _send(session)
    assert stats.get("dry_run", 0) >= 1
    files = sorted(_outbox().glob("*_sub" + str(sub.id) + ".html"))
    assert files
    page = files[0].read_text(encoding="utf-8")
    assert "/api/subscriptions/unsubscribe/" in page and "Se désinscrire en un clic" in page
    assert "<script" not in page.lower() and "<img" not in page.lower() and 'width="600"' in page
    assert files[0].with_suffix(".txt").exists()
    for issue in session.scalars(select(NewsletterIssue)):
        assert EMAIL not in json.dumps(issue.content) and EMAIL not in (issue.html or "")
    for f in _outbox().glob("*"):
        assert EMAIL not in f.read_text(encoding="utf-8")
    assert all(EMAIL not in r.getMessage() for r in caplog.records)
    # Jamais deux envois de la meme edition au meme abonnement
    assert _send(session).get("deja_envoye", 0) >= 1


def test_envoi_smtp_en_tete_list_unsubscribe(session, composed, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent.append(msg)

    monkeypatch.setattr(newsletter.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(config, "SMTP_HOST", "smtp.exemple.test")
    monkeypatch.setattr(config, "SMTP_FROM", "veille@exemple.test")
    sub, token = _subscribe(session)
    newsletter.confirm_subscription(session, token)
    stats = newsletter.send_week(session, dry_run=False, today=conftest.TODAY)
    assert stats.get("sent") == 1 and sent
    assert sent[0]["List-Unsubscribe"].startswith("<" + config.PUBLIC_API_URL)
    assert sent[0]["Subject"].startswith("Alice, ")


# ---------------------------------------------------------------------------
# RG48 abonnements
# ---------------------------------------------------------------------------


def test_double_opt_in_et_desinscription_en_un_clic(client, session, composed):
    body = {"email": EMAIL, "first_name": "Alice", "sectors": ["food_beverage"], "markets": ["europe"],
            "consent": True}
    r = client.post("/api/subscriptions", headers=H, json=body)
    assert r.status_code == 202 and r.json()["consent_text_version"] == config.CONSENT_TEXT_VERSION
    assert client.post("/api/subscriptions", headers=H, json={**body, "consent": False}).status_code == 422
    sub = session.scalar(select(Subscription))
    assert sub.confirm_token_hash and not sub.confirmed_at
    # Non confirme : rien n'est envoye
    assert not _send(session).get("dry_run")
    text_value = (_outbox() / ("confirmation_sub" + str(sub.id) + ".txt")).read_text(encoding="utf-8")
    token = re.search(r"/confirm/([A-Za-z0-9_\-]+)", text_value).group(1)
    assert token not in (sub.confirm_token_hash or "")            # stocke en hash seulement
    assert client.get("/api/subscriptions/confirm/" + token).status_code == 200
    assert client.get("/api/subscriptions/confirm/" + token).status_code == 404   # usage unique
    assert _send(session).get("dry_run") == 1
    # La confirmation porte le meme suffixe : sans ce filtre, le resultat dependait de l'ordre du systeme de fichiers
    page = next(p for p in _outbox().glob("*_sub" + str(sub.id) + ".html")
                if not p.name.startswith("confirmation")).read_text(encoding="utf-8")
    link = re.search(r"/api/subscriptions/unsubscribe/([A-Za-z0-9_.\-]+)", page).group(1)
    assert client.get("/api/subscriptions/unsubscribe/" + link).status_code == 200    # sans cle d'API
    assert client.get("/api/subscriptions/unsubscribe/" + link).status_code == 404
    session.expire_all()
    assert session.get(Subscription, sub.id).unsubscribed_at is not None
    newsletter.compose_all(session, composed, conftest.TODAY)
    assert not _send(session).get("dry_run")


def test_abonnement_me_et_routes_admin(client, session):
    body = {"email": EMAIL, "first_name": "Alice", "sectors": ["beauty"], "markets": ["france"], "consent": True}
    _row, key = create_api_key(session, "commercial", "commercial", ["CLI-FB-01"])
    hk = {"X-API-Key": key}
    assert client.post("/api/subscriptions", headers=hk, json=body).status_code == 202
    me = client.get("/api/subscriptions/me", headers=hk).json()
    assert me["sectors"] == ["beauty"] and me["markets"] == ["france"]
    upd = {"first_name": "Alice", "sectors": ["beauty", "general"], "markets": ["asie_pacifique"],
           "blocks": ["tendances"], "client_scope": "selected", "client_ids": ["CLI-FB-01"]}
    assert client.put("/api/subscriptions/me", headers=hk, json=upd).json()["sectors"] == ["beauty", "general"]
    assert client.put("/api/subscriptions/me", headers=hk, json={**upd, "client_ids": ["CLI-BE-01"]}).status_code == 403
    assert client.get("/api/subscriptions", headers=hk).status_code == 403
    assert len(client.get("/api/subscriptions", headers=H).json()) == 1
    sub_id = me["id"]
    assert client.delete("/api/subscriptions/" + str(sub_id), headers=hk).status_code == 403
    assert client.delete("/api/subscriptions/" + str(sub_id), headers=H).status_code == 204


def test_purge_des_abonnements_desinscrits(session):
    sub, token = _subscribe(session)
    newsletter.confirm_subscription(session, token)
    sub.unsubscribed_at = datetime.now(timezone.utc) - timedelta(days=config.SUBSCRIPTION_RETENTION_DAYS_AFTER_UNSUB + 1)
    session.commit()
    assert newsletter.purge_unsubscribed(session) == 1
    assert session.scalar(select(func.count(Subscription.id))) == 0


# ---------------------------------------------------------------------------
# RG49 fichier client
# ---------------------------------------------------------------------------


def test_commercial_ne_voit_que_ses_clients_importes(client, session):
    _r1, key_a = create_api_key(session, "commercial A", "commercial", ["CLI-FB-01"])
    _r2, key_b = create_api_key(session, "commercial B", "commercial", ["CLI-FB-02"])
    rows = [{"id": "REAL-A1", "label": "Client reel A1", "sector": "food_beverage", "active_markets": ["FR"]}]
    r = client.post("/api/clients/import?kind=clients", headers={"X-API-Key": key_a}, json=rows)
    assert r.status_code == 200 and r.json()["accepted"] == 1
    session.expire_all()
    imported = session.get(Client, "REAL-A1")
    assert imported.owner_key_id == _r1.id and imported.client_data_source.value == "reel"
    seen_a = {c["id"] for c in client.get("/api/clients", headers={"X-API-Key": key_a}).json()}
    seen_b = {c["id"] for c in client.get("/api/clients", headers={"X-API-Key": key_b}).json()}
    assert seen_a == {"CLI-FB-01", "REAL-A1"} and "REAL-A1" not in seen_b
    assert client.get("/api/recommendations/REAL-A1", headers={"X-API-Key": key_b}).status_code == 403
    assert client.get("/api/recommendations/REAL-A1", headers={"X-API-Key": key_a}).status_code == 200
    _rl, key_l = create_api_key(session, "lecteur", "lecture")
    assert client.post("/api/clients/import?kind=clients", headers={"X-API-Key": key_l}, json=rows).status_code == 403


def test_import_rejette_formules_fichiers_trop_gros_et_non_utf8(client, session, monkeypatch):
    csv_body = ("id,label,sector\nREAL-F1,=HYPERLINK(\"http://x\"),food_beverage\nREAL-F2,Client sain,beauty\n"
                "REAL-F3,@SUM(A1),beauty\n")
    r = client.post("/api/clients/import?kind=clients", headers={**H, "Content-Type": "text/csv"}, content=csv_body)
    out = r.json()
    assert out["accepted"] == 1 and {x["line"] for x in out["rejected"]} == {2, 4}
    assert all("formule" in x["reason"] or "= + - ou @" in x["reason"] for x in out["rejected"])
    sales = "concept_id,market,week,metric,value,source_name\n+food_yuzu,FR,2026-10-26,units,1,x\n"
    r = client.post("/api/clients/import?kind=sales&client_id=CLI-FB-01", headers={**H, "Content-Type": "text/csv"},
                    content=sales)
    assert r.json()["accepted"] == 0 and "= + - ou @" in r.json()["rejected"][0]["reason"]
    monkeypatch.setattr(config, "IMPORT_MAX_BYTES", 100)
    big = "id,label,sector\n" + "\n".join("R" + str(i) + ",Client,beauty" for i in range(20))
    assert client.post("/api/clients/import?kind=clients", headers={**H, "Content-Type": "text/csv"},
                       content=big).status_code == 413
    monkeypatch.setattr(config, "IMPORT_MAX_BYTES", 5 * 1024 * 1024)
    monkeypatch.setattr(config, "IMPORT_MAX_ROWS", 3)
    assert client.post("/api/clients/import?kind=clients", headers={**H, "Content-Type": "text/csv"},
                       content=big).status_code == 413
    latin = "id,label,sector\nR1,Société,beauty\n".encode("latin-1")
    assert client.post("/api/clients/import?kind=clients", headers={**H, "Content-Type": "text/csv"},
                       content=latin).status_code == 422
    batches = list(session.scalars(select(ImportBatch)))
    assert batches and batches[0].valid_rows == 1 and batches[0].rejected_rows == 2
    # Le fichier brut n'est pas conserve : seules les lignes valides des ventes vont dans data/import
    assert not list(Path(config.CSV_IMPORT_DIR).glob("*.csv")) or all(
        "+food" not in f.read_text(encoding="utf-8") for f in Path(config.CSV_IMPORT_DIR).glob("*.csv"))


def test_format_attendu_documente_clients_et_ventes():
    text_value = (config.DATA_DIR / "import" / "format_attendu.csv.exemple").read_text(encoding="utf-8")
    assert "concept_id,market,week,metric,value,source_name" in text_value
    assert "id,label,sector" in text_value


# ---------------------------------------------------------------------------
# RG50 lancement et RG51 retention
# ---------------------------------------------------------------------------


def test_rattrapage_au_demarrage(session):
    monday = datetime(2026, 11, 16, 6, 30, tzinfo=timezone.utc)
    out = pipeline.startup_catchup(session, now=monday)
    assert out["run_created"] is not None and out["digest_created"] is not None
    kinds = {r.params.get("kind") for r in session.scalars(select(Run))}
    assert kinds == {"full", "digest"}
    # Run deja en attente : pas de doublon
    again = pipeline.startup_catchup(session, now=monday)
    assert again["run_created"] is None
    # Un mardi, pas de composition rattrapee
    tuesday = monday + timedelta(days=1)
    for r in session.scalars(select(Run)):
        r.status, r.finished_at = RunStatus.SUCCESS, tuesday
    session.commit()
    assert pipeline.startup_catchup(session, now=tuesday) == {"run_created": None, "digest_created": None}


def test_battement_dans_system_state_et_planification(session_factory):
    from apscheduler.schedulers.background import BackgroundScheduler

    pipeline.heartbeat(session_factory)
    with session_factory() as s:
        beat = s.get(SystemState, pipeline.HEARTBEAT_KEY)
        assert beat is not None and "at" in beat.value
    sched = pipeline.schedule_jobs(BackgroundScheduler(timezone="UTC"), session_factory)
    ids = {j.id for j in sched.get_jobs()}
    assert {"weekly_full_run", "weekly_digest_compose", "weekly_newsletter_send", "worker_heartbeat",
            "daily_collect"} <= ids
    trig = str(sched.get_job("weekly_full_run").trigger)
    assert "day_of_week='sun'" in trig and "hour='22'" in trig
    assert "day_of_week='mon'" in str(sched.get_job("weekly_newsletter_send").trigger)


def test_purge_dry_run_ne_supprime_rien(session, composed, capsys):
    from models import RawPoint, SourceObservation

    before = (session.scalar(select(func.count(RawPoint.id))), session.scalar(select(func.count(SourceObservation.id))))
    plan, old = runner.purge_plan(session)
    assert {p["table"] for p in plan} >= {"raw_points", "source_observations.raw_payload", "data/outbox",
                                          *config.NEVER_PURGED_TABLES}
    assert all(p["rows"] == 0 for p in plan) and old == []         # durees a None : rien de concerne
    assert config.RETENTION_RAW_PAYLOAD_DAYS is None and config.RETENTION_RAW_POINTS_DAYS is None
    after = (session.scalar(select(func.count(RawPoint.id))), session.scalar(select(func.count(SourceObservation.id))))
    assert before == after


def test_doctor_rapporte_base_worker_et_ollama(session, session_factory):
    checks = {name: (ok, detail) for name, ok, detail in runner.doctor(session)}
    assert checks["base"][0] is True and checks["worker"][0] is False
    pipeline.heartbeat(session_factory)
    checks = {name: (ok, detail) for name, ok, detail in runner.doctor(session)}
    assert checks["worker"][0] is True and "ollama" in checks and "taille des donnees" in checks
