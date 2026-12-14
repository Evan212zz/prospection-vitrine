"""Suivi IMAP des retours et réponses (Module 7).

Analyse les messages récents d'une boîte IMAP pour détecter :
  - Les **bounces** (Mailer-Daemon, Delivery Status Notification) -> transition
    ``ENVOYE``/``RELANCE`` vers ``BOUNCE``.
  - Les **réponses** provenant de l'adresse ou du domaine d'un prospect contacté
    (``ENVOYE``/``RELANCE``) -> transition vers ``REPONDU``.
  - Les **opt-out** dans le texte d'une réponse (« pas de stagiaire », « ne pas
    me relancer », « ne plus me contacter », « désinscrire », « complet cette
    année ») -> ``db.marquer_opt_out()`` : drapeau ``opt_out = 1`` + transition
    vers ``REFUSE`` (jamais d'``UPDATE`` direct de la colonne ``statut``).

Contraintes :
  - ``--dry-run`` par défaut : **aucune connexion IMAP réelle** sans ``--no-dry-run``.
  - Aucun envoi SMTP (lecture seule IMAP).
  - Toutes les transitions passent par ``prospection.db.transition()``.
  - Respecte la machine à états (n'agit que sur ``ENVOYE``/``RELANCE``).

Configuration (variables d'environnement, avec repli sur SMTP_) :
  - ``IMAP_HOST`` (défaut : ``imap.gmail.com``)
  - ``IMAP_PORT`` (défaut : ``993``)
  - ``IMAP_USER`` (repli sur ``SMTP_USER``)
  - ``IMAP_PASS`` (repli sur ``SMTP_PASS``)

CLI Typer :
    python -m prospection.mail.imap_check --dry-run           (simulation, défaut)
    python -m prospection.mail.imap_check --no-dry-run         (connexion réelle)
    python -m prospection.mail.imap_check --limit 50 --since-days 7
"""
from __future__ import annotations

import email
import email.utils
import imaplib
import logging
import os
import re
import sqlite3
import sys
import unicodedata
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from prospection.config import get_config
from prospection.db import (
    STATUT_BOUNCE,
    STATUT_ENVOYE,
    STATUT_RELANCE,
    STATUT_REPONDU,
    connect,
    marquer_opt_out,
    transition,
)

# Console Windows : forcer UTF-8 pour les caractères accentués et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.mail.imap_check")
console = Console()

app = typer.Typer(add_completion=False, help="Suivi IMAP des retours et réponses.")

# ---------------------------------------------------------------------------
# Configuration IMAP (avec repli sur SMTP_USER/SMTP_PASS)
# ---------------------------------------------------------------------------
def _get_imap_config() -> dict[str, Any]:
    """Retourne la config IMAP depuis l'environnement avec repli sur SMTP.

    Ordre de priorité pour user/password :
      1. ``IMAP_USER`` / ``IMAP_PASS`` (variables dédiées IMAP).
      2. ``SMTP_USER`` / ``SMTP_PASS`` (repli, car souvent identiques).

    Returns
    -------
    dict
        ``{"host": str, "port": int, "user": str, "password": str}``.
    """
    cfg = get_config()
    host = os.environ.get("IMAP_HOST", "imap.gmail.com").strip()
    port = int(os.environ.get("IMAP_PORT", "993"))
    user = os.environ.get("IMAP_USER", "").strip() or cfg.env.smtp_user
    password = os.environ.get("IMAP_PASS", "").strip() or cfg.env.smtp_pass
    return {"host": host, "port": port, "user": user, "password": password}


# ---------------------------------------------------------------------------
# Détection de bounces
# ---------------------------------------------------------------------------
_BOUNCE_SENDERS = (
    "mailer-daemon",
    "postmaster",
    "mail delivery",
    "mail delivery system",
    "mail delivery subsystem",
    "bounce",
    "auto-reply",
    "no-reply",
    "noreply",
)

