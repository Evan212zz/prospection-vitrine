"""Relances J+7 des prospects ENVOYE sans reponse (Module 6).

Selectionne les prospects ENVOYE dont le dernier envoi (statut='ENVOYE') date
de plus de ``relance.delai_jours`` jours (defaut 7, configurable via
``config.toml``), qui n'ont **aucune** entree dans ``relances`` et ne sont pas
en ``REPONDU`` / ``REFUSE`` / ``BOUNCE``.

Genere un email de relance court (3-4 lignes max, rappelant l'objet initial
sans pression) et l'envoie via les fonctions SMTP de ``sender.py`` en
respectant ``quota_journalier`` et le mode ``--dry-run`` (defaut ``True``).

En mode reel (``--no-dry-run``) :
  * Insere une ligne dans ``relances`` (``numero=1``, ``statut='ENVOYE'``).
  * Transition ``ENVOYE -> RELANCE`` (autorisee par la machine a etats).
  * Incremente ``quota_journalier``.
  * Pause aleatoire entre envois (anti-spam).

CLI Typer :
    python -m prospection.mail.followups --dry-run           (simulation, defaut)
    python -m prospection.mail.followups --limit 10
    python -m prospection.mail.followups --no-dry-run         (envoi reel)
"""
from __future__ import annotations

import logging
import random
import sys
import time
from datetime import datetime
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from prospection.config import get_config
from prospection.db import (
    STATUT_ENVOYE,
    STATUT_RELANCE,
    connect,
    incrementer_quota,
    quota_aujourdhui,
    quota_disponible,
    transition,
)
from prospection.mail.sender import (
    _construire_email,
    _envoyer_smtp,
    _est_bounce,
    _est_compte_protege,
    _extraire_code_smtp,
    _extraire_mail,
    _hash_body,
    _pause_aleatoire,
)

# Console Windows : forcer UTF-8 pour les caracteres accentues et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.mail.followups")
console = Console()

app = typer.Typer(add_completion=False, help="Relances J+7 des prospects ENVOYE sans reponse.")


# ---------------------------------------------------------------------------
# Requete SQL : prospects ENVOYE eligibles a la relance
# ---------------------------------------------------------------------------
def _prospects_a_relancer(conn, delai_jours: int, limit: int) -> list[dict[str, Any]]:
    """Recupere les prospects ENVOYE eligibles a une relance J+7.

    Criteres :
      * ``statut = 'ENVOYE'``
      * Le dernier envoi ``statut='ENVOYE'`` date de plus de ``delai_jours`` jours.
      * Aucune entree dans ``relances`` (jamais relance).
      * Le prospect n'est pas en ``REPONDU`` / ``REFUSE`` / ``BOUNCE`` (implicite
        via ``statut = 'ENVOYE'`` mais explicite par securite).
      * L'entreprise n'est pas un compte protege (garde AGENTS.md, reprise du
        helper ``_est_compte_protege`` de ``sender.py`` — meme logique, pas de
        duplication) : ces comptes ne sont jamais relances.

    Joint ``entreprises`` (nom, ville, site_url) et la derniere ``qualifications``
    pour recuperer ``json_raw`` (besoin_detecte, etc.).

    Returns
    -------
    list[dict]
        Liste de dicts avec les cles : ``prospect_id``, ``statut``,
        ``email_contact``, ``nom``, ``ville``, ``site_url``, ``envoi_id``,
        ``envoi_sujet``, ``envoi_sent_at``, ``envoi_body_hash``,
        ``envoi_message_id``, ``qualif_json_raw``.
    """
    rows = conn.execute(
        """
        SELECT p.id            AS prospect_id,
               p.statut        AS statut,
               p.email_contact AS email_contact,
               p.score         AS score,
               p.note          AS note,
               e.id            AS entreprise_id,
               e.nom           AS nom,
               e.ville         AS ville,
               e.site_url      AS site_url,
               ev.id           AS envoi_id,
               ev.sujet        AS envoi_sujet,
               ev.sent_at      AS envoi_sent_at,
               ev.body_hash    AS envoi_body_hash,
               ev.smtp_message_id AS envoi_message_id,
               q.json_raw      AS qualif_json_raw
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        JOIN envois ev ON ev.id = (
            SELECT MAX(e2.id) FROM envois e2
            WHERE e2.prospect_id = p.id AND e2.statut = 'ENVOYE'
        )
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
        WHERE p.statut = ?
          AND NOT EXISTS (
              SELECT 1 FROM relances r WHERE r.prospect_id = p.id
          )
          AND ev.sent_at <= datetime('now', ?)
        ORDER BY p.priorite DESC, p.id ASC
        """,
        (STATUT_ENVOYE, f"-{delai_jours} days"),
    ).fetchall()
    # Garde comptes proteges (B2) : filtre en Python apres la requete pour que
    # ``limit`` compte uniquement des prospects relancables (les comptes
    # proteges ne consomment pas les places de la file de relance).
    eligibles: list[dict[str, Any]] = []
    for row in rows:
        if _est_compte_protege(row["nom"]):
            logger.info(
                "Compte protege exclut de la relance J+%d : prospect #%s (%s)",
                delai_jours, row["prospect_id"], row["nom"],
            )
            continue
        eligibles.append(dict(row))
        if len(eligibles) >= limit:
            break
    return eligibles


