"""One-shot de backfill : propagation des scores LLM vers ``prospects.score``.

La colonne ``prospects.score`` existe (indexee ``idx_prospects_score``) mais
n'a jamais ete renseignee : les qualifications portent le score, les
prospects restent a NULL. Ce script rattrape l'historique en une passe.

Regles :
  * Cible : prospects dont ``score`` est NULL ET possedant au moins une
    qualification avec un score non NULL ; le score retenu est celui de la
    qualification la plus recente (``MAX(id)``), coherent avec le « Top 5 »
    de ``python -m prospection.db stats``.
  * Toute ecriture passe par :func:`prospection.db.repercuter_score` :
    seule la colonne ``score`` est ecrite, la colonne ``statut`` n'est
    jamais touchee (transition centralisee via ``db.transition``).
  * Idempotent : les prospects deja scores ne sont pas cibles ; relancer
    le script apres une nouvelle nuit ne recrit rien.

Securite : SIMULATION PAR DEFAUT. Sans drapeau, la base est seulement lue
et le script affiche le nombre de lignes qui seraient mises a jour. Les
ecritures ne demarrent qu'avec le drapeau explicite ``--appliquer``.
Aucune initialisation (``init_db``) n'est effectuee : la base de
production doit exister telle quelle.

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\backfill_scores.py            # simulation
    .\\.venv\\Scripts\\python.exe scripts\\backfill_scores.py --appliquer  # ecrit
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import typer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from prospection import db  # noqa: E402

HELP = (
    "Renseigne prospects.score a partir des qualifications existantes "
    "(simulation par defaut ; ecrit uniquement avec --appliquer)."
)

# Selection des cibles : la qualification la plus recente (MAX(id)) gagne,
# comme dans le « Top 5 » de db stats. Les prospects deja scores sont exclus
# (idempotence : relancer le script ne recrit jamais une valeur presente).
SQL_CIBLES = """
    SELECT p.id            AS prospect_id,
           e.nom           AS nom,
           p.statut        AS statut,
           q.id            AS qualif_id,
           q.score         AS score
    FROM prospects p
    JOIN entreprises e ON e.id = p.entreprise_id
    JOIN qualifications q ON q.id = (
        SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
    )
    WHERE p.score IS NULL AND q.score IS NOT NULL
    ORDER BY p.id
"""


def selection_cibles(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Retourne les lignes (prospect_id, nom, statut, qualif_id, score) a mettre a jour."""
    return conn.execute(SQL_CIBLES).fetchall()


def appliquer_backfill(conn: sqlite3.Connection) -> tuple[int, int]:
    """Repercuter chaque cible via :func:`prospection.db.repercuter_score`.

    Retourne ``(ecrits, erreurs)``. Une ligne en echec est journalisee et
    n'interrompt jamais la boucle.
    """
    ecrits = 0
    erreurs = 0
    for row in selection_cibles(conn):
        try:
            db.repercuter_score(int(row["prospect_id"]), int(row["score"]), conn)
            ecrits += 1
        except (ValueError, sqlite3.Error) as exc:
            erreurs += 1
            print(f"  [erreur] #{row['prospect_id']} {row['nom']} : {exc}")
    return ecrits, erreurs


app = typer.Typer(help=HELP)


@app.command(help=HELP)
def main_command(
    appliquer: bool = typer.Option(
        False,
        "--appliquer",
        help="Ecrire reellement prospects.score (sinon : simulation lecture seule).",
    ),
    limite: int = typer.Option(
        0, "--limite", help="Apercu des N premieres cibles affichees (0 = toutes)."
    ),
) -> None:
    """Simule puis (avec ``--appliquer``) propage les scores vers ``prospects.score``."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = Path(db.get_config().db_path)
    if not chemin.exists():
        print(f"Base introuvable : {chemin} (aucune initialisation automatique).")
        raise typer.Exit(code=1)

    mode = "applique" if appliquer else "simulation"
    conn: sqlite3.Connection | None = None
    try:
        conn = db.connect(chemin)
        cibles = selection_cibles(conn)
    except sqlite3.Error as exc:
        print(f"Ouverture/lecture de la base impossible ({mode}) : {exc}")
        if conn is not None:
            conn.close()
        raise typer.Exit(code=1)

    try:
        print(f"Base : {chemin} | mode : {mode}")
        print(f"Lignes qui seraient mises a jour : {len(cibles)}")

        apercu: Any = cibles if limite <= 0 else cibles[:limite]
        for row in apercu:
            print(
                f"  #{row['prospect_id']} {str(row['nom'])[:30]} "
                f"({row['statut']}) <- qualif #{row['qualif_id']} score={row['score']}"
            )
        if limite > 0 and len(cibles) > limite:
            print(f"  ... et {len(cibles) - limite} de plus")

        if not appliquer:
            print("Simulation : aucune ecriture. Relancer avec --appliquer pour ecrire.")
            return

        ecrits, erreurs = appliquer_backfill(conn)
        print(f"Ecrits : {ecrits} | erreurs : {erreurs}")
        if erreurs > 0:
            raise typer.Exit(code=1)
    finally:
        conn.close()


# Objet CLI invocable par typer.testing.CliRunner (voir reppeche_refuse.py).
main = app


if __name__ == "__main__":
    app()
