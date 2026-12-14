"""Tests de l'interface web FastAPI (Module 7).

Couvre les routes :
  - GET  /          (tableau de bord)
  - GET  /review    (liste des prospects QUALIFIE)
  - POST /review/{prospect_id} (valider / editer_valider / refuser)
  - GET  /prospects (liste filtrable par statut)
  - POST /prospects/{prospect_id}/reply (REPONDU / REFUSE)
  - GET  /health    (statut app + base SQLite)

Utilise une base SQLite temporaire (jamais prospection.db de production).
Aucun envoi SMTP, aucune connexion IMAP.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Ajouter src/ au path (comme conftest.py)
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def web_app(tmp_db_path: Path, initialized_db: Path):
    """Retourne l'application FastAPI avec DB override vers la base temporaire."""
    from prospection.web import app as app_module

    old_override = app_module._DB_PATH_OVERRIDE
    app_module._DB_PATH_OVERRIDE = initialized_db
    yield app_module
    app_module._DB_PATH_OVERRIDE = old_override


@pytest.fixture()
def client(web_app):
    """Retourne un TestClient FastAPI pointant vers la base temporaire."""
    return TestClient(web_app.app)


@pytest.fixture()
def db_with_data(initialized_db: Path):
    """Crée une base temporaire avec entreprises, prospects et qualifications de test."""
    from prospection.db import connect, transition, STATUT_QUALIFIE, STATUT_ENVOYE

    conn = connect(initialized_db)
    try:
        # Entreprise 1
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
            "adresse, code_postal, ville, departement, telephone, site_url, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("11111111100011", "111111111", "ACME WEB SARL", "6201Z", "SARL",
             "10 rue du Test", "39000", "Dole", "39", None, "https://acme.fr", "test"),
        )
        eid1 = int(cur.lastrowid)

        # Prospect 1 : QUALIFIE (pour /review)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact, score, priorite) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid1, "CRAWLE", "contact@acme.fr", 75, 5),
        )
        pid1 = int(cur.lastrowid)
        # Transition CRAWLE -> A_QUALIFIER -> QUALIFIE
        transition(conn, pid1, "A_QUALIFIER", commit=False)
        transition(conn, pid1, STATUT_QUALIFIE, commit=False)
        # Qualification avec json_raw
        json_raw = json.dumps({
            "pertinent": 1,
            "score_pertinence": 82,
            "besoin_detecte": "Agence web cherchant un stagiaire dev",
            "objet": "Recherche stage développeur - mai 2027",
            "corps_mail": "Bonjour,\n\nJe suis en première année de BTS SIO à Dole et cherche un stage.",
            "rationale": "Agence web Python/Django, stack compatible.",
        }, ensure_ascii=False)
        conn.execute(
            "INSERT INTO qualifications (prospect_id, model, score, recommande, argument, json_raw) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pid1, "Qwen3.8_Flash-3", 82, 1, "Agence web Python", json_raw),
        )

        # Entreprise 2
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
            "adresse, code_postal, ville, departement, telephone, site_url, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("22222222200022", "222222222", "BETA LOGICIEL SAS", "6202A", "SAS",
             "20 avenue Test", "25000", "Besancon", "25", None, "https://beta.fr", "test"),
        )
        eid2 = int(cur.lastrowid)

        # Prospect 2 : QUALIFIE (pour /review, second prospect)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact, score, priorite) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid2, "CRAWLE", "rh@beta.fr", 65, 3),
        )
        pid2 = int(cur.lastrowid)
        transition(conn, pid2, "A_QUALIFIER", commit=False)
        transition(conn, pid2, STATUT_QUALIFIE, commit=False)
        json_raw2 = json.dumps({
            "pertinent": 1,
            "score_pertinence": 65,
            "besoin_detecte": "Éditeur logiciel .NET/WPF",
            "objet": "Demande de stage dev logiciel - mai 2027",
            "corps_mail": "Bonjour,\n\nJe recherche un stage de 6 semaines en dev logiciel.",
            "rationale": "Éditeur .NET/WPF, stack alignée.",
        }, ensure_ascii=False)
        conn.execute(
            "INSERT INTO qualifications (prospect_id, model, score, recommande, argument, json_raw) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pid2, "Qwen3.8_Flash-3", 65, 1, "Éditeur .NET", json_raw2),
        )

        # Prospect 3 : ENVOYE (pour /prospects/reply et dashboard)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact, score, priorite) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid2, "CRAWLE", "jobs@beta.fr", 70, 4),
        )
        pid3 = int(cur.lastrowid)
        transition(conn, pid3, "A_QUALIFIER", commit=False)
        transition(conn, pid3, STATUT_QUALIFIE, commit=False)
        transition(conn, pid3, "A_ENVOYER", commit=False)
        transition(conn, pid3, STATUT_ENVOYE, commit=False)
        # Envoi
        conn.execute(
            "INSERT INTO envois (prospect_id, sujet, body_hash, smtp_message_id, statut) "
            "VALUES (?, ?, ?, ?, ?)",
            (pid3, "Recherche stage développeur - mai 2027", "abc123", "msg-id-test", "ENVOYE"),
        )

        # Prospect 4 : REFUSE (pour dashboard)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact, score, priorite) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid1, "CRAWLE", "stage@acme.fr", 30, 1),
        )
        pid4 = int(cur.lastrowid)
        transition(conn, pid4, "A_QUALIFIER", commit=False)
        transition(conn, pid4, "REFUSE", commit=False)

        conn.commit()
        yield {
            "eid1": eid1, "eid2": eid2,
            "pid1": pid1, "pid2": pid2, "pid3": pid3, "pid4": pid4,
        }
    finally:
        conn.close()


