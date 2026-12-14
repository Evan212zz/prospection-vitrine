"""Dashboard terminal rich du pipeline de prospection (Module 6).

CLI Typer avec deux commandes :
  * ``stats`` : affiche un tableau de bord ``rich`` complet (repartition par
    statut, taux de qualification, quota du jour, derniers envois et relances
    a venir).
  * ``mark-reply <prospect_id> --statut REPONDU|REFUSE`` : permet de marquer
    manuellement une reponse recue afin d'arreter definitivement toute relance.

CLI :
    python -m prospection.dashboard stats
    python -m prospection.dashboard mark-reply 3 --statut REPONDU
    python -m prospection.dashboard mark-reply 5 --statut REFUSE
"""
from __future__ import annotations

import logging
import sys
from datetime import date, datetime

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from prospection.config import get_config
from prospection.db import (
    STATUT_BOUNCE,
    STATUT_ENVOYE,
    STATUT_QUALIFIE,
    STATUT_REFUSE,
    STATUT_RELANCE,
    STATUT_REPONDU,
    connect,
    est_terminal,
    quota_aujourdhui,
    transition,
)

# Console Windows : forcer UTF-8 pour les caracteres accentues et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.dashboard")
console = Console()

app = typer.Typer(add_completion=False, help="Dashboard terminal du pipeline de prospection.")


# ---------------------------------------------------------------------------
# Helpers de formatage
# ---------------------------------------------------------------------------
def _couleur_statut(statut: str) -> str:
    """Retourne la couleur rich associee a un statut."""
    couleurs = {
        "NOUVEAU": "white",
        "A_CRAWLER": "yellow",
        "CRAWLE": "blue",
        "A_QUALIFIER": "yellow",
        "QUALIFIE": "bold green",
        "A_ENVOYER": "cyan",
        "ENVOYE": "bold blue",
        "RELANCE": "magenta",
        "REPONDU": "green",
        "REFUSE": "dim",
        "BOUNCE": "red",
        "ERREUR_MX": "red",
        "ERREUR_CRAWL": "red",
        "ERREUR_LLM": "red",
        "URL_NON_TROUVEE": "yellow",
    }
    return couleurs.get(statut, "white")


def _pct(part: int, total: int) -> str:
    """Retourne un pourcentage formaté (ex. ``"42.9%"``). Retourne ``"—"`` si total=0."""
    if total <= 0:
        return "—"
    return f"{(part / total) * 100:.1f}%"


