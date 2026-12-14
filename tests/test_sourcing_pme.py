"""Tests du filtre INSEE « effectif hors PME » (Module 1, api_gouv).

Fonction pure : aucun reseau, aucune base SQLite. Couvre la liste blanche
des tranches d'effectif salarie conservees (02..31) et le rejet des tranches
hors cible (00, 01, 32, 41, 51...), tranches absentes/None/NN conservees.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prospection.sourcing.api_gouv import _TRANCHES_PME, _effectif_hors_pme


def test_tranches_pme_conservees():
    """Tranches cibles 3-249 salaries : conservees a la source."""
    for tranche in ("02", "03", "11", "12", "21", "22", "31"):
        assert _effectif_hors_pme({"tranche_effectif_salarie": tranche}) is False, tranche


def test_tranches_hors_cible_rejetees():
    """00/01 (trop petit) et 32/41/51 (grands groupes) : rejetes."""
    for tranche in ("00", "01", "32", "41", "51"):
        assert _effectif_hors_pme({"tranche_effectif_salarie": tranche}) is True, tranche


def test_tranche_absente_ou_inconnue_conservee():
    """Cle absente, None, vide, NN : PME sans donnee publique, conservee."""
    assert _effectif_hors_pme({}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": None}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": ""}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": "NN"}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": "nn"}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": "   "}) is False


def test_tranche_inconnue_hors_liste_blanche_rejetee():
    """Toute tranche declaree hors liste blanche est rejetee (liste blanche)."""
    assert _effectif_hors_pme({"tranche_effectif_salarie": "42"}) is True
    assert _effectif_hors_pme({"tranche_effectif_salarie": "52"}) is True
    assert _effectif_hors_pme({"tranche_effectif_salarie": "99"}) is True
    assert _TRANCHES_PME == frozenset({"02", "03", "11", "12", "21", "22", "31"})


def test_blancs_autour_dune_tranche_valide():
    """Le strip s'applique avant la comparaison (donnees API parfois espacees)."""
    assert _effectif_hors_pme({"tranche_effectif_salarie": " 02 "}) is False
    assert _effectif_hors_pme({"tranche_effectif_salarie": " 41 "}) is True
