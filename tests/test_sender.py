"""Tests unitaires pour prospection.mail.sender (fonctions pures + SMTP).

Tests des fonctions pures : _extraire_mail, _hash_body, _domaine_from,
_extraire_code_smtp, _est_bounce, _construire_email.
Tests SMTP (mockés) : _resoudre_protocole_smtp, _tester_connexion_smtp.

Aucun acces reseau ni base de donnees (smtplib mocké).
"""
from __future__ import annotations

from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import smtplib

from prospection.mail.sender import (
    _construire_email,
    _domaine_from,
    _est_bounce,
    _extraire_code_smtp,
    _extraire_mail,
    _hash_body,
    _resoudre_protocole_smtp,
    _tester_connexion_smtp,
)


# ---------------------------------------------------------------------------
# _extraire_mail
# ---------------------------------------------------------------------------
class TestExtraireMail:
    """Tests de la fonction _extraire_mail."""

    def test_json_valide_complet(self):
        json_raw = '{"objet": "Objet test", "corps_mail": "Corps test", "besoin_detecte": "Besoin", "score_pertinence": 85}'
        result = _extraire_mail(json_raw)
        assert result["objet"] == "Objet test"
        assert result["corps_mail"] == "Corps test"
        assert result["besoin_detecte"] == "Besoin"
        assert result["score_pertinence"] == 85

    def test_json_none(self):
        result = _extraire_mail(None)
        assert result["objet"] == "(aucun)"
        assert result["corps_mail"] == ""
        assert result["besoin_detecte"] == ""
        assert result["score_pertinence"] is None

    def test_json_vide(self):
        result = _extraire_mail("")
        assert result["objet"] == "(aucun)"
        assert result["corps_mail"] == ""

    def test_json_invalide(self):
        result = _extraire_mail("pas du json")
        assert result["objet"] == "(invalide)"
        assert result["corps_mail"] == ""

    def test_json_non_dict(self):
        """Un JSON qui est une liste ou un string retourne (invalide)."""
        result = _extraire_mail('["pas", "un", "dict"]')
        assert result["objet"] == "(invalide)"

    def test_json_champs_manquants(self):
        """Les champs manquants ont des valeurs par defaut."""
        json_raw = '{"objet": "Objet"}'
        result = _extraire_mail(json_raw)
        assert result["objet"] == "Objet"
        assert result["corps_mail"] == ""
        assert result["besoin_detecte"] == ""
        assert result["score_pertinence"] is None

    def test_json_score_string(self):
        """Le score en string est conserve tel quel."""
        json_raw = '{"objet": "O", "corps_mail": "C", "besoin_detecte": "B", "score_pertinence": "75"}'
        result = _extraire_mail(json_raw)
        assert result["score_pertinence"] == "75"

    def test_json_champs_non_string(self):
        """Les champs non-string sont convertis en string."""
        json_raw = '{"objet": 42, "corps_mail": true, "besoin_detecte": null}'
        result = _extraire_mail(json_raw)
        assert result["objet"] == "42"
        assert result["corps_mail"] == "True"
        assert result["besoin_detecte"] == "None"


# ---------------------------------------------------------------------------
# _hash_body
# ---------------------------------------------------------------------------
class TestHashBody:
    """Tests de la fonction _hash_body (SHA-256)."""

    def test_hash_format(self):
        """Le hash est un hex SHA-256 de 64 caracteres."""
        h = _hash_body("corps du mail")
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)

    def test_hash_deterministe(self):
        """Meme contenu -> meme hash."""
        assert _hash_body("test") == _hash_body("test")

    def test_hash_contenus_differents(self):
        """Contenus differents -> hashes differents."""
        assert _hash_body("a") != _hash_body("b")

    def test_hash_vide(self):
        """Hash d'une chaine vide."""
        h = _hash_body("")
        assert h == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    def test_hash_unicode(self):
        """Hash d'un contenu Unicode (accents, emojis)."""
        h = _hash_body("Café ☕ éàè")
        assert len(h) == 64

    def test_hash_hello_world(self):
        """Test vector connu : SHA-256('hello world')."""
        assert _hash_body("hello world") == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"


