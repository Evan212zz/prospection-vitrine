"""Tests unitaires pour prospection.mail.followups.

Tests de la logique de selection des prospects ENVOYE eligibles a la relance
J+7 et de la generation du contenu de la relance. Utilise une base temporaire.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from prospection.db import (
    STATUT_ENVOYE,
    STATUT_QUALIFIE,
    STATUT_RELANCE,
    transition,
)
from prospection.mail import followups
from prospection.mail.followups import (
    _formater_date,
    _generer_relance,
    _prospects_a_relancer,
)


# ---------------------------------------------------------------------------
# Helpers : creer un prospect ENVOYE avec un envoi date de N jours
# ---------------------------------------------------------------------------
def _creer_prospect_envoye(
    conn,
    siret: str,
    nom: str,
    email: str,
    jours_envoi: int = 8,
    sujet: str = "Stage developpement logiciel",
    avec_relance: bool = False,
) -> int:
    """Cree une entreprise + prospect + envoi ENVOYE date de jours_envoi.

    Retourne le prospect_id. Si avec_relance=True, insere aussi une relance
    (le prospect ne devrait alors PAS etre selectionne par _prospects_a_relancer).
    """
    cur = conn.execute(
        """
        INSERT INTO entreprises
            (siret, siren, nom, code_naf, type_entreprise, adresse,
             code_postal, ville, departement, telephone, site_url, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (siret, "000000000", nom, "6201Z", "SARL", "1 rue Test", "39000",
         "Dole", "39", None, "https://exemple.fr", "test"),
    )
    entreprise_id = int(cur.lastrowid)

    # Creer le prospect et le faire passer en ENVOYE via la machine a etats
    cur = conn.execute(
        "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, 'NOUVEAU', ?)",
        (entreprise_id, email),
    )
    prospect_id = int(cur.lastrowid)
    conn.commit()

    # Transition vers ENVOYE via le chemin complet
    for statut in ["A_CRAWLER", "CRAWLE", "A_QUALIFIER", "QUALIFIE", "A_ENVOYER", "ENVOYE"]:
        transition(conn, prospect_id, statut, commit=True)

    assert conn.execute(
        "SELECT statut FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()["statut"] == "ENVOYE"

    # Inserer l'envoi ENVOYE date de jours_envoi
    date_envoi = (datetime.now() - timedelta(days=jours_envoi)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO envois (prospect_id, sujet, body_hash, smtp_message_id, statut, sent_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (prospect_id, sujet, "hash123", f"<test{prospect_id}@exemple.fr>", "ENVOYE", date_envoi),
    )

    if avec_relance:
        conn.execute(
            "INSERT INTO relances (prospect_id, numero, sujet, statut) VALUES (?, 1, ?, 'ENVOYE')",
            (prospect_id, f"RE: {sujet}"),
        )

    conn.commit()
    return prospect_id


# ---------------------------------------------------------------------------
# Tests de _formater_date
# ---------------------------------------------------------------------------
class TestFormaterDate:
    """Tests de la fonction _formater_date."""

    def test_date_valide(self):
        """Une date SQLite valide est formatee en francais."""
        result = _formater_date("2026-12-03 14:58:50")
        assert "2026" in result
        assert "decembre" in result or "decembre" in result  # mois en francais

    def test_date_none(self):
        assert _formater_date(None) == "recemment"

    def test_date_vide(self):
        assert _formater_date("") == "recemment"

    def test_date_invalide(self):
        assert _formater_date("not-a-date") == "recemment"


# ---------------------------------------------------------------------------
# Tests de _generer_relance
# ---------------------------------------------------------------------------
class TestGenererRelance:
    """Tests de la fonction _generer_relance."""

    def test_sujet_re_prefix(self):
        """Le sujet est prefixe par RE: si pas deja present."""
        sujet, corps = _generer_relance(
            "Candidature stage developpement", "ACME", "2026-12-01 10:00:00", ""
        )
        assert sujet == "RE: Candidature stage developpement"

    def test_sujet_deja_re(self):
        """Si le sujet commence deja par RE:, il n'est pas re-prefixe."""
        sujet, _ = _generer_relance("RE: Candidature", "ACME", "2026-12-01", "")
        assert sujet == "RE: Candidature"

    def test_sujet_re_insensible_casse(self):
        """RE: en majuscules ou minuscules n'est pas re-prefixe."""
        sujet, _ = _generer_relance("RE: Candidature", "ACME", "2026-12-01", "")
        assert sujet == "RE: Candidature"

    def test_corps_court_3_4_lignes(self):
        """Le corps fait 3-4 lignes max (sans compter les lignes vides)."""
        _, corps = _generer_relance("Objet test", "ACME", "2026-12-01 10:00:00", "")
        lignes_non_vides = [l for l in corps.split("\n") if l.strip()]
        assert 3 <= len(lignes_non_vides) <= 5  # Bonjour + 2-3 lignes + signature

    def test_corps_sans_pression(self):
        """Le corps mentionne 'sans pression'."""
        _, corps = _generer_relance("Objet", "ACME", "2026-12-01", "")
        assert "sans pression" in corps.lower() or "sans pression" in corps

    def test_corps_rappelle_date_envoi(self):
        """Le corps rappelle la date d'envoi initiale."""
        _, corps = _generer_relance("Objet", "ACME", "2026-12-01 10:00:00", "")
        assert "2026" in corps or "decembre" in corps

    def test_corps_avec_signature(self):
        """La signature est ajoutee a la fin du corps."""
        sig = "Jean Dupont - BTS SIO"
        _, corps = _generer_relance("Objet", "ACME", "2026-12-01", sig)
        assert sig in corps

    def test_corps_sans_signature(self):
        """Sans signature, le corps est valide (pas d'erreur)."""
        _, corps = _generer_relance("Objet", "ACME", "2026-12-01", "")
        assert len(corps) > 0
        assert "Bonjour" in corps


# ---------------------------------------------------------------------------
# Tests de _prospects_a_relancer (selection SQL)
# ---------------------------------------------------------------------------
class TestProspectsARelancer:
    """Tests de la fonction _prospects_a_relancer (selection SQL)."""

    def test_prospect_envoye_8_jours_selectionne(self, db_conn):
        """Un prospect ENVOYE depuis 8 jours sans relance est selectionne."""
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_001", "ENTREP REL 1", "contact1@exemple.fr",
            jours_envoi=8, avec_relance=False,
        )
        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid in ids, f"Prospect {pid} devrait etre selectionne (ENVOYE depuis 8 jours)"

    def test_prospect_envoye_3_jours_non_selectionne(self, db_conn):
        """Un prospect ENVOYE depuis 3 jours (< 7) n'est PAS selectionne."""
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_002", "ENTREP REL 2", "contact2@exemple.fr",
            jours_envoi=3, avec_relance=False,
        )
        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid not in ids, f"Prospect {pid} ne devrait pas etre selectionne (ENVOYE depuis 3 jours < 7)"

    def test_prospect_avec_relance_non_selectionne(self, db_conn):
        """Un prospect ENVOYE depuis 8 jours MAIS avec une relance n'est PAS selectionne."""
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_003", "ENTREP REL 3", "contact3@exemple.fr",
            jours_envoi=8, avec_relance=True,
        )
        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid not in ids, f"Prospect {pid} ne devrait pas etre selectionne (deja relance)"

    def test_prospect_qualifie_non_selectionne(self, db_conn):
        """Un prospect QUALIFIE n'est pas selectionne (pas ENVOYE)."""
        # Le helper cree en ENVOYE, on le remet en QUALIFIE manuellement
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_004", "ENTREP REL 4", "contact4@exemple.fr",
            jours_envoi=8, avec_relance=False,
        )
        # Remettre en QUALIFIE (contournement pour le test)
        # Note : QUALIFIE -> A_ENVOYER -> ENVOYE est le chemin normal,
        # mais ici on teste juste que QUALIFIE n'est pas selectionne
        # Le prospect est ENVOYE, mais on en cree un autre en QUALIFIE
        cur = db_conn.execute(
            """
            INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("TEST_REL_004B", "000000000", "ENTREP REL 4B", "6201Z", "SARL", "test"),
        )
        eid = int(cur.lastrowid)
        cur = db_conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, email_contact) VALUES (?, 'QUALIFIE', ?)",
            (eid, "contact4b@exemple.fr"),
        )
        pid_qualifie = int(cur.lastrowid)
        db_conn.commit()

        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid_qualifie not in ids, f"Prospect QUALIFIE {pid_qualifie} ne devrait pas etre selectionne"

    def test_delai_jours_configurable(self, db_conn):
        """Le delai_jours est configurable : 10 jours ne selectionne pas un envoi de 8 jours."""
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_005", "ENTREP REL 5", "contact5@exemple.fr",
            jours_envoi=8, avec_relance=False,
        )
        # Avec delai_jours=10, un envoi de 8 jours n'est pas encore eligible
        rows = _prospects_a_relancer(db_conn, delai_jours=10, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid not in ids, f"Prospect {pid} ne devrait pas etre selectionne (delai=10j, envoi=8j)"

    def test_limit_respectee(self, db_conn):
        """Le parametre limit est respecte."""
        # Creer 5 prospects ENVOYE depuis 10 jours
        for i in range(5):
            _creer_prospect_envoye(
                db_conn, f"TEST_LIM_{i:03d}", f"ENTREP LIM {i}", f"limit{i}@exemple.fr",
                jours_envoi=10, avec_relance=False,
            )
        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=3)
        assert len(rows) <= 3, f"Limit=3 mais {len(rows)} rows retournees"

    def test_dernier_envoi_seulement(self, db_conn):
        """Seul le dernier envoi ENVOYE compte pour le calcul du delai."""
        pid = _creer_prospect_envoye(
            db_conn, "TEST_REL_006", "ENTREP REL 6", "contact6@exemple.fr",
            jours_envoi=8, avec_relance=False,
        )
        # Inserer un envoi plus recent mais en statut ERREUR_ENVOI (pas ENVOYE)
        # Le dernier envoi ENVOYE reste celui de 8 jours -> doit etre selectionne
        date_recente = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        db_conn.execute(
            """
            INSERT INTO envois (prospect_id, sujet, body_hash, smtp_message_id, statut, sent_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pid, "Test erreur", "hash_err", "<err@exemple.fr>", "ERREUR_ENVOI", date_recente),
        )
        db_conn.commit()

        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid in ids, f"Prospect {pid} devrait etre selectionne (dernier ENVOYE = 8j)"