def _insert_review_prospect(
    db_path: Path,
    siret: str,
    nom: str,
    email_contact,
) -> int:
    """Insère une entreprise + un prospect QUALIFIE (avec qualification) pour /review.

    `email_contact` peut etre None, "" ou "   " pour tester le contrat
    `email_manquant`. Retourne l'id du prospect cree.
    """
    from prospection.db import connect, transition, STATUT_QUALIFIE

    conn = connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
            "adresse, code_postal, ville, departement, telephone, site_url, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (siret, siret[:9], nom, "6201Z", "SARL",
             "1 rue du Test", "39000", "Dole", "39", None, f"https://{siret[:9]}.fr", "test"),
        )
        eid = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact, score, priorite) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid, "CRAWLE", email_contact, 70, 4),
        )
        pid = int(cur.lastrowid)
        # Transition CRAWLE -> A_QUALIFIER -> QUALIFIE (jamais d'UPDATE direct)
        transition(conn, pid, "A_QUALIFIER", commit=False)
        transition(conn, pid, STATUT_QUALIFIE, commit=False)
        json_raw = json.dumps({
            "pertinent": 1,
            "score_pertinence": 70,
            "besoin_detecte": "Societe informatique seeking stagiaire dev",
            "objet": f"Stage dev - {nom}",
            "corps_mail": "Bonjour,\n\nJe recherche un stage en developpement.",
            "rationale": "Societe informatique, stack compatible.",
        }, ensure_ascii=False)
        conn.execute(
            "INSERT INTO qualifications (prospect_id, model, score, recommande, argument, json_raw) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pid, "Qwen3.8_Flash-3", 70, 1, "Societe informatique", json_raw),
        )
        conn.commit()
        return pid
    finally:
        conn.close()


def _review_card(html: str, pid: int) -> str:
    """Extrait le bloc HTML de la carte /review d'un prospect (entre ses formulaires).

    Chaque prospect QUALIFIE porte un formulaire d'action par prospect_id ;
    la carte commence au <form> precedent le premier bouton de la carte et
    s'arrete au <form> du prospect suivant (ou </main> a defaut).
    """
    marker = f"/review/{pid}"
    premiere = html.find(marker)
    if premiere == -1:
        return ""
    # remonter au <form> qui precede la premiere occurrence
    debut = html.rfind("<form", 0, premiere)
    if debut == -1:
        debut = 0
    suivant = html.find(marker, premiere + 1)
    if suivant == -1:
        fin = html.find("</main>", premiere)
        fin = fin if fin != -1 else len(html)
    else:
        fin = html.rfind("<form", 0, suivant)
        fin = fin if fin != -1 else suivant
    return html[debut:fin]