# ---------------------------------------------------------------------------
# _domaine_from
# ---------------------------------------------------------------------------
class TestDomaineFrom:
    """Tests de la fonction _domaine_from."""

    def test_email_simple(self):
        assert _domaine_from("alex.martin@gmail.com") == "gmail.com"

    def test_email_avec_nom(self):
        """Le format 'Nom <email@domaine>' est gere via parseaddr."""
        assert _domaine_from("Alex <alex.martin@gmail.com>") == "gmail.com"

    def test_email_avec_nom_complet(self):
        """Le format 'Prenom Nom <email@domaine>' est gere."""
        assert _domaine_from("Alex Martin <alex.martin@gmail.com>") == "gmail.com"

    def test_email_sous_domaine(self):
        """Les sous-domaines sont conserves (pour le Message-ID)."""
        assert _domaine_from("contact@mail.koralix.fr") == "mail.koralix.fr"

    def test_email_majuscules(self):
        assert _domaine_from("contact@KORALIX.FR") == "koralix.fr"

    def test_email_sans_arobase(self):
        """Un email sans @ retourne 'localhost'."""
        assert _domaine_from("pasdarobase") == "localhost"

    def test_email_vide(self):
        assert _domaine_from("") == "localhost"

    def test_email_none(self):
        assert _domaine_from(None) == "localhost"

    def test_email_avec_espaces(self):
        """Les espaces sont retires par strip()."""
        assert _domaine_from("contact@koralix.fr  ") == "koralix.fr"

    def test_email_avec_chevrons_seulement(self):
        """Le format '<email@domaine>' est gere."""
        assert _domaine_from("<contact@koralix.fr>") == "koralix.fr"


# ---------------------------------------------------------------------------
# _extraire_code_smtp
# ---------------------------------------------------------------------------
class TestExtraireCodeSmtp:
    """Tests de la fonction _extraire_code_smtp."""

    def test_attr_smtp_code_direct(self):
        """Un exception avec smtp_code attribut retourne le code."""

        class FakeExc(Exception):
            smtp_code = 550

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) == 550

    def test_attr_smtp_code_string(self):
        """Un smtp_code en string est converti en int."""

        class FakeExc(Exception):
            smtp_code = "552"

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) == 552

    def test_attr_smtp_code_invalide(self):
        """Un smtp_code non-convertible retourne None."""

        class FakeExc(Exception):
            smtp_code = "abc"

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) is None

    def test_attr_smtp_code_none(self):
        """Un smtp_code None retourne None."""

        class FakeExc(Exception):
            smtp_code = None

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) is None

    def test_sans_attr_smtp_code(self):
        """Une exception sans smtp_code retourne None."""

        class FakeExc(Exception):
            pass

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) is None

    def test_recipients_dict(self):
        """Un attribut recipients (dict) avec codes est utilise."""

        class FakeExc(Exception):
            recipients = {"addr@example.fr": (550, "User unknown")}

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) == 550

    def test_recipients_dict_multiple(self):
        """Le premier code valide du dict recipients est retourne."""

        class FakeExc(Exception):
            recipients = {
                "addr1@example.fr": (None, ""),
                "addr2@example.fr": (551, "User unknown"),
                "addr3@example.fr": (552, "Mailbox full"),
            }

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) == 551

    def test_recipients_non_dict(self):
        """Un recipients non-dict est ignore."""

        class FakeExc(Exception):
            recipients = ["addr@example.fr"]

        exc = FakeExc("test")
        assert _extraire_code_smtp(exc) is None


