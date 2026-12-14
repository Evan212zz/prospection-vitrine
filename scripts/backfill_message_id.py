"""One-shot de backfill : rattraper le suivi des envois reels deja partis.

Contexte (audit 2026-12-13) : les 15 envois reels partis avant la pose du
suivi ont laisse ``prospects.message_id`` a NULL alors que la table ``envois``
porte bien leur ``smtp_message_id``. Sans cette colonne technique de
correlation, les relances et le suivi IMAP (``In-Reply-To`` / ``References``)
ne peuvent pas retrouver ces mails.

Regle :
  - pour chaque ligne de ``envois`` de statut ENVOYE dont ``smtp_message_id``
    est non vide, si le prospect a sa colonne ``message_id`` NULL (ou vide),
    copier ``smtp_message_id`` dans ``prospects.message_id`` ;
  - la colonne statut n'est jamais touchee : aucune transition n'est jouee,
    seule la colonne technique de suivi est ecrite, via la fonction
    centralisee :func:`prospection.db.enregistrer_message_id` ;
  - un prospect ayant plusieurs envois ENVOYE ne recoit que le Message-ID du
    premier envoi (ordre ``envois.id``) ; les suivants sont comptes en
    « deja remplis ».

Securite : simulation par defaut (liste prospect_id / message_id, aucune
ecriture). Le mode applique n'est actif qu'avec le drapeau explicite
``--appliquer``. Connexion via :func:`prospection.db.connect`.

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\backfill_message_id.py
    .\\.venv\\Scripts\\python.exe scripts\\backfill_message_id.py --appliquer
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
    "Copie les smtp_message_id des envois ENVOYE vers prospects.message_id "
    "quand elle est NULL (simulation par defaut, ecriture avec --appliquer)."
)


# ---------------------------------------------------------------------------
# Selection (lecture seule)
# ---------------------------------------------------------------------------
def _charger_candidats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Liste les envois ENVOYE avec un ``smtp_message_id`` non vide.

    Retourne une liste de dictionnaires ``{envoi_id, prospect_id,
    smtp_message_id, message_id_actuel}``, tries par prospect puis par envoi
    (le premier envoi d'un prospect est prioritaire pour le backfill).
    """
    lignes = conn.execute(
        """
        SELECT en.id            AS envoi_id,
               en.prospect_id   AS prospect_id,
               en.smtp_message_id AS smtp_message_id,
               p.message_id     AS message_id_actuel
        FROM envois en
        JOIN prospects p ON p.id = en.prospect_id
        WHERE en.statut = ?
          AND en.smtp_message_id IS NOT NULL
          AND TRIM(en.smtp_message_id) <> ''
        ORDER BY en.prospect_id, en.id
        """,
        (db.STATUT_ENVOYE,),
    ).fetchall()
    return [
        {
            "envoi_id": int(ligne["envoi_id"]),
            "prospect_id": int(ligne["prospect_id"]),
            "smtp_message_id": str(ligne["smtp_message_id"] or "").strip(),
            "message_id_actuel": ligne["message_id_actuel"],
        }
        for ligne in lignes
    ]


def _classer(candidats: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Separe les candidats en ``(a_backfiller, nb_deja_remplies)``.

    ``a_backfiller`` : un seul candidat par prospect (le premier envoi dont le
    prospect a ``message_id`` NULL/vide). ``nb_deja_remplies`` compte les
    lignes deja couvertes (prospect deja rempli, y compris par un envoi
    precedent du meme prospect dans cette execution).
    """
    a_backfiller: list[dict[str, Any]] = []
    nb_deja_remplies = 0
    vus: set[int] = set()
    for ligne in candidats:
        deja = ligne["message_id_actuel"] is not None and str(ligne["message_id_actuel"]).strip()
        if deja or ligne["prospect_id"] in vus:
            nb_deja_remplies += 1
            continue
        vus.add(ligne["prospect_id"])
        a_backfiller.append(ligne)
    return a_backfiller, nb_deja_remplies


app = typer.Typer(help=HELP)


@app.command(help=HELP)
def main_command(
    appliquer: bool = typer.Option(
        False,
        "--appliquer",
        help="Ecrire reellement prospects.message_id (sinon : simulation, "
        "aucune ecriture).",
    ),
) -> None:
    """Simule puis (avec ``--appliquer``) ecrit les Message-ID manquants."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = Path(db.get_config().db_path)
    mode = "applique" if appliquer else "simulation"
    try:
        conn = db.connect(chemin)
    except sqlite3.Error as exc:
        print(f"Ouverture de la base impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)

    try:
        candidats = _charger_candidats(conn)
        a_backfiller, nb_deja_remplies = _classer(candidats)

        print(f"Base : {chemin} | mode : {mode}")
        print(
            f"Envois ENVOYE avec smtp_message_id : {len(candidats)} | "
            f"a backfiller : {len(a_backfiller)} | deja remplies : {nb_deja_remplies}"
        )

        nb_maj = 0
        erreurs = 0
        for ligne in a_backfiller:
            entete = (
                f"  [{mode}] prospect_id={ligne['prospect_id']} "
                f"message_id={ligne['smtp_message_id']}"
            )
            if not appliquer:
                print(entete)
                continue
            try:
                db.enregistrer_message_id(
                    ligne["prospect_id"], ligne["smtp_message_id"], conn
                )
            except (ValueError, sqlite3.Error) as exc:
                erreurs += 1
                print(f"  [erreur] prospect_id={ligne['prospect_id']} : {exc}")
                continue
            nb_maj += 1
            print(entete)

        print(f"Resume : mises a jour = {nb_maj} | deja remplies = {nb_deja_remplies}")
        if erreurs:
            print(f"Erreurs : {erreurs}")
            raise typer.Exit(code=1)
    except sqlite3.Error as exc:
        # Selection impossible (base absente ou schéma hors norme) : on ne
        # casse pas le shell du driver.
        print(f"Selection impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)
    finally:
        conn.close()


# Objet CLI invocable par typer.testing.CliRunner (voir reppeche_refuse.py).
main = app


if __name__ == "__main__":
    app()
