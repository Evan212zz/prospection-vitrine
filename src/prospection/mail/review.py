"""Revue humaine des prospects qualifiés (Module 5).

Interface CLI interactive (typer + rich) pour valider, éditer ou refuser les
prospects en statut ``QUALIFIE`` avant l'envoi SMTP.

Actions par prospect (affiché avec entreprise, ville, email, score, besoin
détecté, objet et corps extraits de ``qualifications.json_raw``) :

  [v]alider  -> transition QUALIFIE -> A_ENVOYER
  [e]diter   -> modifier objet/corps dans qualifications.json_raw puis A_ENVOYER
  [r]efuser  -> transition QUALIFIE -> REFUSE (note = raison)
  [s]auter   -> passer au suivant sans changement

CLI :
    python -m prospection.mail.review
    python -m prospection.mail.review --limit 50
    python -m prospection.mail.review --prospect-id 3 --yes
    python -m prospection.mail.review --yes --dry-run
"""
from __future__ import annotations

import json
import logging
import sys
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from prospection.config import get_config
from prospection.db import (
    STATUT_A_ENVOYER,
    STATUT_QUALIFIE,
    STATUT_REFUSE,
    connect,
    transition,
)

# Console Windows : forcer UTF-8 pour les caractères accentués et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.mail.review")
console = Console()

app = typer.Typer(add_completion=False, help="Revue humaine des prospects QUALIFIE.")


