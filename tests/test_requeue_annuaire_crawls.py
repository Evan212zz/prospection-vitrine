"""Tests du one-shot ``scripts/requeue_annuaire_crawls.py`` (triage 14/12).

Couverture cible (max 5) :
1. nouvelle arete ERREUR_CRAWL -> NOUVEAU dans le graphe db.TRANSITIONS ;
2. logique ``_juger`` (annuaire / transitoire / robots / sans URL) ;
3. simulation par defaut : aucune ecriture ;
4. ``--appliquer`` : annuaire -> NOUVEAU + site_url effacee, transitoire ->
   A_CRAWLER, robots -> ERREUR_CRAWL conserve ;
5. comptes proteges ignores (id 3/8 ne peuvent pas etre ERREUR_CRAWL ici, on
   verifie le predicat).
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

SCRIPT_PATH = ROOT / "scripts" / "requeue_annuaire_crawls.py"


@pytest.fixture(scope="module")
def script():
    """Charge ``scripts/requeue_annuaire_crawls.py`` comme module (sans l'exécuter)."""
    spec = importlib.util.spec_from_file_location("requeue_annuaire_crawls", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def run_script(script, initialized_db: Path, monkeypatch):
    """Retourne ``run(args)`` : invoque le CLI avec get_config() détourné."""
    from prospection import db as db_module
    from types import SimpleNamespace

    def _fake_get_config() -> SimpleNamespace:
        return SimpleNamespace(
            db_path=Path(initialized_db),
            envoi=SimpleNamespace(quota_journalier=35),
        )

    monkeypatch.setattr(db_module, "get_config", _fake_get_config)

    def run(args: list[str] | None = None):
        return CliRunner().invoke(script.main, args or [])

    return run


# ---------------------------------------------------------------------------
# Données d'entrée (INSERT directs = données, jamais des transitions)
# ---------------------------------------------------------------------------
def _inserer(
    conn: sqlite3.Connection, nom: str, site_url: str | None, note: str,
    statut: str = "ERREUR_CRAWL",
) -> int:
    cur = conn.execute(
        "INSERT INTO entreprises (nom, code_naf, site_url, source) "
        "VALUES (?, '6201Z', ?, 'test')",
        (nom, site_url),
    )
    eid = int(cur.lastrowid)
    cur = conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, note) VALUES (?, ?, ?)",
        (eid, statut, note),
    )
    return int(cur.lastrowid)


def _etat(conn: sqlite3.Connection, pid: int) -> tuple[str, str | None]:
    row = conn.execute("SELECT statut, note FROM prospects WHERE id = ?", (pid,)).fetchone()
    return str(row[0]), row[1]


# ---------------------------------------------------------------------------
# 1. Graphe d'états
# ---------------------------------------------------------------------------
def test_arete_erreur_crawl_vers_nouveau():
    from prospection import db

    assert db.STATUT_NOUVEAU in db.TRANSITIONS[db.STATUT_ERREUR_CRAWL]
    assert db.STATUT_A_CRAWLER in db.TRANSITIONS[db.STATUT_ERREUR_CRAWL]
    # Aucune autre porte de sortie ajoutee au passage.
    assert db.TRANSITIONS[db.STATUT_ERREUR_CRAWL] == frozenset(
        {db.STATUT_A_CRAWLER, db.STATUT_NOUVEAU}
    )


# ---------------------------------------------------------------------------
# 2. Logique de triage
# ---------------------------------------------------------------------------
def test_juger_classesLesQuatreFamilles(script):
    action, motif = script._juger("https://annuaire.lafrenchtechbfc.fr/x", "ReadTimeout ...")
    assert action == "annuaire" and "lafrenchtechbfc" in motif
    action, _ = script._juger("https://www.infoisinfo.fr/fiche", "ConnectionError ...")
    assert action == "annuaire"  # annuaire prioritaire meme si note transitoire
    action, motif = script._juger(
        "https://biximontreal.com", "requests: SSLError: handshake failure"
    )
    assert action == "requeue" and "transitoire" in motif
    action, _ = script._juger("https://www.skinsoft.org", "toutes les pages bloquées par robots.txt (4/4)")
    assert action == "conserve"
    action, _ = script._juger(None, "échec crawl (aucune page OK)")
    assert action == "conserve"