# ---------------------------------------------------------------------------
# Generation du contenu de la relance
# ---------------------------------------------------------------------------
def _formater_date(sent_at: str | None) -> str:
    """Formate une date ``sent_at`` (format SQLite ``datetime('now')``) en date lisible.

    Exemple : ``"2026-12-11 14:58:50"`` -> ``"11 decembre 2026"``.
    Retourne ``"recemment"`` si le parsing echoue.
    """
    if not sent_at:
        return "recemment"
    try:
        # Format SQLite : "YYYY-MM-DD HH:MM:SS"
        dt = datetime.strptime(sent_at.strip(), "%Y-%m-%d %H:%M:%S")
        mois_fr = [
            "janvier", "fevrier", "mars", "avril", "mai", "juin",
            "juillet", "aout", "septembre", "octobre", "novembre", "decembre",
        ]
        return f"{dt.day} {mois_fr[dt.month - 1]} {dt.year}"
    except (ValueError, IndexError):
        return "recemment"


def _generer_relance(
    sujet_initial: str,
    nom_entreprise: str,
    sent_at: str | None,
    signature: str,
) -> tuple[str, str]:
    """Genere un email de relance court (3-4 lignes max, sans pression).

    Parameters
    ----------
    sujet_initial : str
        Objet de l'email initial (depuis ``envois.sujet``).
    nom_entreprise : str
        Nom de l'entreprise (pour personnalisation eventuelle).
    sent_at : str | None
        Date d'envoi initial (format SQLite) pour reference dans le corps.
    signature : str
        Signature depuis ``config.env.email_signature``.

    Returns
    -------
    tuple[str, str]
        ``(sujet_relance, corps_relance)``. Le sujet est ``RE: {sujet_initial}``
        (ou ``sujet_initial`` s'il commence deja par ``RE:``).
    """
    # Sujet : prefixe RE: si pas deja present
    if sujet_initial and sujet_initial.upper().startswith("RE:"):
        sujet_relance = sujet_initial
    else:
        sujet_relance = f"RE: {sujet_initial}" if sujet_initial else "RE: Candidature stage"

    date_envoi = _formater_date(sent_at)

    # Corps court (3-4 lignes max), sans pression, rappelant l'objet initial.
    lignes = [
        "Bonjour,",
        "",
        f"Je me permets de revenir vers vous concernant ma candidature pour un stage",
        f"de developpement logiciel, envoyee le {date_envoi}. "
        f"Sans pression de votre part, je reste disponible pour tout echange.",
        "",
    ]
    if signature:
        lignes.append(signature)
    corps = "\n".join(lignes)
    return sujet_relance, corps