def _formater_date(dt_str: str | None) -> str:
    """Formate une date SQLite ``datetime('now')`` en ``DD/MM/YYYY HH:MM``."""
    if not dt_str:
        return "—"
    try:
        dt = datetime.strptime(dt_str.strip()[:19], "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return dt_str[:16] if dt_str else "—"


# ---------------------------------------------------------------------------
# Commande : stats
# ---------------------------------------------------------------------------
def _stats_statuts(conn) -> dict[str, int]:
    """Repartition des prospects par statut."""
    rows = conn.execute(
        "SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut ORDER BY n DESC"
    ).fetchall()
    return {r["statut"]: r["n"] for r in rows}


def _stats_taux_qualification(conn) -> dict[str, int]:
    """Calcule le taux de qualification (QUALIFIE / (QUALIFIE + REFUSE + ERREUR_LLM))."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM prospects WHERE statut IN ('QUALIFIE', 'REFUSE', 'ERREUR_LLM', 'A_ENVOYER', 'ENVOYE', 'RELANCE', 'REPONDU', 'BOUNCE')"
    ).fetchone()
    qualifies = int(row["n"]) if row else 0
    row_q = conn.execute(
        "SELECT COUNT(*) AS n FROM prospects WHERE statut = 'QUALIFIE'"
    ).fetchone()
    nb_qualifie = int(row_q["n"]) if row_q else 0
    return {"qualifies": nb_qualifie, "total_qualifies": qualifies}


def _stats_envois_recents(conn, limit: int = 10) -> list[dict]:
    """Derniers envois (statut ENVOYE ou BOUNCE) avec prospect + entreprise."""
    rows = conn.execute(
        """
        SELECT ev.id, ev.prospect_id, ev.sujet, ev.statut, ev.sent_at,
               p.email_contact, e.nom AS entreprise_nom
        FROM envois ev
        JOIN prospects p ON p.id = ev.prospect_id
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE ev.statut IN ('ENVOYE', 'BOUNCE', 'ERREUR_ENVOI')
        ORDER BY ev.sent_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def _stats_relances_a_venir(conn, delai_jours: int, limit: int = 10) -> list[dict]:
    """Prospects ENVOYE eligibles a une relance J+7 (sans relance, dernier envoi > delai_jours)."""
    rows = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact,
               e.nom AS entreprise_nom,
               ev.id AS envoi_id, ev.sujet AS envoi_sujet, ev.sent_at AS envoi_sent_at,
               (julianday('now') - julianday(ev.sent_at)) AS jours_depuis_envoi
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        JOIN envois ev ON ev.id = (
            SELECT MAX(e2.id) FROM envois e2
            WHERE e2.prospect_id = p.id AND e2.statut = 'ENVOYE'
        )
        WHERE p.statut = 'ENVOYE'
          AND NOT EXISTS (SELECT 1 FROM relances r WHERE r.prospect_id = p.id)
          AND ev.sent_at <= datetime('now', ?)
        ORDER BY ev.sent_at ASC
        LIMIT ?
        """,
        (f"-{delai_jours} days", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _matin_relances_a_venir(conn, min_days: int, max_days: int, limit: int = 10) -> list[dict]:
    """Prospects ENVOYE/RELANCE dont le dernier envoi/relance tombe dans la
    fenetre de relance ``min_days``..``max_days`` (J+7..J+10 a la config par
    defaut).

    Le « dernier contact » retenu est le dernier envoi ``ENVOYE`` (statut
    ENVOYE) ou, a defaut, la derniere relance deja partie (statut RELANCE).
    Les comptes proteges sont exclus en Python via le helper de ``sender.py``
    (le nom des comptes proteges ne doit jamais etre recopie ici).
    Retourne des dicts ``id`` / ``nom`` / ``jours_depuis`` / ``statut``,
    bornes a ``limit`` lignes.
    """
    rows = conn.execute(
        """
        SELECT t.prospect_id, t.statut, t.nom, t.dernier_date,
               (julianday('now') - julianday(t.dernier_date)) AS jours_brut
        FROM (
            SELECT p.id AS prospect_id,
                   p.statut AS statut,
                   e.nom AS nom,
                   COALESCE(
                       (SELECT MAX(ev.sent_at) FROM envois ev
                        WHERE ev.prospect_id = p.id AND ev.statut = 'ENVOYE'),
                       (SELECT MAX(r.sent_at) FROM relances r
                        WHERE r.prospect_id = p.id)
                   ) AS dernier_date
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE p.statut IN ('ENVOYE', 'RELANCE')
        ) AS t
        WHERE t.dernier_date IS NOT NULL
          AND t.dernier_date <= datetime('now', ?)
          AND t.dernier_date >= datetime('now', ?)
        ORDER BY t.dernier_date ASC
        LIMIT ?
        """,
        (f"-{int(min_days)} days", f"-{int(max_days)} days", int(limit) * 3),
    ).fetchall()

    from prospection.mail.sender import _est_compte_protege

    resultats: list[dict] = []
    for r in rows:
        nom = str(r["nom"] or "")
        if _est_compte_protege(nom):
            continue
        jours = None
        if r["jours_brut"] is not None:
            jours = max(0, int(float(r["jours_brut"])))
        resultats.append({
            "id": int(r["prospect_id"]),
            "nom": nom,
            "jours_depuis": jours,
            "statut": str(r["statut"]),
        })
        if len(resultats) >= limit:
            break
    return resultats


def _stats_relances_envoyees(conn, limit: int = 10) -> list[dict]:
    """Dernieres relances envoyees."""
    rows = conn.execute(
        """
        SELECT r.id, r.prospect_id, r.numero, r.sujet, r.statut, r.sent_at,
               p.email_contact, e.nom AS entreprise_nom
        FROM relances r
        JOIN prospects p ON p.id = r.prospect_id
        JOIN entreprises e ON e.id = p.entreprise_id
        ORDER BY r.sent_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.command()
def stats() -> None:
    """Affiche un tableau de bord rich complet du pipeline."""
    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        # --- Repartition par statut ---
        statuts = _stats_statuts(conn)
        total_prospects = sum(statuts.values())

        table_statuts = Table(title="Repartition des prospects par statut", show_lines=False)
        table_statuts.add_column("Statut", style="cyan", no_wrap=True)
        table_statuts.add_column("Nombre", justify="right", style="green")
        table_statuts.add_column("%", justify="right", style="yellow")

        # Ordre logique des statuts
        ordre_statuts = [
            "NOUVEAU", "A_CRAWLER", "CRAWLE", "A_QUALIFIER", "QUALIFIE",
            "A_ENVOYER", "ENVOYE", "RELANCE", "REPONDU", "REFUSE",
            "BOUNCE", "ERREUR_MX", "ERREUR_CRAWL", "ERREUR_LLM",
            "URL_NON_TROUVEE",
        ]
        for s in ordre_statuts:
            if s in statuts:
                couleur = _couleur_statut(s)
                n = statuts[s]
                table_statuts.add_row(
                    f"[{couleur}]{s}[/{couleur}]",
                    str(n),
                    _pct(n, total_prospects),
                )
        # Statuts non listes (securite)
        for s, n in statuts.items():
            if s not in ordre_statuts:
                table_statuts.add_row(s, str(n), _pct(n, total_prospects))

        console.print()
        console.print(Panel.fit(
            f"[bold cyan]Dashboard Prospection[/bold cyan] — {date.today().isoformat()}",
            border_style="cyan",
        ))
        console.print()
        console.print(table_statuts)

        # --- Taux de qualification ---
        quali = _stats_taux_qualification(conn)
        nb_qualifie = quali["qualifies"]
        total_qualifies = quali["total_qualifies"]
        table_quali = Table(title="Taux de qualification", show_lines=False)
        table_quali.add_column("Metrique", style="cyan", no_wrap=True)
        table_quali.add_column("Valeur", justify="right", style="green")
        table_quali.add_row("Prospects qualifiables (QUALIFIE + suites)", str(total_qualifies))
        table_quali.add_row("Actuellement QUALIFIE (en attente revue)", str(nb_qualifie))
        table_quali.add_row("Taux de qualification", _pct(nb_qualifie, total_qualifies))
        console.print()
        console.print(table_quali)

        # --- Quota du jour ---
        quota = quota_aujourdhui(conn)
        table_quota = Table(title="Quota journalier", show_lines=False)
        table_quota.add_column("Date", style="cyan")
        table_quota.add_column("Envois", justify="right", style="green")
        table_quota.add_column("Plafond", justify="right", style="yellow")
        table_quota.add_column("Restant", justify="right", style="magenta")
        restant = max(0, quota["quota_max"] - quota["count"])
        couleur_restant = "green" if restant > 0 else "red"
        table_quota.add_row(
            quota["date"],
            str(quota["count"]),
            str(quota["quota_max"]),
            f"[{couleur_restant}]{restant}[/{couleur_restant}]",
        )
        console.print()
        console.print(table_quota)

        # --- Derniers envois ---
        envois = _stats_envois_recents(conn, limit=10)
        if envois:
            table_envois = Table(title="Derniers envois (10 max)", show_lines=False)
            table_envois.add_column("ID", justify="right", style="cyan")
            table_envois.add_column("Prospect", style="white")
            table_envois.add_column("Email", style="blue")
            table_envois.add_column("Statut", style="yellow")
            table_envois.add_column("Date", style="dim")
            table_envois.add_column("Sujet", style="green")
            for e in envois:
                couleur = {
                    "ENVOYE": "green",
                    "BOUNCE": "red",
                    "ERREUR_ENVOI": "yellow",
                }.get(e["statut"], "white")
                table_envois.add_row(
                    str(e["id"]),
                    (e["entreprise_nom"] or "")[:25],
                    (e["email_contact"] or "")[:30],
                    f"[{couleur}]{e['statut']}[/{couleur}]",
                    _formater_date(e["sent_at"]),
                    (e["sujet"] or "")[:50],
                )
            console.print()
            console.print(table_envois)
        else:
            console.print("\n[dim]Aucun envoi en base.[/dim]")

        # --- Relances a venir (eligibles J+7) ---
        relances_a_venir = _stats_relances_a_venir(conn, cfg.relance.delai_jours, limit=10)
        if relances_a_venir:
            table_relances = Table(
                title=f"Relances a venir (ENVOYE > {cfg.relance.delai_jours} jours, sans relance)",
                show_lines=False,
            )
            table_relances.add_column("ID", justify="right", style="cyan")
            table_relances.add_column("Prospect", style="white")
            table_relances.add_column("Email", style="blue")
            table_relances.add_column("Dernier envoi", style="dim")
            table_relances.add_column("Jours", justify="right", style="magenta")
            table_relances.add_column("Sujet initial", style="green")
            for r in relances_a_venir:
                jours = r.get("jours_depuis_envoi")
                jours_str = f"{jours:.0f}j" if jours is not None else "—"
                table_relances.add_row(
                    str(r["prospect_id"]),
                    (r["entreprise_nom"] or "")[:25],
                    (r["email_contact"] or "")[:30],
                    _formater_date(r["envoi_sent_at"]),
                    jours_str,
                    (r["envoi_sujet"] or "")[:45],
                )
            console.print()
            console.print(table_relances)
        else:
            console.print(
                f"\n[dim]Aucune relance a venir (aucun prospect ENVOYE de plus de "
                f"{cfg.relance.delai_jours} jours sans relance).[/dim]"
            )

        # --- Relances envoyees ---
        relances_envoyees = _stats_relances_envoyees(conn, limit=10)
        if relances_envoyees:
            table_rel_env = Table(title="Relances envoyees (10 max)", show_lines=False)
            table_rel_env.add_column("ID", justify="right", style="cyan")
            table_rel_env.add_column("Prospect", style="white")
            table_rel_env.add_column("Num", justify="right")
            table_rel_env.add_column("Statut", style="yellow")
            table_rel_env.add_column("Date", style="dim")
            table_rel_env.add_column("Sujet", style="green")
            for r in relances_envoyees:
                couleur = {
                    "ENVOYE": "green",
                    "BOUNCE": "red",
                    "REPONDU": "blue",
                }.get(r["statut"], "white")
                table_rel_env.add_row(
                    str(r["id"]),
                    (r["entreprise_nom"] or "")[:25],
                    str(r["numero"]),
                    f"[{couleur}]{r['statut']}[/{couleur}]",
                    _formater_date(r["sent_at"]),
                    (r["sujet"] or "")[:45],
                )
            console.print()
            console.print(table_rel_env)

        # --- Resume final ---
        console.print()
        nb_envoye = statuts.get("ENVOYE", 0)
        nb_relance = statuts.get("RELANCE", 0)
        nb_qualifie_actuel = nb_qualifie
        console.print(
            f"[bold]Resume :[/bold] {total_prospects} prospects | "
            f"{nb_qualifie_actuel} QUALIFIE (a valider) | "
            f"{nb_envoye} ENVOYE | {nb_relance} RELANCE | "
            f"Quota : {quota['count']}/{quota['quota_max']}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Commande : mark-reply
# ---------------------------------------------------------------------------
@app.command("mark-reply")
def mark_reply(
    prospect_id: int = typer.Argument(..., help="ID du prospect a marquer."),
    statut: str = typer.Option(
        ...,
        "--statut",
        help="Nouveau statut : REPONDU ou REFUSE.",
    ),
) -> None:
    """Marque manuellement une reponse recue pour arreter les relances.

    Transitions autorisees :
      * ENVOYE -> REPONDU (reponse positive ou neutre recue)
      * ENVOYE -> REFUSE (refus explicite recue)
      * RELANCE -> REPONDU (reponse apres relance)
      * RELANCE -> REFUSE (refus apres relance)

    Ces transitions arretent definitivement toute relance future car REPONDU et
    REFUSE sont des statuts terminaux.
    """
    statut = statut.upper().strip()

    if statut not in (STATUT_REPONDU, STATUT_REFUSE):
        console.print(
            f"[red]Statut invalide : {statut!r}. Valeurs acceptees : REPONDU, REFUSE.[/red]"
        )
        raise typer.Exit(code=2)

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        # Verifier que le prospect existe et est dans un statut permettant la transition
        from prospection.db import statut_actuel, transition_autorisee

        try:
            ancien = statut_actuel(conn, prospect_id)
        except ValueError as exc:
            console.print(f"[red]Prospect #{prospect_id} introuvable : {exc}[/red]")
            raise typer.Exit(code=1)

        if not transition_autorisee(ancien, statut):
            autorises_vers = {
                STATUT_ENVOYE: [STATUT_RELANCE, STATUT_REPONDU, STATUT_REFUSE, STATUT_BOUNCE],
                STATUT_RELANCE: [STATUT_REPONDU, STATUT_REFUSE, STATUT_BOUNCE],
            }
            console.print(
                f"[red]Transition interdite : {ancien} -> {statut}.[/red]\n"
                f"Le prospect #{prospect_id} est en statut [bold]{ancien}[/bold].\n"
                f"Transitions autorisees depuis {ancien} : "
                f"{', '.join(autorises_vers.get(ancien, []))}"
            )
            raise typer.Exit(code=1)

        # Recuperer les infos du prospect pour l'affichage
        row = conn.execute(
            """
            SELECT p.id, p.statut, p.email_contact, p.note,
                   e.nom AS entreprise_nom, e.site_url
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE p.id = ?
            """,
            (prospect_id,),
        ).fetchone()

        if row is None:
            console.print(f"[red]Prospect #{prospect_id} introuvable.[/red]")
            raise typer.Exit(code=1)

        nom = row["entreprise_nom"] or f"#{prospect_id}"
        email = row["email_contact"] or "(aucun)"

        # Appliquer la transition
        note = f"Marque manuellement comme {statut} via dashboard mark-reply"
        try:
            ancien_reel, nouveau = transition(
                conn, prospect_id, statut, note=note, commit=True,
            )
        except ValueError as exc:
            console.print(f"[red]Erreur de transition : {exc}[/red]")
            raise typer.Exit(code=1)

        console.print(
            f"[green]Prospect #{prospect_id} {nom}[/green] "
            f"[dim]({email})[/dim]\n"
            f"  [bold]{ancien_reel}[/bold] -> [bold {('green' if statut == 'REPONDU' else 'yellow')}]{statut}[/bold {('green' if statut == 'REPONDU' else 'yellow')}]\n"
            f"  [dim]Note : {note}[/dim]\n"
            f"  [green]Aucune relance future ne sera envoyee (statut terminal).[/green]"
        )

        # Verifier que le statut est bien terminal (REFUSE est « fermé » pour les
        # relances : seule l'arête manuelle REFUSE -> A_CRAWLER existe, jamais
        # empruntée automatiquement ; les relances ne ciblent que ENVOYE/RELANCE).
        if not est_terminal(statut) and statut != STATUT_REFUSE:
            console.print(
                f"[yellow]Attention : {statut} n'est pas un statut terminal. "
                f"Des relances pourraient encore etre envoyees.[/yellow]"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Commande : prospects (liste/filtre par statut)
# ---------------------------------------------------------------------------
@app.command("prospects")
def prospects(
    statut: str = typer.Option(
        "",
        "--statut",
        "-s",
        help="Filtrer par statut (ex. QUALIFIE, ENVOYE, REFUSE). Vide = tous.",
    ),
    limit: int = typer.Option(
        50, "--limit", "-n", help="Nombre maximum de prospects a afficher."
    ),
) -> None:
    """Liste les prospects avec leur entreprise, email, score et statut.

    Filtre par statut avec --statut, trie par priorite decroissante puis id.
    """
    statut = statut.upper().strip() if statut else ""

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        if statut:
            # Valider le statut
            from prospection.db import STATUTS_VALIDES
            if statut not in STATUTS_VALIDES:
                console.print(
                    f"[red]Statut invalide : {statut!r}.[/red]\n"
                    f"Statuts valides : {', '.join(sorted(STATUTS_VALIDES))}"
                )
                raise typer.Exit(code=2)

            rows = conn.execute(
                """
                SELECT p.id, p.statut, p.email_contact, p.score, p.priorite, p.note,
                       e.nom AS entreprise_nom, e.ville, e.site_url, e.code_naf,
                       q.score AS qualif_score, q.qualified_at, q.model
                FROM prospects p
                JOIN entreprises e ON e.id = p.entreprise_id
                LEFT JOIN qualifications q ON q.id = (
                    SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
                )
                WHERE p.statut = ?
                ORDER BY p.priorite DESC, p.id ASC
                LIMIT ?
                """,
                (statut, limit),
            ).fetchall()
            titre = f"Prospects en statut {statut} ({len(rows)})"
        else:
            rows = conn.execute(
                """
                SELECT p.id, p.statut, p.email_contact, p.score, p.priorite, p.note,
                       e.nom AS entreprise_nom, e.ville, e.site_url, e.code_naf,
                       q.score AS qualif_score, q.qualified_at, q.model
                FROM prospects p
                JOIN entreprises e ON e.id = p.entreprise_id
                LEFT JOIN qualifications q ON q.id = (
                    SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
                )
                ORDER BY p.priorite DESC, p.id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            titre = f"Tous les prospects ({len(rows)}, limite={limit})"

        if not rows:
            console.print(f"[yellow]Aucun prospect trouve.[/yellow]")
            raise typer.Exit(code=0)

        table = Table(title=titre, show_lines=False)
        table.add_column("ID", justify="right", style="cyan")
        table.add_column("Entreprise", style="white")
        table.add_column("Ville", style="dim")
        table.add_column("Statut", style="yellow")
        table.add_column("Score", justify="right")
        table.add_column("Email", style="blue")
        table.add_column("Site", style="dim")
        table.add_column("Note", style="dim")

        for r in rows:
            couleur = _couleur_statut(r["statut"])
            score = r["qualif_score"] if r["qualif_score"] is not None else (r["score"] or "—")
            table.add_row(
                str(r["id"]),
                (r["entreprise_nom"] or "")[:25],
                (r["ville"] or "")[:15],
                f"[{couleur}]{r['statut']}[/{couleur}]",
                str(score),
                (r["email_contact"] or "—")[:30],
                (r["site_url"] or "—")[:30],
                (r["note"] or "")[:40],
            )
        console.print()
        console.print(table)

        # Resume par statut
        console.print()
        statuts = _stats_statuts(conn)
        total = sum(statuts.values())
        r_table = Table(title="Repartition par statut", show_lines=False)
        r_table.add_column("Statut", style="cyan")
        r_table.add_column("Nombre", justify="right", style="green")
        r_table.add_column("%", justify="right")
        for s in sorted(statuts.keys()):
            n = statuts[s]
            r_table.add_row(s, str(n), _pct(n, total))
        console.print(r_table)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Commande : export (export CSV des prospects)
# ---------------------------------------------------------------------------
@app.command("export")
def export(
    statut: str = typer.Option(
        "",
        "--statut",
        "-s",
        help="Filtrer par statut (ex. QUALIFIE, ENVOYE). Vide = tous.",
    ),
    output: str = typer.Option(
        "",
        "--output",
        "-o",
        help="Fichier de sortie (defaut : data/export_prospects_YYYY-MM-DD.csv).",
    ),
) -> None:
    """Exporte les prospects (avec entreprise + qualification) en CSV.

    Genere un fichier CSV UTF-8 avec separateur virgule, utilisable dans Excel
    ou LibreOffice. Inclut l'entreprise, le statut, le score, l'email, le site,
    la derniere qualification (objet, corps, besoin, rationale) et les dates.
    """
    import csv
    from pathlib import Path as PathLib

    statut = statut.upper().strip() if statut else ""

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        if statut:
            from prospection.db import STATUTS_VALIDES
            if statut not in STATUTS_VALIDES:
                console.print(
                    f"[red]Statut invalide : {statut!r}.[/red]\n"
                    f"Statuts valides : {', '.join(sorted(STATUTS_VALIDES))}"
                )
                raise typer.Exit(code=2)

            rows = conn.execute(
                """
                SELECT p.id, p.statut, p.email_contact, p.score, p.priorite, p.note,
                       p.created_at, p.updated_at,
                       e.nom AS entreprise_nom, e.siret, e.ville, e.code_postal,
                       e.departement, e.code_naf, e.type_entreprise, e.site_url, e.source,
                       q.score AS qualif_score, q.recommande, q.qualified_at, q.model,
                       q.json_raw, q.argument
                FROM prospects p
                JOIN entreprises e ON e.id = p.entreprise_id
                LEFT JOIN qualifications q ON q.id = (
                    SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
                )
                WHERE p.statut = ?
                ORDER BY p.priorite DESC, p.id ASC
                """,
                (statut,),
            ).fetchall()
            suffix = f"_{statut}"
        else:
            rows = conn.execute(
                """
                SELECT p.id, p.statut, p.email_contact, p.score, p.priorite, p.note,
                       p.created_at, p.updated_at,
                       e.nom AS entreprise_nom, e.siret, e.ville, e.code_postal,
                       e.departement, e.code_naf, e.type_entreprise, e.site_url, e.source,
                       q.score AS qualif_score, q.recommande, q.qualified_at, q.model,
                       q.json_raw, q.argument
                FROM prospects p
                JOIN entreprises e ON e.id = p.entreprise_id
                LEFT JOIN qualifications q ON q.id = (
                    SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
                )
                ORDER BY p.priorite DESC, p.id ASC
                """,
            ).fetchall()
            suffix = ""

        if not rows:
            console.print(f"[yellow]Aucun prospect a exporter.[/yellow]")
            raise typer.Exit(code=0)

        # Determiner le chemin de sortie
        if output:
            out_path = PathLib(output)
        else:
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            date_str = date.today().isoformat()
            out_path = cfg.data_dir / f"export_prospects{suffix}_{date_str}.csv"

        # Ecrire le CSV
        colonnes = [
            "id", "statut", "entreprise", "siret", "ville", "code_postal",
            "departement", "code_naf", "type_entreprise", "site_url", "source",
            "email_contact", "score", "priorite", "note",
            "qualif_score", "recommande", "qualif_model", "qualified_at",
            "argument", "created_at", "updated_at",
        ]

        with out_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh, delimiter=",", quoting=csv.QUOTE_MINIMAL)
            writer.writerow(colonnes)
            for r in rows:
                writer.writerow([
                    r["id"], r["statut"], r["entreprise_nom"] or "",
                    r["siret"] or "", r["ville"] or "", r["code_postal"] or "",
                    r["departement"] or "", r["code_naf"] or "",
                    r["type_entreprise"] or "", r["site_url"] or "", r["source"] or "",
                    r["email_contact"] or "", r["score"] or "", r["priorite"],
                    r["note"] or "",
                    r["qualif_score"] or "", r["recommande"] or "",
                    r["model"] or "", r["qualified_at"] or "",
                    r["argument"] or "", r["created_at"], r["updated_at"],
                ])

        console.print(
            f"[green]{len(rows)} prospect(s) exporte(s) vers :[/green] [bold]{out_path}[/bold]"
        )
        console.print(f"[dim]Colonnes : {', '.join(colonnes)}[/dim]")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Rapport du matin (pré-vol d'envoi) : ce que l'humain doit regarder AVANT
# de lancer le sender. Relit les mêmes gardes que sender.py, en LECTURE SEULE.
# ---------------------------------------------------------------------------
@app.command()
def matin(
    as_json: bool = typer.Option(False, "--json", help="Sortie JSON machine."),
) -> None:
    """Rapport du matin : file A_ENVOYER filtrée par les gardes d'envoi, quota,
    créneau du jour, backlog QUALIFIE et dernier run nocturne."""
    import json as _json
    import sqlite3

    from prospection.mail.sender import (
        _dans_creneau,
        _domaine_coherent,
        _est_compte_protege,
    )

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        rows = conn.execute(
            """
            SELECT p.id, p.email_contact, p.score, e.nom AS nom, e.site_url
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE p.statut = 'A_ENVOYER'
            ORDER BY p.score DESC NULLS LAST, p.id ASC
            """
        ).fetchall()

        lignes: list[dict] = []
        compte = {"OK": 0, "DOMAINE": 0, "SANS_EMAIL": 0, "PROTEGE": 0}
        for r in rows:
            email = str(r["email_contact"] or "").strip()
            nom = str(r["nom"] or "")
            if _est_compte_protege(nom):
                tag = "PROTEGE"
                motif = "compte interdit (AGENTS.md)"
            elif not email:
                tag = "SANS_EMAIL"
                motif = "aucune adresse : envoi impossible"
            else:
                ok, m = _domaine_coherent(email, r["site_url"])
                tag = "OK" if ok else "DOMAINE"
                motif = "" if ok else str(m or "")
            compte[tag] += 1
            lignes.append({
                "id": int(r["id"]), "nom": nom, "email": email,
                "score": r["score"], "garde": tag, "motif": motif,
            })

        # --- Relances a venir (fenetre config relance, J+7..J+10 par defaut) ---
        cfg_relance = getattr(cfg, "relance", None)
        min_days = int(getattr(cfg_relance, "relance_min_days", 7))
        max_days = int(getattr(cfg_relance, "relance_max_days", 10))
        eligibles_relance = _matin_relances_a_venir(conn, min_days, max_days, limit=200)
        nb_relances = len(eligibles_relance)
        relances = eligibles_relance[:10]  # ids affiches bornes a 10

        ok_creneau, motif_creneau = _dans_creneau(cfg)
        quota = quota_aujourdhui(conn)
        nb_qualifie = conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE statut = 'QUALIFIE'"
        ).fetchone()["n"]

        dernier_run: dict | None = None
        try:
            run = conn.execute(
                "SELECT id, started_at, statut FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if run is not None:
                dernier_run = {
                    "id": int(run["id"]),
                    "started_at": str(run["started_at"]),
                    "statut": str(run["statut"]),
                }
        except sqlite3.Error:
            pass  # base ancienne sans table runs : signalé comme absent

        if as_json:
            console.print(_json.dumps({
                "date": date.today().isoformat(),
                "creneau_ok": ok_creneau, "creneau_motif": motif_creneau,
                "quota": quota, "file_a_envoyer": lignes, "compte": compte,
                "qualifie_en_attente": nb_qualifie, "dernier_run": dernier_run,
                "relances_a_venir": relances,
                "relances_a_venir_total": nb_relances,
                "relances_fenetre_jours": [min_days, max_days],
            }, ensure_ascii=False))
            raise typer.Exit(code=0)

        titre = "Envoi possible aujourd'hui" if ok_creneau else "Envoi refusé aujourd'hui"
        couleur = "green" if ok_creneau else "red"
        console.print(Panel(
            f"[{couleur}]{titre}[/{couleur}] — {motif_creneau}\n"
            f"Quota du jour : {quota['count']}/{quota['quota_max']}",
            title="Rapport du matin",
        ))

        table = Table(title=f"File A_ENVOYER ({len(lignes)})", show_lines=False)
        table.add_column("ID", justify="right", style="cyan")
        table.add_column("Entreprise", style="white")
        table.add_column("E-mail", style="blue")
        table.add_column("Score", justify="right", style="green")
        table.add_column("Garde", style="yellow")
        table.add_column("Motif", style="red")
        for l in lignes:
            if l["garde"] == "OK":
                continue
            table.add_row(
                str(l["id"]), l["nom"][:34], l["email"][:40],
                str(l["score"] or ""), l["garde"], l["motif"][:60],
            )
        if len(table.rows):
            console.print(table)
        console.print(
            f"[green]Envoyables nets : {compte['OK']}[/green] | "
            f"[yellow]domaine à valider : {compte['DOMAINE']}[/yellow] | "
            f"[red]sans e-mail : {compte['SANS_EMAIL']}[/red] | "
            f"protégés : {compte['PROTEGE']} | "
            f"QUALIFIE en attente de revue : {nb_qualifie}"
        )

        # Section relances à venir : ce qui part en relance dans la fenêtre
        # autorisée par la config (J+7..J+10 par défaut), comptes protégés exclus.
        console.print(
            f"[magenta]Relances a venir (fenetre J+{min_days}..J+{max_days}) : "
            f"{nb_relances}[/magenta]"
        )
        for x in relances:
            console.print(
                f"[dim]  #{x['id']} {x['nom'][:30]} — {x['statut']}, "
                f"dernier contact il y a {x['jours_depuis']} j[/dim]"
            )

        if dernier_run:
            console.print(
                f"[dim]Dernier run nocturne : #{dernier_run['id']} "
                f"{dernier_run['started_at']} — {dernier_run['statut']}[/dim]"
            )
        else:
            console.print("[dim]Aucun run nocturne enregistré.[/dim]")
    finally:
        conn.close()


def main() -> None:
    """Point d'entree pour ``python -m prospection.dashboard``."""
    app()


if __name__ == "__main__":
    main()
