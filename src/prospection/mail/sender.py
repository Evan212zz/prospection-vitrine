"""Envoi SMTP sécurisé des prospects validés (Module 5).

CLI Typer :
    python -m prospection.mail.sender --dry-run           (simulation, défaut)
    python -m prospection.mail.sender --limit 10
    python -m prospection.mail.sender --no-dry-run         (envoi réel)
    python -m prospection.mail.sender --relances           (relances filées, dry-run)
    python -m prospection.mail.sender --ignore-schedule    (sortie du créneau horaire)

Comportement :
  1. Lit les prospects ``A_ENVOYER`` (jointure ``entreprises`` + dernière
     ``qualifications.json_raw`` pour l'objet et le corps du mail).
  2. Vérifie le quota du jour dans ``quota_journalier`` (plafond
     ``config.toml [envoi] quota_journalier``, ex. 35/jour) et stoppe proprement
     si atteint.
  2b. Vérifie la **fenêtre d'envoi** : ``[envoi] send_days`` (ISO, lundi=1) entre
      ``send_hour_start`` et ``send_hour_end``. Hors créneau = refus avec message
      clair en envoi réel (aucune écriture), simple avertissement en dry-run ;
      le flag ``--ignore-schedule`` lève cette contrainte.
  2c. Les comptes protégés ``KORALIX`` et ``NIMBUS.FR`` ne sont **jamais** envoyés.
  3. Vérifie les MX via :func:`prospection.mail.mx_check.verifier_mx` (sinon
     transition ``A_ENVOYER -> ERREUR_MX``).
  4. ``--dry-run`` : simule l'envoi, affiche le récapitulatif rich, **ne modifie
     pas la base** et **ne touche pas au serveur SMTP**.
  5. Mode réel (``--no-dry-run``) :
     - Envoie via ``smtplib`` (STARTTLS/SSL selon ``[envoi] use_starttls``).
     - Enregistre dans ``envois`` (``sujet``, ``body_hash``, ``smtp_message_id``,
       ``statut``, ``sent_at``).
     - Incrémente ``quota_journalier``.
     - Passe le prospect en ``ENVOYE`` (ou ``BOUNCE`` sur erreur SMTP 5xx).
  6. Relances filées (:func:`envoyer_relance`, flag CLI ``--relances``) : fenêtre
     J+``relance_min_days`` .. J+``relance_max_days`` (7 à 10 jours par défaut),
     plafond ``relance.max_relances``, objet ``Re: <objet initial>``, en-têtes
     ``In-Reply-To``/``References`` issus de ``prospects.message_id``, corps 3
     lignes maximum. Jamais si ``opt_out = 1``, si le prospect a répondu
     (``REPONDU``) ou s'il est terminal (``REFUSE``/``BOUNCE``/``ERREUR_MX``) ;
     tout passage de statut passe par ``db.transition()``.
     - Applique une pause aléatoire ``delay_min_sec``..``delay_max_sec`` entre deux
        envois (0 s en dry-run et dans les tests) et mémorise l'en-tête
        ``Message-ID`` dans ``prospects.message_id``
        (:func:`prospection.db.enregistrer_message_id`).

Sécurité :
  - ``--dry-run`` par défaut (aucun envoi réel sans ``--no-dry-run`` explicite).
  - Vérification MX systématique avant l'envoi (anti-bounce).
  - CV PDF **obligatoire** en envoi réel (envois initiaux comme relances) :
    ``CV_PDF_PATH`` (``.env``) ou ``data/cv.pdf`` par défaut, extension ``.pdf``
    exigée, taille plafonnée à ``[envoi] cv_max_size_mb`` (2 Mo par défaut). La
    pièce jointe est toujours nommée ``CV_Alex_Martin.pdf``. Un CV absent,
    non PDF ou trop lourd bloque l'envoi (le prospect reste ``A_ENVOYER``,
    aucune transition).
  - Objet : celui de la qualification (gabarit 45-65 caractères revérifié ici),
    repli sur ``SUJET_STANDARD`` s'il est absent ou hors bornes.
  - Pied de mail systématique (envoi et relance) : « Si vous n'accueillez pas de
    stagiaire cette année, un simple retour me permettra de ne plus vous
    relancer. »
  - Fenêtre d'envoi : ``[envoi] send_days`` (ISO, lundi=1) entre
    ``send_hour_start`` et ``send_hour_end`` ; hors créneau = refus clair en envoi
    réel (avertissement en dry-run), sauf flag ``--ignore-schedule``.
  - Comptes protégés ``KORALIX`` et ``NIMBUS.FR`` : jamais envoyés, jamais relancés.
  - Email du prospect vs domaine du site de l'entreprise (T1, envoi réel
    uniquement) : adresse hébergée sur un autre domaine = envoi refusé (motif
    ``domaine different``, compteur ``domaines_differents``), simple
    avertissement en simulation. La comparaison s'appuie sur
    :func:`prospection.db.normaliser_domaine` et accepte le lien de
    sous-domaine (``mail.koralix.fr`` vs ``koralix.fr``).
  - Quota journalier respecté (jamais dépassé).
  - Pause aléatoire entre envois (anti-spam).
  - Credentials SMTP lus depuis ``.env`` (``SMTP_HOST``, ``SMTP_PORT``,
    ``SMTP_USER``, ``SMTP_PASS``, ``EMAIL_FROM``, ``EMAIL_SIGNATURE``).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import random
import smtplib
import sys
import time
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from prospection.config import get_config
from prospection.db import (
    STATUT_A_ENVOYER,
    STATUT_BOUNCE,
    STATUT_ENVOYE,
    STATUT_ERREUR_MX,
    STATUT_REFUSE,
    STATUT_RELANCE,
    STATUT_REPONDU,
    connect,
    enregistrer_message_id,
    incrementer_nb_relances,
    incrementer_quota,
    normaliser_domaine,
    quota_disponible,
    quota_aujourdhui,
    transition,
)
from prospection.llm.prompts import OBJET_LONGUEUR_MAX, OBJET_LONGUEUR_MIN
from prospection.mail.mx_check import verifier_mx

# Console Windows : forcer UTF-8 pour les caractères accentués et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.mail.sender")
console = Console()

# Fenêtre de pause aléatoire entre deux envois : valeurs de repli si la config
# est absente ou incohérente. En mode réel la plage utilisée est
# config.envoi.delay_min_sec .. delay_max_sec ; 0 s en dry-run et dans les tests.
PAUSE_MIN_SEC: int = 45
PAUSE_MAX_SEC: int = 90

# Objet de repli : gabarit imposé (« Candidature stage <domaine> (6 sem. -
# mai/juin 2027) - Alex Martin »), 60 caractères, dans la fenêtre 45-65.
# Utilisé quand l'objet issu de la qualification est absent ou hors bornes.
SUJET_STANDARD: str = "Candidature stage dev (6 sem. - mai/juin 2027) - Alex Martin"

# Taille maximale du CV en octets quand la config est muette (2 Mio). La limite
# réelle vient de ``config.envoi.cv_max_size_mb`` (en mégaoctets).
TAILLE_MAX_CV_OCTETS: int = 2_097_152
OCTETS_PAR_MO: int = 1_048_576

# Nom public de la pièce jointe, identique pour tous les envois.
NOM_CV_PDF: str = "CV_Alex_Martin.pdf"

# Pied de mail systématique (envoi initial comme relance) : il ouvre la porte à
# un refus explicite et évite de relancer une boîte qui n'accueille pas de stagiaire.
PIED_DE_MAIL: str = (
    "Si vous n'accueillez pas de stagiaire cette année, un simple retour "
    "me permettra de ne plus vous relancer."
)

# Comptes protégés (règle AGENTS.md) : jamais envoyés, jamais relancés. La
# machine à états n'interdit pas A_ENVOYER -> ENVOYE : la garde doit être ici.
_COMPTES_PROTEGES: tuple[str, ...] = ("koralix", "nimbus.fr")

# Statuts où aucune relance n'est jamais émise : réponse reçue, refus explicite,
# ou statuts terminaux de non-livrabilité (cf. db.TRANSITIONS, arêtes sortantes
# vides).
_STATUTS_SANS_RELANCE: frozenset[str] = frozenset(
    {STATUT_REPONDU, STATUT_REFUSE, STATUT_BOUNCE, STATUT_ERREUR_MX}
)
# Statuts depuis lesquels une relance est légalement autorisée par la machine à
# états : ENVOYE -> RELANCE est la seule arête de relance. RELANCE -> RELANCE
# n'existe pas dans db.TRANSITIONS : la 2e relance ne re-transitionne donc pas
# (le statut reste RELANCE), seule nb_relances avance.
_STATUTS_RELANCABLES: frozenset[str] = frozenset({STATUT_ENVOYE, STATUT_RELANCE})

# --- Fenêtre d'envoi (config.toml [envoi]) : valeurs de repli si config muette ---
# send_days = jours ISO (lundi=1 .. dimanche=7) ; le créneau horaire couvre les
# heures send_hour_start .. send_hour_end - 1 (send_hour_end est exclusive,
# cohérent avec la validation config.py qui exige start < end).
JOURS_ENVOI_DEFAUT: tuple[int, ...] = (2, 3, 4)
HEURE_ENVOI_DEBUT: int = 8
HEURE_ENVOI_FIN: int = 10

NOMS_JOURS_ISO: dict[int, str] = {
    1: "lundi",
    2: "mardi",
    3: "mercredi",
    4: "jeudi",
    5: "vendredi",
    6: "samedi",
    7: "dimanche",
}

# --- Relances (config.toml [relance]) : replis si config muette ---
RELANCE_MAX_DEFAUT: int = 2
RELANCE_MIN_JOURS_DEFAUT: int = 7
RELANCE_MAX_JOURS_DEFAUT: int = 10
RELANCE_PREFIXE: str = "Re: "
RELANCE_LIGNES_MAX: int = 3

app = typer.Typer(add_completion=False, help="Envoi SMTP sécurisé des prospects A_ENVOYER.")


# ---------------------------------------------------------------------------
# Lecture des prospects A_ENVOYER
# ---------------------------------------------------------------------------
def _lire_prospects_a_envoyer(conn, limit: int) -> list[dict[str, Any]]:
    """Récupère les prospects ``A_ENVOYER`` avec entreprise + dernière qualification.

    Joint ``entreprises`` (nom, ville, site_url) et la dernière ligne de
    ``qualifications`` (via sous-requête ``MAX(id)``) pour récupérer
    ``json_raw`` (objet, corps_mail, besoin_detecte, score_pertinence).
    """
    rows = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.score, p.note,
               COALESCE(p.opt_out, 0) AS opt_out,
               e.id AS entreprise_id, e.nom, e.ville, e.site_url,
               q.id AS qualif_id, q.json_raw, q.score AS qualif_score, q.model
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
        WHERE p.statut = ?
        ORDER BY p.priorite DESC, p.id ASC
        LIMIT ?
        """,
        (STATUT_A_ENVOYER, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _extraire_mail(json_raw: str | None) -> dict[str, Any]:
    """Extrait l'objet et le corps du mail depuis ``qualifications.json_raw``.

    Retourne un dict avec ``objet``, ``corps_mail``, ``besoin_detecte``,
    ``score_pertinence`` (ou des valeurs par défaut si json_raw est invalide).
    """
    if not json_raw:
        return {"objet": "(aucun)", "corps_mail": "", "besoin_detecte": "", "score_pertinence": None}
    try:
        import json

        data = json.loads(json_raw)
        if not isinstance(data, dict):
            return {"objet": "(invalide)", "corps_mail": "", "besoin_detecte": "", "score_pertinence": None}
        return {
            "objet": str(data.get("objet", "(aucun)")),
            "corps_mail": str(data.get("corps_mail", "")),
            "besoin_detecte": str(data.get("besoin_detecte", "")),
            "score_pertinence": data.get("score_pertinence"),
        }
    except (ValueError, TypeError):
        return {"objet": "(invalide)", "corps_mail": "", "besoin_detecte": "", "score_pertinence": None}


# ---------------------------------------------------------------------------
# Utilitaires SMTP
# ---------------------------------------------------------------------------
def _hash_body(corps: str) -> str:
    """Retourne le SHA-256 du corps final (pour détecter les doublons d'envoi)."""
    return hashlib.sha256(corps.encode("utf-8")).hexdigest()


def _resoudre_protocole_smtp(port: int, use_starttls: bool) -> bool:
    """Résout le protocole SMTP (STARTTLS vs SSL implicite) selon le port.

    Règles de cohérence :
      - Port 465  → SSL implicite (``use_starttls=False``).
      - Port 587  → STARTTLS (``use_starttls=True``).
      - Autre port → respecte la configuration ``use_starttls`` telle quelle.

    Parameters
    ----------
    port : int
        Port SMTP (587, 465, ou autre).
    use_starttls : bool
        Valeur configurée dans ``config.toml`` (``[envoi] use_starttls``).

    Returns
    -------
    bool
        ``True`` pour STARTTLS, ``False`` pour SSL implicite.
    """
    if port == 465:
        return False  # SSL implicite — STARTTLS n'a pas de sens sur 465
    if port == 587:
        return True   # STARTTLS — 587 est le port de submission avec STARTTLS
    return use_starttls


def _authentifier_smtp(server: smtplib.SMTP, user: str, password: str) -> None:
    """Authentifie une session SMTP via AUTH PLAIN (ou LOGIN en fallback).

    Utilise ``server.auth("PLAIN", ...)`` au lieu de ``server.login()`` pour
    capturer directement l'erreur 535 (credentials invalides). En effet,
    ``server.login()`` avale ``SMTPAuthenticationError`` et tente la méthode
    suivante, mais Gmail ferme la connexion après 535, provoquant
    ``SMTPServerDisconnected`` au lieu de l'erreur d'auth claire.

    Si PLAIN n'est pas supporté par le serveur, fallback sur ``server.login()``.

    Raises
    ------
    SMTPAuthenticationError
        Si le serveur refuse l'authentification (code 535 généralement).
    SMTPException
        Pour toute autre erreur SMTP.
    """
    auth_methods = server.esmtp_features.get("auth", "").split()
    if "PLAIN" in auth_methods:
        def _auth_plain(challenge: bytes | None = None) -> str:
            # PLAIN : la réponse initiale est "\0user\0password" (raw string).
            # server.auth() se charge du base64 — ne PAS encoder ici.
            return f"\0{user}\0{password}"

        server.auth("PLAIN", _auth_plain, initial_response_ok=True)
    elif "LOGIN" in auth_methods:
        def _auth_login(challenge: bytes | None = None) -> str:
            # LOGIN : le serveur envoie un challenge ("Username:" ou "Password:").
            # On retourne le user ou le password (raw) — server.auth() encode en base64.
            ch = challenge.decode("utf-8", errors="replace").lower() if isinstance(challenge, bytes) else (challenge or "").lower()
            if "user" in ch or "username" in ch:
                return user
            return password

        server.auth("LOGIN", _auth_login, initial_response_ok=False)
    else:
        # Fallback : ni PLAIN ni LOGIN supportés, on tente login() quand même.
        server.login(user, password)


def _tester_connexion_smtp(cfg) -> tuple[bool, str | None]:
    """Teste la connexion SMTP (connect + STARTTLS/SSL + login) **sans envoyer** de message.

    Utilisé par ``--test-connexion`` et comme pre-flight check avant la boucle
    d'envoi en mode réel.

    Returns
    -------
    tuple[bool, str | None]
        ``(ok, erreur)`` — ``ok=True`` si la connexion et l'authentification
        réussissent. ``erreur`` contient un message lisible si échec.
    """
    host = cfg.env.smtp_host
    port = cfg.env.smtp_port
    user = cfg.env.smtp_user
    password = cfg.env.smtp_pass
    use_starttls = _resoudre_protocole_smtp(port, cfg.envoi.use_starttls)

    logger.info(
        "Test connexion SMTP %s:%d (%s) user=%s",
        host, port, "STARTTLS" if use_starttls else "SSL implicite",
        user or "(aucun)",
    )

    try:
        if use_starttls:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.ehlo()
                code, _ = server.starttls()
                if code != 220:
                    return (False, f"STARTTLS refusé par le serveur (code {code})")
                server.ehlo()
                if user and password:
                    _authentifier_smtp(server, user, password)
        else:
            with smtplib.SMTP_SSL(host, port, timeout=30) as server:
                server.ehlo()
                if user and password:
                    _authentifier_smtp(server, user, password)
        return (True, None)
    except smtplib.SMTPAuthenticationError as exc:
        return (False, f"Authentification refusée (code {exc.smtp_code}): {_decode_smtp_msg(exc)}")
    except smtplib.SMTPServerDisconnected as exc:
        return (False, f"Serveur déconnecté: {exc}")
    except smtplib.SMTPResponseException as exc:
        code = int(exc.smtp_code) if exc.smtp_code else None
        return (False, f"SMTP {code}: {_decode_smtp_msg(exc)}")
    except smtplib.SMTPException as exc:
        return (False, f"SMTP {type(exc).__name__}: {exc}")
    except (OSError, TimeoutError) as exc:
        return (False, f"Erreur réseau: {type(exc).__name__}: {exc}")


def _domaine_from(email_from: str | None) -> str:
    """Extrait le domaine de l'adresse expéditeur (pour le Message-ID).

    Gère le format ``Nom <email@domaine>`` via :func:`email.utils.parseaddr`.
    Retourne ``localhost`` si l'email est vide, ``None`` ou sans ``@``.
    Conserve les sous-domaines (ex. ``mail.koralix.fr`` reste ``mail.koralix.fr``).
    """
    if not email_from:
        return "localhost"
    from email.utils import parseaddr

    _, addr = parseaddr(email_from)
    if "@" not in addr:
        return "localhost"
    domaine = addr.rsplit("@", 1)[-1].strip().lower()
    return domaine or "localhost"


def _limite_cv_octets(cfg) -> int:
    """Taille maximale du CV en octets, depuis ``[envoi] cv_max_size_mb`` (2 Mo par défaut)."""
    mb = getattr(cfg.envoi, "cv_max_size_mb", None)
    try:
        mb_val = int(mb) if mb is not None else 0
    except (TypeError, ValueError):
        mb_val = 0
    if mb_val <= 0:
        return TAILLE_MAX_CV_OCTETS
    return mb_val * OCTETS_PAR_MO


def _valider_cv(cfg) -> tuple[Path | None, str | None]:
    """Valide le CV PDF à joindre : existence, extension ``.pdf``, taille maximale.

    Erreur **bloquante explicite** dans les trois cas (CV absent, CV non PDF, CV
    trop lourd) : l'appelant doit refuser l'envoi et laisser le prospect en
    ``A_ENVOYER`` (aucune transition de statut).

    Chemin résolu ainsi : ``cfg.env.cv_pdf_path`` (variable ``CV_PDF_PATH`` du
    ``.env``) s'il est défini, sinon ``cfg.data_dir / "cv.pdf"`` par défaut.
    La limite de taille vient de ``[envoi] cv_max_size_mb`` (mégaoctets).

    Returns
    -------
    tuple[Path | None, str | None]
        ``(chemin, erreur)`` — ``chemin`` est le PDF utilisable si tout est OK,
        sinon ``None`` accompagné du message bloquant lisible.
    """
    brut = str(getattr(cfg.env, "cv_pdf_path", "") or "").strip()
    chemin = Path(brut) if brut else Path(str(cfg.data_dir)) / "cv.pdf"
    if not chemin.is_file():
        return (
            None,
            f"CV bloquant : fichier absent ({chemin}). "
            "Définir CV_PDF_PATH dans .env ou déposer data/cv.pdf.",
        )
    if chemin.suffix.casefold() != ".pdf":
        return (
            None,
            f"CV bloquant : {chemin.name} n'est pas un PDF "
            f"(extension {chemin.suffix or 'aucune'} attendue : .pdf).",
        )
    taille = chemin.stat().st_size
    limite = _limite_cv_octets(cfg)
    if taille > limite:
        return (
            None,
            f"CV bloquant : taille {taille} octets > plafond "
            f"{limite // OCTETS_PAR_MO} Mo ({limite} octets).",
        )
    return (chemin, None)


def _joindre_cv(msg: EmailMessage, chemin: Path) -> None:
    """Attache le CV PDF au message, toujours nommé :data:`NOM_CV_PDF`.

    Laisse remonter l'OSError de lecture : l'appelant doit bloquer l'envoi
    plutôt que d'envoyer un mail sans CV (le CV est obligatoire).
    """
    msg.add_attachment(
        chemin.read_bytes(),
        maintype="application",
        subtype="pdf",
        filename=NOM_CV_PDF,
    )


def _construire_email(
    from_addr: str,
    to_addr: str,
    sujet: str,
    corps: str,
    message_id: str | None = None,
    cv_path: Path | None = None,
    *,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> EmailMessage:
    """Construit un :class:`email.message.EmailMessage` prêt à envoyer.

    ``cv_path`` (optionnel) joint le CV PDF ; sans lui le message reste un
    simple text/plain (rétro-compatibilité des appels existants).

    ``in_reply_to`` / ``references`` (optionnels) : en-têtes de file de
    discussion utilisés par les relances (``prospects.message_id`` comme
    ancêtre). ``References`` accepte une ou plusieurs valeurs séparées par un
    espace ; il n'est pas émis s'il est vide.
    """
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = sujet
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = message_id or make_msgid(domain=_domaine_from(from_addr))
    if in_reply_to and in_reply_to.strip():
        msg["In-Reply-To"] = in_reply_to.strip()
    if references and references.strip():
        msg["References"] = " ".join(references.split())
    msg.set_content(corps)
    if cv_path is not None:
        _joindre_cv(msg, Path(cv_path))
    return msg


def _decode_smtp_msg(exc: BaseException) -> str:
    """Décode le message d'une exception SMTP (smtp_error peut être bytes ou str).

    ``SMTPResponseException`` et ses sous-classes (``SMTPAuthenticationError``,
    ``SMTPServerDisconnected``) stockent le message dans ``smtp_error``, qui peut
    être ``bytes`` (réponse brute du serveur) ou ``str``. On decode en UTF-8
    si nécessaire pour obtenir une chaîne affichable.
    """
    msg = getattr(exc, "smtp_error", None)
    if msg is None:
        return str(exc)
    if isinstance(msg, bytes):
        return msg.decode("utf-8", errors="replace")
    return str(msg)


def _extraire_code_smtp(exc: BaseException) -> int | None:
    """Extrait le code SMTP d'une exception (5xx = bounce, 4xx = temporaire)."""
    code = getattr(exc, "smtp_code", None)
    if code:
        try:
            return int(code)
        except (TypeError, ValueError):
            return None
    recipients = getattr(exc, "recipients", None)
    if isinstance(recipients, dict):
        for addr_code in recipients.values():
            if isinstance(addr_code, tuple) and addr_code[0]:
                try:
                    return int(addr_code[0])
                except (TypeError, ValueError):
                    continue
    return None


def _est_bounce(code: int | None) -> bool:
    """Un code SMTP 5xx (500-599) indique un échec définitif (bounce)."""
    return code is not None and 500 <= code < 600


def _envoyer_smtp(
    cfg,
    msg: EmailMessage,
) -> tuple[bool, str | None, str | None, int | None]:
    """Envoie un EmailMessage via SMTP (STARTTLS ou SSL selon config).

    Le protocole (STARTTLS vs SSL implicite) est résolu via
    :func:`_resoudre_protocole_smtp` à partir du port et de ``use_starttls``
    pour garantir la cohérence (port 465 → SSL, port 587 → STARTTLS).

    Returns
    -------
    tuple[bool, str | None, str | None, int | None]
        ``(ok, message_id, erreur, code_smtp)``. ``ok=True`` si l'envoi a
        réussi. ``code_smtp`` est le code d'erreur SMTP (5xx/4xx) si applicable.
    """
    host = cfg.env.smtp_host
    port = cfg.env.smtp_port
    user = cfg.env.smtp_user
    password = cfg.env.smtp_pass
    use_starttls = _resoudre_protocole_smtp(port, cfg.envoi.use_starttls)
    message_id = msg["Message-ID"]

    logger.debug(
        "Envoi SMTP %s:%d (%s) from=%s user=%s",
        host, port, "STARTTLS" if use_starttls else "SSL implicite",
        msg["From"], user or "(aucun)",
    )

    try:
        if use_starttls:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                if user and password:
                    _authentifier_smtp(server, user, password)
                server.send_message(msg)
        else:
            # SSL implicite (port 465 généralement).
            with smtplib.SMTP_SSL(host, port, timeout=30) as server:
                server.ehlo()
                if user and password:
                    _authentifier_smtp(server, user, password)
                server.send_message(msg)
        return (True, message_id, None, None)
    except smtplib.SMTPAuthenticationError as exc:
        # Authentification refusée (535 généralement) — sous-classe de
        # SMTPResponseException, doit être attrapée AVANT.
        code = int(exc.smtp_code) if exc.smtp_code else None
        return (False, message_id, f"Auth SMTP {code}: {_decode_smtp_msg(exc)}", code)
    except smtplib.SMTPServerDisconnected as exc:
        # Le serveur a fermé la connexion sans réponse propre (sous-classe
        # directe de SMTPException, PAS de SMTPResponseException).
        return (False, message_id, f"SMTPServerDisconnected: {exc}", None)
    except smtplib.SMTPRecipientsRefused as exc:
        code = _extraire_code_smtp(exc)
        return (False, message_id, f"SMTPRecipientsRefused: {exc.recipients}", code)
    except smtplib.SMTPResponseException as exc:
        code = int(exc.smtp_code) if exc.smtp_code else None
        return (False, message_id, f"SMTP {code}: {_decode_smtp_msg(exc)}", code)
    except smtplib.SMTPException as exc:
        code = _extraire_code_smtp(exc)
        return (False, message_id, f"SMTPException: {type(exc).__name__}: {exc}", code)
    except (OSError, TimeoutError) as exc:
        return (False, message_id, f"Erreur réseau: {type(exc).__name__}: {exc}", None)


def _inserer_envoi(
    conn,
    prospect_id: int,
    sujet: str,
    body_hash: str | None,
    message_id: str | None,
    statut: str,
    erreur: str | None = None,
    *,
    commit: bool = True,
) -> None:
    """Insère une ligne dans la table ``envois`` (journal des envois SMTP)."""
    conn.execute(
        """
        INSERT INTO envois (prospect_id, sujet, body_hash, smtp_message_id, statut, erreur)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (prospect_id, sujet, body_hash, message_id, statut, erreur),
    )
    if commit:
        conn.commit()


def _pause_aleatoire(min_sec: int, max_sec: int) -> int:
    """Calcule une pause aléatoire (secondes) bornée par la consigne Module 5."""
    lo = max(45, min_sec)
    hi = min(90, max_sec)
    if hi < lo:
        hi = lo
    return random.randint(lo, hi)


# ---------------------------------------------------------------------------
# Garde-fous : fenêtre d'envoi, comptes protégés, objet
# ---------------------------------------------------------------------------
def _jours_envoi(cfg) -> list[int]:
    """Jours ISO d'envoi (lundi=1) depuis ``[envoi] send_days``, validés et triés."""
    brut = getattr(cfg.envoi, "send_days", None) or list(JOURS_ENVOI_DEFAUT)
    jours: list[int] = []
    for val in brut:
        try:
            jour = int(val)
        except (TypeError, ValueError):
            continue
        if 1 <= jour <= 7 and jour not in jours:
            jours.append(jour)
    return sorted(jours) or list(JOURS_ENVOI_DEFAUT)


def _heures_envoi(cfg) -> tuple[int, int]:
    """Heures (début inclus, fin exclusive) du créneau d'envoi."""
    try:
        debut = int(getattr(cfg.envoi, "send_hour_start", HEURE_ENVOI_DEBUT))
        fin = int(getattr(cfg.envoi, "send_hour_end", HEURE_ENVOI_FIN))
    except (TypeError, ValueError):
        return (HEURE_ENVOI_DEBUT, HEURE_ENVOI_FIN)
    if not (0 <= debut < fin <= 23):
        return (HEURE_ENVOI_DEBUT, HEURE_ENVOI_FIN)
    return (debut, fin)


def _decrire_creneau(cfg) -> str:
    """Description lisible du créneau : « mardi,mercredi,jeudi 8h-10h »."""
    jours = _jours_envoi(cfg)
    debut, fin = _heures_envoi(cfg)
    libelles = ",".join(NOMS_JOURS_ISO.get(j, str(j)) for j in jours)
    return f"{libelles} {debut}h-{fin}h"


def _dans_creneau(
    cfg, maintenant: datetime | None = None
) -> tuple[bool, str]:
    """Vrai si ``maintenant`` (défaut : maintenant) tombe dans le créneau d'envoi.

    Le créneau combine ``[envoi] send_days`` (jours ISO, lundi=1) et les heures
    ``send_hour_start`` .. ``send_hour_end`` (fin exclusive : avec 8 et 10, les
    heures envoyables sont 8h et 9h). Retourne ``(ok, motif_lisible)`` — jamais
    d'exception.
    """
    now = maintenant or datetime.now()
    jours = _jours_envoi(cfg)
    debut, fin = _heures_envoi(cfg)
    jour = now.isoweekday()
    libelle = NOMS_JOURS_ISO.get(jour, str(jour))
    creneau = _decrire_creneau(cfg)
    if jour not in jours:
        return (False, f"{libelle} hors jours d'envoi ({creneau})")
    if not (debut <= now.hour < fin):
        return (False, f"{libelle} {now.hour}h hors horaires ({creneau})")
    return (True, f"{libelle} {now.hour}h dans le créneau ({creneau})")


def _est_compte_protege(nom: str | None) -> bool:
    """Vrai si l'entreprise est un compte protégé (``KORALIX``, ``NIMBUS.FR``).

    Garde AGENTS.md : ces comptes ne sont **jamais** envoyés ni relancés. La
    machine à états n'interdit pas ``A_ENVOYER -> ENVOYE`` : la garde est ici.
    Comparaison insensible à la casse, par sous-chaîne (le sens le plus sûr :
    bloquer plutôt qu'envoyer).
    """
    n = (nom or "").strip().casefold()
    if not n:
        return False
    return any(protege in n for protege in _COMPTES_PROTEGES)


def _domaine_email(email: str | None) -> str:
    """Domaine d'une adresse email en minuscules ('' si absente ou sans ``@``).

    Gère le format ``Nom <email@domaine>`` via :func:`email.utils.parseaddr`,
    comme :func:`_domaine_from`, mais retourne une chaîne vide (et non
    ``localhost``) quand l'adresse est inutilisable : le garde-fou domaine ne
    doit jamais inventer un domaine.
    """
    if not email:
        return ""
    from email.utils import parseaddr

    _, addr = parseaddr(str(email).strip())
    if "@" not in addr:
        return ""
    return addr.rsplit("@", 1)[-1].strip().lower()


def _domaine_coherent(
    email_contact: str | None, site_url: str | None
) -> tuple[bool, str]:
    """Garde T1 : l'email du prospect doit être hébergé sur le domaine de l'entreprise.

    Comparaison entre le domaine de ``email_contact`` (:func:`_domaine_email`)
    et celui du site de l'entreprise (:func:`prospection.db.normaliser_domaine`) :
    identiques, ou liés par un sous-domaine dans un sens ou dans l'autre
    (``contact@mail.koralix.fr`` accepté pour ``https://koralix.fr``). Site inconnu
    ou email vide : la garde ne s'applique pas (le cas est déjà traité par la
    revue et par le contrôle MX).

    Returns
    -------
    tuple[bool, str]
        ``(ok, motif_lisible)`` — en envoi réel, ``ok=False`` refuse l'envoi
        avec le motif « domaine different » (le prospect reste ``A_ENVOYER``).
    """
    domaine_site = normaliser_domaine(site_url)
    domaine_mail = _domaine_email(email_contact)
    if not domaine_site or not domaine_mail:
        return (True, "garde domaine non applicable (site ou email absent)")
    if (
        domaine_mail == domaine_site
        or domaine_mail.endswith("." + domaine_site)
        or domaine_site.endswith("." + domaine_mail)
    ):
        return (True, f"domaine cohérent ({domaine_mail} / {domaine_site})")
    return (False, f"domaine different : {domaine_mail} vs {domaine_site}")


def _resoudre_objet(objet_brut: str | None) -> tuple[str, bool]:
    """Objet de la qualification, revérifié dans la fenêtre 45-65 caractères.

    Repli sur :data:`SUJET_STANDARD` (même gabarit) si l'objet est absent, vide,
    placeholder ou hors bornes. Retourne ``(objet, repli_applique)``.
    """
    o = (objet_brut or "").strip()
    if not o or o in {"(aucun)", "(invalide)"}:
        return (SUJET_STANDARD, True)
    if not (OBJET_LONGUEUR_MIN <= len(o) <= OBJET_LONGUEUR_MAX):
        return (SUJET_STANDARD, True)
    return (o, False)


def _signer(corps: str, signature: str | None = None) -> str:
    """Ajoute la signature optionnelle (``.env EMAIL_SIGNATURE``) en fin de corps."""
    texte = (corps or "").rstrip()
    if signature and str(signature).strip():
        texte = texte + "\n\n" + str(signature).strip()
    return texte


def _corps_final(corps: str, signature: str | None = None) -> str:
    """Corps d'envoi initial : corps LLM + pied de mail systématique + signature.

    Le pied de mail (:data:`PIED_DE_MAIL`) est ajouté aux envois initiaux ; les
    relances le portent déjà dans leurs 3 lignes (:func:`_corps_relance`) et
    passent directement par :func:`_signer`.
    """
    return _signer((corps or "").rstrip() + "\n\n" + PIED_DE_MAIL, signature)


# ---------------------------------------------------------------------------
# Relances filées
# ---------------------------------------------------------------------------
def _lire_prospects_a_relancer(conn, limit: int) -> list[dict[str, Any]]:
    """Prospects relançables : statut ``ENVOYE``/``RELANCE``, jamais ``opt_out``.

    ``REPONDU``, ``REFUSE``, ``BOUNCE`` et ``ERREUR_MX`` sont exclus par la
    requête (statuts sans relance) ; le plafond ``max_relances`` et la fenêtre
    J+n sont contrôlés plus fin dans :func:`envoyer_relance`.
    """
    rows = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.message_id,
               p.note, COALESCE(p.nb_relances, 0) AS nb_relances,
               COALESCE(p.opt_out, 0) AS opt_out,
               e.id AS entreprise_id, e.nom
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut IN (?, ?) AND COALESCE(p.opt_out, 0) = 0
        ORDER BY p.priorite DESC, p.id ASC
        LIMIT ?
        """,
        (STATUT_ENVOYE, STATUT_RELANCE, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _dernier_envoi(conn, prospect_id: int) -> str | None:
    """Horodatage du dernier envoi/relance réussi (``envois`` + ``relances``).

    Retourne ``None`` si aucune date n'est trouvable (le prospect n'est alors
    pas relançable, la fenêtre J+n ne pouvant pas être calculée).
    """
    row = conn.execute(
        """
        SELECT MAX(sent_at) AS sent_at FROM (
            SELECT sent_at FROM envois
             WHERE prospect_id = ? AND statut = 'ENVOYE'
            UNION ALL
            SELECT sent_at FROM relances
             WHERE prospect_id = ? AND statut = 'ENVOYE'
        ) AS derniers
        """,
        (prospect_id, prospect_id),
    ).fetchone()
    valeur = (row["sent_at"] if row else None) or None
    return str(valeur) if valeur else None


def _jours_depuis(valeur: str | None, aujourd_hui: date | None = None) -> int | None:
    """Nombre de jours calendaires écoulés depuis un horodatage SQLite.

    Accepte ``YYYY-MM-DD`` ou ``YYYY-MM-DD HH:MM:SS`` (le format de
    ``datetime('now')``). Retourne ``None`` si la valeur est absente ou illisible.
    """
    texte = (valeur or "").strip()
    if not texte:
        return None
    try:
        quand = datetime.strptime(texte[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    reference = aujourd_hui or date.today()
    return (reference - quand).days


def _fenetre_relance(
    cfg, date_envoi: str | None, aujourd_hui: date | None = None
) -> tuple[bool, str, int | None]:
    """Contrôle la fenêtre de relance J+``relance_min_days`` .. J+``relance_max_days``.

    Returns
    -------
    tuple[bool, str, int | None]
        ``(ok, motif, jours_ecoules)`` — ``jours_ecoules`` vaut ``None`` si la
        date d'envoi est introuvable.
    """
    try:
        mini = int(getattr(cfg.relance, "relance_min_days", RELANCE_MIN_JOURS_DEFAUT))
    except (TypeError, ValueError):
        mini = RELANCE_MIN_JOURS_DEFAUT
    try:
        maxi = int(getattr(cfg.relance, "relance_max_days", RELANCE_MAX_JOURS_DEFAUT))
    except (TypeError, ValueError):
        maxi = RELANCE_MAX_JOURS_DEFAUT
    if mini < 1:
        mini = RELANCE_MIN_JOURS_DEFAUT
    if maxi < mini:
        maxi = mini

    jours = _jours_depuis(date_envoi, aujourd_hui)
    if jours is None:
        return (False, "aucune date d'envoi connue (fenêtre J+n calculable)", None)
    if jours < mini:
        return (False, f"trop tôt : J+{jours} < J+{mini}", jours)
    if jours > maxi:
        return (False, f"trop tard : J+{jours} > J+{maxi}", jours)
    return (True, f"dans la fenêtre J+{mini}..J+{maxi} (J+{jours})", jours)


def _sujet_initial(conn, prospect_id: int) -> str | None:
    """Objet réellement envoyé (``envois.sujet``), repli sur la qualification."""
    row = conn.execute(
        "SELECT sujet FROM envois WHERE prospect_id = ? AND statut = 'ENVOYE' "
        "ORDER BY id DESC LIMIT 1",
        (prospect_id,),
    ).fetchone()
    if row and (row["sujet"] or "").strip():
        return str(row["sujet"]).strip()
    row = conn.execute(
        "SELECT json_raw FROM qualifications WHERE prospect_id = ? ORDER BY id DESC LIMIT 1",
        (prospect_id,),
    ).fetchone()
    if row:
        objet = _extraire_mail(row["json_raw"]).get("objet")
        objet = (str(objet) if objet else "").strip()
        if objet and objet not in {"(aucun)", "(invalide)"}:
            return objet
    return None


def _sujet_relance(sujet_initial: str | None) -> str:
    """Objet de relance : ``Re: <objet initial>``, sans préfixe « Re: » dupliqué."""
    base = (sujet_initial or SUJET_STANDARD).strip()
    while base.casefold().startswith(RELANCE_PREFIXE.casefold()):
        base = base[len(RELANCE_PREFIXE):].strip()
    return RELANCE_PREFIXE + base


def _corps_relance() -> str:
    """Corps de relance : 3 lignes maximum, dont le pied de mail systématique."""
    lignes = [
        "Bonjour, je fais suite à ma candidature : ce stage conventionné de 6 "
        "semaines (210 h, sans gratification obligatoire) en mai-juin 2027 "
        "m'intéresse toujours.",
        "Je peux passer vous voir ou en discuter dix minutes par téléphone, "
        "quand cela vous arrange.",
        PIED_DE_MAIL,
    ]
    # Garde-fou : jamais plus de RELANCE_LIGNES_MAX lignes de fond.
    return "\n".join(lignes[:RELANCE_LIGNES_MAX])


def _inserer_relance(
    conn,
    prospect_id: int,
    numero: int,
    sujet: str,
    statut: str,
    erreur: str | None = None,
    *,
    commit: bool = True,
) -> None:
    """Insère une ligne dans le journal ``relances`` (UNIQUE prospect+numero)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO relances (prospect_id, numero, sujet, statut, erreur)
        VALUES (?, ?, ?, ?, ?)
        """,
        (prospect_id, numero, sujet, statut, erreur),
    )
    if commit:
        conn.commit()


def envoyer_relance(
    conn,
    prospect: dict[str, Any],
    *,
    dry_run: bool = True,
    cfg=None,
    cv_chemin: Path | None = None,
    maintenant: datetime | None = None,
    aujourd_hui: date | None = None,
    ignorer_creneau: bool = False,
) -> dict[str, Any]:
    """Relance un prospect déjà ``ENVOYE``/``RELANCE`` (file In-Reply-To/References).

    Garde-fous appliqués dans l'ordre, chacun retournant un motif lisible sans
    écriture en base :

      1. compte protégé ``KORALIX`` / ``NIMBUS.FR`` ;
      2. ``opt_out = 1`` ou statut sans relance (``REPONDU``, ``REFUSE``,
         ``BOUNCE``, ``ERREUR_MX``) ;
      3. statut non relançable (pas ``ENVOYE``/``RELANCE``) ;
      4. plafond ``[relance] max_relances`` déjà atteint (``prospects.nb_relances``) ;
      5. fenêtre J+``relance_min_days`` .. J+``relance_max_days`` depuis le
         dernier envoi (``envois``/``relances``, ou ``prospect["date_envoi"]``
         ``YYYY-MM-DD`` si fourni) ; référence « aujourd'hui » réglable par
         ``aujourd_hui`` ;
      6. créneau horaire ``[envoi] send_days`` + ``send_hour_start..send_hour_end``
         (levé uniquement par ``ignorer_creneau=True``, posé par le flag CLI
         ``--ignore-schedule``) ;
      7. MX valide, puis CV PDF (obligatoire en envoi réel) ;
      8. quota journalier restant.

    Envoi réel : ``relances`` (journal), ``incrementer_nb_relances``,
    ``transition(conn, pid, STATUT_RELANCE)`` **seulement depuis ENVOYE**
    (``RELANCE -> RELANCE`` est interdit par la machine à états),
    ``enregistrer_message_id`` avec le ``Message-ID`` SMTP pour la file suivante,
    ``BOUNCE`` sur code 5xx. En dry-run : aucune écriture, aucun SMTP.

    Returns
    -------
    dict
        ``{prospect_id, nom, email, statut, motif, nb_relances, sujet,
        message_id, erreur}`` — ``statut`` vaut ``DRY-RUN``, ``ENVOYE``,
        ``BOUNCE``, ``ERREUR_ENVOI`` ou ``BLOQUE`` (motif de refus).
    """
    cfg = cfg or get_config()
    pid = prospect["prospect_id"] if "prospect_id" in prospect else prospect["id"]
    nom = prospect.get("nom") or f"#{pid}"
    email = prospect.get("email_contact") or ""
    statut_courant = prospect.get("statut") or ""
    nb_relances = int(prospect.get("nb_relances") or 0)
    opt_out = int(prospect.get("opt_out") or 0)

    def _refus(motif: str, statut: str = "BLOQUE") -> dict[str, Any]:
        return {
            "prospect_id": pid,
            "nom": nom,
            "email": email,
            "statut": statut,
            "motif": motif,
            "nb_relances": nb_relances,
            "sujet": None,
            "message_id": None,
            "erreur": None,
        }

    if _est_compte_protege(nom):
        return _refus("compte protégé (KORALIX / NIMBUS.FR) : jamais relancé")
    if opt_out:
        return _refus("opt_out = 1 : relance interdite")
    if statut_courant in _STATUTS_SANS_RELANCE:
        return _refus(f"statut {statut_courant} : aucune relance")
    if statut_courant not in _STATUTS_RELANCABLES:
        return _refus(f"statut {statut_courant or '(vide)'} non relançable")

    try:
        plafond = int(getattr(cfg.relance, "max_relances", RELANCE_MAX_DEFAUT))
    except (TypeError, ValueError):
        plafond = RELANCE_MAX_DEFAUT
    if nb_relances >= plafond:
        return _refus(f"plafond max_relances atteint ({nb_relances}/{plafond})")

    if not email:
        return _refus("aucun email de contact")

    date_envoi = prospect.get("date_envoi") or _dernier_envoi(conn, pid)
    ok_fenetre, motif_fenetre, jours = _fenetre_relance(cfg, date_envoi, aujourd_hui)
    if not ok_fenetre:
        return _refus(motif_fenetre)

    if not ignorer_creneau:
        ok_creneau, motif_creneau = _dans_creneau(cfg, maintenant)
        if not ok_creneau:
            return _refus(motif_creneau)

    sujet = _sujet_relance(_sujet_initial(conn, pid))
    # Le corps de relance porte déjà le pied de mail (3 lignes max) : seule la
    # signature est ajoutée.
    corps = _signer(_corps_relance(), cfg.env.email_signature)
    message_id_ref = (str(prospect.get("message_id") or "") or "").strip()
    numero = nb_relances + 1

    mx_ok, mx_msg = verifier_mx(email)
    if not mx_ok:
        return _refus(f"MX invalide : {mx_msg}")

    if dry_run:
        return {
            "prospect_id": pid,
            "nom": nom,
            "email": email,
            "statut": "DRY-RUN",
            "motif": f"{motif_fenetre} ; relance n°{numero} ; {sujet[:60]}"
            + ("" if message_id_ref else " ; message_id absent (file non threading)"),
            "nb_relances": nb_relances,
            "sujet": sujet,
            "message_id": message_id_ref or None,
            "erreur": None,
            "jours": jours,
        }

    # --- Envoi réel ---
    if quota_disponible(conn) <= 0:
        return _refus("quota journalier atteint")
    if cv_chemin is None:
        return _refus("CV PDF indisponible : relance bloquée")

    try:
        msg = _construire_email(
            cfg.env.email_from,
            email,
            sujet,
            corps,
            cv_path=cv_chemin,
            in_reply_to=message_id_ref or None,
            references=message_id_ref or None,
        )
    except OSError as exc:
        return _refus(f"CV illisible : {type(exc).__name__}: {exc}")
    message_id = msg["Message-ID"]

    ok, msg_id_ret, err, code = _envoyer_smtp(cfg, msg)
    if ok:
        _inserer_relance(
            conn, pid, numero, sujet, "ENVOYE", erreur=None, commit=False
        )
        incrementer_quota(conn, 1)
        incrementer_nb_relances(pid, conn, commit=False)
        if statut_courant == STATUT_ENVOYE:
            transition(
                conn,
                pid,
                STATUT_RELANCE,
                note=f"relance n°{numero} (J+{jours})",
                commit=False,
            )
        enregistrer_message_id(pid, msg_id_ret or message_id, conn, commit=False)
        conn.commit()
        return {
            "prospect_id": pid,
            "nom": nom,
            "email": email,
            "statut": "ENVOYE",
            "motif": f"relance n°{numero} envoyée (J+{jours})",
            "nb_relances": nb_relances + 1,
            "sujet": sujet,
            "message_id": msg_id_ret or message_id,
            "erreur": None,
            "jours": jours,
        }

    if _est_bounce(code):
        _inserer_relance(conn, pid, numero, sujet, "BOUNCE", erreur=err, commit=False)
        incrementer_quota(conn, 1)
        transition(
            conn, pid, STATUT_BOUNCE,
            note=f"SMTP {code} relance: {(err or '')[:160]}",
            commit=False,
        )
        conn.commit()
        return {
            "prospect_id": pid,
            "nom": nom,
            "email": email,
            "statut": "BOUNCE",
            "motif": f"bounce SMTP {code} sur la relance",
            "nb_relances": nb_relances,
            "sujet": sujet,
            "message_id": msg_id_ret,
            "erreur": err,
            "jours": jours,
        }

    _inserer_relance(conn, pid, numero, sujet, "ERREUR_ENVOI", erreur=err, commit=True)
    return {
        "prospect_id": pid,
        "nom": nom,
        "email": email,
        "statut": "ERREUR_ENVOI",
        "motif": f"erreur temporaire ({(err or '')[:80]}) : relance non comptée",
        "nb_relances": nb_relances,
        "sujet": sujet,
        "message_id": msg_id_ret,
        "erreur": err,
        "jours": jours,
    }


# ---------------------------------------------------------------------------
# Affichage
# ---------------------------------------------------------------------------
def _afficher_resume(stats: dict[str, Any], dry_run: bool) -> None:
    """Affiche un tableau récapitulatif rich en fin d'envoi."""
    mode = "[yellow]DRY-RUN[/yellow]" if dry_run else "[green]ENVOI RÉEL[/green]"
    table = Table(title=f"Envoi SMTP — Résumé ({mode})", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", justify="right", style="green")
    table.add_row("Prospects vus", str(stats["vus"]))
    if dry_run:
        table.add_row("Simulés (seraient envoyés)", str(stats.get("simules", 0)))
    else:
        table.add_row("Envoyés (ENVOYE)", str(stats["envoyes"]))
    table.add_row("Bounces (BOUNCE)", str(stats["bounces"]))
    table.add_row("Erreurs MX (ERREUR_MX)", str(stats["erreurs_mx"]))
    table.add_row("Erreurs SMTP (réseau/4xx)", str(stats["erreurs_smtp"]))
    table.add_row("Bloqués CV (A_ENVOYER conservé)", str(stats.get("erreurs_cv", 0)))
    table.add_row(
        "Bloqués protégés/opt-out", str(stats.get("proteges", 0))
    )
    table.add_row(
        "Bloqués domaine différent (T1)", str(stats.get("domaines_differents", 0))
    )
    table.add_row("Ignorés (sans qualification)", str(stats["ignores"]))
    table.add_row("Quota restant", str(stats["quota_restant"]))
    console.print()
    console.print(table)

    if stats["detail"]:
        t2 = Table(title="Détail par prospect", show_lines=False)
        t2.add_column("ID", justify="right", style="cyan")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Email", style="blue")
        t2.add_column("MX", justify="center")
        t2.add_column("Statut", style="yellow")
        t2.add_column("Détail")
        for d in stats["detail"]:
            mx = "[green]OK[/green]" if d["mx_ok"] else "[red]KO[/red]"
            couleur = {
                "ENVOYE": "green",
                "BOUNCE": "red",
                "ERREUR_MX": "red",
                "ERREUR_ENVOI": "yellow",
                "BLOQUE_CV": "red",
                "BLOQUE_PROTEGE": "red",
                "BLOQUE_OPT_OUT": "yellow",
                "BLOQUE_DOMAINE": "yellow",
                "IGNORE": "yellow",
                "DRY-RUN": "cyan",
            }.get(d["statut"], "white")
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:30],
                d["email"] or "(aucun)",
                mx,
                f"[{couleur}]{d['statut']}[/{couleur}]",
                (d["detail"] or "")[:60],
            )
        console.print(t2)
    console.print()


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_sender(limit: int = 50, dry_run: bool = True, ignore_schedule: bool = False) -> dict[str, Any]:
    """Boucle d'envoi SMTP des prospects ``A_ENVOYER``.

    Parameters
    ----------
    limit : int
        Nombre maximum de prospects à traiter.
    dry_run : bool
        Si ``True`` (défaut), simule l'envoi sans modifier la base ni toucher
        au serveur SMTP. Si ``False``, envoie réellement les emails.
    ignore_schedule : bool
        Si ``True``, le créneau horaire ``[envoi] send_days`` /
        ``send_hour_start..send_hour_end`` est ignoré (sortie de fenêtre
        volontaire, flag CLI ``--ignore-schedule``). Par défaut, un envoi réel
        hors créneau est refusé sans aucune écriture en base.

    Returns
    -------
    dict
        Statistiques : ``vus``, ``envoyes``, ``bounces``, ``erreurs_mx``,
        ``erreurs_smtp``, ``erreurs_cv``, ``proteges``, ``domaines_differents``,
        ``simules`` (compteur des simulations dry-run), ``ignores``,
        ``quota_restant``, ``creneau``, ``detail``.
    """
    cfg = get_config()
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "vus": 0,
        "envoyes": 0,
        "simules": 0,
        "bounces": 0,
        "erreurs_mx": 0,
        "erreurs_smtp": 0,
        "erreurs_cv": 0,
        "proteges": 0,
        "domaines_differents": 0,
        "ignores": 0,
        "quota_restant": 0,
        "creneau": None,
        "detail": [],
    }

    try:
        rows = _lire_prospects_a_envoyer(conn, limit)
        if not rows:
            console.print(
                "[yellow]Aucun prospect en statut A_ENVOYER. "
                "Lancez 'python -m prospection.mail.review' pour valider des prospects.[/yellow]"
            )
            return stats

        # Fenêtre d'envoi (jours ISO send_days + heures send_hour_start..send_hour_end).
        ok_creneau, motif_creneau = _dans_creneau(cfg)
        stats["creneau"] = {
            "ok": ok_creneau,
            "motif": motif_creneau,
            "ignore": ignore_schedule,
        }
        if not ok_creneau:
            if ignore_schedule:
                console.print(
                    f"[yellow]Créneau ignoré (--ignore-schedule) : {motif_creneau}[/yellow]"
                )
            elif dry_run:
                console.print(
                    f"[yellow]Avertissement (dry-run) : {motif_creneau} — "
                    f"l'envoi réel serait refusé.[/yellow]"
                )
            else:
                console.print(
                    f"[red bold]Hors créneau d'envoi : {motif_creneau}[/red bold]\n"
                    f"[yellow]Envoi réel refusé — aucune écriture en base. "
                    f"Flag --ignore-schedule pour une sortie exceptionnelle.[/yellow]"
                )
                return stats

        # Quota journalier
        quota = quota_aujourdhui(conn)
        dispo = quota_disponible(conn)
        stats["quota_restant"] = dispo
        quota_max = quota["quota_max"]

        if dispo <= 0:
            console.print(
                f"[red bold]Quota journalier atteint : {quota['count']}/{quota_max} envois aujourd'hui. "
                f"Arrêt.[/red bold]"
            )
            return stats

        mode_str = (
            "[bold yellow]DRY-RUN[/bold yellow] (simulation, aucun envoi réel)"
            if dry_run
            else f"[bold red]ENVOI RÉEL[/bold red] via {cfg.env.smtp_host}:{cfg.env.smtp_port}"
        )
        console.print(
            f"\n[bold cyan]Envoi SMTP[/bold cyan] — {len(rows)} prospect(s) A_ENVOYER "
            f"(limit={limit}) — {mode_str}\n"
            f"  Quota : {quota['count']}/{quota_max} (disponible : {dispo})\n"
            f"  From  : {cfg.env.email_from or '(non configuré)'}\n"
            f"  SMTP  : {cfg.env.smtp_host}:{cfg.env.smtp_port} "
            f"({'STARTTLS' if cfg.envoi.use_starttls else 'SSL'})\n"
            f"  Créneau : {_decrire_creneau(cfg)} — {motif_creneau}\n"
            f"  CV joint : {NOM_CV_PDF}\n"
        )

        # Vérifications préalables en mode réel
        if not dry_run:
            if not cfg.env.smtp_host:
                console.print("[red bold]SMTP_HOST non configuré dans .env. Arrêt.[/red bold]")
                return stats
            if not cfg.env.email_from:
                console.print("[red bold]EMAIL_FROM non configuré dans .env. Arrêt.[/red bold]")
                return stats
            if not cfg.env.smtp_user or not cfg.env.smtp_pass:
                console.print(
                    "[yellow]SMTP_USER/SMTP_PASS non configurés — "
                    "tentative d'envoi sans authentification.[/yellow]"
                )

            # Pre-flight : test de connexion SMTP (connect + STARTTLS/SSL + login)
            # sans envoyer de message. Évite de traiter tous les prospects pour
            # découvrir l'échec au premier envoi.
            use_starttls = _resoudre_protocole_smtp(cfg.env.smtp_port, cfg.envoi.use_starttls)
            console.print(
                f"  [dim]Pre-flight : test connexion {cfg.env.smtp_host}:{cfg.env.smtp_port} "
                f"({'STARTTLS' if use_starttls else 'SSL implicite'})…[/dim]"
            )
            ok_conn, err_conn = _tester_connexion_smtp(cfg)
            if not ok_conn:
                console.print(
                    f"[red bold]Échec de la connexion SMTP : {err_conn}[/red bold]\n"
                    f"[yellow]Vérifiez SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS dans .env "
                    f"et use_starttls dans config.toml.[/yellow]"
                )
                return stats
            console.print("  [green]Pre-flight : connexion SMTP OK ✓[/green]")

        # CV PDF : validation unique avant la boucle (obligatoire en envoi réel).
        cv_chemin, cv_erreur = _valider_cv(cfg)
        if cv_erreur:
            if dry_run:
                console.print(
                    f"[yellow]Avertissement (dry-run) : {cv_erreur} — "
                    f"l'envoi réel serait bloqué.[/yellow]"
                )
            else:
                console.print(
                    f"[red bold]CV PDF invalide : {cv_erreur}[/red bold]\n"
                    f"[yellow]Envoi réel bloqué — les prospects restent en A_ENVOYER "
                    f"(aucune transition de statut).[/yellow]"
                )
        else:
            console.print(
                f"  [dim]CV joint : {cv_chemin} "
                f"({cv_chemin.stat().st_size} octets)[/dim]"
            )

        envoyes_ce_tour = 0
        for i, row in enumerate(rows, 1):
            stats["vus"] += 1
            pid = row["prospect_id"]
            nom = row["nom"] or f"#{row['entreprise_id']}"
            email = row["email_contact"] or ""
            mail = _extraire_mail(row.get("json_raw"))
            # Objet : celui de la qualification (gabarit 45-65 revérifié ici),
            # repli sur SUJET_STANDARD s'il est absent ou hors bornes.
            sujet, objet_replie = _resoudre_objet(mail.get("objet"))
            corps = mail["corps_mail"]

            # Garde AGENTS.md : comptes protégés et opt-out ne sont jamais envoyés.
            if _est_compte_protege(nom):
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} — "
                    f"BLOQUÉ (compte protégé KORALIX/NIMBUS.FR)[/red]"
                )
                stats["proteges"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": False, "statut": "BLOQUE_PROTEGE",
                    "detail": "Compte protégé : jamais envoyé",
                })
                continue
            if int(row.get("opt_out") or 0):
                console.print(
                    f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} — "
                    f"BLOQUÉ (opt_out = 1)[/yellow]"
                )
                stats["proteges"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": False, "statut": "BLOQUE_OPT_OUT",
                    "detail": "Opt-out : relance et envoi bloqués",
                })
                continue

            # Garde T1 : email attendu sur le domaine de l'entreprise (annuaire
            # ou relais tiers = forte chance de mauvais destinataire). Envoi
            # réel : refus sans aucune écriture (le prospect reste A_ENVOYER) ;
            # simulation : simple avertissement, le tour continue normalement.
            ok_domaine, motif_domaine = _domaine_coherent(email, row.get("site_url"))
            if not ok_domaine:
                if dry_run:
                    console.print(
                        f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} — "
                        f"AVERTISSEMENT {motif_domaine} "
                        f"(l'envoi réel serait refusé)[/yellow]"
                    )
                else:
                    console.print(
                        f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} — "
                        f"BLOQUÉ ({motif_domaine})[/red]"
                    )
                    stats["domaines_differents"] += 1
                    stats["detail"].append({
                        "prospect_id": pid, "nom": nom, "email": email,
                        "mx_ok": False, "statut": "BLOQUE_DOMAINE",
                        "detail": motif_domaine,
                    })
                    continue

            # Prospect sans qualification (pas d'objet/corps) -> ignoré
            if not row.get("qualif_id") or not corps:
                console.print(
                    f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} — "
                    f"IGNORÉ (aucune qualification / corps vide)[/yellow]"
                )
                stats["ignores"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": False, "statut": "IGNORE",
                    "detail": "Aucune qualification ou corps vide",
                })
                continue

            # CV invalide en envoi réel : on bloque l'envoi sans aucune
            # transition (pas de MX, pas d'envoi) — le prospect reste A_ENVOYER.
            if not dry_run and cv_chemin is None:
                detail_cv = (cv_erreur or "CV PDF invalide")[:120]
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} — "
                    f"BLOQUÉ (CV) : {detail_cv[:60]}[/red]"
                )
                stats["erreurs_cv"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": False, "statut": "BLOQUE_CV", "detail": detail_cv,
                })
                continue

            # Vérification MX
            mx_ok, mx_msg = verifier_mx(email) if email else (False, "Aucun email de contact")
            if not mx_ok:
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} — "
                    f"ERREUR_MX : {mx_msg}[/red]"
                )
                if not dry_run:
                    try:
                        transition(
                            conn, pid, STATUT_ERREUR_MX,
                            note=f"MX: {mx_msg[:200]}", commit=False,
                        )
                        conn.commit()
                    except ValueError as exc:
                        logger.error("Transition ERREUR_MX impossible pour #%s : %s", pid, exc)
                        conn.rollback()
                stats["erreurs_mx"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": False, "statut": "ERREUR_MX", "detail": mx_msg,
                })
                continue

            # --- Mode DRY-RUN : simulation, on s'arrête ici ---
            if dry_run:
                console.print(
                    f"  [{i}/{len(rows)}] [cyan]#{pid} {nom[:30]:<30} <{email}> — "
                    f"MX OK — DRY-RUN (non envoyé)[/cyan]\n"
                    f"           Objet : {sujet[:70]} "
                    f"{'(repli standard)' if objet_replie else ''}— "
                    f"CV : {NOM_CV_PDF} ({cv_chemin or '[red]ABSENT[/red]'})"
                )
                stats["simules"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": True, "statut": "DRY-RUN",
                    "detail": f"Objet: {sujet[:60]}",
                })
                continue

            # --- Mode RÉEL : envoi SMTP ---
            # Vérification quota avant chaque envoi
            dispo = quota_disponible(conn)
            if dispo <= 0:
                console.print(
                    f"[red]Quota journalier atteint ({quota_max}). "
                    f"Arrêt avant le prospect #{pid}.[/red]"
                )
                stats["quota_restant"] = 0
                break
            stats["quota_restant"] = dispo

            # Construction du corps final (corps LLM + pied de mail + signature)
            corps_final = _corps_final(corps, cfg.env.email_signature)
            body_hash = _hash_body(corps_final)

            # Construction du message (CV PDF validé avant la boucle)
            try:
                msg = _construire_email(
                    cfg.env.email_from, email, sujet, corps_final, cv_path=cv_chemin
                )
            except OSError as exc:
                # Lecture du CV impossible (droits, disque) : on bloque l'envoi,
                # aucune transition — le prospect reste A_ENVOYER.
                detail_cv = f"CV illisible : {type(exc).__name__}: {exc}"[:120]
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} — "
                    f"BLOQUÉ (CV) : {detail_cv[:60]}[/red]"
                )
                stats["erreurs_cv"] += 1
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": True, "statut": "BLOQUE_CV", "detail": detail_cv,
                })
                continue
            message_id = msg["Message-ID"]

            # Envoi SMTP
            ok, msg_id_ret, err, code = _envoyer_smtp(cfg, msg)

            if ok:
                _inserer_envoi(
                    conn, pid, sujet, body_hash, msg_id_ret, "ENVOYE",
                    erreur=None, commit=False,
                )
                incrementer_quota(conn, 1)
                transition(conn, pid, STATUT_ENVOYE, commit=False)
                # Message-ID de référence : sert de parent In-Reply-To/References
                # pour la relance filée (cf. envoyer_relance).
                enregistrer_message_id(pid, msg_id_ret or message_id, conn, commit=False)
                conn.commit()
                stats["envoyes"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [green]#{pid} {nom[:30]:<30} <{email}> — "
                    f"ENVOYE (ok) (quota {quota['count'] + stats['envoyes']}/{quota_max})[/green]"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": True, "statut": "ENVOYE",
                    "detail": f"Message-ID: {msg_id_ret}",
                })
            elif _est_bounce(code):
                _inserer_envoi(
                    conn, pid, sujet, body_hash, msg_id_ret, "BOUNCE",
                    erreur=err, commit=False,
                )
                incrementer_quota(conn, 1)
                transition(conn, pid, STATUT_BOUNCE, note=f"SMTP {code}: {err[:200]}", commit=False)
                conn.commit()
                stats["bounces"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [red]#{pid} {nom[:30]:<30} <{email}> — "
                    f"BOUNCE (SMTP {code}) : {err[:60]}[/red]"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": True, "statut": "BOUNCE",
                    "detail": f"SMTP {code}: {err[:60]}",
                })
            else:
                # Erreur temporaire (4xx, réseau, timeout) : on laisse en A_ENVOYER
                # pour un retry futur. On journalise dans envois sans transition.
                _inserer_envoi(
                    conn, pid, sujet, body_hash, msg_id_ret, "ERREUR_ENVOI",
                    erreur=err, commit=True,
                )
                stats["erreurs_smtp"] += 1
                console.print(
                    f"  [{i}/{len(rows)}] [yellow]#{pid} {nom[:30]:<30} <{email}> — "
                    f"ERREUR_ENVOI (retry possible) : {err[:60]}[/yellow]"
                )
                stats["detail"].append({
                    "prospect_id": pid, "nom": nom, "email": email,
                    "mx_ok": True, "statut": "ERREUR_ENVOI",
                    "detail": err[:60],
                })

            # Pause aléatoire entre deux envois (pas après le dernier)
            if i < len(rows) and stats["envoyes"] + stats["bounces"] < len(rows):
                dispo = quota_disponible(conn)
                if dispo <= 0:
                    break
                pause = _pause_aleatoire(cfg.envoi.delay_min_sec, cfg.envoi.delay_max_sec)
                console.print(f"  [dim]Pause {pause}s avant le prochain envoi...[/dim]")
                time.sleep(pause)

        stats["quota_restant"] = quota_disponible(conn)
        _afficher_resume(stats, dry_run)
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Boucle de relances filées
# ---------------------------------------------------------------------------
def _afficher_resume_relances(stats: dict[str, Any], dry_run: bool) -> None:
    """Tableau récapitulatif rich de la campagne de relances."""
    mode = "[yellow]DRY-RUN[/yellow]" if dry_run else "[green]ENVOI RÉEL[/green]"
    table = Table(title=f"Relances SMTP — Résumé ({mode})", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", justify="right", style="green")
    table.add_row("Prospects vus", str(stats["vus"]))
    table.add_row("Relancés (RELANCE)", str(stats["relances"]))
    table.add_row("Relances simulées (dry-run)", str(stats["simulees"]))
    table.add_row("Bounces (BOUNCE)", str(stats["bounces"]))
    table.add_row("Erreurs SMTP", str(stats["erreurs_smtp"]))
    table.add_row("Bloqués (garde-fous)", str(stats["bloques"]))
    table.add_row("Quota restant", str(stats["quota_restant"]))
    console.print()
    console.print(table)

    if stats["detail"]:
        t2 = Table(title="Détail par prospect", show_lines=False)
        t2.add_column("ID", justify="right", style="cyan")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Email", style="blue")
        t2.add_column("Statut", style="yellow")
        t2.add_column("Détail")
        for d in stats["detail"]:
            couleur = {
                "ENVOYE": "green",
                "DRY-RUN": "cyan",
                "BOUNCE": "red",
                "ERREUR_ENVOI": "yellow",
                "BLOQUE": "white",
            }.get(d["statut"], "white")
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:30],
                d["email"] or "(aucun)",
                f"[{couleur}]{d['statut']}[/{couleur}]",
                (d["motif"] or "")[:70],
            )
        console.print(t2)
    console.print()


