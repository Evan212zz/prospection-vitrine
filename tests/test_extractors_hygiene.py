"""Tests d'hygiene email du crawl (Module 2, extractors.score_email).

Fonctions pures : aucun reseau, aucune base SQLite. Couvre l'ordre metier
recrutement@ > jobs@ > rh@ > stage@ > carriere@ > contact@ > autre, le bonus
page /recrutement (simple departage) et le rejet des localparts poubelle
(newsletter, compta, facturation, dpo, presse). Couvre aussi l'hygiene email
T2 : extensions d'image, domaines parasites de tiers, cles sentry ingest, et
le filtre unique applique par extraire_emails (secours Tavily inclus).
"""
from __future__ import annotations

import sys
from pathlib import Path

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prospection.crawl.extractors import est_poubelle, extraire_emails, score_email


def test_ordre_strict_des_localparts():
    """Ordre metier strict : plus le rang est haut, plus l'adresse est retenue."""
    emails = [
        "recrutement@acme.fr", "jobs@acme.fr", "rh@acme.fr", "stage@acme.fr",
        "carriere@acme.fr", "contact@acme.fr", "info@acme.fr",
    ]
    scores = [score_email(e) for e in emails]
    assert all(a > b for a, b in zip(scores, scores[1:])), scores
    assert score_email("recrutement@acme.fr") > score_email("jobs@acme.fr")
    assert score_email("jobs@acme.fr") > score_email("rh@acme.fr")
    assert score_email("rh@acme.fr") > score_email("stage@acme.fr")
    assert score_email("stage@acme.fr") > score_email("carriere@acme.fr")
    assert score_email("carriere@acme.fr") > score_email("contact@acme.fr")


def test_bonus_page_recrutement():
    """Bonus +1 si la page d'origine est recrutement/stage/carriere."""
    base = score_email("contact@acme.fr", "https://acme.fr/")
    assert score_email("contact@acme.fr", "https://acme.fr/recrutement") == base + 1
    assert score_email("contact@acme.fr", "https://acme.fr/carriere") == base + 1
    assert score_email("contact@acme.fr", "https://acme.fr/stages") == base + 1
    assert score_email("contact@acme.fr", None) == base
    assert score_email("contact@acme.fr", "https://acme.fr/a-propos") == base


def test_bonus_ne_remonte_jamais_un_rang():
    """Le bonus de page n'inverse jamais l'ordre metier des localparts."""
    recrutement = score_email("recrutement@acme.fr", "https://acme.fr/")
    contact_bonus = score_email("contact@acme.fr", "https://acme.fr/recrutement")
    assert recrutement > contact_bonus
    assert score_email("rh@acme.fr") > score_email("contact@acme.fr", "https://acme.fr/recrutement")


def test_localparts_poubelle_rejetees():
    """newsletter/compta/facturation rejoints a dpo/presse/rgpd/noreply."""
    for poubelle in (
        "newsletter@acme.fr", "compta@acme.fr", "facturation@acme.fr",
        "dpo@acme.fr", "presse@acme.fr", "rgpd@acme.fr", "noreply@acme.fr",
    ):
        assert est_poubelle(poubelle) is True, poubelle
    for valide in ("recrutement@acme.fr", "contact@acme.fr", "rh@acme.fr"):
        assert est_poubelle(valide) is False, valide


def test_score_email_invalides():
    """Adresse vide ou sans @ : score -1 (jamais retenue)."""
    assert score_email("") == -1
    assert score_email("pas-d-email") == -1
    assert score_email("contact@acme.fr") >= 0


def test_poubelle_extensions_image():
    """Domaine en extension d'image (.webp/.png/.jpg/...) : adresse rejetee."""
    for poubelle in (
        "logo@acme.webp", "photo@acme.png", "banniere@site.jpg",
        "image@site.jpeg", "icone@site.gif", "illus@site.svg",
    ):
        assert est_poubelle(poubelle) is True, poubelle
    assert est_poubelle("contact@acme.fr") is False


def test_poubelle_domaines_parasites_et_sentry_ingest():
    """Domaines parasites de tiers + cles d'ingestion Sentry : rejetees."""
    for poubelle in (
        "contact@tavily.com", "contact@doctrine.fr", "contact@clustor.app",
        "contact@map-france.com", "contact@crwflags.com",
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6@o1234567.ingest.sentry.io",
    ):
        assert est_poubelle(poubelle) is True, poubelle
    # Un sous-domaine sentry classique etait deja filtre (garde non-regression).
    assert est_poubelle("ops@sentry.io") is True


def test_extraire_emails_filtre_tout_y_compris_secours():
    """extraire_emails exclut poubelles de toute source (mailto, texte brut).

    Le secours Tavily passe par extraire_emails (fetcher._emails_via_secours) :
    le meme filtre s'applique donc sans logique dupliquee.
    """
    texte = (
        '<a href="mailto:contact@acme.fr">Nous</a> '
        "logo@acme.webp "
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6@o1234567.ingest.sentry.io "
        "resultats@tavily.com "
        "info@acme.fr"
    )
    assert extraire_emails(texte) == ["contact@acme.fr", "info@acme.fr"]