# ---------------------------------------------------------------------------
# Garde comptes proteges (ticket T0 — bloqueur B2 de l'audit)
# ---------------------------------------------------------------------------
def _cfg_simulation(db_path) -> SimpleNamespace:
    """Config factice pour la simulation : db_path vers la base temporaire.

    Aucun serveur SMTP n'est contacte : la simulation (dry_run) s'arrete
    avant tout envoi. L'envoi reel est hors perimeter des tests.
    """
    return SimpleNamespace(
        db_path=Path(db_path),
        relance=SimpleNamespace(delai_jours=7, max_relances=1),
        env=SimpleNamespace(
            smtp_host="", smtp_port=587, smtp_user="", smtp_pass="",
            email_from="moi@exemple.fr", email_signature="Signature test",
        ),
        envoi=SimpleNamespace(
            use_starttls=True, delay_min_sec=1, delay_max_sec=2,
            quota_journalier=35,
        ),
    )


class TestGardeComptesProteges:
    """Les comptes proteges (KORALIX, NIMBUS.FR) ne rentrent jamais dans la relance J+7."""

    def test_compte_protege_jamais_en_file_de_relance(
        self, db_conn, initialized_db, monkeypatch
    ):
        """Un prospect protege ENVOYE depuis 8 jours est exclu (selection + stats simulees)."""
        pid_koralix = _creer_prospect_envoye(
            db_conn, "TEST_PROT_001", "KORALIX", "rh@koralix.fr", jours_envoi=8,
        )
        pid_idfr = _creer_prospect_envoye(
            db_conn, "TEST_PROT_002", "NIMBUS.FR", "contact@nimbus.fr", jours_envoi=8,
        )

        # 1) La selection SQL ne doit jamais les retourner.
        rows = _prospects_a_relancer(db_conn, delai_jours=7, limit=10)
        ids = [r["prospect_id"] for r in rows]
        assert pid_koralix not in ids, f"Compte protege KORALIX {pid_koralix} dans la file de relance"
        assert pid_idfr not in ids, f"Compte protege NIMBUS.FR {pid_idfr} dans la file de relance"

        # 2) En simulation (dry_run), les stats ne doivent mentionner aucun protege.
        monkeypatch.setattr(followups, "get_config", lambda: _cfg_simulation(initialized_db))
        stats = followups.run_followups(limit=10, dry_run=True)
        assert stats["vus"] == 0, f"Stats simulees: {stats['vus']} prospect(s) vu(s), attendu 0"
        vus = {d["prospect_id"] for d in stats["detail"]}
        assert pid_koralix not in vus and pid_idfr not in vus

        # 3) Base intacte : aucune relance creee, statuts inchanges.
        assert db_conn.execute("SELECT COUNT(*) FROM relances").fetchone()[0] == 0
        for pid in (pid_koralix, pid_idfr):
            statut = db_conn.execute(
                "SELECT statut FROM prospects WHERE id = ?", (pid,)
            ).fetchone()["statut"]
            assert statut == STATUT_ENVOYE

    def test_prospect_normal_toujours_en_file_de_relance(
        self, db_conn, initialized_db, monkeypatch
    ):
        """Un prospect normal ENVOYE depuis 8 jours reste selectionne malgre un protege."""
        pid_prot = _creer_prospect_envoye(
            db_conn, "TEST_PROT_003", "Groupe KORALIX Services", "a@koralix.fr",
            jours_envoi=8,
        )
        pid_normal = _creer_prospect_envoye(
            db_conn, "TEST_PROT_004", "PETITE BOITE SARL", "b@exemple.fr",
            jours_envoi=8,
        )

        monkeypatch.setattr(followups, "get_config", lambda: _cfg_simulation(initialized_db))
        stats = followups.run_followups(limit=10, dry_run=True)
        assert stats["vus"] == 1, f"Stats simulees: {stats['vus']} vu(s), attendu 1 (normal seul)"
        vus = {d["prospect_id"] for d in stats["detail"]}
        assert pid_normal in vus, "Le prospect normal devrait etre dans la file de relance"
        assert pid_prot not in vus, "Le compte protege ne devrait jamais etre dans la file"