# ---------------------------------------------------------------------------
# _est_bounce
# ---------------------------------------------------------------------------
class TestEstBounce:
    """Tests de la fonction _est_bounce."""

    def test_code_550_bounce(self):
        assert _est_bounce(550) is True

    def test_code_551_bounce(self):
        assert _est_bounce(551) is True

    def test_code_599_bounce(self):
        assert _est_bounce(599) is True

    def test_code_500_bounce(self):
        assert _est_bounce(500) is True

    def test_code_450_non_bounce(self):
        """Un code 4xx est temporaire, pas un bounce."""
        assert _est_bounce(450) is False

    def test_code_451_non_bounce(self):
        assert _est_bounce(451) is False

    def test_code_250_non_bounce(self):
        """Un code 2xx est un succes, pas un bounce."""
        assert _est_bounce(250) is False

    def test_code_none_non_bounce(self):
        assert _est_bounce(None) is False

    def test_code_499_non_bounce(self):
        assert _est_bounce(499) is False

    def test_code_600_non_bounce(self):
        """Un code >= 600 n'est pas un bounce (hors plage 500-599)."""
        assert _est_bounce(600) is False


# ---------------------------------------------------------------------------
# _construire_email
# ---------------------------------------------------------------------------
class TestConstruireEmail:
    """Tests de la fonction _construire_email."""

    def test_email_headers_base(self):
        """L'email a les headers From, To, Subject, Date, Message-ID."""
        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@koralix.fr",
            "Objet test",
            "Corps du mail",
        )
        assert isinstance(msg, EmailMessage)
        assert msg["From"] == "alex.martin@gmail.com"
        assert msg["To"] == "contact@koralix.fr"
        assert msg["Subject"] == "Objet test"
        assert msg["Date"] is not None
        assert msg["Message-ID"] is not None

    def test_email_corps(self):
        """Le corps est defini."""
        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@koralix.fr",
            "Objet",
            "Corps du mail test",
        )
        content = msg.get_content()
        assert "Corps du mail test" in content

    def test_email_message_id_personnalise(self):
        """Un Message-ID personnalise est utilise."""
        custom_id = "<custom@exemple.fr>"
        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@koralix.fr",
            "Objet",
            "Corps",
            message_id=custom_id,
        )
        assert msg["Message-ID"] == custom_id

    def test_email_message_id_auto(self):
        """Sans Message-ID, un ID auto est genere avec le domaine de l'expediteur."""
        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@koralix.fr",
            "Objet",
            "Corps",
        )
        msg_id = msg["Message-ID"]
        assert msg_id is not None
        assert "gmail.com" in msg_id

    def test_email_message_id_auto_domaine(self):
        """Le Message-ID auto utilise le domaine de l'expediteur."""
        msg = _construire_email(
            "contact@koralix.fr",
            "destinataire@exemple.fr",
            "Objet",
            "Corps",
        )
        msg_id = msg["Message-ID"]
        assert msg_id is not None
        assert "koralix.fr" in msg_id

    def test_email_unicode(self):
        """L'email supporte les caracteres Unicode (accents)."""
        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@koralix.fr",
            "Objet avec accents éàè",
            "Corps avec accents : éàèùç ☕",
        )
        assert msg["Subject"] == "Objet avec accents éàè"
        content = msg.get_content()
        assert "éàèùç" in content


# ---------------------------------------------------------------------------
# _resoudre_protocole_smtp
# ---------------------------------------------------------------------------
class TestResoudreProtocoleSmtp:
    """Tests de la fonction _resoudre_protocole_smtp.

    Vérifie la cohérence port/protocole :
      - 587 → STARTTLS (True)
      - 465 → SSL implicite (False)
      - autre → respecte la config use_starttls
    """

    def test_port_587_starttls_true(self):
        """Port 587 → STARTTLS quelle que soit la config."""
        assert _resoudre_protocole_smtp(587, True) is True

    def test_port_587_starttls_false_corrige(self):
        """Port 587 + use_starttls=False → corrigé en True (STARTTLS).

        Cas typique : .env a SMTP_PORT=587 mais config.toml a use_starttls=false.
        """
        assert _resoudre_protocole_smtp(587, False) is True

    def test_port_465_ssl_false(self):
        """Port 465 → SSL implicite quelle que soit la config."""
        assert _resoudre_protocole_smtp(465, False) is False

    def test_port_465_starttls_true_corrige(self):
        """Port 465 + use_starttls=True → corrigé en False (SSL implicite).

        Cas typique : .env a SMTP_PORT=465 mais config.toml a use_starttls=true.
        """
        assert _resoudre_protocole_smtp(465, True) is False

    def test_port_25_respecte_config_true(self):
        """Port 25 + use_starttls=True → True (STARTTLS)."""
        assert _resoudre_protocole_smtp(25, True) is True

    def test_port_25_respecte_config_false(self):
        """Port 25 + use_starttls=False → False (pas de STARTTLS)."""
        assert _resoudre_protocole_smtp(25, False) is False

    def test_port_2525_respecte_config_true(self):
        """Port 2525 + use_starttls=True → True."""
        assert _resoudre_protocole_smtp(2525, True) is True

    def test_port_2525_respecte_config_false(self):
        """Port 2525 + use_starttls=False → False."""
        assert _resoudre_protocole_smtp(2525, False) is False


