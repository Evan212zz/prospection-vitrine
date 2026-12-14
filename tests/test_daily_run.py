"""Tests G0.3 — chaine quotidienne db-backup -> imap_check -> run_daily.

Base SQLite temporaire, zero reseau/IMAP/SMTP (dry-run), sous-processus
pipeline monkeypatche. 5 tests cibles (convention du depot).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from prospection import daily_run
from prospection.db import connect, run_demarrer, run_terminer


class TestTableRuns:
    """Table `runs` : presence, ouverture et cloture de run."""

    def test_runs_table_and_demarrer(self, initialized_db: Path):
        conn = connect(initialized_db)
        try:
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "runs" in tables

            run_id = run_demarrer(conn, dry_run=True)
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            assert row["statut"] == "DEBUTE"
            assert row["dry_run"] == 1
            assert row["finished_at"] is None
        finally:
            conn.close()

    def test_run_terminer_compteurs_json(self, initialized_db: Path):
        conn = connect(initialized_db)
        try:
            run_id = run_demarrer(conn, dry_run=False)
            run_terminer(
                conn, run_id, "OK",
                rc_backup=0, rc_imap=0, rc_pipeline=0,
                backup_fichier="data/backups/x.db", backup_octets=4096,
                compteurs={"avant": {"prospects_total": 1}, "apres": {"prospects_total": 2}},
                notes="ras",
            )
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            assert row["statut"] == "OK"
            assert row["finished_at"] is not None
            assert json.loads(row["compteurs"])["apres"]["prospects_total"] == 2

            with pytest.raises(ValueError):
                run_terminer(conn, run_id, "MAUVAIS_STATUT")
        finally:
            conn.close()


class TestSauvegarde:
    """db-backup : copie VACUUM INTO valide + purge a N fichiers."""

    def test_sauvegarder_base_valide_et_purge(self, initialized_db: Path, tmp_path: Path):
        dest_dir = tmp_path / "backups"
        dest_dir.mkdir()
        # Faux backups anciens (noms tries par chaine = par date ISO).
        for i in range(3):
            (dest_dir / f"prospection_backup_2020-01-0{i + 1}_000000.db").write_bytes(b"x")

        dest, taille = daily_run.sauvegarder_base(dest_dir=dest_dir, keep=2, db_path=initialized_db)
        assert dest.exists() and taille > 0

        # Backup coherent : integrity_check OK et table runs presente.
        conn = sqlite3.connect(str(dest))
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='runs'"
            ).fetchone()[0] == 1
        finally:
            conn.close()

        restants = sorted(dest_dir.glob("prospection_backup_*.db"))
        assert len(restants) == 2, "la purge doit laisser exactement `keep` fichiers"
        assert dest in restants, "le backup le plus recent doit etre conserve"


class TestChaine:
    """Chaine complete : statuts OK / ECHEC / PARTIEL selon les codes retour."""

    def test_run_chaine_ok_dry_run(
        self, initialized_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(daily_run, "lancer_pipeline", lambda **kw: 0)
        resume = daily_run.run_chaine(
            limit=5, dry_run=True, db_path=initialized_db, dest_dir=tmp_path / "bk"
        )
        assert resume["statut"] == "OK"
        assert (resume["rc_backup"], resume["rc_imap"], resume["rc_pipeline"]) == (0, 0, 0)
        assert resume["compteurs"]["avant"]["prospects_total"] == 0
        assert "imap" in resume["compteurs"]

        conn = connect(initialized_db)
        try:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (resume["run_id"],)).fetchone()
            assert row["statut"] == "OK" and row["dry_run"] == 1
            assert row["backup_fichier"] == resume["backup_fichier"]
        finally:
            conn.close()

    def test_run_chaine_echec_pipeline_et_partiel_backup(
        self, initialized_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Pipeline en echec -> statut ECHEC.
        monkeypatch.setattr(daily_run, "lancer_pipeline", lambda **kw: 1)
        resume = daily_run.run_chaine(
            limit=5, dry_run=True, db_path=initialized_db, dest_dir=tmp_path / "bk1"
        )
        assert resume["statut"] == "ECHEC" and resume["rc_pipeline"] == 1

        # Backup en echec, pipeline OK -> statut PARTIEL.
        def boom(**kw):
            raise FileNotFoundError("base introuvable")

        monkeypatch.setattr(daily_run, "sauvegarder_base", boom)
        monkeypatch.setattr(daily_run, "lancer_pipeline", lambda **kw: 0)
        resume = daily_run.run_chaine(
            limit=5, dry_run=True, db_path=initialized_db, dest_dir=tmp_path / "bk2"
        )
        assert resume["statut"] == "PARTIEL" and resume["rc_backup"] == 1