_BOUNCE_SUBJECTS = (
    "delivery status notification",
    "returned mail",
    "mail delivery failed",
    "delivery failure",
    "undeliverable",
    "boîte aux lettres saturée",
    "mailbox full",
    "quota exceeded",
)


def _is_bounce(from_header: str | None, subject: str | None) -> bool:
    """Détecte si un message est un bounce (Mailer-Daemon, DSN, etc.).

    Vérifie l'en-tête ``From`` et le ``Subject`` contre des motifs connus.
    """
    from_lower = (from_header or "").lower()
    subject_lower = (subject or "").lower()

    for sender in _BOUNCE_SENDERS:
        if sender in from_lower:
            return True
    for subj in _BOUNCE_SUBJECTS:
        if subj in subject_lower:
            return True
    return False


def _extract_emails(text: str | None) -> list[str]:
    """Extrait toutes les adresses email d'un texte."""
    if not text:
        return []
    return re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", text)


def _extract_bounce_recipient(body: str | None) -> str | None:
    """Extrait l'adresse du destinataire original depuis un DSN (Delivery Status Notification).

    Cherche d'abord les en-têtes DSN standard ``Final-Recipient`` et
    ``Original-Recipient``, puis tombe sur la première adresse email du corps
    qui ne ressemble pas à l'expéditeur du bounce.
    """
    if not body:
        return None

    # DSN standard : "Final-Recipient: rfc822;email@domain.com"
    for pattern in (
        r"Final-Recipient:\s*[a-zA-Z0-9]*;?\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
        r"Original-Recipient:\s*[a-zA-Z0-9]*;?\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
    ):
        m = re.search(pattern, body, re.IGNORECASE)
        if m:
            return m.group(1).strip().lower()

    # Fallback : extraire toutes les adresses du corps et prendre la première
    emails = _extract_emails(body)
    if emails:
        return emails[0].lower()
    return None


# ---------------------------------------------------------------------------
# Détection d'opt-out (refus définitif du destinataire)
# ---------------------------------------------------------------------------
# Formulations stockées DÉJÀ normalisées (minuscules, sans accents, ponctuation
# remplacée par une espace) : la comparaison se fait sur le texte normalisé par
# :func:`_normaliser_texte`. Un seul mot-cle matche -> opt-out.
_OPT_OUT_MOTIFS: tuple[str, ...] = (
    # Pas de stage / pas de stagiaire
    "pas de stagiaire",
    "pas de stagiaires",
    "pas de stage",
    "pas d accueil de stagiaire",
    "pas d un stagiaire",
    "je ne prends pas de stagiaire",
    "nous ne prenons pas de stagiaire",
    # Ne plus relancer
    "ne pas me relancer",
    "ne plus me relancer",
    "ne me relancez pas",
    "pas de relance",
    # Ne plus contacter
    "ne pas me contacter",
    "ne plus me contacter",
    "ne me contactez plus",
    "ne plus m ecrire",
    # Désinscription
    "desinscrire",
    "desinscription",
    "desinscrire de votre liste",
    "retirer de votre liste",
    # Capacité / session complète
    "complet cette annee",
    "plus de place cette annee",
    "pas de place cette annee",
    "effectif complet",
    "plus de poste disponible",
)


