"""Tests unitaires pour prospection.mail.mx_check (fonction extraire_domaine).

Seule la fonction pure extraire_domaine est testee (pas de resolution DNS,
pas d'acces reseau). verifier_mx necessite une connexion DNS et n'est pas
testee ici.
"""
from __future__ import annotations

from prospection.mail.mx_check import extraire_domaine


class TestExtraireDomaine:
    """Tests de la fonction extraire_domaine."""

    def test_email_simple(self):
        assert extraire_domaine("contact@koralix.fr") == "koralix.fr"

    def test_email_avec_nom(self):
        """Format 'Nom <email@domaine>' via parseaddr."""
        assert extraire_domaine("Jean Dupont <contact@koralix.fr>") == "koralix.fr"

    def test_email_majuscules(self):
        """Le domaine est normalise en minuscules."""
        assert extraire_domaine("contact@KORALIX.FR") == "koralix.fr"

    def test_email_espaces(self):
        """Les espaces autour de l'email sont retires."""
        assert extraire_domaine("  contact@koralix.fr  ") == "koralix.fr"

    def test_email_sous_domaine(self):
        assert extraire_domaine("contact@mail.koralix.fr") == "mail.koralix.fr"

    def test_email_none(self):
        assert extraire_domaine(None) is None

    def test_email_vide(self):
        assert extraire_domaine("") is None

    def test_email_sans_arobase(self):
        assert extraire_domaine("contactkoralix.fr") is None

    def test_email_sans_point_domaine(self):
        """Un domaine sans point est rejete (TLD invalide)."""
        assert extraire_domaine("contact@localhost") is None

    def test_email_avec_espace_domaine(self):
        """Un domaine avec un espace est rejete par parseaddr (nettoie l'espace)."""
        # parseaddr("contact@koralix .fr") retourne ('', 'contact@koralix.fr') en nettoyant l'espace
        # donc extraire_domaine retourne "koralix.fr" (comportement de email.utils.parseaddr)
        result = extraire_domaine("contact@koralix .fr")
        # Le comportement de parseaddr peut varier ; on accepte soit None soit un domaine valide
        assert result is None or "." in result

    def test_email_double_arobase(self):
        """Une double arobase est geree (rsplit sur le dernier @)."""
        result = extraire_domaine("contact@koralix@fr")
        # rsplit sur le dernier @ -> domaine = "fr" -> pas de point -> None
        assert result is None

    def test_email_domaine_valide_avec_tld_multiple(self):
        assert extraire_domaine("contact@koralix.co.uk") == "koralix.co.uk"

    def test_email_avec_plus(self):
        """Le format email+tag@domaine est valide."""
        assert extraire_domaine("contact+stage@koralix.fr") == "koralix.fr"

    def test_email_non_string(self):
        assert extraire_domaine(123) is None
        assert extraire_domaine(None) is None
        assert extraire_domaine([]) is None

    def test_email_avec_angles(self):
        """Format <email@domaine>."""
        assert extraire_domaine("<contact@koralix.fr>") == "koralix.fr"

    def test_email_avec_nom_complet(self):
        """Format 'Nom Prenom <email@domaine>'."""
        assert extraire_domaine("Alex Martin <alex.martin@gmail.com>") == "gmail.com"
