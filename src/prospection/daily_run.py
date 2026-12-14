"""G0.3 — Chaîne quotidienne unique : db-backup -> imap_check -> run_daily.

Enchainement planifié par ``scripts/install_schedule.ps1`` (tâche Windows
quotidienne à 3h00, WakeToRun). Chaque exécution est journalisée dans la
table ``runs`` (``db.run_demarrer`` / ``db.run_terminer``) avec :

* les codes retour de chaque étape (``rc_backup``, ``rc_imap``, ``rc_pipeline``) ;
* le fichier de backup produit et sa taille ;
* un snapshot JSON des compteurs avant/après (prospects par statut, quota,
  imap : surveillés / bounces / réponses).

Le mode **dry-run est le défaut** : aucune connexion IMAP réelle, relances
en simulation. ``--no-dry-run`` est réservé à l'opérateur humain (le plugin
swarm bloque ce drapeau pour les agents).

CLI :
    python -m prospection.daily_run run --limit 10
    python -m prospection.daily_run run --limit 25 --no-dry-run
    python -m prospection.daily_run last
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from prospection.config import get_config
from prospection.db import connect, run_demarrer, run_terminer

# Console Windows : forcer UTF-8 (mêmes précautions que pipeline.py).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = __import__("logging").getLogger("prospection.daily_run")
console = Console()

app = typer.Typer(add_completion=False, help="Chaîne quotidienne G0.3 (backup -> IMAP -> pipeline).")

BACKUP_GLOB = "prospection_backup_*.db"


# ---------------------------------------------------------------------------
# Étape 1 : db-backup
# ---------------------------------------------------------------------------
def sauvegarder_base(
    dest_dir: Path | None = None,
    keep: int = 14,
    db_path: Path | str | None = None,
) -> tuple[Path, int]:
    """Copie cohérente de la base (VACUUM INTO) puis purge à ``keep`` fichiers.

    Retourne ``(chemin_du_backup, taille_octets)``. Lève ``FileNotFoundError``
    si la base source est absente.
    """
    cfg = get_config()
    src = Path(db_path) if db_path else cfg.db_path
    if not src.exists():
        raise FileNotFoundError(f"base introuvable : {src}")
    dest_dir = dest_dir or (cfg.data_dir / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest = dest_dir / f"prospection_backup_{ts}.db"
    i = 2
    while dest.exists():  # deux runs dans la meme seconde : suffixe _2, _3...
        dest = dest_dir / f"prospection_backup_{ts}_{i}.db"
        i += 1
    conn = connect(src)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
        try:
            conn.execute(f"VACUUM INTO '{dest.as_posix()}'")
        except Exception:
            # Repli : copie brute (la base est au repos à 3h du matin).
            shutil.copy2(src, dest)
    finally:
        conn.close()

    # Purge : on ne garde que les ``keep`` backups les plus récents.
    anciens = sorted(dest_dir.glob(BACKUP_GLOB), key=lambda p: p.name, reverse=True)[keep:]
    for vieux in anciens:
        try:
            vieux.unlink()
        except OSError:
            pass

    return dest, dest.stat().st_size


# ---------------------------------------------------------------------------
# Snapshot des compteurs (log JSON dans runs.compteurs)
# ---------------------------------------------------------------------------
def snapshot_compteurs(conn) -> dict[str, Any]:
    """Instantané global de la base : total, par statut, quota du jour."""
    total = conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"]
    par_statut = {
        r["statut"]: r["n"]
        for r in conn.execute("SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut")
    }
    q = conn.execute(
        "SELECT count, quota_max FROM quota_journalier ORDER BY date DESC LIMIT 1"
    ).fetchone()
    quota = {"count": q["count"], "quota_max": q["quota_max"]} if q else {"count": 0, "quota_max": 0}
    return {"prospects_total": total, "par_statut": par_statut, "quota": quota}


# ---------------------------------------------------------------------------
# Étape 3 : run_daily (pipeline complet, sous-processus isolé)
# ---------------------------------------------------------------------------
def lancer_pipeline(limit: int, dry_run: bool, timeout_min: int = 60) -> int:
    """Lance ``python -m prospection.pipeline run`` en sous-processus.

    Retourne le code de retour (124 en cas de timeout, 1 si le module échoue
    au démarrage). Le pipeline n'envoie JAMAIS de nouveaux mails : seuls les
    followups J+7 existent, et ils restent en dry-run par défaut.
    """
    cmd = [
        sys.executable, "-m", "prospection.pipeline", "run",
        "--limit", str(limit),
        "--dry-run" if dry_run else "--no-dry-run",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(Path(__file__).resolve().parents[2]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_min * 60,
        )
        return proc.returncode
    except subprocess.TimeoutExpired:
        logger.error("pipeline : timeout après %s min", timeout_min)
        return 124
    except Exception as exc:  # pragma: no cover - protection runtime
        logger.error("pipeline : lancement impossible : %s", exc)
        return 1


# ---------------------------------------------------------------------------
# Chaîne complète
# ---------------------------------------------------------------------------
def run_chaine(
    limit: int = 10,
    dry_run: bool = True,
    keep_backups: int = 14,
    timeout_min: int = 60,
    db_path: Path | str | None = None,
    dest_dir: Path | None = None,
) -> dict[str, Any]:
    """Enchaine db-backup -> imap_check -> pipeline et journalise dans ``runs``.

    Statut final : ``OK`` si les trois étapes réussissent, ``ECHEC`` si le
    pipeline échoue, ``PARTIEL`` si seule backup/IMAP échoue.
    """
    cfg = get_config()
    conn = connect(db_path if db_path else cfg.db_path)
    run_id = run_demarrer(conn, dry_run=dry_run)
    t0 = time.time()
    notes: list[str] = []

    compteurs: dict[str, Any] = {"avant": snapshot_compteurs(conn)}

    # --- Étape 1 : db-backup ---
    rc_backup, backup_fichier, backup_octets = 1, None, None
    try:
        dest, taille = sauvegarder_base(dest_dir=dest_dir, keep=keep_backups, db_path=db_path)
        rc_backup, backup_fichier, backup_octets = 0, str(dest), taille
    except Exception as exc:
        notes.append(f"backup : {exc}")

    # --- Étape 2 : imap_check (dry-run par défaut, aucune connexion réelle) ---
    rc_imap = 0
    try:
        from prospection.mail.imap_check import run_imap_check

        imap_stats = run_imap_check(dry_run=dry_run, limit=limit, db_path=db_path)
        compteurs["imap"] = {
            k: imap_stats.get(k)
            for k in ("prospects_surveilles", "total", "bounces", "reponses", "ignores", "erreurs")
        }
    except Exception as exc:
        rc_imap = 1
        notes.append(f"imap : {exc}")

    # --- Étape 3 : run_daily (pipeline) ---
    rc_pipeline = lancer_pipeline(limit=limit, dry_run=dry_run, timeout_min=timeout_min)
    if rc_pipeline != 0:
        notes.append(f"pipeline : code retour {rc_pipeline}")

    compteurs["apres"] = snapshot_compteurs(conn)
    compteurs["duree_s"] = round(time.time() - t0, 1)

    if rc_pipeline != 0:
        statut = "ECHEC"
    elif rc_backup != 0 or rc_imap != 0:
        statut = "PARTIEL"
    else:
        statut = "OK"

    run_terminer(
        conn, run_id, statut,
        rc_backup=rc_backup, rc_imap=rc_imap, rc_pipeline=rc_pipeline,
        backup_fichier=backup_fichier, backup_octets=backup_octets,
        compteurs=compteurs, notes="; ".join(notes) or None,
    )
    conn.close()

    return {
        "run_id": run_id,
        "statut": statut,
        "rc_backup": rc_backup,
        "rc_imap": rc_imap,
        "rc_pipeline": rc_pipeline,
        "backup_fichier": backup_fichier,
        "backup_octets": backup_octets,
        "compteurs": compteurs,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
@app.command()
def run(
    limit: int = typer.Option(10, "--limit", help="Volume max par étape (défaut : 10)."),
    dry_run: bool = typer.Option(
        True, "--dry-run/--no-dry-run",
        help="Défaut : IMAP simulé + relances simulées. --no-dry-run réservé à l'opérateur.",
    ),
    keep_backups: int = typer.Option(14, "--keep-backups", help="Nombre de backups conservés."),
    timeout_min: int = typer.Option(60, "--timeout-min", help="Timeout du pipeline en minutes."),
) -> None:
    """Enchaine db-backup -> imap_check -> pipeline (dry-run par défaut) et journalise dans runs."""
    resume = run_chaine(limit=limit, dry_run=dry_run, keep_backups=keep_backups, timeout_min=timeout_min)
    couleur = {"OK": "green", "PARTIEL": "yellow", "ECHEC": "red"}[resume["statut"]]
    console.print(
        f"\n[bold]Run #{resume['run_id']}[/bold] — chaîne G0.3 — "
        f"[{couleur}]{resume['statut']}[/{couleur}] "
        f"(backup rc={resume['rc_backup']}, imap rc={resume['rc_imap']}, "
        f"pipeline rc={resume['rc_pipeline']}, {resume['compteurs']['duree_s']}s)"
    )
    if resume["backup_fichier"]:
        console.print(f"  Backup : {resume['backup_fichier']} ({resume['backup_octets']} octets)")
    if resume["notes"]:
        console.print(f"  Notes  : {'; '.join(resume['notes'])}")
    if resume["statut"] == "ECHEC":
        raise typer.Exit(code=1)
    if resume["statut"] == "PARTIEL":
        raise typer.Exit(code=2)


@app.command()
def last(
    n: int = typer.Option(5, "--n", help="Nombre de dernières runs affichées."),
) -> None:
    """Affiche les ``n`` dernières exécutions journalisées dans la table ``runs``."""
    cfg = get_config()
    conn = connect(cfg.db_path)
    rows = conn.execute(
        "SELECT id, started_at, finished_at, dry_run, statut, rc_backup, rc_imap, "
        "rc_pipeline, backup_fichier, backup_octets, notes FROM runs "
        "ORDER BY id DESC LIMIT ?",
        (n,),
    ).fetchall()
    conn.close()
    if not rows:
        console.print("[dim]Aucune exécution enregistrée (lancez `run`).[/dim]")
        return
    for r in rows:
        couleur = {"OK": "green", "PARTIEL": "yellow", "ECHEC": "red", "DEBUTE": "cyan"}[r["statut"]]
        console.print(
            f"#{r['id']} {r['started_at']} [{couleur}]{r['statut']}[/{couleur}] "
            f"dry_run={r['dry_run']} rc=({r['rc_backup']},{r['rc_imap']},{r['rc_pipeline']}) "
            f"{r['backup_fichier'] or '-'}"
            + (f" — {r['notes']}" if r["notes"] else "")
        )


def main() -> None:
    """Point d'entrée pour ``python -m prospection.daily_run``."""
    app()


if __name__ == "__main__":
    main()
