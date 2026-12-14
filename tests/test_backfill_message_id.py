"""Tests du one-shot ``scripts/backfill_message_id.py`` (ticket T4).

Le script est charge par chemin (il n'est pas dans le paquet ``prospection``)
et resout le chemin de la base via ``db.get_config()`` : celui-ci est donc
patche pour pointer vers une base SQLite temporaire (jamais la base de
production ``prospection.db``).

Couverture (2 tests maximum, charte PROMPT_NUIT) :
  - simulation par defaut : la liste prospect_id / message_id s'affiche,
    ``prospects.message_id`` reste NULL, resume ``mises a jour = 0`` ;
  - mode ``--appliquer`` : le ``smtp_message_id`` du premier envoi ENVOYE est
    copie dans ``prospects.message_id`` ; les envois sans identifiant, les
    prospects deja remplis et les deuxiemes envois du meme prospect sont
    ignores ; relance idempotente ; la colonne statut reste ENVOYE.

Aucun reseau, aucun SMTP, aucun IMAP, aucune ecriture hors base temporaire.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

# Ajouter src/ au path (comme conftest.py) pour importer prospection.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

SCRIPT_PATH = ROOT / "scripts" / "backfill_message_id.py"


# ---------------------------------------------------------------------------
# Chargement du script et isolation de la base
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def script():
    """Charge ``scripts/backfill_message_id.py`` comme module (sans l'exécuter)."""
    spec = importlib.util.spec_from_file_location("backfill_message_id", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def run_script(script, initialized_db: Path, monkeypatch):
    """Retourne ``run(args)`` : invoque le CLI avec ``get_config()`` détourné."""
    from prospection import db as db_module

    def _fake_get_config() -> SimpleNamespace:
        return SimpleNamespace(db_path=Path(initialized_db))

    monkeypatch.setattr(db_module, "get_config", _fake_get_config)

    def run(args: list[str] | None = None):
        return CliRunner().invoke(script.main, args or [])

    return run


# ---------------------------------------------------------------------------
# Helpers d'insertion (données d'entrée ; statuts posés via transition())
# ---------------------------------------------------------------------------
def _creer_prospect_envoye(conn: sqlite3.Connection, nom: str) -> int:
    """Crée entreprise + prospect, amène le prospect en ENVOYE via la machine
    à états (:func:`prospection.db.transition`), retourne son id."""
    cur = conn.execute(
        "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
        "site_url, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (None, None, nom, "6201Z", "SARL", "https://exemple.fr", "test"),
    )
    entreprise_id = int(cur.lastrowid)
    cur = conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact) "
        "VALUES (?, 'NOUVEAU', ?)",
        (entreprise_id, f"contact-{nom}@exemple.fr"),
    )
    prospect_id = int(cur.lastrowid)
    conn.commit()
    for statut in ("A_CRAWLER", "CRAWLE", "A_QUALIFIER", "QUALIFIE", "A_ENVOYER", "ENVOYE"):
        from prospection.db import transition

        transition(conn, prospect_id, statut, commit=True)
    return prospect_id


def _inserer_envoi(
    conn: sqlite3.Connection,
    prospect_id: int,
    smtp_message_id: str | None,
    message_id_prospect: str | None = None,
) -> None:
    """Insère un envoi ENVOYE (donnée d'entrée) et pré-remplit éventuellement
    la colonne technique ``prospects.message_id`` via la fonction dédiée."""
    conn.execute(
        "INSERT INTO envois (prospect_id, sujet, body_hash, smtp_message_id, statut) "
        "VALUES (?, ?, ?, ?, 'ENVOYE')",
        (prospect_id, "Stage developpement logiciel", "hash123", smtp_message_id),
    )
    if message_id_prospect is not None:
        from prospection.db import enregistrer_message_id

        enregistrer_message_id(prospect_id, message_id_prospect, conn)
    conn.commit()


def _message_id(conn: sqlite3.Connection, prospect_id: int) -> str | None:
    ligne = conn.execute(
        "SELECT message_id FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    return ligne["message_id"]


# ---------------------------------------------------------------------------
# Test 1 : simulation par defaut (aucune ecriture) puis resume
# ---------------------------------------------------------------------------
def test_simulation_par_defaut_necrit_rien(run_script, initialized_db: Path):
    """Sans ``--appliquer`` : la liste s'affiche mais rien n'est écrit."""
    conn = sqlite3.connect(str(initialized_db))
    conn.row_factory = sqlite3.Row
    p1 = _creer_prospect_envoye(conn, "ALPHA")
    _inserer_envoi(conn, p1, "<msg-alpha@exemple.fr>")
    conn.close()

    result = run_script()
    assert result.exit_code == 0
    assert f"prospect_id={p1}" in result.output
    assert "message_id=<msg-alpha@exemple.fr>" in result.output
    assert "mode : simulation" in result.output
    assert "mises a jour = 0" in result.output

    conn = sqlite3.connect(str(initialized_db))
    conn.row_factory = sqlite3.Row
    assert _message_id(conn, p1) is None
    conn.close()


# ---------------------------------------------------------------------------
# Test 2 : --appliquer copie le Message-ID, ignore le reste, idempotent
# ---------------------------------------------------------------------------
def test_appliquer_copie_et_idempotent(run_script, initialized_db: Path):
    """Avec ``--appliquer`` : copie ciblée, exclusions respectées, relance nulle."""
    conn = sqlite3.connect(str(initialized_db))
    conn.row_factory = sqlite3.Row
    p1 = _creer_prospect_envoye(conn, "BRAVO")   # message_id NULL -> backfill
    p2 = _creer_prospect_envoye(conn, "CHARLIE")  # deja rempli -> ignore
    p3 = _creer_prospect_envoye(conn, "DELTA")   # envoi sans identifiant -> hors cible

    _inserer_envoi(conn, p1, "<msg1-bravo@exemple.fr>")
    _inserer_envoi(conn, p1, "<msg2-bravo@exemple.fr>")  # 2e envoi -> deja rempli
    _inserer_envoi(conn, p2, "<msg-charlie@exemple.fr>", message_id_prospect="<deja-la@exemple.fr>")
    _inserer_envoi(conn, p3, None)
    conn.close()

    result = run_script(["--appliquer"])
    assert result.exit_code == 0
    assert "mode : applique" in result.output
    assert "mises a jour = 1" in result.output
    assert "deja remplies = 2" in result.output

    conn = sqlite3.connect(str(initialized_db))
    conn.row_factory = sqlite3.Row
    assert _message_id(conn, p1) == "<msg1-bravo@exemple.fr>"
    assert _message_id(conn, p2) == "<deja-la@exemple.fr>"
    assert _message_id(conn, p3) is None
    # La colonne statut n'est jamais touchee par le backfill.
    statut = conn.execute("SELECT statut FROM prospects WHERE id = ?", (p1,)).fetchone()["statut"]
    assert statut == "ENVOYE"
    conn.close()

    # Relance idempotente : plus aucune mise a jour.
    second = run_script(["--appliquer"])
    assert second.exit_code == 0
    assert "mises a jour = 0" in second.output