def _button_tag(html: str, action: str) -> str:
    """Retourne la balise <button> complete liee a une action ("" si absente).

    Cherche d'abord un `value="action"` dans la balise, puis a defaut le
    libelle du bouton (Valider / Enregistrer / Refuser) pour rester robuste
    aux variantes de markup du template review.html.
    """
    pattern = re.compile(r"<button\b[^>]*\bvalue=[\"']" + re.escape(action) + r"[\"'][^>]*>")
    m = pattern.search(html)
    if m:
        return m.group(0)
    libelle = {"valider": "Valider", "editer_valider": "Enregistrer", "refuser": "Refuser"}.get(action)
    if libelle:
        pos = html.find(f">{libelle}")
        if pos != -1:
            debut = html.rfind("<button", 0, pos)
            if debut != -1:
                fin = html.find(">", debut)
                if fin != -1:
                    return html[debut:fin + 1]
    return ""


# ---------------------------------------------------------------------------
# Tests GET / (dashboard)
# ---------------------------------------------------------------------------
class TestDashboard:
    def test_dashboard_200(self, client, db_with_data):
        """GET / retourne 200 et contient les compteurs de statut."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Tableau de bord" in resp.text
        assert "Prospects par statut" in resp.text

    def test_dashboard_compteurs(self, client, db_with_data):
        """Le dashboard affiche les compteurs par statut."""
        resp = client.get("/")
        assert resp.status_code == 200
        # Il doit y avoir au moins 2 prospects QUALIFIE et 1 ENVOYE
        assert "QUALIFIE" in resp.text
        assert "ENVOYE" in resp.text

    def test_dashboard_quota(self, client, db_with_data):
        """Le dashboard affiche le quota SMTP du jour."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Quota SMTP" in resp.text

    def test_dashboard_derniers_envois(self, client, db_with_data):
        """Le dashboard affiche les derniers envois."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Derniers envois" in resp.text

    def test_dashboard_relances(self, client, db_with_data):
        """Le dashboard affiche la section relances J+7."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Relances" in resp.text

    def test_dashboard_empty_db(self, client, initialized_db):
        """Le dashboard fonctionne avec une base vide."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Tableau de bord" in resp.text


# ---------------------------------------------------------------------------
# Tests GET /review
# ---------------------------------------------------------------------------
class TestReview:
    def test_review_200(self, client, db_with_data):
        """GET /review retourne 200 et affiche les prospects QUALIFIE."""
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "Revue des prospects" in resp.text

    def test_review_affiche_prospects_qualifie(self, client, db_with_data):
        """GET /review affiche les 2 prospects QUALIFIE avec leurs champs éditables."""
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "ACME WEB SARL" in resp.text
        assert "BETA LOGICIEL SAS" in resp.text
        # Champs éditables
        assert 'name="objet"' in resp.text
        assert 'name="corps_mail"' in resp.text
        # Boutons d'action
        assert "Valider" in resp.text
        assert "Enregistrer" in resp.text
        assert "Refuser" in resp.text
        # L'objet et le corps sont pré-remplis depuis json_raw
        assert "Recherche stage développeur - mai 2027" in resp.text

    def test_review_aucun_prospect(self, client, initialized_db):
        """GET /review avec base vide affiche un message 'aucun prospect'."""
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "Aucun prospect" in resp.text or "aucun prospect" in resp.text.lower()

    def test_review_affiche_besoin_et_rationale(self, client, db_with_data):
        """GET /review affiche le besoin détecté et le rationale."""
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "Agence web cherchant un stagiaire dev" in resp.text
        assert "Agence web Python/Django" in resp.text


# ---------------------------------------------------------------------------
# Tests GET /review — badge « E-mail manquant » / contrat email_manquant
# ---------------------------------------------------------------------------
class TestReviewEmailManquant:
    """Contrat `email_manquant` : email_contact None, "" ou "   " => badge + boutons désactivés."""

    # --- Rendu du contexte email_manquant (None, "", "   ") ---

    def test_email_manquant_none(self, client, web_app, initialized_db):
        """email_contact=None => email_manquant vrai dans le contexte rendu."""
        pid = _insert_review_prospect(initialized_db, "33333333300033", "GAMMA SANS EMAIL", None)
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "GAMMA SANS EMAIL" in resp.text
        assert "E-mail manquant" in resp.text
        assert _review_card(resp.text, pid)

    def test_email_manquant_vide(self, client, web_app, initialized_db):
        """email_contact="" => email_manquant vrai, badge « E-mail manquant » rendu."""
        pid = _insert_review_prospect(initialized_db, "44444444400044", "DELTA EMAIL VIDE", "")
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "DELTA EMAIL VIDE" in resp.text
        assert "E-mail manquant" in resp.text
        assert _review_card(resp.text, pid)

    def test_email_manquant_espaces(self, client, web_app, initialized_db):
        """email_contact="   " => email_manquant vrai, badge « E-mail manquant » rendu."""
        pid = _insert_review_prospect(initialized_db, "55555555500055", "EPSILON EMAIL ESPACES", "   ")
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "EPSILON EMAIL ESPACES" in resp.text
        assert "E-mail manquant" in resp.text
        assert _review_card(resp.text, pid)

    def test_email_manquant_present_si_absent(self, client, web_app, initialized_db):
        """Un seul prospect sans e-mail suffit a faire apparaitre le badge sur /review."""
        _insert_review_prospect(initialized_db, "66666666600066", "ZETA UNIQUE SANS EMAIL", None)
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "E-mail manquant" in resp.text

    # --- Boutons désactivés pour un prospect sans e-mail ---

    def test_boutons_valider_desactives_email_absent(self, client, web_app, initialized_db):
        """Sans e-mail : valider et editer_valider ont l'attribut disabled."""
        pid = _insert_review_prospect(initialized_db, "77777777700077", "ETA PAS D EMAIL", None)
        resp = client.get("/review")
        assert resp.status_code == 200
        carte = _review_card(resp.text, pid)
        assert carte, "la carte du prospect sans e-mail doit etre rendue"

        bouton_valider = _button_tag(carte, "valider")
        assert bouton_valider, "le bouton valider doit etre present"
        assert "disabled" in bouton_valider

        bouton_editer = _button_tag(carte, "editer_valider")
        assert bouton_editer, "le bouton editer_valider doit etre present"
        assert "disabled" in bouton_editer

    def test_bouton_refuser_actif_email_absent(self, client, web_app, initialized_db):
        """Sans e-mail : le bouton refuser reste actif (pas de disabled)."""
        pid = _insert_review_prospect(initialized_db, "88888888800088", "THETA REFUSER ACTIF", None)
        resp = client.get("/review")
        assert resp.status_code == 200
        carte = _review_card(resp.text, pid)
        assert carte

        bouton_refuser = _button_tag(carte, "refuser")
        assert bouton_refuser, "le bouton refuser doit etre present"
        assert "disabled" not in bouton_refuser

    # --- Prospect avec e-mail valide : pas de badge, boutons actifs ---

    def test_email_valide_pas_de_badge_boutons_actifs(self, client, db_with_data):
        """Avec e-mail valide : pas de badge « E-mail manquant », boutons actifs."""
        pid = db_with_data["pid1"]  # contact@acme.fr
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "ACME WEB SARL" in resp.text
        assert "E-mail manquant" not in resp.text

        carte = _review_card(resp.text, pid)
        assert carte

        bouton_valider = _button_tag(carte, "valider")
        assert bouton_valider, "le bouton valider doit etre present"
        assert "disabled" not in bouton_valider

        bouton_editer = _button_tag(carte, "editer_valider")
        assert bouton_editer, "le bouton editer_valider doit etre present"
        assert "disabled" not in bouton_editer

        bouton_refuser = _button_tag(carte, "refuser")
        assert bouton_refuser, "le bouton refuser doit etre present"
        assert "disabled" not in bouton_refuser

    # --- Prospects protégés KORALIX / NIMBUS.FR : rendu non cassé ---

    def test_proteges_koralix_idfr_rendu_non_casse(self, client, web_app, initialized_db):
        """KORALIX et NIMBUS.FR (avec e-mail) rendent sans badge et sans erreur."""
        pid_koralix = _insert_review_prospect(initialized_db, "99999999900099", "KORALIX", "contact@koralix.fr")
        pid_idfr = _insert_review_prospect(initialized_db, "00000000100001", "NIMBUS.FR", "contact@nimbus.fr")
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "KORALIX" in resp.text
        assert "NIMBUS.FR" in resp.text
        assert "E-mail manquant" not in resp.text
        assert _review_card(resp.text, pid_koralix)
        assert _review_card(resp.text, pid_idfr)

    def test_proteges_koralix_idfr_sans_email_rendu_non_casse(self, client, web_app, initialized_db):
        """KORALIX et NIMBUS.FR sans e-mail : rendu OK, badge present, refuser reste actif."""
        pid_koralix = _insert_review_prospect(initialized_db, "99999999800098", "KORALIX", None)
        pid_idfr = _insert_review_prospect(initialized_db, "00000000200002", "NIMBUS.FR", "   ")
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "KORALIX" in resp.text
        assert "NIMBUS.FR" in resp.text
        assert "E-mail manquant" in resp.text

        for pid in (pid_koralix, pid_idfr):
            carte = _review_card(resp.text, pid)
            assert carte, f"la carte du protege {pid} doit etre rendue"
            bouton_refuser = _button_tag(carte, "refuser")
            assert bouton_refuser, "le bouton refuser doit rester present"
            assert "disabled" not in bouton_refuser


