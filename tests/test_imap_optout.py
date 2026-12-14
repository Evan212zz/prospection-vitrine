"""Tests de detection d'opt-out dans les reponses IMAP (Module 7, mail.imap_check).

Fonction pure ``_detecter_opt_out`` : aucune connexion IMAP reelle, aucun
reseau, aucune base SQLite. Couvre les variantes accentuees et majuscules.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prospection.mail.imap_check import _detecter_opt_out


def test_pas_de_stagiaire():
    """« pas de stagiaire » detecte, casse et accents ignores."""
    assert _detecter_opt_out(None, "Nous n'accueillons pas de stagiaire cette annee.")
    assert _detecter_opt_out(None, "PAS DE STAGIAIRE ICI.")
    assert _detecter_opt_out("Pas de stagiaire", None)


def test_ne_me_relancez_plus():
    """Formules de non-relance detectees (variantes accentuees/majuscules)."""
    assert _detecter_opt_out(None, "Merci, ne me relancez pas.")
    assert _detecter_opt_out(None, "NE ME RELANCEZ PAS.")
    assert _detecter_opt_out(None, "Merci de ne plus me relancer.")


def test_desinscription():
    """Desinscription detectee avec et sans accents."""
    assert _detecter_opt_out(None, "Merci de me désinscrire de votre liste.")
    assert _detecter_opt_out(None, "merci de me désinscrire")
    assert _detecter_opt_out("DÉSINSCRIPTION", None)


def test_complet_cette_annee():
    """Capacite d'accueil complete detectee (accents + majuscules)."""
    assert _detecter_opt_out(None, "COMPLET CETTE ANNÉE.")
    assert _detecter_opt_out(None, "Il n'y a plus de place cette année.")
    assert _detecter_opt_out(None, "Effectif complet.")


def test_message_neutre_aucun_opt_out():
    """Reponse neutre ou vide : aucun motif (None), pas de faux positif."""
    assert _detecter_opt_out(
        "Re: Candidature stage dev",
        "Merci pour votre message, envoyez-nous votre CV par mail.",
    ) is None
    assert _detecter_opt_out(None, None) is None
    assert _detecter_opt_out("", "") is None
