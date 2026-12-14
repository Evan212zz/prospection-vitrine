"""Tests unitaires pour prospection.mail.imap_check (Module 7).

Tests des fonctions pures (détection de bounces, extraction d'emails, matching
de prospects) et de la CLI en mode --dry-run (aucune connexion IMAP réelle).

Utilise des mocks pour imaplib.IMAP4_SSL lors des tests de mode réel.
Aucune connexion IMAP réelle n'est établie.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Tests de _get_imap_config()
# ---------------------------------------------------------------------------
class TestGetImapConfig:
    def test_config_par_defaut(self):
        """La config par défaut utilise imap.gmail.com:993."""
        from prospection.mail.imap_check import _get_imap_config

        # Sauvegarder et nettoyer les variables d'environnement
        old = {
            k: os.environ.pop(k, None)
            for k in ("IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASS")
        }
        try:
            cfg = _get_imap_config()
            assert cfg["host"] == "imap.gmail.com"
            assert cfg["port"] == 993
            # user/password viennent de SMTP_USER/SMTP_PASS (via get_config)
            # ou sont vides si non configurés
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    def test_config_avec_env_vars(self):
        """Les variables IMAP_* prioritaires sur SMTP_*."""
        from prospection.mail.imap_check import _get_imap_config

        old = {
            k: os.environ.pop(k, None)
            for k in ("IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASS")
        }
        try:
            os.environ["IMAP_HOST"] = "imap.test.com"
            os.environ["IMAP_PORT"] = "993"
            os.environ["IMAP_USER"] = "imapuser@test.com"
            os.environ["IMAP_PASS"] = "imappass123"
            cfg = _get_imap_config()
            assert cfg["host"] == "imap.test.com"
            assert cfg["port"] == 993
            assert cfg["user"] == "imapuser@test.com"
            assert cfg["password"] == "imappass123"
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v
                elif k in os.environ:
                    del os.environ[k]
            # Nettoyer les variables de test
            for k in ("IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASS"):
                os.environ.pop(k, None)

    def test_config_repli_smtp(self):
        """Si IMAP_USER n'est pas défini, on utilise SMTP_USER (via get_config)."""
        from prospection.mail.imap_check import _get_imap_config

        old = {
            k: os.environ.pop(k, None)
            for k in ("IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASS")
        }
        try:
            os.environ.pop("IMAP_USER", None)
            os.environ.pop("IMAP_PASS", None)
            cfg = _get_imap_config()
            # user/password viennent de get_config().env.smtp_user/smtp_pass
            # (qui lit SMTP_USER/SMTP_PASS du .env)
            assert isinstance(cfg["user"], str)
            assert isinstance(cfg["password"], str)
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v


