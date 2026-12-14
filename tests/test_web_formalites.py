"""Tests de la route POST /prospects/{id}/formalites (Module 7/8, web/app).

Base SQLite temporaire + TestClient FastAPI (ASGI en processus, aucun reseau
externe, aucun SMTP/IMAP). WEB_TOKEN retire de l'environnement comme dans les
tests web existants : aucun controle d'authentification.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture()
def web_app(tmp_db_path: Path, initialized_db: Path):
    """Application FastAPI avec DB override vers la base temporaire."""
    from prospection.web import app as app_module

    old_override = app_module._DB_PATH_OVERRIDE
    app_module._DB_PATH_OVERRIDE = initialized_db
    yield app_module
    app_module._DB_PATH_OVERRIDE = old_override


@pytest.fixture()
def client(web_app, initialized_db, monkeypatch):
    """TestClient sans jeton (WEB_TOKEN vide/absente, comportement local).

    Override de la dependance ``get_db`` : la route ``formalites`` est un
    endpoint ``async`` execute dans le thread de la boucle evenements du
    TestClient, different de celui du thread principal. Une connexion
    ``check_same_thread=False`` evite l'erreur sqlite3 inter-threads, sans
    jamais toucher a la base de production.
    """
    import sqlite3

    monkeypatch.delenv("WEB_TOKEN", raising=False)

    def _get_db_test():
        conn = sqlite3.connect(str(initialized_db), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    web_app.app.dependency_overrides[web_app.get_db] = _get_db_test
    yield TestClient(web_app.app)
    web_app.app.dependency_overrides.clear()


def _payload() -> dict:
    return {"items": [
        {"id": "convention_tripartite",
         "libelle": "Convention tripartite signée AVANT le jour 1", "coche": True},
        {"id": "attestation_fin_de_stage", "coche": False},
    ]}


def test_formalites_prospect_inconnu_404(client):
    """Prospect inexistant : 404, aucune ecriture."""
    rep = client.post("/prospects/999999/formalites", json=_payload())
    assert rep.status_code == 404
    assert "introuvable" in rep.json()["detail"]


def test_formalites_corps_non_json_400(client, sample_prospect):
    """Corps invalide (pas du JSON) : 400."""
    rep = client.post(
        f"/prospects/{sample_prospect}/formalites",
        content="ceci n'est pas du json {",
        headers={"Content-Type": "application/json"},
    )
    assert rep.status_code == 400


def test_formalites_payload_sans_items_400(client, sample_prospect):
    """JSON valide mais sans la cle "items" (liste) : 400."""
    rep = client.post(f"/prospects/{sample_prospect}/formalites",
                      json={"items": "pas-une-liste"})
    assert rep.status_code == 400


def test_formalites_succes_accents_preserves(client, initialized_db, sample_prospect):
    """Succes : formalites_json ecrit en base, accents et cochages preservés."""
    rep = client.post(f"/prospects/{sample_prospect}/formalites", json=_payload())
    assert rep.status_code == 200
    corps = rep.json()
    assert corps["prospect_id"] == sample_prospect
    assert corps["enregistres"] == 2 and corps["coches"] == 1

    from prospection.db import connect

    conn = connect(initialized_db)
    try:
        brut = conn.execute(
            "SELECT formalites_json FROM prospects WHERE id = ?",
            (sample_prospect,),
        ).fetchone()[0]
    finally:
        conn.close()

    assert brut
    data = json.loads(brut)
    elements = {i["id"]: i for i in data["items"]}
    assert elements["convention_tripartite"]["coche"] is True
    assert elements["attestation_fin_de_stage"]["coche"] is False
    assert "signée AVANT" in elements["convention_tripartite"]["libelle"]
    # Libelle manquant repris du referentiel, avec ses accents.
    assert "Attestation de fin de stage" in elements["attestation_fin_de_stage"]["libelle"]


def test_formalites_statut_inchange(client, initialized_db, sample_prospect):
    """Aucun changement de statut : la machine a etats n'est pas sollicitee."""
    rep = client.post(f"/prospects/{sample_prospect}/formalites", json=_payload())
    assert rep.status_code == 200

    from prospection.db import connect

    conn = connect(initialized_db)
    try:
        statut = conn.execute(
            "SELECT statut FROM prospects WHERE id = ?", (sample_prospect,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert statut == "NOUVEAU"
