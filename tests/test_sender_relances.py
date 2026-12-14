"""Tests CV, pied de mail, creneau et relances (Module 5/6, mail.sender).

Prospects mocks + base SQLite temporaire : aucun SMTP reel, aucun MX reel
(``verifier_mx`` mocked), aucun reseau, aucun secret.
"""
from __future__ import annotations

import sys
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prospection.mail.sender import (
    NOM_CV_PDF,
    PIED_DE_MAIL,
    SUJET_STANDARD,
    _corps_final,
    _dans_creneau,
    _joindre_cv,
    _sujet_relance,
    _valider_cv,
    envoyer_relance,
)


def _cfg(cv_mb: int = 2, max_relances: int = 2) -> SimpleNamespace:
    """Config factice : [envoi] mardi-jeudi 8h-10h, [relance] J+7..J+10, max 2."""
    return SimpleNamespace(
        env=SimpleNamespace(cv_pdf_path="", email_signature=None,
                            email_from="test@example.fr"),
        envoi=SimpleNamespace(send_days=[2, 3, 4], send_hour_start=8,
                              send_hour_end=10, cv_max_size_mb=cv_mb),
        relance=SimpleNamespace(max_relances=max_relances, relance_min_days=7,
                                relance_max_days=10),
        data_dir=Path("."),
    )


def _prospect(**maj) -> dict:
    """Prospect mock deja ENVOYE (J+8 au 2026-12-13 si date_envoi 2026-12-05)."""
    p = {
        "id": 1, "nom": "TEST ENTREPRISE SARL", "email_contact": "contact@exemple.fr",
        "statut": "ENVOYE", "nb_relances": 0, "opt_out": 0, "date_envoi": "2026-12-05",
    }
    p.update(maj)
    return p


def test_valider_cv_bloquant(tmp_path: Path):
    """CV absent, non PDF ou trop lourd -> erreur bloquante lisible."""
    cfg = _cfg()
    cfg.env.cv_pdf_path = str(tmp_path / "cv.pdf")
    chemin, erreur = _valider_cv(cfg)
    assert chemin is None and erreur and "CV bloquant" in erreur and "absent" in erreur

    txt = tmp_path / "cv.txt"
    txt.write_text("faux cv", encoding="utf-8")
    cfg.env.cv_pdf_path = str(txt)
    chemin, erreur = _valider_cv(cfg)
    assert chemin is None and "CV bloquant" in erreur and "pas un PDF" in erreur

    pdf = tmp_path / "cv.pdf"
    pdf.write_bytes(b"x" * (3 * 1_048_576))  # 3 Mo > plafond 2 Mo
    cfg.env.cv_pdf_path = str(pdf)
    chemin, erreur = _valider_cv(cfg)
    assert chemin is None and "CV bloquant" in erreur and "taille" in erreur

    pdf.write_bytes(b"%PDF-1.4 tiny")
    chemin, erreur = _valider_cv(cfg)
    assert erreur is None and chemin == pdf


def test_joindre_cv_nom_public(tmp_path: Path):
    """La piece jointe s'appelle toujours CV_Alex_Martin.pdf."""
    vrai = tmp_path / "renamed_fichier.pdf"
    vrai.write_bytes(b"%PDF-1.4 tiny")
    msg = EmailMessage()
    _joindre_cv(msg, vrai)
    assert NOM_CV_PDF == "CV_Alex_Martin.pdf"
    pieces = list(msg.iter_attachments())
    assert len(pieces) == 1
    assert pieces[0].get_filename() == "CV_Alex_Martin.pdf"
    assert pieces[0].get_content_type() == "application/pdf"


def test_pied_de_mail_et_creneau():
    """PIED_DE_MAIL dans le corps final ; creneau mardi 8h-10h (fin exclusive)."""
    assert PIED_DE_MAIL in _corps_final("Bonjour, je cherche un stage.")

    cfg = _cfg()
    ok, _ = _dans_creneau(cfg, datetime(2026, 12, 15, 9, 0))   # mardi 9h
    assert ok is True
    ok, motif = _dans_creneau(cfg, datetime(2026, 12, 15, 10, 0))  # mardi 10h
    assert ok is False and "hors horaires" in motif
    ok, motif = _dans_creneau(cfg, datetime(2026, 12, 13, 9, 0))   # dimanche
    assert ok is False and "hors jours" in motif