# ---------------------------------------------------------------------------
# Tests de _is_bounce()
# ---------------------------------------------------------------------------
class TestIsBounce:
    def test_bounce_mailer_daemon(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification") is True

    def test_bounce_postmaster(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("Postmaster <postmaster@example.com>", "Returned mail") is True

    def test_bounce_subject_dsn(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("someone@example.com", "Delivery Status Notification (Failure)") is True

    def test_bounce_subject_undeliverable(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("bounce@example.com", "Undeliverable: Your message could not be delivered") is True

    def test_bounce_mailbox_full(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("Mail Delivery System <mailer-daemon@isp.fr>", "Boîte aux lettres saturée") is True

    def test_pas_bounce_reponse_normale(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("contact@acme.fr", "Re: Candidature stage") is False

    def test_pas_bounce_email_normal(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("rh@beta.fr", "Votre candidature") is False

    def test_bounce_from_none(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce(None, "Delivery Status Notification") is True

    def test_bounce_subject_none(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("mailer-daemon@example.com", None) is True

    def test_bounce_both_none(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce(None, None) is False

    def test_bounce_no_reply_address(self):
        from prospection.mail.imap_check import _is_bounce

        assert _is_bounce("no-reply@linkedin.com", "You have 1 new message") is True


# ---------------------------------------------------------------------------
# Tests de _extract_emails()
# ---------------------------------------------------------------------------
class TestExtractEmails:
    def test_email_simple(self):
        from prospection.mail.imap_check import _extract_emails

        assert _extract_emails("Contactez-nous à contact@acme.fr") == ["contact@acme.fr"]

    def test_emails_multiples(self):
        from prospection.mail.imap_check import _extract_emails

        result = _extract_emails("Écrivez à a@x.fr ou b@y.com pour plus d'infos")
        assert "a@x.fr" in result
        assert "b@y.com" in result

    def test_email_dans_headers(self):
        from prospection.mail.imap_check import _extract_emails

        result = _extract_emails("From: rh@beta.fr\nTo: me@gmail.com")
        assert "rh@beta.fr" in result
        assert "me@gmail.com" in result

    def test_aucun_email(self):
        from prospection.mail.imap_check import _extract_emails

        assert _extract_emails("Pas d'email ici") == []

    def test_texte_vide(self):
        from prospection.mail.imap_check import _extract_emails

        assert _extract_emails("") == []
        assert _extract_emails(None) == []

    def test_email_avec_subdomain(self):
        from prospection.mail.imap_check import _extract_emails

        result = _extract_emails("Contact: contact@mail.acme.fr")
        assert "contact@mail.acme.fr" in result


# ---------------------------------------------------------------------------
# Tests de _extract_bounce_recipient()
# ---------------------------------------------------------------------------
class TestExtractBounceRecipient:
    def test_dsn_final_recipient(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        body = (
            "Content-Type: message/delivery-status\n\n"
            "Reporting-MTA: dns; googlemail.com\n"
            "Final-Recipient: rfc822;contact@acme.fr\n"
            "Action: failed\n"
            "Status: 5.1.1\n"
        )
        result = _extract_bounce_recipient(body)
        assert result == "contact@acme.fr"

    def test_dsn_original_recipient(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        body = (
            "Original-Recipient: rfc822;rh@beta.fr\n"
            "Action: failed\n"
        )
        result = _extract_bounce_recipient(body)
        assert result == "rh@beta.fr"

    def test_dsn_final_recipient_uppercase(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        body = "FINAL-RECIPIENT: rfc822;CONTACT@ACME.FR\nAction: failed\n"
        result = _extract_bounce_recipient(body)
        assert result == "contact@acme.fr"

    def test_fallback_premier_email(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        body = "The message could not be delivered to john@example.com."
        result = _extract_bounce_recipient(body)
        assert result == "john@example.com"

    def test_body_vide(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        assert _extract_bounce_recipient("") is None
        assert _extract_bounce_recipient(None) is None

    def test_aucun_email_dans_body(self):
        from prospection.mail.imap_check import _extract_bounce_recipient

        body = "Message could not be delivered. No email address found."
        result = _extract_bounce_recipient(body)
        assert result is None


# ---------------------------------------------------------------------------
# Tests de _match_prospect_by_email() et _match_prospect_by_domain()
# ---------------------------------------------------------------------------
class TestMatchProspect:
    def test_match_email_exact(self):
        from prospection.mail.imap_check import _match_prospect_by_email

        email_map = {"contact@acme.fr": 1, "rh@beta.fr": 2}
        assert _match_prospect_by_email("contact@acme.fr", email_map) == 1
        assert _match_prospect_by_email("rh@beta.fr", email_map) == 2

    def test_match_email_case_insensitive(self):
        from prospection.mail.imap_check import _match_prospect_by_email

        email_map = {"contact@acme.fr": 1}
        assert _match_prospect_by_email("CONTACT@ACME.FR", email_map) == 1
        assert _match_prospect_by_email("Contact@Acme.fr", email_map) == 1

    def test_match_email_no_match(self):
        from prospection.mail.imap_check import _match_prospect_by_email

        email_map = {"contact@acme.fr": 1}
        assert _match_prospect_by_email("unknown@other.fr", email_map) is None

    def test_match_email_empty(self):
        from prospection.mail.imap_check import _match_prospect_by_email

        email_map = {"contact@acme.fr": 1}
        assert _match_prospect_by_email("", email_map) is None
        assert _match_prospect_by_email(None, email_map) is None

    def test_match_domain_exact(self):
        from prospection.mail.imap_check import _match_prospect_by_domain

        domain_map = {"acme.fr": [1, 3], "beta.fr": [2]}
        result = _match_prospect_by_domain("john@acme.fr", domain_map)
        assert 1 in result
        assert 3 in result

    def test_match_domain_case_insensitive(self):
        from prospection.mail.imap_check import _match_prospect_by_domain

        domain_map = {"acme.fr": [1]}
        result = _match_prospect_by_domain("John@ACME.FR", domain_map)
        assert result == [1]

    def test_match_domain_no_match(self):
        from prospection.mail.imap_check import _match_prospect_by_domain

        domain_map = {"acme.fr": [1]}
        result = _match_prospect_by_domain("john@other.fr", domain_map)
        assert result == []

    def test_match_domain_from_with_name(self):
        from prospection.mail.imap_check import _match_prospect_by_domain

        domain_map = {"acme.fr": [1]}
        result = _match_prospect_by_domain("John Doe <john@acme.fr>", domain_map)
        assert result == [1]

    def test_match_domain_empty(self):
        from prospection.mail.imap_check import _match_prospect_by_domain

        domain_map = {"acme.fr": [1]}
        assert _match_prospect_by_domain("", domain_map) == []
        assert _match_prospect_by_domain(None, domain_map) == []


# ---------------------------------------------------------------------------
# Tests de _load_prospect_emails() (avec base temporaire)
# ---------------------------------------------------------------------------
class TestLoadProspectEmails:
    def test_load_emails_envoye_et_relance(self, initialized_db: Path):
        """Charge les emails des prospects ENVOYE et RELANCE."""
        from prospection.db import connect, transition
        from prospection.mail.imap_check import _load_prospect_emails

        conn = connect(initialized_db)
        try:
            # Créer une entreprise
            cur = conn.execute(
                "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
                "source) VALUES (?, ?, ?, ?, ?, ?)",
                ("12345678900012", "123456789", "TEST SARL", "6201Z", "SARL", "test"),
            )
            eid = int(cur.lastrowid)

            # Prospect ENVOYE
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "contact@acme.fr"),
            )
            pid1 = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid1, "A_QUALIFIER", commit=False)
            transition(conn, pid1, "QUALIFIE", commit=False)
            transition(conn, pid1, "A_ENVOYER", commit=False)
            transition(conn, pid1, "ENVOYE", commit=False)

            # Prospect RELANCE
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "rh@beta.fr"),
            )
            pid2 = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid2, "A_QUALIFIER", commit=False)
            transition(conn, pid2, "QUALIFIE", commit=False)
            transition(conn, pid2, "A_ENVOYER", commit=False)
            transition(conn, pid2, "ENVOYE", commit=False)
            transition(conn, pid2, "RELANCE", commit=False)

            # Prospect QUALIFIE (ne doit PAS être chargé)
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "qualifie@gamma.fr"),
            )
            pid3 = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid3, "A_QUALIFIER", commit=False)
            transition(conn, pid3, "QUALIFIE", commit=False)

            conn.commit()

            email_map, domain_map = _load_prospect_emails(conn)
            assert "contact@acme.fr" in email_map
            assert "rh@beta.fr" in email_map
            assert "qualifie@gamma.fr" not in email_map
            assert "acme.fr" in domain_map
            assert "beta.fr" in domain_map
            assert "gamma.fr" not in domain_map
        finally:
            conn.close()

    def test_load_emails_empty(self, initialized_db: Path):
        """Aucun prospect ENVOYE/RELANCE -> maps vides."""
        from prospection.db import connect
        from prospection.mail.imap_check import _load_prospect_emails

        conn = connect(initialized_db)
        try:
            email_map, domain_map = _load_prospect_emails(conn)
            assert email_map == {}
            assert domain_map == {}
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Tests de _process_message()
# ---------------------------------------------------------------------------
class TestProcessMessage:
    def test_bounce_avec_prospect_match(self):
        """Un bounce dont le destinataire correspond à un prospect ENVOYE."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
            "to": "contact@acme.fr",
            "subject": "Delivery Status Notification (Failure)",
            "body": "Final-Recipient: rfc822;contact@acme.fr\nAction: failed\nStatus: 5.1.1",
            "date": "Mon, 1 Jan 2026 10:00:00 +0100",
            "message_id": "<bounce123@googlemail.com>",
        }
        result = _process_message(msg, email_map, domain_map)
        assert result["type"] == "bounce"
        assert result["prospect_id"] == 42
        assert result["email"] == "contact@acme.fr"

    def test_bounce_sans_prospect_match(self):
        """Un bounce dont le destinataire ne correspond à aucun prospect."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
            "to": "unknown@other.fr",
            "subject": "Delivery Status Notification (Failure)",
            "body": "Final-Recipient: rfc822;unknown@other.fr\nAction: failed",
            "date": "",
            "message_id": "",
        }
        result = _process_message(msg, email_map, domain_map)
        assert result["type"] == "bounce"
        assert result["prospect_id"] is None

    def test_reponse_par_email_exact(self):
        """Une réponse dont l'expéditeur correspond à un prospect ENVOYE."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "Contact ACME <contact@acme.fr>",
            "to": "me@gmail.com",
            "subject": "Re: Candidature stage",
            "body": "Bonjour, nous avons bien reçu votre candidature.",
            "date": "Mon, 1 Jan 2026 10:00:00 +0100",
            "message_id": "<reply123@acme.fr>",
        }
        result = _process_message(msg, email_map, domain_map)
        assert result["type"] == "reponse"
        assert result["prospect_id"] == 42
        assert "contact@acme.fr" in result["email"]

    def test_reponse_par_domaine(self):
        """Une réponse dont le domaine correspond à un prospect ENVOYE."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "RH <rh@acme.fr>",
            "to": "me@gmail.com",
            "subject": "Re: Votre candidature",
            "body": "Bonjour, merci pour votre candidature.",
            "date": "",
            "message_id": "",
        }
        result = _process_message(msg, email_map, domain_map)
        assert result["type"] == "reponse"
        assert result["prospect_id"] == 42
        assert "rh@acme.fr" in result["email"]

    def test_message_ignore(self):
        """Un message qui n'est ni un bounce ni une réponse de prospect."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "newsletter@spotify.com",
            "to": "me@gmail.com",
            "subject": "Your weekly playlist",
            "body": "Check out your new playlist!",
            "date": "",
            "message_id": "",
        }
        result = _process_message(msg, email_map, domain_map)
        assert result["type"] == "ignore"
        assert result["prospect_id"] is None

    def test_bounce_prioritaire_sur_reponse(self):
        """Si un message est à la fois un bounce et provient d'un prospect, c'est un bounce."""
        from prospection.mail.imap_check import _process_message

        email_map = {"contact@acme.fr": 42}
        domain_map = {"acme.fr": [42]}
        msg = {
            "from": "mailer-daemon@acme.fr",
            "to": "me@gmail.com",
            "subject": "Delivery Status Notification",
            "body": "Final-Recipient: rfc822;contact@acme.fr",
            "date": "",
            "message_id": "",
        }
        result = _process_message(msg, email_map, domain_map)
        # Le bounce est détecté en premier (from contient mailer-daemon)
        assert result["type"] == "bounce"


# ---------------------------------------------------------------------------
# Tests de _parse_message() et _get_text_body()
# ---------------------------------------------------------------------------
class TestParseMessage:
    def test_parse_message_simple(self):
        """Parse un message email simple (text/plain)."""
        from prospection.mail.imap_check import _parse_message

        raw = (
            b"From: contact@acme.fr\r\n"
            b"To: me@gmail.com\r\n"
            b"Subject: Re: Candidature\r\n"
            b"Date: Mon, 1 Jan 2026 10:00:00 +0100\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Bonjour, merci pour votre candidature."
        )
        msg = _parse_message(raw)
        assert msg["from"] == "contact@acme.fr"
        assert msg["to"] == "me@gmail.com"
        assert msg["subject"] == "Re: Candidature"
        assert "Bonjour" in msg["body"]

    def test_parse_message_multipart(self):
        """Parse un message multipart (text/plain + text/html)."""
        from prospection.mail.imap_check import _parse_message

        raw = (
            b"From: mailer-daemon@example.com\r\n"
            b"To: me@gmail.com\r\n"
            b"Subject: Delivery Status Notification\r\n"
            b'MIME-Version: 1.0\r\n'
            b'Content-Type: multipart/alternative; boundary="boundary123"\r\n'
            b"\r\n"
            b"--boundary123\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Final-Recipient: rfc822;contact@acme.fr\r\n"
            b"Action: failed\r\n"
            b"\r\n"
            b"--boundary123\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            b"\r\n"
            b"<p>Delivery failed</p>\r\n"
            b"--boundary123--\r\n"
        )
        msg = _parse_message(raw)
        assert msg["from"] == "mailer-daemon@example.com"
        assert msg["subject"] == "Delivery Status Notification"
        assert "Final-Recipient" in msg["body"]
        assert "contact@acme.fr" in msg["body"]

    def test_get_text_body_plain(self):
        """Extrait le corps text/plain d'un message simple."""
        from prospection.mail.imap_check import _get_text_body
        import email

        msg = email.message_from_string(
            "From: test@test.fr\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "\r\n"
            "Hello, this is the body."
        )
        body = _get_text_body(msg)
        assert "Hello, this is the body." in body

    def test_get_text_body_multipart(self):
        """Extrait le corps text/plain d'un message multipart."""
        from prospection.mail.imap_check import _get_text_body
        import email

        raw = (
            "From: test@test.fr\r\n"
            'Content-Type: multipart/alternative; boundary="b"\r\n'
            "\r\n"
            "--b\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "\r\n"
            "Plain text body.\r\n"
            "--b\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "\r\n"
            "<p>HTML body</p>\r\n"
            "--b--\r\n"
        )
        msg = email.message_from_string(raw)
        body = _get_text_body(msg)
        assert "Plain text body." in body

    def test_get_text_body_empty(self):
        """Retourne une chaîne vide si pas de corps text/plain."""
        from prospection.mail.imap_check import _get_text_body
        import email

        msg = email.message_from_string(
            "From: test@test.fr\r\n"
            "Content-Type: text/html\r\n"
            "\r\n"
            "<p>HTML only</p>"
        )
        body = _get_text_body(msg)
        assert body == ""


# ---------------------------------------------------------------------------
# Tests de run_imap_check() en mode dry-run
# ---------------------------------------------------------------------------
class TestRunImapCheckDryRun:
    def test_dry_run_aucune_connexion(self, initialized_db: Path):
        """En mode dry-run, aucune connexion IMAP n'est établie."""
        from prospection.mail.imap_check import run_imap_check

        stats = run_imap_check(dry_run=True, limit=10, since_days=7, db_path=initialized_db)
        assert stats["dry_run"] is True
        assert stats["total"] == 0
        assert stats["bounces"] == 0
        assert stats["reponses"] == 0
        assert stats["erreurs"] == 0

    def test_dry_run_avec_prospects(self, initialized_db: Path):
        """En mode dry-run, affiche les prospects ENVOYE/RELANCE surveillés."""
        from prospection.db import connect, transition
        from prospection.mail.imap_check import run_imap_check

        conn = connect(initialized_db)
        try:
            cur = conn.execute(
                "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("11111111100011", "111111111", "TEST IMAP SARL", "6201Z", "SARL", "test"),
            )
            eid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "contact@test-imap.fr"),
            )
            pid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid, "A_QUALIFIER", commit=False)
            transition(conn, pid, "QUALIFIE", commit=False)
            transition(conn, pid, "A_ENVOYER", commit=False)
            transition(conn, pid, "ENVOYE", commit=False)
            conn.commit()
        finally:
            conn.close()

        stats = run_imap_check(dry_run=True, limit=10, since_days=7, db_path=initialized_db)
        assert stats["dry_run"] is True
        assert stats["prospects_surveilles"] == 1


# ---------------------------------------------------------------------------
# Tests de run_imap_check() en mode réel (avec mock IMAP)
# ---------------------------------------------------------------------------
class TestRunImapCheckReal:
    """Tests du mode réel avec un mock de imaplib.IMAP4_SSL."""

    def test_mode_sans_credentials(self, initialized_db: Path):
        """En mode réel sans IMAP_USER/IMAP_PASS, retourne une erreur."""
        from prospection.mail.imap_check import run_imap_check

        # S'assurer qu'aucun credential IMAP/SMTP n'est disponible
        old = {
            k: os.environ.pop(k, None)
            for k in ("IMAP_USER", "IMAP_PASS", "SMTP_USER", "SMTP_PASS")
        }
        try:
            # get_config() est caché, donc SMTP_USER/SMTP_PASS vient du .env
            # On ne peut pas facilement mocker get_config, mais on peut mocker
            # _get_imap_config pour retourner des credentials vides
            with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg:
                mock_cfg.return_value = {
                    "host": "imap.test.com",
                    "port": 993,
                    "user": "",
                    "password": "",
                }
                stats = run_imap_check(dry_run=False, limit=5, since_days=7, db_path=initialized_db)
                assert stats["erreurs"] >= 1
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    def test_mode_avec_mock_imap_bounce(self, initialized_db: Path):
        """Mode réel avec mock IMAP : détecte un bounce et applique la transition BOUNCE."""
        from prospection.db import connect, transition
        from prospection.mail.imap_check import run_imap_check

        # Créer un prospect ENVOYE
        conn = connect(initialized_db)
        try:
            cur = conn.execute(
                "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("22222222200022", "222222222", "MOCK IMAP SARL", "6201Z", "SARL", "test"),
            )
            eid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "bounce@test-mock.fr"),
            )
            pid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid, "A_QUALIFIER", commit=False)
            transition(conn, pid, "QUALIFIE", commit=False)
            transition(conn, pid, "A_ENVOYER", commit=False)
            transition(conn, pid, "ENVOYE", commit=False)
            conn.commit()
        finally:
            conn.close()

        # Mock IMAP
        mock_mail = MagicMock()
        mock_mail.select.return_value = ("OK", [b"1"])
        mock_mail.search.return_value = ("OK", [b"1"])
        # Message de bounce
        raw_bounce = (
            b"From: Mail Delivery Subsystem <mailer-daemon@test.com>\r\n"
            b"To: me@gmail.com\r\n"
            b"Subject: Delivery Status Notification (Failure)\r\n"
            b"Date: Mon, 1 Jan 2026 10:00:00 +0100\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Final-Recipient: rfc822;bounce@test-mock.fr\r\n"
            b"Action: failed\r\n"
            b"Status: 5.1.1\r\n"
        )
        mock_mail.fetch.return_value = ("OK", [(b"1", raw_bounce)])
        mock_mail.logout.return_value = ("OK", [b"BYE"])

        with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg, \
             patch("prospection.mail.imap_check.imaplib.IMAP4_SSL", return_value=mock_mail):
            mock_cfg.return_value = {
                "host": "imap.test.com",
                "port": 993,
                "user": "test@test.com",
                "password": "pass123",
            }
            stats = run_imap_check(dry_run=False, limit=10, since_days=7, db_path=initialized_db)

        assert stats["total"] == 1
        assert stats["bounces"] == 1
        assert stats["reponses"] == 0

        # Vérifier que le prospect est passé en BOUNCE
        from prospection.db import connect as connect2, statut_actuel

        conn = connect2(initialized_db)
        try:
            assert statut_actuel(conn, pid) == "BOUNCE"
        finally:
            conn.close()

    def test_mode_avec_mock_imap_reponse(self, initialized_db: Path):
        """Mode réel avec mock IMAP : détecte une réponse et applique la transition REPONDU."""
        from prospection.db import connect, transition
        from prospection.mail.imap_check import run_imap_check

        # Créer un prospect ENVOYE
        conn = connect(initialized_db)
        try:
            cur = conn.execute(
                "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("33333333300033", "333333333", "REPLY IMAP SARL", "6201Z", "SARL", "test"),
            )
            eid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
                (eid, "CRAWLE", "reponse@test-mock.fr"),
            )
            pid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            transition(conn, pid, "A_QUALIFIER", commit=False)
            transition(conn, pid, "QUALIFIE", commit=False)
            transition(conn, pid, "A_ENVOYER", commit=False)
            transition(conn, pid, "ENVOYE", commit=False)
            conn.commit()
        finally:
            conn.close()

        # Mock IMAP
        mock_mail = MagicMock()
        mock_mail.select.return_value = ("OK", [b"1"])
        mock_mail.search.return_value = ("OK", [b"1"])
        # Message de réponse
        raw_reply = (
            b"From: Contact <reponse@test-mock.fr>\r\n"
            b"To: me@gmail.com\r\n"
            b"Subject: Re: Candidature stage\r\n"
            b"Date: Mon, 1 Jan 2026 10:00:00 +0100\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Bonjour, nous avons bien recu votre candidature."
        )
        mock_mail.fetch.return_value = ("OK", [(b"1", raw_reply)])
        mock_mail.logout.return_value = ("OK", [b"BYE"])

        with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg, \
             patch("prospection.mail.imap_check.imaplib.IMAP4_SSL", return_value=mock_mail):
            mock_cfg.return_value = {
                "host": "imap.test.com",
                "port": 993,
                "user": "test@test.com",
                "password": "pass123",
            }
            stats = run_imap_check(dry_run=False, limit=10, since_days=7, db_path=initialized_db)

        assert stats["total"] == 1
        assert stats["reponses"] == 1
        assert stats["bounces"] == 0

        # Vérifier que le prospect est passé en REPONDU
        from prospection.db import connect as connect2, statut_actuel

        conn = connect2(initialized_db)
        try:
            assert statut_actuel(conn, pid) == "REPONDU"
        finally:
            conn.close()

    def test_mode_avec_mock_imap_ignore(self, initialized_db: Path):
        """Mode réel avec mock IMAP : message ignoré (ni bounce ni réponse de prospect)."""
        from prospection.mail.imap_check import run_imap_check

        # Mock IMAP avec un message qui n'est ni un bounce ni une réponse
        mock_mail = MagicMock()
        mock_mail.select.return_value = ("OK", [b"1"])
        mock_mail.search.return_value = ("OK", [b"1"])
        raw_ignore = (
            b"From: newsletter@spotify.com\r\n"
            b"To: me@gmail.com\r\n"
            b"Subject: Your weekly playlist\r\n"
            b"Date: Mon, 1 Jan 2026 10:00:00 +0100\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Check out your new playlist!"
        )
        mock_mail.fetch.return_value = ("OK", [(b"1", raw_ignore)])
        mock_mail.logout.return_value = ("OK", [b"BYE"])

        with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg, \
             patch("prospection.mail.imap_check.imaplib.IMAP4_SSL", return_value=mock_mail):
            mock_cfg.return_value = {
                "host": "imap.test.com",
                "port": 993,
                "user": "test@test.com",
                "password": "pass123",
            }
            stats = run_imap_check(dry_run=False, limit=10, since_days=7, db_path=initialized_db)

        assert stats["total"] == 1
        assert stats["ignores"] == 1
        assert stats["bounces"] == 0
        assert stats["reponses"] == 0

    def test_mode_avec_mock_imap_aucun_message(self, initialized_db: Path):
        """Mode réel avec mock IMAP :aucun message trouvé."""
        from prospection.mail.imap_check import run_imap_check

        mock_mail = MagicMock()
        mock_mail.select.return_value = ("OK", [b"0"])
        mock_mail.search.return_value = ("OK", [b""])
        mock_mail.logout.return_value = ("OK", [b"BYE"])

        with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg, \
             patch("prospection.mail.imap_check.imaplib.IMAP4_SSL", return_value=mock_mail):
            mock_cfg.return_value = {
                "host": "imap.test.com",
                "port": 993,
                "user": "test@test.com",
                "password": "pass123",
            }
            stats = run_imap_check(dry_run=False, limit=10, since_days=7, db_path=initialized_db)

        assert stats["total"] == 0
        assert stats["bounces"] == 0
        assert stats["reponses"] == 0