def _normaliser_texte(texte: str | None) -> str:
    """Normalise un texte pour la recherche de mots-cles : minuscules, sans
    accents, ponctuation et apostrophes remplacées par des espaces.

    ``« Merci de ne plus me contacter. »`` -> ``merci de ne plus me contacter``.
    """
    if not texte:
        return ""
    decompose = unicodedata.normalize("NFD", str(texte))
    sans_accents = "".join(c for c in decompose if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", sans_accents.casefold()).strip()


def _detecter_opt_out(sujet: str | None, corps: str | None) -> str | None:
    """Retourne le mot-cle d'opt-out trouvé dans le sujet ou le corps, sinon ``None``.

    La comparaison ignore la casse, les accents et la ponctuation. Le premier
    mot-cle rencontré est retourné tel quel (déjà normalisé) pour servir de
    ``motif`` à ``db.marquer_opt_out()``.
    """
    texte = f"{_normaliser_texte(sujet)} {_normaliser_texte(corps)}"
    if not texte.strip():
        return None
    for motif in _OPT_OUT_MOTIFS:
        if motif in texte:
            return motif
    return None


# ---------------------------------------------------------------------------
# Matching des prospects
# ---------------------------------------------------------------------------
def _load_prospect_emails(conn) -> tuple[dict[str, int], dict[str, list[int]]]:
    """Charge les adresses email et domaines des prospects ENVOYE/RELANCE.

    Returns
    -------
    tuple
        ``(email_map, domain_map)`` où :
        - ``email_map`` : ``{email_contact: prospect_id}`` (clé en minuscules).
        - ``domain_map`` : ``{domain: [prospect_id, ...]}`` (domaine en minuscules).
    """
    rows = conn.execute(
        "SELECT id, email_contact FROM prospects "
        "WHERE statut IN (?, ?) AND email_contact IS NOT NULL AND email_contact != ''",
        (STATUT_ENVOYE, STATUT_RELANCE),
    ).fetchall()
    email_map: dict[str, int] = {}
    domain_map: dict[str, list[int]] = {}
    for r in rows:
        addr = (r["email_contact"] or "").strip().lower()
        if not addr or "@" not in addr:
            continue
        email_map[addr] = r["id"]
        domain = addr.rsplit("@", 1)[-1]
        domain_map.setdefault(domain, []).append(r["id"])
    return email_map, domain_map


def _match_prospect_by_email(addr: str | None, email_map: dict[str, int]) -> int | None:
    """Matche une adresse email à un prospect_id (insensible à la casse)."""
    if not addr:
        return None
    addr_lower = addr.strip().lower()
    return email_map.get(addr_lower)


def _match_prospect_by_domain(from_addr: str | None, domain_map: dict[str, list[int]]) -> list[int]:
    """Retourne les prospect_ids dont le domaine correspond à l'expéditeur ``from_addr``."""
    if not from_addr:
        return []
    parsed = email.utils.parseaddr(from_addr)
    addr = parsed[1] if parsed[1] else from_addr
    if "@" not in addr:
        return []
    domain = addr.rsplit("@", 1)[-1].strip().lower()
    return list(domain_map.get(domain, []))


# ---------------------------------------------------------------------------
# Comptes protégés (règle AGENTS.md) : jamais touchés par l'automatisation
# ---------------------------------------------------------------------------
# La machine à états de db.py n'interdit PAS ENVOYE/RELANCE -> REFUSE : la
# protection des comptes KORALIX et NIMBUS.FR doit donc être explicite ici.
_PROTEGES_IMAP: tuple[str, ...] = ("koralix", "nimbus.fr")


def _est_protegee(nom: str | None) -> bool:
    """Vrai si le nom d'entreprise correspond à un compte protégé (casse/espaces ignorés)."""
    normalise = (nom or "").casefold().replace(" ", "")
    return any(protection.replace(" ", "") in normalise for protection in _PROTEGES_IMAP)


def _charger_prospect_ids_proteges(conn) -> set[int]:
    """Prospects ENVOYE/RELANCE rattachés à une entreprise protégée (KORALIX, NIMBUS.FR)."""
    rows = conn.execute(
        "SELECT p.id, e.nom FROM prospects p "
        "JOIN entreprises e ON e.id = p.entreprise_id "
        "WHERE p.statut IN (?, ?)",
        (STATUT_ENVOYE, STATUT_RELANCE),
    ).fetchall()
    return {int(r["id"]) for r in rows if _est_protegee(r["nom"])}


# ---------------------------------------------------------------------------
# Parsing des messages IMAP
# ---------------------------------------------------------------------------
def _get_text_body(msg: email.message.Message) -> str:
    """Extrait le corps texte (text/plain) d'un message email.

    Parcourt les parties multipart et retourne la première partie text/plain
    décodée. Retourne une chaîne vide si aucune partie text/plain n'est trouvée.
    """
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
    else:
        ct = msg.get_content_type()
        if ct == "text/plain":
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
    return ""


def _parse_message(raw_bytes: bytes) -> dict[str, str]:
    """Parse un message email brut (bytes) en dict {from, subject, body, to, date}."""
    msg = email.message_from_bytes(raw_bytes)
    return {
        "from": msg.get("From", "") or "",
        "to": msg.get("To", "") or "",
        "subject": msg.get("Subject", "") or "",
        "body": _get_text_body(msg),
        "date": msg.get("Date", "") or "",
        "message_id": msg.get("Message-ID", "") or "",
    }


def _fetch_recent_messages(
    mail: imaplib.IMAP4_SSL,
    limit: int = 50,
    since_days: int = 7,
) -> list[dict[str, str]]:
    """Récupère les messages récents d'une boîte IMAP connectée.

    Parameters
    ----------
    mail : imaplib.IMAP4_SSL
        Connexion IMAP déjà authentifiée.
    limit : int
        Nombre maximum de messages à récupérer.
    since_days : int
        Nombre de jours à considérer (critère de recherche SINCE).

    Returns
    -------
    list[dict]
        Liste de dicts {from, to, subject, body, date, message_id}.
    """
    status, _ = mail.select("INBOX")
    if status != "OK":
        return []

    # Critère SINCE : messages des N derniers jours
    from datetime import date, timedelta

    since_date = date.today() - timedelta(days=since_days)
    since_str = since_date.strftime("%d-%b-%Y")  # Format IMAP : 01-Jan-2026

    status, data = mail.search(None, f'SINCE {since_str}')
    if status != "OK" or not data or not data[0]:
        return []

    ids = data[0].split()
    if not ids:
        return []

    # Prendre les N derniers (les plus récents sont à la fin)
    ids = ids[-limit:]

    messages: list[dict[str, str]] = []
    for uid in ids:
        status, msg_data = mail.fetch(uid, "(RFC822)")
        if status != "OK" or not msg_data or not msg_data[0]:
            continue
        raw = msg_data[0][1]
        if isinstance(raw, bytes):
            messages.append(_parse_message(raw))
    return messages


# ---------------------------------------------------------------------------
# Traitement d'un message
# ---------------------------------------------------------------------------
def _process_message(
    msg: dict[str, str],
    email_map: dict[str, int],
    domain_map: dict[str, list[int]],
) -> dict[str, Any]:
    """Analyse un message et détermine l'action à effectuer.

    Returns
    -------
    dict
        ``{"type": "bounce"|"reponse"|"ignore", "prospect_id": int|None,
        "email": str|None, "detail": str, "opt_out_motif": str|None}``.
        ``opt_out_motif`` n'est renseigné que pour une réponse de prospect
        contenant une formulation de refus définitif.
    """
    from_header = msg.get("from", "")
    subject = msg.get("subject", "")
    body = msg.get("body", "")

    # 1. Détection de bounce
    if _is_bounce(from_header, subject):
        recipient = _extract_bounce_recipient(body) or _extract_bounce_recipient(subject)
        # Chercher aussi dans l'en-tête To
        if not recipient:
            recipient = _extract_emails(msg.get("to", ""))
            recipient = recipient[0] if recipient else None
        pid = _match_prospect_by_email(recipient, email_map)
        if pid is not None:
            return {
                "type": "bounce",
                "prospect_id": pid,
                "email": recipient,
                "detail": f"Bounce détecté — destinataire {recipient} (prospect #{pid})",
                "opt_out_motif": None,
            }
        return {
            "type": "bounce",
            "prospect_id": None,
            "email": recipient,
            "detail": f"Bounce détecté mais aucun prospect correspondant ({recipient or 'destinataire inconnu'})",
            "opt_out_motif": None,
        }

    # 2. Détection de réponse (From correspond à un prospect)
    parsed = email.utils.parseaddr(from_header)
    from_addr = parsed[1] if parsed[1] else from_header
    if from_addr and "@" in from_addr:
        # Match exact par email
        pid = _match_prospect_by_email(from_addr, email_map)
        if pid is not None:
            return {
                "type": "reponse",
                "prospect_id": pid,
                "email": from_addr,
                "detail": f"Réponse du prospect #{pid} ({from_addr})",
                "opt_out_motif": _detecter_opt_out(subject, body),
            }
        # Match par domaine
        pids = _match_prospect_by_domain(from_header, domain_map)
        if pids:
            return {
                "type": "reponse",
                "prospect_id": pids[0],
                "email": from_addr,
                "detail": f"Réponse du domaine d'un prospect #{pids[0]} ({from_addr})",
                "opt_out_motif": _detecter_opt_out(subject, body),
            }

    return {
        "type": "ignore",
        "prospect_id": None,
        "email": from_addr,
        "detail": "Message ignoré (ni bounce ni réponse d'un prospect)",
        "opt_out_motif": None,
    }


def _apply_transition(
    conn,
    prospect_id: int,
    nouveau_statut: str,
    note: str,
    dry_run: bool,
) -> bool:
    """Applique une transition via ``db.transition()`` (ou simule en dry-run).

    Returns
    -------
    bool
        ``True`` si la transition a réussi (ou serait applicable en dry-run).
    """
    if dry_run:
        return True
    try:
        transition(conn, prospect_id, nouveau_statut, note=note, commit=True)
        return True
    except ValueError as exc:
        logger.warning("Transition %s impossible pour #%s : %s", nouveau_statut, prospect_id, exc)
        return False


def _appliquer_opt_out(conn, prospect_id: int, motif: str, proteges: set[int]) -> str:
    """Applique un opt-out via ``db.marquer_opt_out()`` (opt_out=1 + transition REFUSE).

    Aucun ``UPDATE`` direct de la colonne ``statut`` : la transition est faite
    par ``db.py``. Un retour ``None`` signifie « deja REFUSE » ou « arete
    interdite » : on n'insiste pas.

    Parameters
    ----------
    prospect_id : int
        Prospect concerné par la réponse.
    motif : str
        Mot-cle d'opt-out détecté (déjà normalisé), utilisé comme ``note``.
    proteges : set[int]
        Prospects rattachés à un compte protégé (KORALIX, NIMBUS.FR) : jamais touchés.

    Returns
    -------
    str
        ``"opt_out"`` (drapeau posé et transition acceptée), ``"deja_refuse"``
        (drapeau posé, statut déjà REFUSE ou arête interdite), ``"protege"``
        (compte protégé, aucune écriture) ou ``"erreur"``.
    """
    if prospect_id in proteges:
        logger.warning(
            "Opt-out ignoré pour le prospect #%s : compte protégé (KORALIX / NIMBUS.FR)",
            prospect_id,
        )
        return "protege"
    try:
        resultat = marquer_opt_out(
            prospect_id, conn, motif=f"Opt-out IMAP : « {motif} »", commit=True
        )
    except (ValueError, sqlite3.OperationalError) as exc:
        logger.warning("Opt-out impossible pour #%s : %s", prospect_id, exc)
        return "erreur"
    return "opt_out" if resultat is not None else "deja_refuse"


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_imap_check(
    dry_run: bool = True,
    limit: int = 50,
    since_days: int = 7,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Analyse les messages IMAP récents pour détecter bounces et réponses.

    Parameters
    ----------
    dry_run : bool
        Si ``True`` (défaut), **aucune connexion IMAP n'est établie** et aucune
        transition n'est appliquée. Affiche seulement les prospects surveillés.
    limit : int
        Nombre maximum de messages à analyser.
    since_days : int
        Nombre de jours à considérer pour les messages récents (critère SINCE IMAP).
    db_path : Path | str | None
        Chemin de la base SQLite. Si ``None``, utilise ``config.db_path``.

    Returns
    -------
    dict
        Statistiques : ``total``, ``bounces``, ``reponses``, ``opt_out``,
        ``opt_out_deja_refuse``, ``proteges``, ``ignores``, ``erreurs``,
        ``prospects_surveilles``, ``detail``, ``dry_run``.
    """
    cfg = get_config()
    conn = connect(db_path if db_path else cfg.db_path)

    stats: dict[str, Any] = {
        "total": 0,
        "bounces": 0,
        "reponses": 0,
        "opt_out": 0,
        "opt_out_deja_refuse": 0,
        "proteges": 0,
        "ignores": 0,
        "erreurs": 0,
        "prospects_surveilles": 0,
        "detail": [],
        "dry_run": dry_run,
    }

    try:
        # Charger les prospects ENVOYE/RELANCE à surveiller
        email_map, domain_map = _load_prospect_emails(conn)
        stats["prospects_surveilles"] = len(email_map)
        # Garde explicite AGENTS.md : la machine à états n'interdit pas
        # ENVOYE/RELANCE -> REFUSE, les comptes protégés sont donc filtrés ici.
        proteges = _charger_prospect_ids_proteges(conn)

        imap_cfg = _get_imap_config()

        mode_str = (
            "[bold yellow]DRY-RUN[/bold yellow] (aucune connexion IMAP réelle)"
            if dry_run
            else f"[bold red]CONNEXION RÉELLE[/bold red] via {imap_cfg['host']}:{imap_cfg['port']}"
        )
        console.print(
            f"\n[bold cyan]Suivi IMAP[/bold cyan] — {mode_str}\n"
            f"  Boîte : {imap_cfg['user'] or '(non configuré)'}\n"
            f"  Prospects surveillés (ENVOYE/RELANCE) : {len(email_map)} emails, "
            f"{len(domain_map)} domaines\n"
            f"  Comptes protégés ignorés (KORALIX / NIMBUS.FR) : {len(proteges)}\n"
            f"  Limite : {limit} messages / {since_days} jours\n"
        )

        # Afficher les prospects surveillés
        rows = conn.execute(
            "SELECT p.id, p.statut, p.email_contact, e.nom "
            "FROM prospects p JOIN entreprises e ON e.id = p.entreprise_id "
            "WHERE p.statut IN (?, ?) AND p.email_contact IS NOT NULL AND p.email_contact != '' "
            "ORDER BY p.id ASC",
            (STATUT_ENVOYE, STATUT_RELANCE),
        ).fetchall()
        if rows:
            table = Table(title="Prospects surveillés (ENVOYE / RELANCE)", show_lines=False)
            table.add_column("ID", justify="right", style="cyan")
            table.add_column("Entreprise", style="white")
            table.add_column("Email", style="blue")
            table.add_column("Statut", style="yellow")
            for r in rows:
                table.add_row(
                    str(r["id"]),
                    (r["nom"] or "")[:35],
                    r["email_contact"] or "",
                    r["statut"],
                )
            console.print(table)

        # --- Mode DRY-RUN : pas de connexion IMAP ---
        if dry_run:
            console.print(
                f"\n[yellow]DRY-RUN[/yellow] — {len(email_map)} prospect(s) ENVOYE/RELANCE seraient "
                f"surveillés. Aucune connexion IMAP établie.\n"
                f"  Pour analyser réellement : [bold]--no-dry-run[/bold]\n"
                f"  Config IMAP : {imap_cfg['host']}:{imap_cfg['port']} (user={imap_cfg['user'] or '(non configuré)'})"
            )
            if not imap_cfg["user"] or not imap_cfg["password"]:
                console.print(
                    "[red]IMAP_USER/IMAP_PASS non configurés. "
                    "Définissez IMAP_USER/IMAP_PASS (ou SMTP_USER/SMTP_PASS) dans .env.[/red]"
                )
            console.print(
                f"[dim]Détection opt-out active : {len(_OPT_OUT_MOTIFS)} formulations "
                "recherchées (refus définitif → opt_out = 1 + REFUSE).</dim>"
            )
            return stats

        # --- Mode RÉEL : connexion IMAP ---
        if not imap_cfg["user"] or not imap_cfg["password"]:
            console.print(
                "[red bold]IMAP_USER/IMAP_PASS non configurés. "
                "Définissez IMAP_USER/IMAP_PASS (ou SMTP_USER/SMTP_PASS) dans .env. Abandon.[/red bold]"
            )
            stats["erreurs"] = 1
            return stats

        try:
            console.print(f"  Connexion IMAP SSL {imap_cfg['host']}:{imap_cfg['port']}...")
            mail = imaplib.IMAP4_SSL(imap_cfg["host"], imap_cfg["port"], timeout=30)
            try:
                mail.login(imap_cfg["user"], imap_cfg["password"])
                console.print("  [green]Connexion IMAP OK ✓[/green]")

                messages = _fetch_recent_messages(mail, limit=limit, since_days=since_days)
                console.print(f"  {len(messages)} message(s) récent(s) à analyser.\n")

                for i, msg in enumerate(messages, 1):
                    stats["total"] += 1
                    result = _process_message(msg, email_map, domain_map)
                    rtype = result["type"]
                    pid = result["prospect_id"]
                    detail = result["detail"]

                    if rtype == "bounce" and pid is not None:
                        ok = _apply_transition(
                            conn, pid, STATUT_BOUNCE,
                            note=f"Bounce IMAP: {detail[:200]}", dry_run=False,
                        )
                        if ok:
                            stats["bounces"] += 1
                            console.print(
                                f"  [{i}/{len(messages)}] [red]BOUNCE[/red] #{pid} "
                                f"<{result['email']}> — {detail[:60]}"
                            )
                        else:
                            stats["erreurs"] += 1
                    elif rtype == "reponse" and pid is not None:
                        motif = result.get("opt_out_motif")
                        if motif:
                            sort = _appliquer_opt_out(conn, pid, motif, proteges)
                            if sort == "opt_out":
                                stats["opt_out"] += 1
                                result["type"] = "opt_out"
                                console.print(
                                    f"  [{i}/{len(messages)}] [red]OPT-OUT[/red] #{pid} "
                                    f"<{result['email']}> — « {motif} » → REFUSE"
                                )
                            elif sort == "deja_refuse":
                                stats["opt_out_deja_refuse"] += 1
                                console.print(
                                    f"  [{i}/{len(messages)}] [dim]OPT-OUT (déjà refusé)[/dim] "
                                    f"#{pid} — « {motif} », statut conservé"
                                )
                            elif sort == "protege":
                                stats["proteges"] += 1
                                console.print(
                                    f"  [{i}/{len(messages)}] [yellow]COMPTE PROTÉGÉ[/yellow] "
                                    f"#{pid} — opt-out ignoré (KORALIX / NIMBUS.FR)"
                                )
                            else:
                                stats["erreurs"] += 1
                        else:
                            ok = _apply_transition(
                                conn, pid, STATUT_REPONDU,
                                note=f"Réponse reçue via IMAP: {detail[:200]}", dry_run=False,
                            )
                            if ok:
                                stats["reponses"] += 1
                                console.print(
                                    f"  [{i}/{len(messages)}] [green]RÉPONSE[/green] #{pid} "
                                    f"<{result['email']}> — {detail[:60]}"
                                )
                            else:
                                stats["erreurs"] += 1
                    else:
                        stats["ignores"] += 1

                    stats["detail"].append(result)

            finally:
                try:
                    mail.logout()
                except Exception:
                    pass

        except imaplib.IMAP4.error as exc:
            console.print(f"[red bold]Erreur IMAP : {exc}[/red bold]")
            stats["erreurs"] += 1
        except (OSError, TimeoutError) as exc:
            console.print(f"[red bold]Erreur réseau IMAP : {exc}[/red bold]")
            stats["erreurs"] += 1

        _afficher_resume(stats)
        return stats

    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Affichage
# ---------------------------------------------------------------------------
def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche un tableau récapitulatif rich en fin d'analyse IMAP."""
    mode = "[yellow]DRY-RUN[/yellow]" if stats["dry_run"] else "[green]RÉEL[/green]"
    table = Table(title=f"Suivi IMAP — Résumé ({mode})", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", justify="right", style="green")
    table.add_row("Messages analysés", str(stats["total"]))
    table.add_row("Bounces détectés", str(stats["bounces"]))
    table.add_row("Réponses détectées", str(stats["reponses"]))
    table.add_row("Opt-out (→ REFUSE)", str(stats.get("opt_out", 0)))
    table.add_row("Opt-out (déjà refusés)", str(stats.get("opt_out_deja_refuse", 0)))
    table.add_row("Comptes protégés ignorés", str(stats.get("proteges", 0)))
    table.add_row("Messages ignorés", str(stats["ignores"]))
    table.add_row("Erreurs", str(stats["erreurs"]))
    table.add_row("Prospects surveillés", str(stats["prospects_surveilles"]))
    console.print()
    console.print(table)

    if stats["detail"]:
        t2 = Table(title="Détail par message", show_lines=False)
        t2.add_column("Type", style="yellow")
        t2.add_column("Prospect", justify="right", style="cyan")
        t2.add_column("Email", style="blue")
        t2.add_column("Détail", style="white")
        for d in stats["detail"]:
            couleur = {
                "bounce": "red",
                "reponse": "green",
                "opt_out": "red",
                "ignore": "dim",
            }.get(d["type"], "white")
            t2.add_row(
                f"[{couleur}]{d['type']}[/{couleur}]",
                f"#{d['prospect_id']}" if d["prospect_id"] else "—",
                d["email"] or "—",
                (d["detail"] or "")[:60],
            )
        console.print(t2)
    console.print()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
@app.command()
def main(
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Mode simulation (défaut : True). Aucune connexion IMAP sans --no-dry-run.",
    ),
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de messages à analyser."
    ),
    since_days: int = typer.Option(
        7, "--since-days", help="Nombre de jours à considérer (critère SINCE IMAP)."
    ),
    db_path: str = typer.Option(
        "", "--db", help="Chemin de base alternatif (défaut: prospection.db)."
    ),
) -> None:
    """Analyse les messages IMAP récents pour détecter bounces, réponses et opt-out.

    En mode --dry-run (défaut), aucune connexion IMAP n'est établie et aucune
    transition n'est appliquée. Utilisez --no-dry-run pour une analyse réelle.

    Une réponse contenant une formulation de refus définitif (« pas de stagiaire »,
    « ne pas me relancer », « ne plus me contacter », « désinscrire », « complet
    cette année ») déclenche ``db.marquer_opt_out()`` : drapeau ``opt_out = 1``
    et transition vers ``REFUSE``. Les comptes protégés (KORALIX, NIMBUS.FR) sont ignorés.

    Configuration (variables d'environnement, avec repli sur SMTP_) :
      IMAP_HOST (défaut : imap.gmail.com)
      IMAP_PORT (défaut : 993)
      IMAP_USER (repli : SMTP_USER)
      IMAP_PASS (repli : SMTP_PASS)
    """
    stats = run_imap_check(
        dry_run=dry_run, limit=limit, since_days=since_days,
        db_path=db_path if db_path else None,
    )

    if stats["dry_run"]:
        console.print(
            f"\n[bold yellow]DRY-RUN terminé[/bold yellow] — "
            f"{stats['prospects_surveilles']} prospect(s) surveillé(s), "
            f"aucune connexion IMAP établie."
        )
    else:
        console.print(
            f"\n[bold green]Analyse terminée[/bold green] — "
            f"{stats['total']} message(s) analysé(s), "
            f"{stats['bounces']} bounce(s), "
            f"{stats['reponses']} réponse(s), "
            f"{stats.get('opt_out', 0)} opt-out, "
            f"{stats['ignores']} ignoré(s), "
            f"{stats['erreurs']} erreur(s)."
        )

    if stats["erreurs"] > 0:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