def test_envoyer_relance_refus(db_conn, monkeypatch):
    """opt_out, REPONDU, plafond et J+6 trop tot : zero envoi, motif lisible."""
    monkeypatch.setattr("prospection.mail.sender.verifier_mx",
                        lambda email: (True, "mock"))
    cfg = _cfg()
    aujourd_hui = date(2026, 12, 13)
    mardi_9h = datetime(2026, 12, 15, 9, 0)

    res = envoyer_relance(db_conn, _prospect(opt_out=1), dry_run=True, cfg=cfg,
                          maintenant=mardi_9h, aujourd_hui=aujourd_hui)
    assert res["statut"] == "BLOQUE" and "opt_out" in res["motif"]

    res = envoyer_relance(db_conn, _prospect(statut="REPONDU"), dry_run=True, cfg=cfg,
                          maintenant=mardi_9h, aujourd_hui=aujourd_hui)
    assert res["statut"] == "BLOQUE" and "REPONDU" in res["motif"]

    res = envoyer_relance(db_conn, _prospect(nb_relances=2), dry_run=True, cfg=cfg,
                          maintenant=mardi_9h, aujourd_hui=aujourd_hui)
    assert res["statut"] == "BLOQUE" and "plafond" in res["motif"]

    res = envoyer_relance(db_conn, _prospect(date_envoi="2026-12-07"), dry_run=True,
                          cfg=cfg, maintenant=mardi_9h, aujourd_hui=aujourd_hui)
    assert res["statut"] == "BLOQUE" and "trop tôt" in res["motif"]

    res = envoyer_relance(db_conn, _prospect(), dry_run=True, cfg=cfg,
                          maintenant=datetime(2026, 12, 13, 9, 0),
                          aujourd_hui=aujourd_hui)
    assert res["statut"] == "BLOQUE" and "hors jours" in res["motif"]


def test_envoyer_relance_acceptee_et_sujet_dedoublonne(db_conn, sample_prospect,
                                                       monkeypatch):
    """J+8 accepte (dry-run), creneau leve par ignorer_creneau, « Re: » non duplique."""
    monkeypatch.setattr("prospection.mail.sender.verifier_mx",
                        lambda email: (True, "mock"))
    db_conn.execute(
        "INSERT INTO envois (prospect_id, sujet, statut) VALUES (?, ?, ?)",
        (sample_prospect, f"Re: Re: {SUJET_STANDARD}", "ENVOYE"),
    )
    db_conn.commit()

    cfg = _cfg()
    p = _prospect(id=sample_prospect, date_envoi="2026-12-05")
    res = envoyer_relance(db_conn, p, dry_run=True, cfg=cfg,
                          maintenant=datetime(2026, 12, 15, 9, 0),
                          aujourd_hui=date(2026, 12, 13))
    assert res["statut"] == "DRY-RUN"
    assert res["sujet"] == f"Re: {SUJET_STANDARD}"
    assert "Re: Re:" not in res["sujet"]

    # Dimanche hors creneau -> refuse, mais ignorer_creneau=True (flag CLI
    # --ignore-schedule) laisse passer la relance.
    res = envoyer_relance(db_conn, p, dry_run=True, cfg=cfg,
                          maintenant=datetime(2026, 12, 13, 9, 0),
                          aujourd_hui=date(2026, 12, 13))
    assert res["statut"] == "BLOQUE" and "hors jours" in res["motif"]
    res = envoyer_relance(db_conn, p, dry_run=True, cfg=cfg,
                          maintenant=datetime(2026, 12, 13, 9, 0),
                          aujourd_hui=date(2026, 12, 13), ignorer_creneau=True)
    assert res["statut"] == "DRY-RUN"

    assert _sujet_relance("Re: Re: Re: Objet") == "Re: Objet"
    assert _sujet_relance(None) == f"Re: {SUJET_STANDARD}"