def run_relances(
    limit: int = 50, dry_run: bool = True, ignore_schedule: bool = False
) -> dict[str, Any]:
    """Boucle de relances filées des prospects ``ENVOYE``/``RELANCE``.

    Mêmes garde-fous que :func:`run_sender` : dry-run par défaut, quota
    journalier, créneau ``[envoi] send_days`` + horaires (levé par
    ``--ignore-schedule``), CV PDF obligatoire en envoi réel, comptes protégés
    jamais relancés, plafond ``[relance] max_relances``, fenêtre
    J+``relance_min_days``..J+``relance_max_days``, jamais si ``opt_out = 1``
    ou statut ``REPONDU``/terminal. Toute transition passe par
    :func:`prospection.db.transition`.
    """
    cfg = get_config()
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "vus": 0,
        "relances": 0,
        "simulees": 0,
        "bloques": 0,
        "bounces": 0,
        "erreurs_smtp": 0,
        "erreurs_mx": 0,
        "erreurs_cv": 0,
        "quota_restant": 0,
        "creneau": None,
        "detail": [],
    }

    try:
        rows = _lire_prospects_a_relancer(conn, limit)
        if not rows:
            console.print(
                "[yellow]Aucun prospect relançable (statut ENVOYE/RELANCE, "
                "opt_out = 0).[/yellow]"
            )
            return stats

        ok_creneau, motif_creneau = _dans_creneau(cfg)
        stats["creneau"] = {
            "ok": ok_creneau,
            "motif": motif_creneau,
            "ignore": ignore_schedule,
        }
        if not ok_creneau:
            if ignore_schedule:
                console.print(
                    f"[yellow]Créneau ignoré (--ignore-schedule) : {motif_creneau}[/yellow]"
                )
            elif dry_run:
                console.print(
                    f"[yellow]Avertissement (dry-run) : {motif_creneau} — "
                    f"la relance réelle serait refusée.[/yellow]"
                )
            else:
                console.print(
                    f"[red bold]Hors créneau d'envoi : {motif_creneau}[/red bold]\n"
                    f"[yellow]Relances réelles refusées — aucune écriture en base. "
                    f"Flag --ignore-schedule pour une sortie exceptionnelle.[/yellow]"
                )
                return stats

        quota = quota_aujourdhui(conn)
        dispo = quota_disponible(conn)
        stats["quota_restant"] = dispo
        if dispo <= 0:
            console.print(
                f"[red bold]Quota journalier atteint : {quota['count']}/{quota['quota_max']} "
                f"envois aujourd'hui. Relances stoppées.[/red bold]"
            )
            return stats

        mode_str = (
            "[bold yellow]DRY-RUN[/bold yellow] (simulation, aucun envoi réel)"
            if dry_run
            else f"[bold red]ENVOI RÉEL[/bold red] via {cfg.env.smtp_host}:{cfg.env.smtp_port}"
        )
        console.print(
            f"\n[bold cyan]Relances filées[/bold cyan] — {len(rows)} prospect(s) "
            f"ENVOYE/RELANCE (limit={limit}) — {mode_str}\n"
            f"  Quota : {quota['count']}/{quota['quota_max']} (disponible : {dispo})\n"
            f"  Fenêtre : J+{cfg.relance.relance_min_days}..J+{cfg.relance.relance_max_days} "
            f"— plafond {cfg.relance.max_relances} relance(s)\n"
            f"  Créneau : {_decrire_creneau(cfg)} — {motif_creneau}\n"
        )

        cv_chemin, cv_erreur = _valider_cv(cfg)
        if cv_erreur:
            if dry_run:
                console.print(
                    f"[yellow]Avertissement (dry-run) : {cv_erreur} — "
                    f"la relance réelle serait bloquée.[/yellow]"
                )
            else:
                console.print(
                    f"[red bold]CV PDF invalide : {cv_erreur}[/red bold]\n"
                    f"[yellow]Relances réelles bloquées — aucun statut modifié.[/yellow]"
                )
                return stats

        envoyees = 0
        for i, row in enumerate(rows, 1):
            stats["vus"] += 1
            try:
                resultat = envoyer_relance(
                    conn,
                    row,
                    dry_run=dry_run,
                    cfg=cfg,
                    cv_chemin=cv_chemin,
                    ignorer_creneau=ignore_schedule,
                )
            except Exception as exc:  # jamais d'arrêt de campagne sur un cas isolé
                logger.exception("Échec relance prospect #%s", row.get("prospect_id"))
                resultat = {
                    "prospect_id": row.get("prospect_id"),
                    "nom": row.get("nom"),
                    "email": row.get("email_contact") or "",
                    "statut": "BLOQUE",
                    "motif": f"{type(exc).__name__}: {exc}"[:120],
                    "nb_relances": row.get("nb_relances") or 0,
                    "sujet": None,
                    "message_id": None,
                    "erreur": str(exc),
                }

            statut_resultat = resultat["statut"]
            if statut_resultat == "ENVOYE":
                stats["relances"] += 1
                envoyees += 1
            elif statut_resultat == "DRY-RUN":
                stats["simulees"] += 1
            elif statut_resultat == "BOUNCE":
                stats["bounces"] += 1
            elif statut_resultat == "ERREUR_ENVOI":
                stats["erreurs_smtp"] += 1
            else:
                stats["bloques"] += 1

            stats["detail"].append(resultat)
            couleur = "green" if statut_resultat in ("ENVOYE", "DRY-RUN") else "yellow"
            console.print(
                f"  [{i}/{len(rows)}] [{couleur}]#{resultat['prospect_id']} "
                f"{(resultat['nom'] or '')[:30]:<30} — {statut_resultat} : "
                f"{(resultat['motif'] or '')[:70]}[/{couleur}]"
            )

            if not dry_run and i < len(rows) and quota_disponible(conn) <= 0:
                console.print("[red]Quota journalier atteint — arrêt des relances.[/red]")
                break
            if not dry_run and envoyees and i < len(rows):
                pause = _pause_aleatoire(cfg.envoi.delay_min_sec, cfg.envoi.delay_max_sec)
                console.print(f"  [dim]Pause {pause}s avant la prochaine relance...[/dim]")
                time.sleep(pause)

        stats["quota_restant"] = quota_disponible(conn)
        _afficher_resume_relances(stats, dry_run)
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI Typer (callback unique — pas de sous-commande)
# ---------------------------------------------------------------------------
@app.callback(invoke_without_command=True)
def main(
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de prospects A_ENVOYER à traiter."
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Simule l'envoi sans modifier la base ni toucher au SMTP (défaut : True).",
    ),
    test_connexion: bool = typer.Option(
        False,
        "--test-connexion",
        help="Teste la connexion SMTP (connect + STARTTLS/SSL + login) sans envoyer de mail, puis quitte.",
    ),
    relances: bool = typer.Option(
        False,
        "--relances",
        help="Campagne de relances filées (Re: + In-Reply-To/References) des prospects ENVOYE/RELANCE.",
    ),
    ignore_schedule: bool = typer.Option(
        False,
        "--ignore-schedule",
        help="Sortie exceptionnelle du créneau d'envoi (jours et horaires configurés).",
    ),
) -> None:
    """Envoi SMTP sécurisé des prospects A_ENVOYER (dry-run par défaut).

    Options :
      --limit N            : Traite au plus N prospects (défaut 50).
      --dry-run            : Simulation sans envoi réel (défaut).
      --no-dry-run         : Envoi réel via SMTP.
      --test-connexion     : Teste la connexion SMTP (login sans envoyer) et quitte.
      --relances           : Campagne de relances filées (fenêtre J+7..J+10,
                            plafond max_relances, jamais sur opt_out/REPONDU).
      --ignore-schedule    : Ignore le créneau horaire d'envoi (exception).
    """
    cfg = get_config()

    # --- Mode --test-connexion : vérifie SMTP sans envoyer de mail ---
    if test_connexion:
        use_starttls = _resoudre_protocole_smtp(cfg.env.smtp_port, cfg.envoi.use_starttls)
        console.print(
            f"\n[bold cyan]Test de connexion SMTP[/bold cyan]\n"
            f"  Hôte      : {cfg.env.smtp_host}\n"
            f"  Port      : {cfg.env.smtp_port}\n"
            f"  Protocole : {'STARTTLS' if use_starttls else 'SSL implicite'}\n"
            f"  User      : {cfg.env.smtp_user or '(non configuré)'}\n"
            f"  From      : {cfg.env.email_from or '(non configuré)'}\n"
        )
        ok, err = _tester_connexion_smtp(cfg)
        if ok:
            console.print("[green]✓ Connexion et authentification SMTP réussies.[/green]")
            raise typer.Exit(code=0)
        else:
            console.print(f"[red]✗ Échec de la connexion SMTP : {err}[/red]")
            raise typer.Exit(code=1)

    # --- Mode relances (dry-run par défaut) ---
    if relances:
        stats = run_relances(
            limit=limit, dry_run=dry_run, ignore_schedule=ignore_schedule
        )
        if stats["vus"] == 0:
            raise typer.Exit(code=0)
        if dry_run:
            console.print(
                f"\n[bold yellow]DRY-RUN relances[/bold yellow] — {stats['vus']} prospect(s) "
                f"vu(s), {stats['simulees']} relance(s) simulée(s), "
                f"{stats['bloques']} bloquée(s) (garde-fous)."
            )
        else:
            console.print(
                f"\n[bold green]Relances terminées[/bold green] — "
                f"{stats['relances']} relance(s) envoyée(s), {stats['bounces']} bounce(s), "
                f"{stats['erreurs_smtp']} erreur(s) SMTP, {stats['bloques']} bloquée(s)."
            )
        if stats["bounces"] > 0 or stats["erreurs_smtp"] > 0:
            raise typer.Exit(code=1)
        raise typer.Exit(code=0)

    # --- Mode normal (dry-run ou envoi réel) ---
    stats = run_sender(
        limit=limit, dry_run=dry_run, ignore_schedule=ignore_schedule
    )

    if stats["vus"] == 0:
        raise typer.Exit(code=0)

    total_envoyes = stats["simules"] if dry_run else stats["envoyes"]
    if dry_run:
        console.print(
            f"\n[bold yellow]DRY-RUN terminé[/bold yellow] — {stats['vus']} prospect(s) vu(s), "
            f"{total_envoyes} seraient envoyés (aucune modification de la base)."
        )
    else:
        console.print(
            f"\n[bold green]Envoi terminé[/bold green] — {total_envoyes} envoyé(s), "
            f"{stats['bounces']} bounce(s), {stats['erreurs_mx']} erreur(s) MX, "
            f"{stats['erreurs_smtp']} erreur(s) SMTP, "
            f"{stats['erreurs_cv']} blocage(s) CV."
        )

    if stats["erreurs_mx"] > 0 or stats["erreurs_smtp"] > 0 or stats["erreurs_cv"] > 0:
        raise typer.Exit(code=1)


def cli() -> None:
    """Point d'entrée pour ``python -m prospection.mail.sender``."""
    app()


if __name__ == "__main__":
    app()
