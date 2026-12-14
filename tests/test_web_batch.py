"""Tests de la route POST /review/batch-validate (web/app.py, Module 7).

Patron de tests/web identique a tests/test_web.py : override de
``prospection.web.app._DB_PATH_OVERRIDE`` vers la base temporaire + TestClient.
Base SQLite temporaire uniquement. Aucun SMTP, aucun IMAP.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Ajouter src/ au path (comme conftest.py / test_web.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Fixtures (patron de tests/test_web.py)
# ---------------------------------------------------------------------------
@pytest.fixture()
def web_app(initialized_db: Path):
    """Application FastAPI avec DB override vers la base temporaire."""
    from prospection.web import app as app_module

    old_override = app_module._DB_PATH_OVERRIDE
    app_module._DB_PATH_OVERRIDE = initialized_db
    yield app_module
    app_module._DB_PATH_OVERRIDE = old_override


@pytest.fixture()
def client(web_app):
    """TestClient FastAPI pointant vers la base temporaire."""
    return TestClient(web_app.app)


def _inserer_qualifie(
    db_conn,
    nom,
    *,
    score=None,
    site_url=None,
    qualification=None,
    email_contact="contact@exemple.fr",
):
    """Insere entreprise + prospect amene jusqu'a QUALIFIE via db.transition().

    Retourne l'id du prospect. ``qualification`` (dict) alimente
    ``qualifications.json_raw`` et ``qualifications.score`` si fourni.
    ``email_contact`` (defaut ``"contact@exemple.fr"``) peut etre ``None``,
    ``""`` ou ``"   "`` pour tester la garde « e-mail vide » de /review.
    """
    from prospection.db import transition

    cur = db_conn.execute(
        "INSERT INTO entreprises (nom, site_url, source) VALUES (?, ?, ?)",
        (nom, site_url, "test"),
    )
    eid = int(cur.lastrowid)
    cur = db_conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact, score) "
        "VALUES (?, ?, ?, ?)",
        (eid, "CRAWLE", email_contact, score),
    )
    pid = int(cur.lastrowid)
    transition(db_conn, pid, "A_QUALIFIER", commit=False)
    transition(db_conn, pid, "QUALIFIE", commit=False)
    if qualification is not None:
        db_conn.execute(
            "INSERT INTO qualifications (prospect_id, model, score, recommande, argument, json_raw) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                pid,
                "Qwen3.8_Flash-3",
                qualification.get("score_pertinence"),
                1,
                "test batch",
                json.dumps(qualification, ensure_ascii=False),
            ),
        )
    db_conn.commit()
    return pid


# ---------------------------------------------------------------------------
# 1. min_score hors bornes -> 400
# ---------------------------------------------------------------------------
class TestValidationMinScore:
    def test_min_score_hors_bornes_renvoie_400(self, client, initialized_db):
        """min_score=-1 et min_score=101 sont rejetes (400), pas 422/500."""
        for valeur in (-1, 101):
            resp = client.post("/review/batch-validate", data={"min_score": valeur})
            assert resp.status_code == 400, f"min_score={valeur}"


# ---------------------------------------------------------------------------
# 2. Comptes proteges (KORALIX / NIMBUS.FR) jamais valides en masse
# ---------------------------------------------------------------------------
class TestComptesProteges:
    def test_koralix_et_idfr_jamais_valides_statut_inchange(self, client, db_conn):
        """Variantes de casse/espaces rangees dans ignores.proteges, statut QUALIFIE."""
        from prospection.db import statut_actuel

        p_koralix = _inserer_qualifie(
            db_conn, "KORALIX", score=90,
            qualification={"score_pertinence": 90, "pertinent": 1},
        )
        p_variantes = [
            _inserer_qualifie(db_conn, "Ko Ralix", score=95),
            _inserer_qualifie(db_conn, "NIMBUS.Fr Studio", score=88),
        ]

        resp = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp.status_code == 200
        corps = resp.json()
        assert corps["valides"] == []
        assert corps["ignores"]["proteges"] == 3
        for pid in [p_koralix, *p_variantes]:
            assert statut_actuel(db_conn, pid) == "QUALIFIE"


# ---------------------------------------------------------------------------
# 3. Score insuffisant / absence de score numerique
# ---------------------------------------------------------------------------
class TestScores:
    def test_score_65_insuffisant_et_sans_score_separe(self, client, db_conn):
        """65 < 75 -> score_insuffisant ; prospect sans score -> sans_score."""
        _inserer_qualifie(
            db_conn, "SOFT SCORE SARL", score=65,
            qualification={"score_pertinence": 65, "pertinent": 1},
        )
        _inserer_qualifie(db_conn, "NULL SCORE SARL", score=None)  # aucune qualification

        resp = client.post("/review/batch-validate")  # defaut min_score=75
        assert resp.status_code == 200
        corps = resp.json()
        assert corps["valides"] == []
        assert corps["ignores"]["score_insuffisant"] == 1
        assert corps["ignores"]["sans_score"] == 1
        assert corps["min_score"] == 75
        assert corps["total_qualifie"] == 2


# ---------------------------------------------------------------------------
# 4. Validation effective des QUALIFIE >= seuil
# ---------------------------------------------------------------------------
class TestValidationEffective:
    def test_qualifie_valide_envoye_exclus_base_vide_200(self, client, db_conn, initialized_db):
        """Score >= 75 -> A_ENVOYER ; base vide -> 200 valides=[] ; ENVOYE/REFUSE excludes."""
        from prospection.db import statut_actuel, transition

        # Base sans QUALIFIE : 200 et pas de 404.
        resp0 = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp0.status_code == 200
        assert resp0.json()["valides"] == []
        assert resp0.json()["total_qualifie"] == 0

        p_ok = _inserer_qualifie(
            db_conn, "HAUT SCORE SARL", score=80, site_url="https://haut.fr",
            qualification={"score_pertinence": 80, "pertinent": 1},
        )
        # ENVOYE et REFUSE avec scores eleves ne doivent jamais etre selectionnes.
        p_env = _inserer_qualifie(db_conn, "DEJA ENVOYE SARL", score=99)
        transition(db_conn, p_env, "A_ENVOYER", commit=False)
        transition(db_conn, p_env, "ENVOYE", commit=False)
        p_ref = _inserer_qualifie(db_conn, "REFUSE SARL", score=97)
        transition(db_conn, p_ref, "REFUSE", commit=False)
        db_conn.commit()

        resp = client.post("/review/batch-validate", data={"min_score": 75, "limit": 50})
        assert resp.status_code == 200
        corps = resp.json()
        assert corps["valides"] == [p_ok]
        assert statut_actuel(db_conn, p_ok) == "A_ENVOYER"
        assert statut_actuel(db_conn, p_env) == "ENVOYE"
        assert statut_actuel(db_conn, p_ref) == "REFUSE"
        assert corps["total_qualifie"] == 1

        # Re-passe : le prospect valide n'est plus QUALIFIE, plus aucun valide.
        resp2 = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp2.status_code == 200
        assert resp2.json()["valides"] == []


# ---------------------------------------------------------------------------
# 5. Non-regression des routes existantes + jamais de 422 sur batch-validate
# ---------------------------------------------------------------------------
class TestNonRegression:
    def test_review_sante_et_batch_jamais_422(self, client, db_conn):
        """GET /review a le bouton, POST /review/{pid} -> 303, /health -> 200."""
        p = _inserer_qualifie(
            db_conn, "REGRESSION SARL", score=70,
            qualification={"score_pertinence": 70, "pertinent": 1},
        )

        resp_review = client.get("/review")
        assert resp_review.status_code == 200
        assert "btn-batch-validate" in resp_review.text

        resp_valider = client.post(
            f"/review/{p}", data={"action": "valider"}, follow_redirects=False
        )
        assert resp_valider.status_code == 303

        resp_health = client.get("/health")
        assert resp_health.status_code == 200

        # batch-validate ne renvoie JAMAIS 422 (formulaires par defaut ou explicites).
        for data in (
            {},
            {"min_score": "75", "limit": "50"},
            {"min_score": 0, "limit": 1},
            {"min_score": 100, "limit": 999},
        ):
            resp = client.post("/review/batch-validate", data=data)
            assert resp.status_code != 422, f"data={data}"
            assert resp.status_code == 200, f"data={data}"


# ---------------------------------------------------------------------------
# 6. Garde « e-mail vide » : GET /review expose email_manquant
# ---------------------------------------------------------------------------
class TestReviewEmailManquant:
    """GET /review expose le champ booleen email_manquant (badge « E-mail manquant »).

    Cas couverts : email_contact None, "" et "   " -> email_manquant vrai ;
    e-mail valide -> email_manquant faux (pas de badge).
    """

    def test_email_manquant_none(self, client, db_conn):
        """email_contact=None -> badge « E-mail manquant » present."""
        _inserer_qualifie(
            db_conn, "SANS EMAIL NONE SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact=None,
        )
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "SANS EMAIL NONE SARL" in resp.text
        assert "E-mail manquant" in resp.text

    def test_email_manquant_chaine_vide(self, client, db_conn):
        """email_contact="" -> badge « E-mail manquant » present."""
        _inserer_qualifie(
            db_conn, "SANS EMAIL VIDE SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact="",
        )
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "SANS EMAIL VIDE SARL" in resp.text
        assert "E-mail manquant" in resp.text

    def test_email_manquant_espaces(self, client, db_conn):
        """email_contact="   " -> badge « E-mail manquant » present."""
        _inserer_qualifie(
            db_conn, "SANS EMAIL ESPACES SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact="   ",
        )
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "SANS EMAIL ESPACES SARL" in resp.text
        assert "E-mail manquant" in resp.text

    def test_email_valide_pas_de_badge(self, client, db_conn):
        """email_contact valide -> pas de badge « E-mail manquant » (email_manquant=False)."""
        _inserer_qualifie(
            db_conn, "AVEC EMAIL SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact="contact@exemple.fr",
        )
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "AVEC EMAIL SARL" in resp.text
        assert "E-mail manquant" not in resp.text


# ---------------------------------------------------------------------------
# 7. Garde « e-mail vide » : POST /review/{id} (valider / editer_valider / refuser)
# ---------------------------------------------------------------------------
class TestReviewActionGardeEmail:
    """POST /review/{id} : la garde « e-mail vide » bloque valider et
    editer_valider (400, statut QUALIFIE inchange) mais autorise refuser."""

    def test_valider_sans_email_renvoie_400_statut_inchange(self, client, db_conn):
        """action=valider sans e-mail -> 400, statut reste QUALIFIE, aucune transition."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "VALIDER SANS EMAIL SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact=None,
        )
        resp = client.post(
            f"/review/{p}", data={"action": "valider"}, follow_redirects=False
        )
        assert resp.status_code == 400
        assert "e-mail" in resp.text.lower()
        assert statut_actuel(db_conn, p) == "QUALIFIE"

    def test_editer_valider_sans_email_renvoie_400_statut_inchange(self, client, db_conn):
        """action=editer_valider sans e-mail -> 400, statut reste QUALIFIE."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "EDITER SANS EMAIL SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact=None,
        )
        resp = client.post(
            f"/review/{p}",
            data={"action": "editer_valider", "objet": "Test objet", "corps_mail": "Test corps"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "e-mail" in resp.text.lower()
        assert statut_actuel(db_conn, p) == "QUALIFIE"

    def test_refuser_sans_email_autorise_refuse(self, client, db_conn):
        """action=refuser sans e-mail -> 303, transition REFUSE autorisee."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "REFUSER SANS EMAIL SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact=None,
        )
        resp = client.post(
            f"/review/{p}",
            data={"action": "refuser", "raison": "Pas d'adresse e-mail"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/review" in resp.headers["location"]
        assert statut_actuel(db_conn, p) == "REFUSE"

    def test_valider_avec_email_reussit_a_envoyer(self, client, db_conn):
        """action=valider avec e-mail valide -> 303, transition A_ENVOYER reussie."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "VALIDER AVEC EMAIL SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact="contact@exemple.fr",
        )
        resp = client.post(
            f"/review/{p}", data={"action": "valider"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert "/review" in resp.headers["location"]
        assert statut_actuel(db_conn, p) == "A_ENVOYER"


# ---------------------------------------------------------------------------
# 8. Garde « e-mail vide » : POST /review/batch-validate
# ---------------------------------------------------------------------------
class TestBatchValidateGardeEmail:
    """POST /review/batch-validate : les prospects QUALIFIE sans e-mail sont
    ignores dans ignores['sans_email'] (jamais valides) ; les comptes proteges
    sans e-mail restent dans ignores['proteges'] et ne sont pas transitionnes."""

    def test_sans_email_ignore_dans_sans_email(self, client, db_conn):
        """Un prospect QUALIFIE sans e-mail et score suffisant est ignore dans
        ignores['sans_email'], absent de valides, statut reste QUALIFIE."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "BATCH SANS EMAIL SARL", score=90,
            qualification={"score_pertinence": 90, "pertinent": 1},
            email_contact=None,
        )
        resp = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp.status_code == 200
        corps = resp.json()
        assert corps["valides"] == []
        assert corps["ignores"]["sans_email"] == 1
        assert p not in corps["valides"]
        assert statut_actuel(db_conn, p) == "QUALIFIE"

    def test_proteges_sans_email_jamais_transitionnes(self, client, db_conn):
        """KORALIX et NIMBUS.FR sans e-mail et score eleve : ignores dans
        ignores['proteges'] (pas dans sans_email), jamais transitionnes, statut
        reste QUALIFIE."""
        from prospection.db import statut_actuel

        p_koralix = _inserer_qualifie(
            db_conn, "KORALIX", score=95,
            qualification={"score_pertinence": 95, "pertinent": 1},
            email_contact=None,
        )
        p_idfr = _inserer_qualifie(
            db_conn, "NIMBUS.FR", score=95,
            qualification={"score_pertinence": 95, "pertinent": 1},
            email_contact="",
        )
        resp = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp.status_code == 200
        corps = resp.json()
        assert corps["valides"] == []
        assert corps["ignores"]["proteges"] == 2
        # Le check « protege » vient avant le check « sans e-mail » dans app.py :
        # ces prospects ne tombent donc pas dans sans_email.
        assert corps["ignores"]["sans_email"] == 0
        assert statut_actuel(db_conn, p_koralix) == "QUALIFIE"
        assert statut_actuel(db_conn, p_idfr) == "QUALIFIE"


# ---------------------------------------------------------------------------
# 9. Non-capture : /review/batch-validate n'est pas capturee par /review/{prospect_id}
# ---------------------------------------------------------------------------
class TestRouteBatchValidateNonCapturee:
    """/review/batch-validate (route statique declaree avant /review/{prospect_id})
    l'emporte sur la route dynamique : la requete renvoie un JSON 200 de signature
    batch, pas un 422/303 de la route prospect."""

    def test_batch_validate_renvoie_json_pas_route_prospect(self, client, db_conn):
        """POST /review/batch-validate renvoie un JSON 200 (valides/ignores/min_score/
        total_qualifie) et non un 422 (batch-validate n'est pas un int) ni un 303.
        Le prospect numerique coexistant est valide par la route batch."""
        from prospection.db import statut_actuel

        p = _inserer_qualifie(
            db_conn, "ROUTE BATCH SARL", score=80,
            qualification={"score_pertinence": 80, "pertinent": 1},
            email_contact="contact@exemple.fr",
        )
        resp = client.post("/review/batch-validate", data={"min_score": 75})
        assert resp.status_code == 200
        corps = resp.json()
        # Signature de la route batch (pas celle de /review/{prospect_id}).
        assert set(corps.keys()) >= {"valides", "ignores", "min_score", "total_qualifie"}
        assert corps["min_score"] == 75
        # Le prospect est valide par la route batch (pas 422 sur « batch-validate »).
        assert p in corps["valides"]
        assert statut_actuel(db_conn, p) == "A_ENVOYER"