def test_proteges_et_domaines(script):
    assert script._est_protege(3, "QUELCONQUE") is True
    assert script._est_protege(8, "QUELCONQUE") is True
    assert script._est_protege(9, "KORALIX SERVICES") is True
    assert script._est_protege(9, "STAGE DEV SARL") is False
    assert script._domaine_site("https://WWW.Example.FR/page") == "example.fr"
    assert script._est_annuaire("besancon.infoisinfo.fr") == "infoisinfo.fr"
    assert script._est_annuaire("example.fr") is None


# ---------------------------------------------------------------------------
# 3. Simulation par defaut : aucune ecriture
# ---------------------------------------------------------------------------
def test_simulation_aucune_ecriture(run_script, initialized_db):
    conn = sqlite3.connect(str(initialized_db))
    try:
        pid_ann = _inserer(conn, "INTIREALITY SOLUTIONS", "https://annuaire.lafrenchtechbfc.fr/f", "requests: ReadTimeout")
        pid_tmp = _inserer(conn, "BIXI", "https://biximontreal.com", "requests: SSLError: Max retries")
        pid_rob = _inserer(conn, "SKINSOFT", "https://www.skinsoft.org", "toutes les pages bloquées par robots.txt (4/4)")
        conn.commit()

        result = run_script([])
        assert result.exit_code == 0, result.output
        assert "mode : simulation" in result.output
        assert "[simulation]" in result.output
        for pid in (pid_ann, pid_tmp, pid_rob):
            assert _etat(conn, pid)[0] == "ERREUR_CRAWL"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Application : chaque famille au bon endroit
# ---------------------------------------------------------------------------
def test_appliquer_triage_complet(run_script, initialized_db):
    conn = sqlite3.connect(str(initialized_db))
    try:
        pid_ann = _inserer(conn, "INTIREALITY SOLUTIONS", "https://annuaire.lafrenchtechbfc.fr/f", "requests: ReadTimeout")
        pid_tmp = _inserer(conn, "BIXI", "https://biximontreal.com", "requests: SSLError: Max retries")
        pid_rob = _inserer(conn, "SKINSOFT", "https://www.skinsoft.org", "toutes les pages bloquées par robots.txt (4/4)")
        pid_nouv = _inserer(conn, "ANCIEN ANNUAIRE SARL", "https://www.map-france.com/fiche", "sourcing legacy", statut="NOUVEAU")
        conn.commit()

        result = run_script(["--appliquer"])
        assert result.exit_code == 0, result.output

        statut, note = _etat(conn, pid_ann)
        assert statut == "NOUVEAU" and "annuaire" in note
        # URL parasite effacee : find_urls reprendra la main.
        site = conn.execute(
            "SELECT e.site_url FROM entreprises e JOIN prospects p ON p.entreprise_id = e.id "
            "WHERE p.id = ?", (pid_ann,)
        ).fetchone()[0]
        assert site is None

        # Deja NOUVEAU avec URL d'annuaire : statut inchange, URL effacee, note ajoutee.
        statut, note = _etat(conn, pid_nouv)
        assert statut == "NOUVEAU" and "annuaire" in str(note)
        site = conn.execute(
            "SELECT e.site_url FROM entreprises e JOIN prospects p ON p.entreprise_id = e.id "
            "WHERE p.id = ?", (pid_nouv,)
        ).fetchone()[0]
        assert site is None

        statut, note = _etat(conn, pid_tmp)
        assert statut == "A_CRAWLER" and "transitoire" in note

        assert _etat(conn, pid_rob)[0] == "ERREUR_CRAWL"
    finally:
        conn.close()