# ---------------------------------------------------------------------------
# _tester_connexion_smtp (mockés — aucun accès réseau)
# ---------------------------------------------------------------------------
def _mock_cfg_smtp(
    host: str = "smtp.gmail.com",
    port: int = 587,
    user: str = "user@gmail.com",
    password: str = "app_password",
    use_starttls: bool = True,
) -> MagicMock:
    """Crée un mock de cfg avec les attributs smtp_* et envoi.use_starttls."""
    cfg = MagicMock()
    cfg.env.smtp_host = host
    cfg.env.smtp_port = port
    cfg.env.smtp_user = user
    cfg.env.smtp_pass = password
    cfg.envoi.use_starttls = use_starttls
    return cfg


def _mock_smtp_server(auth_methods: str = "PLAIN LOGIN") -> MagicMock:
    """Crée un mock de serveur SMTP avec esmtp_features configuré.

    Parameters
    ----------
    auth_methods : str
        Les méthodes AUTH supportées (séparées par des espaces), simulées
        dans ``server.esmtp_features['auth']``. Par défaut 'PLAIN LOGIN'.
    """
    server = MagicMock()
    server.esmtp_features = {"auth": auth_methods}
    server.starttls.return_value = (220, b"Ready to start TLS")
    return server


class TestTesterConnexionSmtp:
    """Tests de la fonction _tester_connexion_smtp (smtplib mocké)."""

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_starttls_succes(self, mock_smtp_cls):
        """Connexion STARTTLS réussie : ehlo → starttls → ehlo → auth."""
        server = _mock_smtp_server()
        mock_smtp_cls.return_value.__enter__.return_value = server

        cfg = _mock_cfg_smtp(port=587, use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is True
        assert err is None
        # Vérifie la séquence : ehlo, starttls, ehlo, auth
        assert server.ehlo.call_count == 2
        server.starttls.assert_called_once()
        # _authentifier_smtp utilise server.auth (pas server.login)
        server.auth.assert_called_once()

    @patch("prospection.mail.sender.smtplib.SMTP_SSL")
    def test_ssl_succes(self, mock_smtp_ssl_cls):
        """Connexion SSL implicite (port 465) réussie : ehlo → auth."""
        server = _mock_smtp_server()
        mock_smtp_ssl_cls.return_value.__enter__.return_value = server

        cfg = _mock_cfg_smtp(port=465, use_starttls=False)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is True
        assert err is None
        # SSL : pas de starttls, juste ehlo + auth
        server.ehlo.assert_called_once()
        server.starttls.assert_not_called()
        server.auth.assert_called_once()

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_starttls_succes_sans_auth(self, mock_smtp_cls):
        """Connexion STARTTLS sans user/password (envoi sans auth)."""
        server = _mock_smtp_server()
        mock_smtp_cls.return_value.__enter__.return_value = server

        cfg = _mock_cfg_smtp(user="", password="", use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is True
        assert err is None
        server.auth.assert_not_called()
        server.login.assert_not_called()

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_auth_refusee(self, mock_smtp_cls):
        """SMTPAuthenticationError (535) → retourne (False, message d'auth).

        Simule Gmail qui rejette les credentials avec 535-5.7.8.
        """
        server = _mock_smtp_server()
        mock_smtp_cls.return_value.__enter__.return_value = server
        server.auth.side_effect = smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")

        cfg = _mock_cfg_smtp(use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is False
        assert err is not None
        assert "535" in err or "Auth" in err

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_auth_refusee_fallback_login(self, mock_smtp_cls):
        """Fallback sur server.login() si PLAIN/LOGIN non supportés.

        Vérifie que le fallback server.login() capture aussi SMTPAuthenticationError.
        """
        server = MagicMock()
        server.esmtp_features = {}  # Pas de 'auth' dans esmtp_features
        mock_smtp_cls.return_value.__enter__.return_value = server
        server.starttls.return_value = (220, b"Ready")
        server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Auth failed")

        cfg = _mock_cfg_smtp(use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is False
        assert err is not None
        assert "535" in err or "Auth" in err
        # Le fallback utilise server.login (pas server.auth)
        server.login.assert_called_once()

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_serveur_deconnecte(self, mock_smtp_cls):
        """SMTPServerDisconnected → retourne (False, message de déconnexion)."""
        server = _mock_smtp_server()
        mock_smtp_cls.return_value.__enter__.return_value = server
        server.auth.side_effect = smtplib.SMTPServerDisconnected(
            "Connection unexpectedly closed"
        )

        cfg = _mock_cfg_smtp(use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is False
        assert err is not None
        assert "déconnecté" in err.lower() or "disconnected" in err.lower()

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_starttls_refuse(self, mock_smtp_cls):
        """STARTTLS refusé (code != 220) → retourne (False, message)."""
        server = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = server
        server.starttls.return_value = (502, b"Command not implemented")

        cfg = _mock_cfg_smtp(use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is False
        assert err is not None
        assert "STARTTLS" in err or "502" in err

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_erreur_reseau(self, mock_smtp_cls):
        """OSError (connexion refusée) → retourne (False, message réseau)."""
        mock_smtp_cls.side_effect = OSError("Connection refused")

        cfg = _mock_cfg_smtp(use_starttls=True)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is False
        assert err is not None
        assert "réseau" in err.lower() or "OSError" in err

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_port_465_utilise_ssl(self, mock_smtp_cls):
        """Port 465 → SSL implicite même si use_starttls=True dans la config."""
        with patch("prospection.mail.sender.smtplib.SMTP_SSL") as mock_ssl:
            server = _mock_smtp_server()
            mock_ssl.return_value.__enter__.return_value = server

            cfg = _mock_cfg_smtp(port=465, use_starttls=True)
            ok, err = _tester_connexion_smtp(cfg)

            assert ok is True
            assert err is None
            # SMTP_SSL doit être appelé, pas SMTP
            mock_smtp_cls.assert_not_called()
            mock_ssl.assert_called_once()
            server.auth.assert_called_once()

    @patch("prospection.mail.sender.smtplib.SMTP")
    def test_port_587_utilise_starttls(self, mock_smtp_cls):
        """Port 587 → STARTTLS même si use_starttls=False dans la config."""
        server = _mock_smtp_server()
        mock_smtp_cls.return_value.__enter__.return_value = server

        cfg = _mock_cfg_smtp(port=587, use_starttls=False)
        ok, err = _tester_connexion_smtp(cfg)

        assert ok is True
        assert err is None
        # SMTP (pas SMTP_SSL) doit être appelé pour STARTTLS
        mock_smtp_cls.assert_called_once()
        server.starttls.assert_called_once()
        server.auth.assert_called_once()


# ---------------------------------------------------------------------------
# CV PDF en piece jointe (T3) — _construire_email(cv_path=) et _valider_cv
# Imports locaux : la consigne limite les ajouts a la fin du fichier.
# ---------------------------------------------------------------------------
class TestJointeCv:
    """Tests de la jointe CV PDF (tmp_path, aucun SMTP reel)."""

    def test_jointe_pdf_presente(self, tmp_path):
        """Un CV joint produit une partie application/pdf avec un filename."""
        cv = tmp_path / "CV_Alex_Martin.pdf"
        cv.write_bytes(b"%PDF-1.4\nobjet\ntrailer\n%%EOF")

        msg = _construire_email(
            "alex.martin@gmail.com",
            "contact@exemple.fr",
            "Candidature stage developpement web",
            "Corps du mail",
            cv_path=cv,
        )

        assert msg.is_multipart()
        pdfs = [
            p for p in msg.iter_attachments()
            if p.get_content_type() == "application/pdf"
        ]
        assert len(pdfs) == 1
        assert pdfs[0].get_filename() == "CV_Alex_Martin.pdf"

    def test_cv_absent_retourne_erreur_cv(self, tmp_path):
        """Sans CV_PDF_PATH ni data/cv.pdf -> (None, erreur mentionnant le CV)."""
        from prospection.mail.sender import _valider_cv

        cfg = MagicMock()
        cfg.env.cv_pdf_path = ""
        cfg.data_dir = tmp_path

        chemin, erreur = _valider_cv(cfg)

        assert chemin is None
        assert erreur is not None
        assert "CV" in erreur

    def test_cv_trop_gros_retourne_erreur_taille(self, tmp_path):
        """Un CV de 2 Mio + 1 octet -> (None, erreur de taille)."""
        from prospection.mail.sender import TAILLE_MAX_CV_OCTETS, _valider_cv

        cv = tmp_path / "cv.pdf"
        cv.write_bytes(b"x" * (TAILLE_MAX_CV_OCTETS + 1))

        cfg = MagicMock()
        cfg.env.cv_pdf_path = str(cv)
        cfg.data_dir = tmp_path

        chemin, erreur = _valider_cv(cfg)

        assert chemin is None
        assert erreur is not None
        assert "taille" in erreur.lower()


# ---------------------------------------------------------------------------
# T1 — Gardes de l'envoi initial : comptes protégés, domaine, message_id.
# Base SQLite temporaire, SMTP/MX/preflight bouchés : aucun reseau, aucun
# envoi reel, aucune ecriture sur la base de production.
# Imports locaux : la consigne limite les ajouts a la fin du fichier.
# ---------------------------------------------------------------------------
import json
from datetime import date, datetime
from types import SimpleNamespace

from prospection.db import connect, statut_actuel, transition
from prospection.mail.sender import (
    SUJET_STANDARD,
    _domaine_coherent,
    _est_compte_protege,
    envoyer_relance,
    run_sender,
)


def _cfg_envoi(tmp_path, db_path) -> SimpleNamespace:
    """Config factice complete pour run_sender : base temp, mini CV, creneau plein."""
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 tiny")
    return SimpleNamespace(
        db_path=str(db_path),
        data_dir=tmp_path,
        env=SimpleNamespace(
            smtp_host="smtp.test.local", smtp_port=587, smtp_user=None,
            smtp_pass=None, email_from="alex.martin@example.fr",
            email_signature=None, cv_pdf_path=str(cv),
        ),
        envoi=SimpleNamespace(
            send_days=[1, 2, 3, 4, 5, 6, 7], send_hour_start=0,
            send_hour_end=23, use_starttls=True, cv_max_size_mb=2,
            delay_min_sec=45, delay_max_sec=90,
        ),
        relance=SimpleNamespace(
            max_relances=2, relance_min_days=7, relance_max_days=10,
        ),
    )


def _prospect_a_envoyer(conn, nom: str, site_url: str, email: str) -> int:
    """Entreprise + prospect amene en A_ENVOYER par transitions centralisees (db.transition).

    Inserer le prospect en NOUVEAU puis remonter la machine a etats garantit
    qu'aucune ecriture directe du statut n'est necessaire dans les tests.
    """
    cur = conn.execute(
        "INSERT INTO entreprises (nom, ville, site_url, source) VALUES (?, ?, ?, ?)",
        (nom, "Dole", site_url, "test"),
    )
    pid = int(conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, ?, ?)",
        (int(cur.lastrowid), "NOUVEAU", email),
    ).lastrowid)
    for cible in ("A_CRAWLER", "CRAWLE", "A_QUALIFIER", "QUALIFIE", "A_ENVOYER"):
        transition(conn, pid, cible, commit=False)
    conn.execute(
        "INSERT INTO qualifications (prospect_id, model, score, recommande, argument, json_raw) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (pid, "modele-test", 80, 1, "test T1", json.dumps(
            {"objet": SUJET_STANDARD, "corps_mail": "Corps de test T1",
             "besoin_detecte": "developpement", "score_pertinence": 80},
            ensure_ascii=False,
        )),
    )
    conn.commit()
    return pid


def _boucher_reseau(monkeypatch, cfg) -> list:
    """Bouche get_config / MX / preflight / SMTP du sender : retourne le journal des envois."""
    journal: list = []

    def _faux_envoi(_cfg, msg):
        journal.append(msg)
        return (True, "<msg-id-test-T1@exemple.fr>", None, None)

    monkeypatch.setattr("prospection.mail.sender.get_config", lambda: cfg)
    monkeypatch.setattr(
        "prospection.mail.sender.verifier_mx", lambda _email: (True, "MX mock"))
    monkeypatch.setattr(
        "prospection.mail.sender._tester_connexion_smtp", lambda _cfg: (True, None))
    monkeypatch.setattr("prospection.mail.sender._envoyer_smtp", _faux_envoi)
    return journal


class TestGardesEnvoiInitial:
    """Verrous T1 de la boucle run_sender (garde protegees ~1336, message_id ~1479)."""

    def test_comptes_proteges_refuses_envoi_initial_et_relance(
        self, initialized_db, tmp_path, monkeypatch
    ):
        """Regression KORALIX / NIMBUS.FR (comptes proteges) : BLOQUE_PROTEGE + compteur
        stats['proteges'] a l'envoi initial, BLOQUE a la relance, aucune ecriture."""
        assert _est_compte_protege("KORALIX") is True
        assert _est_compte_protege("NIMBUS.FR") is True
        assert _est_compte_protege("koralix services") is True
        assert _est_compte_protege("EXEMPLE SARL") is False

        conn = connect(initialized_db)
        try:
            pid_koralix = _prospect_a_envoyer(
                conn, "KORALIX", "https://koralix.fr", "contact@koralix.fr")
            pid_idfr = _prospect_a_envoyer(
                conn, "NIMBUS.FR", "https://www.nimbus.fr", "contact@nimbus.fr")

            cfg = _cfg_envoi(tmp_path, initialized_db)
            journal = _boucher_reseau(monkeypatch, cfg)

            stats = run_sender(limit=10, dry_run=True, ignore_schedule=True)
            assert stats["vus"] == 2
            assert stats["proteges"] == 2
            assert {d["statut"] for d in stats["detail"]} == {"BLOQUE_PROTEGE"}
            assert journal == []  # la garde s'applique avant MX et avant tout envoi
            for pid in (pid_koralix, pid_idfr):
                assert statut_actuel(conn, pid) == "A_ENVOYER"
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM envois").fetchone()["n"] == 0

            # Relance : le meme compte protege est refuse (garde sendee en 1er).
            res = envoyer_relance(
                conn,
                {"prospect_id": pid_koralix, "nom": "KORALIX",
                 "email_contact": "contact@koralix.fr", "statut": "ENVOYE",
                 "nb_relances": 0, "opt_out": 0, "date_envoi": "2026-12-05"},
                dry_run=True, cfg=cfg,
                maintenant=datetime(2026, 12, 15, 9, 0),
                aujourd_hui=date(2026, 12, 13),
            )
            assert res["statut"] == "BLOQUE"
            assert "protégé" in res["motif"]
        finally:
            conn.close()

    def test_domaine_different_bloque_envoi_reel_et_avertit_en_simulation(
        self, initialized_db, tmp_path, monkeypatch
    ):
        """Garde T1 domaine : refus + stats['domaines_differents'] en envoi reel,
        simple avertissement en simulation ; sous-domaines acceptes."""
        ok, _ = _domaine_coherent("contact@koralix.fr", "https://www.koralix.fr")
        assert ok is True
        ok, _ = _domaine_coherent("contact@mail.koralix.fr", "https://koralix.fr")
        assert ok is True  # lien de sous-domaine accepte
        ok, _ = _domaine_coherent("group@koralix.fr", "https://site.koralix.fr")
        assert ok is True  # domaine email parent du site
        ok, motif = _domaine_coherent("info@autre-annuaire.fr", "https://exemple.fr")
        assert ok is False and "domaine different" in motif
        ok, _ = _domaine_coherent("contact@exemple.fr", None)
        assert ok is True  # site inconnu : garde non applicable

        conn = connect(initialized_db)
        try:
            pid = _prospect_a_envoyer(
                conn, "STAGE DEV SARL", "https://exemple.fr",
                "info@autre-annuaire.fr")
            cfg = _cfg_envoi(tmp_path, initialized_db)
            journal = _boucher_reseau(monkeypatch, cfg)

            # Simulation : avertissement seulement, le tour se poursuit.
            stats = run_sender(limit=10, dry_run=True, ignore_schedule=True)
            assert stats["domaines_differents"] == 0
            assert stats["detail"][0]["statut"] == "DRY-RUN"

            # Envoi reel (SMTP bouche) : refus avant MX, aucune ecriture.
            stats = run_sender(limit=10, dry_run=False, ignore_schedule=True)
            assert stats["domaines_differents"] == 1
            assert stats["envoyes"] == 0
            assert stats["detail"][0]["statut"] == "BLOQUE_DOMAINE"
            assert "domaine different" in stats["detail"][0]["detail"]
            assert journal == []
            assert statut_actuel(conn, pid) == "A_ENVOYER"
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM envois").fetchone()["n"] == 0
            assert conn.execute(
                "SELECT COALESCE(SUM(count), 0) AS n FROM quota_journalier"
            ).fetchone()["n"] == 0
        finally:
            conn.close()

    def test_dry_run_compte_simules_et_non_envoyes(
        self, initialized_db, tmp_path, monkeypatch
    ):
        """Regression comptage (14/12) : en simulation, les prospects valides
        sont comptes dans stats['simules'] (jamais 'envoyes') — sinon le resume
        annonce « 0 seraient envoyes » alors que le tableau affiche les tours."""
        conn = connect(initialized_db)
        try:
            _prospect_a_envoyer(
                conn, "STAGE DEV SARL", "https://exemple.fr",
                "contact@exemple.fr")
            _prospect_a_envoyer(
                conn, "SOFTWARE SAS", "https://software.fr",
                "contact@software.fr")
            cfg = _cfg_envoi(tmp_path, initialized_db)
            journal = _boucher_reseau(monkeypatch, cfg)

            stats = run_sender(limit=10, dry_run=True, ignore_schedule=True)
            assert stats["vus"] == 2
            assert stats["simules"] == 2
            assert stats["envoyes"] == 0
            assert journal == []  # aucun envoi reel meme bouché
            assert all(d["statut"] == "DRY-RUN" for d in stats["detail"])
        finally:
            conn.close()

    def test_message_id_enregistre_a_l_envoi_initial(
        self, initialized_db, tmp_path, monkeypatch
    ):
        """prospects.message_id est ecrit via enregistrer_message_id quand l'envoi
        initial reussit (sender.py ~1479) ; idem dans envois.smtp_message_id."""
        conn = connect(initialized_db)
        try:
            pid = _prospect_a_envoyer(
                conn, "EXEMPLE SARL", "https://exemple.fr", "contact@exemple.fr")
            cfg = _cfg_envoi(tmp_path, initialized_db)
            journal = _boucher_reseau(monkeypatch, cfg)

            stats = run_sender(limit=10, dry_run=False, ignore_schedule=True)

            assert stats["envoyes"] == 1
            assert len(journal) == 1
            assert journal[0]["To"] == "contact@exemple.fr"
            row = conn.execute(
                "SELECT message_id FROM prospects WHERE id = ?", (pid,)
            ).fetchone()
            assert row["message_id"] == "<msg-id-test-T1@exemple.fr>"
            assert statut_actuel(conn, pid) == "ENVOYE"
            envoi = conn.execute(
                "SELECT smtp_message_id FROM envois WHERE prospect_id = ?", (pid,)
            ).fetchone()
            assert envoi["smtp_message_id"] == "<msg-id-test-T1@exemple.fr>"
        finally:
            conn.close()
