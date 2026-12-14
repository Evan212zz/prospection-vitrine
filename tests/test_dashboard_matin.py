"""Tests de la commande ``dashboard matin`` (rapport pré-vol d'envoi, 14/12).

Cinq tests : tri par les gardes sender (OK / domaine / sans e-mail / protégé),
sortie texte lisible, sortie JSON parsable, et section relances à venir
(fenêtre J+7..J+10, comptes protégés exclus). Base temporaire via
``initialized_db``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prospection import dashboard  # noqa: E402

runner = CliRunner()


@pytest.fixture()
def cfg_patch(initialized_db: Path, monkeypatch):
    def _fake_get_config():
        return SimpleNamespace(
            db_path=Path(initialized_db),
            envoi=SimpleNamespace(
                send_days=[2, 3, 4], send_hour_start=8, send_hour_end=10,
                quota_journalier=35,
            ),
            relance=SimpleNamespace(
                delai_jours=7, relance_min_days=7, relance_max_days=10,
            ),
        )

    monkeypatch.setattr(dashboard, "get_config", _fake_get_config)
    monkeypatch.setenv("COLUMNS", "10000")
    return initialized_db


def _inserer(conn: sqlite3.Connection, nom: str, site_url, email) -> int:
    cur = conn.execute(
        "INSERT INTO entreprises (nom, code_naf, site_url, source) "
        "VALUES (?, '6201Z', ?, 'test')",
        (nom, site_url),
    )
    cur = conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact, score) "
        "VALUES (?, 'A_ENVOYER', ?, 80)",
        (int(cur.lastrowid), email),
    )
    return int(cur.lastrowid)


@pytest.fixture()
def file_mixed(cfg_patch):
    conn = sqlite3.connect(str(cfg_patch))
    try:
        _inserer(conn, "ACME SOFTWARE", "https://acme.fr", "contact@acme.fr")
        _inserer(conn, "MAUVAIS DOMAINE SARL", "https://site-officiel.fr", "info@autre-domaine.fr")
        _inserer(conn, "SANS ADRESSE SA", "https://sans.fr", None)
        _inserer(conn, "KORALIX", "https://koralix.fr", "contact@koralix.fr")
        conn.commit()
    finally:
        conn.close()


def test_matin_trie_par_gardes(file_mixed):
    result = runner.invoke(dashboard.app, ["matin"])
    assert result.exit_code == 0, result.output
    assert "Envoyables nets : 1" in result.output
    assert "domaine à valider : 1" in result.output
    assert "sans e-mail : 1" in result.output
    assert "protégés : 1" in result.output
    assert "MAUVAIS DOMAINE SARL" in result.output  # la ligne bloquee est affichee
    assert "ACME SOFTWARE" not in result.output  # les OK ne sont pas listes


def test_matin_json_parsable(file_mixed):
    result = runner.invoke(dashboard.app, ["matin", "--json"])
    assert result.exit_code == 0, result.output
    etat = json.loads(result.output.strip())
    assert etat["compte"] == {"OK": 1, "DOMAINE": 1, "SANS_EMAIL": 1, "PROTEGE": 1}
    assert len(etat["file_a_envoyer"]) == 4
    assert "creneau_ok" in etat and "quota" in etat
    assert etat["dernier_run"] is None  # base neuve : aucune table runs remplie


def test_matin_base_vide_sans_run(cfg_patch):
    result = runner.invoke(dashboard.app, ["matin"])
    assert result.exit_code == 0, result.output
    assert "Envoyables nets : 0" in result.output
    assert "Aucun run nocturne" in result.output


def _inserer_relancable(conn: sqlite3.Connection, nom: str, statut: str, jours: int) -> int:
    """Prospect ENVOYE/RELANCE avec dernier contact il y a ``jours`` jours.

    ENVOYE -> ligne dans ``envois`` (statut ENVOYE) ; RELANCE -> ligne dans
    ``relances``. ``sent_at`` est calcule avec ``datetime('now', '-N days')``.
    """
    cur = conn.execute(
        "INSERT INTO entreprises (nom, code_naf, site_url, source) "
        "VALUES (?, '6201Z', 'https://exemple.fr', 'test')",
        (nom,),
    )
    prospect_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact, score) "
        "VALUES (?, ?, 'contact@exemple.fr', 70)",
        (prospect_id, statut),
    )
    if statut == "ENVOYE":
        conn.execute(
            "INSERT INTO envois (prospect_id, sujet, statut, sent_at) "
            "VALUES (?, 'Premier contact', 'ENVOYE', datetime('now', ?))",
            (prospect_id, f"-{jours} days"),
        )
    else:
        conn.execute(
            "INSERT INTO relances (prospect_id, numero, sujet, statut, sent_at) "
            "VALUES (?, 1, 'Relance', 'ENVOYE', datetime('now', ?))",
            (prospect_id, f"-{jours} days"),
        )
    return prospect_id


def test_matin_relances_fenetre_et_exclusions(cfg_patch):
    """Fenetre J+7..J+10 : dans la fenetre = affiche ; hors fenetre et
    compte protege = jamais affiches."""
    conn = sqlite3.connect(str(cfg_patch))
    try:
        dans = _inserer_relancable(conn, "DANS FENETRE SARL", "ENVOYE", 8)
        hors = _inserer_relancable(conn, "HORS FENETRE SAS", "ENVOYE", 20)
        protege = _inserer_relancable(conn, "KORALIX SERVICES", "ENVOYE", 8)
        conn.commit()
    finally:
        conn.close()

    result = runner.invoke(dashboard.app, ["matin", "--json"])
    assert result.exit_code == 0, result.output
    etat = json.loads(result.output.strip())
    ids = [x["id"] for x in etat["relances_a_venir"]]
    assert ids == [dans]
    assert hors not in ids and protege not in ids
    assert etat["relances_a_venir_total"] == 1
    assert etat["relances_fenetre_jours"] == [7, 10]
    entree = etat["relances_a_venir"][0]
    assert entree["nom"] == "DANS FENETRE SARL"
    assert entree["jours_depuis"] == 8

    texte = runner.invoke(dashboard.app, ["matin"])
    assert texte.exit_code == 0, texte.output
    assert "Relances a venir (fenetre J+7..J+10) : 1" in texte.output
    assert "DANS FENETRE SARL" in texte.output
    assert "HORS FENETRE SAS" not in texte.output
    assert "KORALIX SERVICES" not in texte.output


def test_matin_relances_statut_relance_et_borne(cfg_patch):
    """Statut RELANCE : la derniere relance compte comme dernier contact ;
    la liste JSON est bornee a 10 ids."""
    conn = sqlite3.connect(str(cfg_patch))
    try:
        relance = _inserer_relancable(conn, "DEJA RELANCE EURL", "RELANCE", 9)
        for i in range(12):
            _inserer_relancable(conn, f"FOURNISSEUR LOGICIEL {i}", "ENVOYE", 7)
        conn.commit()
    finally:
        conn.close()

    result = runner.invoke(dashboard.app, ["matin", "--json"])
    assert result.exit_code == 0, result.output
    etat = json.loads(result.output.strip())
    assert etat["relances_a_venir_total"] == 13
    assert len(etat["relances_a_venir"]) == 10
    ids = [x["id"] for x in etat["relances_a_venir"]]
    assert relance in ids
    entree = next(x for x in etat["relances_a_venir"] if x["id"] == relance)
    assert entree["statut"] == "RELANCE"
    assert entree["jours_depuis"] == 9
