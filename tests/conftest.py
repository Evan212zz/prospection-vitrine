"""Fixtures partagees pour la suite de tests pytest.

Utilise une base de donnees SQLite temporaire (dans le dossier temporaire
systeme) pour ne jamais modifier la base de production ``prospection.db``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ajouter src/ au path pour importer prospection sans installation editable.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture()
def tmp_db_path(tmp_path: Path) -> Path:
    """Retourne le chemin d'une base SQLite temporaire (n'existe pas encore)."""
    return tmp_path / "test_prospection.db"


@pytest.fixture()
def initialized_db(tmp_db_path: Path) -> Path:
    """Cree et initialise une base SQLite temporaire (tables + index + quota).

    Retourne le chemin de la base creee. Les tests peuvent ensuite appeler
    ``connect(tmp_db_path)`` pour obtenir une connexion.
    """
    from prospection.db import init_db

    path = init_db(tmp_db_path)
    yield path
    # Nettoyage : fermer les connexions WAL et supprimer les fichiers
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


@pytest.fixture()
def db_conn(initialized_db: Path):
    """Retourne une connexion ouverte sur la base temporaire initialisee.

    La connexion est fermee automatiquement a la fin du test.
    """
    from prospection.db import connect

    conn = connect(initialized_db)
    yield conn
    conn.close()


@pytest.fixture()
def sample_entreprise(db_conn):
    """Insere une entreprise de test et retourne son ID."""
    cur = db_conn.execute(
        """
        INSERT INTO entreprises
            (siret, siren, nom, code_naf, type_entreprise, adresse,
             code_postal, ville, departement, telephone, site_url, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "12345678900012", "123456789", "TEST ENTREPRISE SARL", "6201Z",
            "SARL", "1 rue Test", "39000", "Dole", "39", None,
            "https://exemple.fr", "test",
        ),
    )
    db_conn.commit()
    return int(cur.lastrowid)


@pytest.fixture()
def sample_prospect(db_conn, sample_entreprise: int) -> int:
    """Cree un prospect NOUVEAU pour l'entreprise de test et retourne son ID."""
    cur = db_conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
        (sample_entreprise, "NOUVEAU", "contact@exemple.fr"),
    )
    db_conn.commit()
    return int(cur.lastrowid)