# ---------------------------------------------------------------------------
# Tests de la CLI (dry-run par défaut)
# ---------------------------------------------------------------------------
class TestCLI:
    def test_cli_dry_run_par_defaut(self, initialized_db: Path):
        """La CLI s'exécute en dry-run par défaut (aucune connexion IMAP)."""
        from typer.testing import CliRunner
        from prospection.mail.imap_check import app

        runner = CliRunner()
        result = runner.invoke(app, ["--db", str(initialized_db)])
        assert result.exit_code == 0
        assert "DRY-RUN" in result.output or "dry-run" in result.output.lower()

    def test_cli_dry_run_explicit(self, initialized_db: Path):
        """La CLI avec --dry-run explicite ne fait aucune connexion IMAP."""
        from typer.testing import CliRunner
        from prospection.mail.imap_check import app

        runner = CliRunner()
        result = runner.invoke(app, ["--dry-run", "--db", str(initialized_db)])
        assert result.exit_code == 0
        assert "DRY-RUN" in result.output or "dry-run" in result.output.lower()

    def test_cli_no_dry_run_sans_credentials(self, initialized_db: Path):
        """La CLI avec --no-dry-run sans credentials IMAP retourne une erreur."""
        from typer.testing import CliRunner
        from prospection.mail.imap_check import app

        with patch("prospection.mail.imap_check._get_imap_config") as mock_cfg:
            mock_cfg.return_value = {
                "host": "imap.test.com",
                "port": 993,
                "user": "",
                "password": "",
            }
            runner = CliRunner()
            result = runner.invoke(app, ["--no-dry-run", "--db", str(initialized_db)])
            # Doit retourner un code d'erreur (credentials manquants)
            assert result.exit_code != 0 or "non configuré" in result.output