# ---------------------------------------------------------------------------
# Lecture des prospects QUALIFIE + dernière qualification
# ---------------------------------------------------------------------------
def _lire_prospects_qualifies(
    conn,
    limit: int,
    prospect_id: int | None = None,
) -> list[dict[str, Any]]:
    """Récupère les prospects ``QUALIFIE`` avec leur dernière qualification.

    Joint ``entreprises`` (nom, ville, code_postal, site_url) et la dernière
    ligne de ``qualifications`` (via sous-requête ``MAX(id)``) pour récupérer
    ``json_raw`` (objet, corps_mail, besoin_detecte, score_pertinence).

    Parameters
    ----------
    limit : int
        Nombre maximum de prospects (ignoré si ``prospect_id`` est fourni).
    prospect_id : int | None
        Si fourni, cible un prospect spécifique (doit être en ``QUALIFIE``).
    """
    base_query = """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.score, p.note,
               e.id AS entreprise_id, e.nom, e.ville, e.code_postal, e.site_url,
               q.id AS qualif_id, q.json_raw, q.score AS qualif_score,
               q.qualified_at, q.model
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
    """
    if prospect_id is not None:
        rows = conn.execute(
            base_query + " WHERE p.statut = ? AND p.id = ? ORDER BY p.priorite DESC, p.id ASC",
            (STATUT_QUALIFIE, prospect_id),
        ).fetchall()
    else:
        rows = conn.execute(
            base_query + " WHERE p.statut = ? ORDER BY p.priorite DESC, p.id ASC LIMIT ?",
            (STATUT_QUALIFIE, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def _parser_json_raw(json_raw: str | None) -> dict[str, Any]:
    """Parse ``qualifications.json_raw`` en dict. Retourne ``{}`` si invalide."""
    if not json_raw:
        return {}
    try:
        data = json.loads(json_raw)
        if not isinstance(data, dict):
            return {}
        return data
    except (json.JSONDecodeError, TypeError):
        return {}


def _mettre_a_jour_json_raw(conn, qualif_id: int, data: dict[str, Any]) -> None:
    """Met à jour ``qualifications.json_raw`` avec un nouveau dict sérialisé."""
    json_raw = json.dumps(data, ensure_ascii=False)
    conn.execute(
        "UPDATE qualifications SET json_raw = ? WHERE id = ?",
        (json_raw, qualif_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Affichage rich
# ---------------------------------------------------------------------------
def _afficher_prospect(row: dict[str, Any], data: dict[str, Any], index: int, total: int) -> None:
    """Affiche un prospect qualifié dans un panel rich (objet + corps du mail)."""
    pid = row["prospect_id"]
    nom = row["nom"] or f"#{row['entreprise_id']}"
    ville = row["ville"] or "—"
    cp = row["code_postal"] or ""
    email = row["email_contact"] or "(aucun)"
    score = data.get("score_pertinence") or row.get("qualif_score") or row.get("score") or "—"
    besoin = data.get("besoin_detecte", "—")
    objet = data.get("objet", "—")
    corps = data.get("corps_mail", "—")
    rationale = data.get("rationale", "")
    model = row.get("model") or "—"

    lieu = f"{ville}" + (f" ({cp})" if cp else "")
    header = (
        f"[bold cyan]Prospect #{pid}[/bold cyan] — {nom}  "
        f"[dim]({index}/{total})[/dim]"
    )

    lignes = [
        f"[bold]Entreprise :[/bold] {nom}",
        f"[bold]Ville      :[/bold] {lieu}",
        f"[bold]Email      :[/bold] [blue]{email}[/blue]",
        f"[bold]Score      :[/bold] [green]{score}/100[/green]  [dim](modèle {model})[/dim]",
        f"[bold]Besoin     :[/bold] {besoin}",
    ]
    if rationale:
        lignes.append(f"[dim]Rationale   :[/dim] {rationale}")
    lignes.append("")
    lignes.append(f"[bold yellow]Objet :[/bold yellow] {objet}")
    lignes.append("")
    lignes.append(f"[bold yellow]Corps :[/bold yellow]")
    lignes.append(corps)

    if not row.get("email_contact"):
        lignes.append("")
        lignes.append("[red bold]! Aucun email de contact -- l'envoi echouera (ERREUR_MX).[/red bold]")

    console.print(Panel("\n".join(lignes), title=header, border_style="cyan", expand=True))


def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche un tableau récapitulatif rich en fin de revue."""
    table = Table(title="Revue humaine — Résumé", show_lines=False)
    table.add_column("Action", style="cyan", no_wrap=True)
    table.add_column("Nombre", justify="right", style="green")
    table.add_row("Prospects vus", str(stats["vus"]))
    table.add_row("Valides (-> A_ENVOYER)", str(stats["valides"]))
    table.add_row("Edites (-> A_ENVOYER)", str(stats["edites"]))
    table.add_row("Refuses (-> REFUSE)", str(stats["refuses"]))
    table.add_row("Sautés", str(stats["sautes"]))
    table.add_row("Erreurs", str(stats["erreurs"]))
    console.print()
    console.print(table)

    if stats["detail"]:
        t2 = Table(title="Détail par prospect", show_lines=False)
        t2.add_column("ID", justify="right", style="cyan")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Action", style="yellow")
        t2.add_column("Nouveau statut", style="green")
        for d in stats["detail"]:
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:35],
                d["action"],
                d["statut"],
            )
        console.print(t2)
    console.print()


# ---------------------------------------------------------------------------
# Édition objet / corps
# ---------------------------------------------------------------------------
def _editer_mail(data: dict[str, Any]) -> dict[str, Any] | None:
    """Permet à l'utilisateur de modifier l'objet et le corps du mail.

    Utilise ``rich.prompt.Prompt`` pour l'objet (une ligne) et ``click.edit``
    pour le corps (éditeur externe). Retourne le nouveau dict (mis à jour) ou
    ``None`` si l'utilisateur annule.
    """
    try:
        import click
    except ImportError:
        console.print("[red]click indisponible — édition impossible.[/red]")
        return None

    objet_actuel = data.get("objet", "")
    corps_actuel = data.get("corps_mail", "")

    console.print("\n[bold]Édition de l'email[/bold] [dim](Entrée pour conserver)[/dim]\n")

    # Objet (une ligne)
    nouvel_objet = Prompt.ask("[bold yellow]Objet[/bold yellow]", default=objet_actuel)
    nouvel_objet = nouvel_objet.strip() or objet_actuel

    # Corps (éditeur externe via click.edit)
    console.print(
        "\n[bold yellow]Corps[/bold yellow] — ouverture de l'éditeur "
        "($EDITOR / notepad)...\n"
        "[dim]Sauvegardez et fermez l'éditeur pour valider. "
        "Fermez sans sauvegarder pour annuler l'édition du corps.[/dim]"
    )
    try:
        nouveau_corps = click.edit(corps_actuel, extension=".txt")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]Éditeur indisponible ({exc}). Corps conservé.[/yellow]")
        nouveau_corps = None

    if nouveau_corps is None:
        # Annulation : on conserve le corps actuel
        nouveau_corps = corps_actuel
    else:
        # click.edit peut renvoyer le texte avec un saut de ligne final
        nouveau_corps = nouveau_corps.rstrip("\n")
        if not nouveau_corps.strip():
            nouveau_corps = corps_actuel

    data_modifie = dict(data)
    data_modifie["objet"] = nouvel_objet
    data_modifie["corps_mail"] = nouveau_corps

    # Confirmation
    if not Confirm.ask("[green]Confirmer cette édition ?[/green]", default=True):
        return None

    return data_modifie


# ---------------------------------------------------------------------------
# Actions individuelles
# ---------------------------------------------------------------------------
def _valider_prospect(conn, row: dict[str, Any], dry_run: bool) -> tuple[str, str]:
    """Valide un prospect : transition QUALIFIE -> A_ENVOYER. Retourne (action, statut)."""
    pid = row["prospect_id"]
    if dry_run:
        return ("valider (dry-run)", STATUT_A_ENVOYER)
    try:
        transition(conn, pid, STATUT_A_ENVOYER, note="Validé en revue humaine", commit=True)
        return ("valider", STATUT_A_ENVOYER)
    except ValueError as exc:
        logger.error("Transition QUALIFIE->A_ENVOYER impossible pour #%s : %s", pid, exc)
        return ("erreur", STATUT_QUALIFIE)


def _refuser_prospect(conn, row: dict[str, Any], raison: str, dry_run: bool) -> tuple[str, str]:
    """Refuse un prospect : transition QUALIFIE -> REFUSE. Retourne (action, statut)."""
    pid = row["prospect_id"]
    if dry_run:
        return ("refuser (dry-run)", STATUT_REFUSE)
    try:
        transition(conn, pid, STATUT_REFUSE, note=raison[:200], commit=True)
        return ("refuser", STATUT_REFUSE)
    except ValueError as exc:
        logger.error("Transition QUALIFIE->REFUSE impossible pour #%s : %s", pid, exc)
        return ("erreur", STATUT_QUALIFIE)


def _editer_prospect(
    conn, row: dict[str, Any], data: dict[str, Any], dry_run: bool
) -> tuple[str, str]:
    """Édite objet/corps puis transition QUALIFIE -> A_ENVOYER. Retourne (action, statut)."""
    pid = row["prospect_id"]
    qualif_id = row.get("qualif_id")
    if not qualif_id:
        console.print("[red]Aucune qualification trouvée — édition impossible.[/red]")
        return ("erreur", STATUT_QUALIFIE)

    nouveau_data = _editer_mail(data)
    if nouveau_data is None:
        return ("edition annulee", STATUT_QUALIFIE)

    if dry_run:
        return ("editer (dry-run)", STATUT_A_ENVOYER)

    try:
        _mettre_a_jour_json_raw(conn, qualif_id, nouveau_data)
        transition(conn, pid, STATUT_A_ENVOYER, note="Édité en revue humaine", commit=True)
        return ("editer", STATUT_A_ENVOYER)
    except ValueError as exc:
        logger.error("Transition QUALIFIE->A_ENVOYER impossible pour #%s : %s", pid, exc)
        return ("erreur", STATUT_QUALIFIE)


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_review(
    limit: int = 50,
    prospect_id: int | None = None,
    yes: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Boucle de revue humaine des prospects ``QUALIFIE``.

    Parameters
    ----------
    limit : int
        Nombre maximum de prospects à afficher (ignoré si ``prospect_id``).
    prospect_id : int | None
        Cible un prospect spécifique.
    yes : bool
        Mode non-interactif : valide automatiquement tous les prospects
        (transition ``QUALIFIE -> A_ENVOYER``).
    dry_run : bool
        Simulation : n'applique aucune transition, affiche seulement ce qui
        se passerait.

    Returns
    -------
    dict
        Statistiques : ``vus``, ``valides``, ``edites``, ``refuses``,
        ``sautes``, ``erreurs``, ``detail``.
    """
    cfg = get_config()
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "vus": 0,
        "valides": 0,
        "edites": 0,
        "refuses": 0,
        "sautes": 0,
        "erreurs": 0,
        "detail": [],
    }

    try:
        rows = _lire_prospects_qualifies(conn, limit, prospect_id)
        if not rows:
            cible = f"prospect #{prospect_id}" if prospect_id else "prospects"
            console.print(
                f"[yellow]Aucun prospect QUALIFIE à recharger ({cible}).[/yellow]"
            )
            return stats

        total = len(rows)
        mode = "[bold yellow]DRY-RUN[/bold yellow] (simulation)" if dry_run else (
            "[bold green]INTERACTIF[/bold green]" if not yes else "[bold green]AUTO-VALIDATION[/bold green]"
        )
        console.print(
            f"\n[bold cyan]Revue humaine[/bold cyan] — {total} prospect(s) QUALIFIE — {mode}\n"
        )

        for i, row in enumerate(rows, 1):
            stats["vus"] += 1
            pid = row["prospect_id"]
            nom = row["nom"] or f"#{row['entreprise_id']}"
            data = _parser_json_raw(row.get("json_raw"))

            _afficher_prospect(row, data, i, total)

            # Mode non-interactif : validation automatique
            if yes:
                action, statut = _valider_prospect(conn, row, dry_run)
                couleur = "green" if statut == STATUT_A_ENVOYER else "red"
                console.print(
                    f"  -> [{couleur}]{action}[/{couleur}] "
                    f"#{pid} {nom[:30]} -> {statut}"
                )
                if statut == STATUT_A_ENVOYER:
                    stats["valides"] += 1
                else:
                    stats["erreurs"] += 1
                stats["detail"].append(
                    {"prospect_id": pid, "nom": nom, "action": action, "statut": statut}
                )
                continue

            # Mode interactif : prompt [v]alider / [e]diter / [r]efuser / [s]auter
            choix = Prompt.ask(
                "[bold]Action[/bold]",
                choices=["v", "e", "r", "s", "q"],
                default="v",
                show_choices=True,
            )

            if choix == "q":
                console.print("[yellow]Sortie demandée.[/yellow]")
                break
            elif choix == "v":
                action, statut = _valider_prospect(conn, row, dry_run)
                if statut == STATUT_A_ENVOYER:
                    stats["valides"] += 1
                else:
                    stats["erreurs"] += 1
            elif choix == "e":
                action, statut = _editer_prospect(conn, row, data, dry_run)
                if statut == STATUT_A_ENVOYER:
                    stats["edites"] += 1
                elif statut == STATUT_QUALIFIE and "annulee" in action:
                    stats["sautes"] += 1
                else:
                    stats["erreurs"] += 1
            elif choix == "r":
                raison_defaut = "Refusé en revue humaine"
                raison = Prompt.ask(
                    "[bold]Raison du refus[/bold] (optionnel)",
                    default=raison_defaut,
                )
                raison = raison.strip() or raison_defaut
                action, statut = _refuser_prospect(conn, row, raison, dry_run)
                if statut == STATUT_REFUSE:
                    stats["refuses"] += 1
                else:
                    stats["erreurs"] += 1
            else:  # "s"
                action, statut = ("sauter", STATUT_QUALIFIE)
                stats["sautes"] += 1

            couleur = {
                STATUT_A_ENVOYER: "green",
                STATUT_REFUSE: "yellow",
                STATUT_QUALIFIE: "cyan",
            }.get(statut, "white")
            console.print(
                f"  -> [{couleur}]{action}[/{couleur}] "
                f"#{pid} {nom[:30]} -> {statut}"
            )
            stats["detail"].append(
                {"prospect_id": pid, "nom": nom, "action": action, "statut": statut}
            )

        _afficher_resume(stats)
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
@app.command()
def run(
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de prospects QUALIFIE à afficher."
    ),
    prospect_id: int | None = typer.Option(
        None, "--prospect-id", help="Cible un prospect spécifique (doit être QUALIFIE)."
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Mode non-interactif : valide automatiquement tous les prospects."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Simulation : n'applique aucune transition."
    ),
) -> None:
    """Revue humaine des prospects QUALIFIE (valider / éditer / refuser / sauter)."""
    stats = run_review(limit=limit, prospect_id=prospect_id, yes=yes, dry_run=dry_run)

    if stats["vus"] == 0:
        raise typer.Exit(code=0)

    total = stats["valides"] + stats["edites"]
    console.print(
        f"\n[bold green]{total} prospect(s) prêt(s) à l'envoi (A_ENVOYER)[/bold green] "
        f"({stats['vus']} vus, {stats['refuses']} refusé(s), "
        f"{stats['sautes']} sauté(s), {stats['erreurs']} erreur(s))."
    )
    if dry_run:
        console.print("[yellow]DRY-RUN : aucune transition appliquée.[/yellow]")

    if stats["erreurs"] > 0 and total == 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entrée pour ``python -m prospection.mail.review``."""
    app()


if __name__ == "__main__":
    main()