# ---------------------------------------------------------------------------
# Tests POST /review/{prospect_id}
# ---------------------------------------------------------------------------
class TestReviewAction:
    def test_valider_prospect(self, client, db_with_data):
        """POST /review/{id} avec action=valider transition QUALIFIE -> A_ENVOYER."""
        pid = db_with_data["pid1"]
        resp = client.post(
            f"/review/{pid}",
            data={"action": "valider"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/review" in resp.headers["location"]

        # Vérifier que le prospect est maintenant A_ENVOYER
        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "A_ENVOYER"
        finally:
            conn.close()

    def test_valider_prospect_follow_redirect(self, client, db_with_data):
        """POST /review/{id} avec action=valider suit la redirection vers /review."""
        pid = db_with_data["pid1"]
        resp = client.post(
            f"/review/{pid}",
            data={"action": "valider"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "Revue des prospects" in resp.text

    def test_refuser_prospect(self, client, db_with_data):
        """POST /review/{id} avec action=refuser transition QUALIFIE -> REFUSE."""
        pid = db_with_data["pid2"]
        resp = client.post(
            f"/review/{pid}",
            data={"action": "refuser", "raison": "Non pertinent"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "REFUSE"
        finally:
            conn.close()

    def test_editer_valider_prospect(self, client, db_with_data):
        """POST /review/{id} avec action=editer_valider met à jour json_raw et transition A_ENVOYER."""
        pid = db_with_data["pid1"]
        nouvel_objet = "Objet modifié par test web"
        nouveau_corps = "Corps modifié par test web.\nNouveau contenu."
        resp = client.post(
            f"/review/{pid}",
            data={
                "action": "editer_valider",
                "objet": nouvel_objet,
                "corps_mail": nouveau_corps,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            # Vérifier la transition
            assert statut_actuel(conn, pid) == "A_ENVOYER"
            # Vérifier que json_raw a été mis à jour
            row = conn.execute(
                "SELECT json_raw FROM qualifications WHERE id = ("
                "SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = ?)",
                (pid,),
            ).fetchone()
            import json as _json

            data = _json.loads(row["json_raw"])
            assert data["objet"] == nouvel_objet
            assert data["corps_mail"] == nouveau_corps
        finally:
            conn.close()

    def test_review_prospect_inexistant(self, client, db_with_data):
        """POST /review/99999 retourne 404 pour un prospect inexistant."""
        resp = client.post(
            "/review/99999",
            data={"action": "valider"},
            follow_redirects=False,
        )
        assert resp.status_code == 404

    def test_review_prospect_non_qualifie(self, client, db_with_data):
        """POST /review/{id} retourne 400 si le prospect n'est pas QUALIFIE."""
        pid = db_with_data["pid3"]  # ENVOYE
        resp = client.post(
            f"/review/{pid}",
            data={"action": "valider"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "QUALIFIE" in resp.text

    def test_review_action_invalide(self, client, db_with_data):
        """POST /review/{id} avec action invalide retourne 400."""
        pid = db_with_data["pid1"]
        resp = client.post(
            f"/review/{pid}",
            data={"action": "invalide"},
            follow_redirects=False,
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Tests GET /prospects
# ---------------------------------------------------------------------------
class TestProspects:
    def test_prospects_200(self, client, db_with_data):
        """GET /prospects retourne 200 et affiche la liste."""
        resp = client.get("/prospects")
        assert resp.status_code == 200
        assert "Prospects" in resp.text

    def test_prospects_affiche_prospects(self, client, db_with_data):
        """GET /prospects affiche les prospects avec leurs statuts."""
        resp = client.get("/prospects")
        assert resp.status_code == 200
        assert "ACME WEB SARL" in resp.text
        assert "BETA LOGICIEL SAS" in resp.text

    def test_prospects_filtre_statut(self, client, db_with_data):
        """GET /prospects?statut=QUALIFIE filtre par statut."""
        resp = client.get("/prospects", params={"statut": "QUALIFIE"})
        assert resp.status_code == 200
        # Les prospects QUALIFIE doivent être présents
        assert "QUALIFIE" in resp.text

    def test_prospects_filtre_statut_invalide(self, client, db_with_data):
        """GET /prospects?statut=INVALIDE retourne 400."""
        resp = client.get("/prospects", params={"statut": "STATUT_INEXISTANT"})
        assert resp.status_code == 400

    def test_prospects_filtre_envoye(self, client, db_with_data):
        """GET /prospects?statut=ENVOYE filtre les prospects ENVOYE."""
        resp = client.get("/prospects", params={"statut": "ENVOYE"})
        assert resp.status_code == 200
        assert "ENVOYE" in resp.text

    def test_prospects_bouton_reponse(self, client, db_with_data):
        """GET /prospects affiche les boutons REPONDU/REFUSER pour ENVOYE/RELANCE."""
        resp = client.get("/prospects")
        assert resp.status_code == 200
        assert "REPONDU" in resp.text
        assert "REFUSER" in resp.text


# ---------------------------------------------------------------------------
# Tests POST /prospects/{prospect_id}/reply
# ---------------------------------------------------------------------------
class TestProspectsReply:
    def test_reply_repondu(self, client, db_with_data):
        """POST /prospects/{id}/reply avec action=repondu transition ENVOYE -> REPONDU."""
        pid = db_with_data["pid3"]  # ENVOYE
        resp = client.post(
            f"/prospects/{pid}/reply",
            data={"action": "repondu"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "REPONDU"
        finally:
            conn.close()

    def test_reply_refuser(self, client, db_with_data):
        """POST /prospects/{id}/reply avec action=refuser transition ENVOYE -> REFUSE."""
        pid = db_with_data["pid3"]  # ENVOYE
        resp = client.post(
            f"/prospects/{pid}/reply",
            data={"action": "refuser", "note": "Refusé après réponse"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "REFUSE"
        finally:
            conn.close()

    def test_reply_prospect_inexistant(self, client, db_with_data):
        """POST /prospects/99999/reply retourne 404."""
        resp = client.post(
            "/prospects/99999/reply",
            data={"action": "repondu"},
            follow_redirects=False,
        )
        assert resp.status_code == 404

    def test_reply_statut_non_autorise(self, client, db_with_data):
        """POST /prospects/{id}/reply retourne 400 si le statut n'est pas ENVOYE/RELANCE."""
        pid = db_with_data["pid1"]  # QUALIFIE (pas ENVOYE/RELANCE)
        resp = client.post(
            f"/prospects/{pid}/reply",
            data={"action": "repondu"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "ENVOYE" in resp.text or "RELANCE" in resp.text

    def test_reply_action_invalide(self, client, db_with_data):
        """POST /prospects/{id}/reply avec action invalide retourne 400."""
        pid = db_with_data["pid3"]
        resp = client.post(
            f"/prospects/{pid}/reply",
            data={"action": "invalide"},
            follow_redirects=False,
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Tests GET /health
# ---------------------------------------------------------------------------
class TestHealth:
    def test_health_ok(self, client, initialized_db):
        """GET /health retourne 200 avec le statut de la base."""
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["app"] == "prospection.web.app"
        assert data["db_exists"] is True
        assert "nb_prospects" in data
        assert "db_wal_mode" in data

    def test_health_db_info(self, client, db_with_data):
        """GET /health retourne les infos de la base avec des données."""
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["nb_tables"] >= 7  # 7 tables minimum
        # Au moins 4 prospects créés par db_with_data
        assert data["nb_prospects"] >= 4


# ---------------------------------------------------------------------------
# Tests de non-régression : machine à états
# ---------------------------------------------------------------------------
class TestMachineAEtats:
    """Vérifie que les routes web respectent la machine à états via db.transition()."""

    def test_valider_passe_par_transition(self, client, db_with_data):
        """La validation passe QUALIFIE -> A_ENVOYER (transition autorisée)."""
        pid = db_with_data["pid1"]
        client.post(f"/review/{pid}", data={"action": "valider"}, follow_redirects=False)

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "A_ENVOYER"
        finally:
            conn.close()

    def test_refuser_passe_par_transition(self, client, db_with_data):
        """Le refus passe QUALIFIE -> REFUSE (transition autorisée)."""
        pid = db_with_data["pid2"]
        client.post(f"/review/{pid}", data={"action": "refuser"}, follow_redirects=False)

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "REFUSE"
        finally:
            conn.close()

    def test_reply_repondu_passe_par_transition(self, client, db_with_data):
        """La réponse passe ENVOYE -> REPONDU (transition autorisée)."""
        pid = db_with_data["pid3"]
        client.post(f"/prospects/{pid}/reply", data={"action": "repondu"}, follow_redirects=False)

        from prospection.db import connect, statut_actuel
        from prospection.web.app import _get_db_path

        conn = connect(_get_db_path())
        try:
            assert statut_actuel(conn, pid) == "REPONDU"
        finally:
            conn.close()

    def test_transition_interdite_niveau_terminal(self, client, db_with_data):
        """Un prospect REFUSE ne peut pas être marqué REPONDU via /prospects/reply."""
        pid = db_with_data["pid4"]  # REFUSE
        resp = client.post(
            f"/prospects/{pid}/reply",
            data={"action": "repondu"},
            follow_redirects=False,
        )
        # REFUSE est terminal, pas ENVOYE/RELANCE -> 400
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Tests d'authentification WEB_TOKEN (T4)
# ---------------------------------------------------------------------------
class TestAuthWebToken:
    """Middleware d'authentification : WEB_TOKEN relu a chaque requete."""

    def test_sans_jeton_401(self, client, db_with_data, monkeypatch):
        """WEB_TOKEN defini, aucun jeton fourni => 401 + message d'erreur JSON."""
        monkeypatch.setenv("WEB_TOKEN", "secret123")
        resp = client.get("/")
        assert resp.status_code == 401
        assert resp.json() == {"erreur": "authentification requise"}

    def test_jeton_valide_header_et_cookie_200(self, client, db_with_data, monkeypatch):
        """Header X-Web-Token OU cookie web_token valides => 200."""
        monkeypatch.setenv("WEB_TOKEN", "secret123")
        resp = client.get("/", headers={"X-Web-Token": "secret123"})
        assert resp.status_code == 200
        assert "Tableau de bord" in resp.text

        client.cookies.set("web_token", "secret123")
        resp_cookie = client.get("/")
        assert resp_cookie.status_code == 200
        client.cookies.clear()

    def test_web_token_absent_200(self, client, db_with_data, monkeypatch):
        """WEB_TOKEN vide/absent => aucun controle, comportement local inchangé."""
        monkeypatch.delenv("WEB_TOKEN", raising=False)
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Tableau de bord" in resp.text


# ---------------------------------------------------------------------------
# Tests GET /review — badge alignement domaine (T11)
# ---------------------------------------------------------------------------
class TestReviewAlignementDomaine:
    """Badge T11 : alignement e-mail / domaine du site, via mail.sender._domaine_coherent.

    Le badge est rendu dans l'en-tete de la carte (avant le <form>) : les tests
    portent donc sur la page complete, la base temporaire etant non ambigue.
    """

    def test_domaine_aligne_badge_vert_sans_alerte(self, client, db_with_data):
        """contact@acme.fr sur https://acme.fr : badge vert, aucune alerte."""
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "ACME WEB SARL" in resp.text
        # Badge vert present (les 2 prospects db_with_data sont alignes).
        assert "badge-domaine-ok" in resp.text
        assert "Domaine aligné" in resp.text
        # Aucune alerte « domaine different » nulle part sur la page.
        assert "badge-domaine-alerte" not in resp.text
        assert "domaine different" not in resp.text

    def test_domaine_different_alerte_affichee(self, client, web_app, initialized_db):
        """contact@autre-domaine.fr sur https://121212121.fr : alerte + motif."""
        pid = _insert_review_prospect(
            initialized_db, "12121212100012", "KAPPA DOMAINE DIFFERENT",
            "contact@autre-domaine.fr",
        )
        resp = client.get("/review")
        assert resp.status_code == 200
        assert "KAPPA DOMAINE DIFFERENT" in resp.text
        assert _review_card(resp.text, pid)
        # Alerte orange avec le motif de la garde T1 (e-mail vs site).
        assert "badge-domaine-alerte" in resp.text
        assert "domaine different" in resp.text
        assert "autre-domaine.fr" in resp.text
        assert "121212121.fr" in resp.text
        # Pas de badge vert sur cette page (prospect unique, non aligne).
        assert "badge-domaine-ok" not in resp.text