# ---------------------------------------------------------------------------
# Insertion dans la table relances
# ---------------------------------------------------------------------------
def _inserer_relance(
    conn,
    prospect_id: int,
    numero: int,
    sujet: str,
    statut: str,
    body_hash: str | None,
    message_id: str | None,
    erreur: str | None = None,
    *,
    commit: bool = True,
) -> int:
    """Insere une ligne dans la table ``relances`` et retourne son id.

    Parameters
    ----------
    prospect_id : int
        ID du prospect.
    numero : int
        Numero de relance (1 pour la premiere, ``relance.max_relances`` = 1).
    sujet : str
        Objet de la relance.
    statut : str
        Statut de la relance : ``'ENVOYE'`` si envoyee avec succes,
        ``'BOUNCE'`` si erreur SMTP 5xx, ``'ERREUR'`` si erreur temporaire.
    body_hash : str | None
        Hash SHA-256 du corps de la relance.
    message_id : str | None
        Message-ID SMTP (en-tete ``Message-ID``).
    erreur : str | None
        Message d'erreur eventuel.
    commit : bool
        Commit automatique apres l'insertion (defaut ``True``).
    """
    cur = conn.execute(
        """
        INSERT INTO relances (prospect_id, numero, sujet, statut, erreur)
        VALUES (?, ?, ?, ?, ?)
        """,
        (prospect_id, numero, sujet, statut, erreur),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Affichage
# ---------------------------------------------------------------------------
def _afficher_resume(stats: dict[str, Any], dry_run: bool) -> None:
    """Affiche un tableau recapitulatif rich en fin de relance."""
    mode = "[yellow]DRY-RUN[/yellow]" if dry_run else "[green]ENVOI REEL[/green]"
    table = Table(title=f"Relances J+7 — Resume ({mode})", show_lines=False)
    table.add_column("Metrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", justify="right", style="green")
    table.add_row("Prospects eligibles", str(stats["vus"]))
    table.add_row("Relances envoyees (RELANCE)", str(stats["relances"]))
    table.add_row("Bounces", str(stats["bounces"]))
    table.add_row("Erreurs SMTP (temporaire)", str(stats["erreurs_smtp"]))
    table.add_row("Ignores (sans email/sujet)", str(stats["ignores"]))
    table.add_row("Quota restant", str(stats["quota_restant"]))
    console.print()
    console.print(table)

    if stats["detail"]:
        t2 = Table(title="Detail par prospect", show_lines=False)
        t2.add_column("ID", justify="right", style="cyan")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Email", style="blue")
        t2.add_column("Envoye le", style="dim")
        t2.add_column("Statut", style="yellow")
        t2.add_column("Detail")
        for d in stats["detail"]:
            couleur = {
                "RELANCE": "green",
                "BOUNCE": "red",
                "ERREUR": "yellow",
                "IGNORE": "yellow",
                "DRY-RUN": "cyan",
            }.get(d["statut"], "white")
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:30],
                d["email"] or "(aucun)",
                (d.get("envoi_sent_at") or "")[:16],
                f"[{couleur}]{d['statut']}[/{couleur}]",
                (d["detail"] or "")[:60],
            )
        console.print(t2)
    console.print()


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_followups(limit: int = 50, dry_run: bool = True) -> dict[str, Any]:
    """Boucle de relance J+7 des prospects ENVOYE sans reponse.

    Parameters
    ----------
    limit : int
        Nombre maximum de prospects a traiter.
    dry_run : bool
        Si ``True`` (defaut), simule l'envoi sans modifier la base ni toucher
        au serveur SMTP. Si ``False``, envoie rellement les relances.

    Returns
    -------
    dict
        Statistiques : ``vus``, ``relances``, ``bounces``, ``erreurs_smtp``,
        ``ignores``, ``quota_restant``, ``detail``.
    """
    cfg = get_config()
    delai_jours = cfg.relance.delai_jours
    max_relances = cfg.relance.max_relances
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "vus": 0,
        "relances": 0,
        "bounces": 0,
        "erreurs_smtp": 0,
        "ignores": 0,
        "quota_restant": 0,
        "detail": [],
    }

    try:
        rows = _prospects_a_relancer(conn, delai_jours, limit)
        if not rows:
            console.print(
                f"[yellow]Aucun prospect eligible a la relance J+{delai_jours} "
                f"(statut ENVOYE, dernier envoi > {delai_jours} jours, sans relance).[/yellow]"
            )
            return stats

        # Quota journalier
        quota = quota_aujourdhui(conn)
        dispo = quota_disponible(conn)
        stats["quota_restant"] = dispo
        quota_max = quota["quota_max"]

        if dispo <= 0 and not dry_run:
            console.print(
                f"[red bold]Quota journalier atteint : {quota['count']}/{quota_max} envois aujourd'hui. "
                f"Arret.[/red bold]"
            )
            return stats

        mode_str = (
            "[bold yellow]DRY-RUN[/bold yellow] (simulation, aucun envoi reel)"
            if dry_run
            else f"[bold red]ENVOI REL[/bold red] via {cfg.env.smtp_host}:{cfg.env.smtp_port}"
        )
        console.print(
            f"\n[bold cyan]Relances J+{delai_jours}[/bold cyan] — {len(rows)} prospect(s) ENVOYE "
            f"sans reponse (limit={limit}, max_relances={max_relances}) — {mode_str}\n"
            f"  Quota : {quota['count']}/{quota_max} (disponible : {dispo})\n"
            f"  From  : {cfg.env.email_from or '(non configure)'}\n"
            f"  SMTP  : {cfg.env.smtp_host}:{cfg.env.smtp_port} "
            f"({'STARTTLS' if cfg.envoi.use_starttls else 'SSL'})\n"
        )

        # Verifications prealables en mode reel
        if not dry_run:
            if not cfg.env.smtp_host:
                console.print("[red bold]SMTP_HOST non configure dans .env. Arret.[/red bold]")
                return stats
            if not cfg.env.email_from:
                console.print("[red bold]EMAIL_FROM non configure dans .env. Arret.[/red bold]")
                return stats
            if not cfg.env.smtp_user or not cfg.env.smtp_pass:
                console.print(
                    "[yellow]SMTP_USER/SMTP_PASS non configures — "
                    "tentative d'envoi sans authentification.[/yellow]"
                )

        for i, row in enumerate(rows, 1):
            stats["vus"] += 1
            pid = row["prospect_id"]
            nom = row["nom"] or f"#{row['entreprise_id']}"
            email = row["email_contact"] or ""
            sujet_initial = row.get("envoi_sujet") or ""
            sent_at = row.get("envoi_sent_at")

            # Prospect sans email -> ignore
            if not email:
                console.print(
                    f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} — "
                    f"IGNORE (aucun email de contact)[/yellow]"
                )
                stats["ignores"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "envoi_sent_at": sent_at,
                    "statut": "IGNORE", "detail": "Aucun email de contact",
                })
                continue

            # Generation de la relance
            sujet_relance, corps_relance = _generer_relance(
                sujet_initial, nom, sent_at, cfg.env.email_signature,
            )

            # --- Mode DRY-RUN : simulation, on s'arrete ici ---
            if dry_run:
                console.print(
                    f"  [{i}/{len(rows)}] [cyan]#{pid} {nom[:30]:<30} <{email}> — "
                    f"DRY-RUN (non envoye)[/cyan]\n"
                    f"           Objet : {sujet_relance[:70]}\n"
                    f"           Dernier envoi : {sent_at or 'inconnu'}"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "envoi_sent_at": sent_at,
                    "statut": "DRY-RUN",
                    "detail": f"Objet: {sujet_relance[:60]}",
                })
                continue

            # --- Mode REEL : envoi SMTP ---
            # Verification quota avant chaque envoi
            dispo = quota_disponible(conn)
            if dispo <= 0:
                console.print(
                    f"[red]Quota journalier atteint ({quota_max}). "
                    f"Arret avant le prospect #{pid}.[/red]"
                )
                stats["quota_restant"] = 0
                break
            stats["quota_restant"] = dispo

            # Construction du corps final (corps + signature deja incluse)
            corps_final = corps_relance.rstrip()
            body_hash = _hash_body(corps_final)

            # Construction du message
            msg = _construire_email(cfg.env.email_from, email, sujet_relance, corps_final)
            message_id = msg["Message-ID"]

            # Envoi SMTP
            ok, msg_id_ret, err, code = _envoyer_smtp(cfg, msg)

            if ok:
                _inserer_relance(
                    conn, pid, numero=1, sujet=sujet_relance, statut="ENVOYE",
                    body_hash=body_hash, message_id=msg_id_ret, erreur=None,
                    commit=False,
                )
                incrementer_quota(conn, 1)
                transition(conn, pid, STATUT_RELANCE, commit=False)
                conn.commit()
                stats["relances"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [green]#{pid} {nom[:30]:<30} <{email}> — "
                    f"RELANCE envoyee (quota {quota['count'] + stats['relances']}/{quota_max})[/green]\n"
                    f"           Objet : {sujet_relance[:70]}"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "envoi_sent_at": sent_at,
                    "statut": "RELANCE",
                    "detail": f"Message-ID: {msg_id_ret}",
                })
            elif _est_bounce(code):
                _inserer_relance(
                    conn, pid, numero=1, sujet=sujet_relance, statut="BOUNCE",
                    body_hash=body_hash, message_id=msg_id_ret, erreur=err,
                    commit=False,
                )
                incrementer_quota(conn, 1)
                transition(conn, pid, STATUT_RELANCE, note=f"Relance bounce SMTP {code}", commit=False)
                conn.commit()
                stats["bounces"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} <{email}> — "
                    f"BOUNCE (SMTP {code}) : {err[:60]}[/red]"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "envoi_sent_at": sent_at,
                    "statut": "BOUNCE",
                    "detail": f"SMTP {code}: {err[:60]}",
                })
            else:
                # Erreur temporaire (4xx, reseau, timeout) : on n'insere pas de
                # relance, on laisse le prospect en ENVOYE pour un retry futur.
                stats["erreurs_smtp"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} <{email}> — "
                    f"ERREUR SMTP (retry possible) : {err[:60]}[/yellow]"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "envoi_sent_at": sent_at,
                    "statut": "ERREUR",
                    "detail": err[:60],
                })

            # Pause aleatoire entre deux envois (pas apres le dernier)
            if i < len(rows) and stats["relances"] + stats["bounces"] < len(rows):
                dispo = quota_disponible(conn)
                if dispo <= 0:
                    break
                pause = _pause_aleatoire(cfg.envoi.delay_min_sec, cfg.envoi.delay_max_sec)
                console.print(f"  [dim]Pause {pause}s avant la prochaine relance...[/dim]")
                time.sleep(pause)

        stats["quota_restant"] = quota_disponible(conn)
        _afficher_resume(stats, dry_run)
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI Typer (callback unique — pas de sous-commande)
# ---------------------------------------------------------------------------
@app.callback(invoke_without_command=True)
def main(
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de prospects ENVOYE a relancer."
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Simule l'envoi sans modifier la base ni toucher au SMTP (defaut : True).",
    ),
) -> None:
    """Relance J+7 les prospects ENVOYE sans reponse (dry-run par defaut)."""
    stats = run_followups(limit=limit, dry_run=dry_run)

    if stats["vus"] == 0:
        raise typer.Exit(code=0)

    if dry_run:
        console.print(
            f"\n[bold yellow]DRY-RUN termine[/bold yellow] — {stats['vus']} prospect(s) eligible(s), "
            f"{stats['relances']} seraient relances (aucune modification de la base)."
        )
    else:
        console.print(
            f"\n[bold green]Relances terminees[/bold green] — {stats['relances']} relance(s) envoyee(s), "
            f"{stats['bounces']} bounce(s), {stats['erreurs_smtp']} erreur(s) SMTP."
        )

    if stats["erreurs_smtp"] > 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entree pour ``python -m prospection.mail.followups``."""
    app()


if __name__ == "__main__":
    app()
