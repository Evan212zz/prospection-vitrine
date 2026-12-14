"""Tests unitaires pour prospection.db (machine a etats, transitions, quota).

Utilise une base SQLite temporaire (fixture ``initialized_db``) pour ne jamais
toucher la base de production.
"""
from __future__ import annotations

from prospection.db import (
    STATUT_A_CRAWLER,
    STATUT_A_ENVOYER,
    STATUT_A_QUALIFIER,
    STATUT_BOUNCE,
    STATUT_CRAWLE,
    STATUT_ENVOYE,
    STATUT_ERREUR_CRAWL,
    STATUT_ERREUR_LLM,
    STATUT_ERREUR_MX,
    STATUT_NOUVEAU,
    STATUT_QUALIFIE,
    STATUT_REFUSE,
    STATUT_RELANCE,
    STATUT_REPONDU,
    STATUTS_TERMINAUX,
    STATUTS_VALIDES,
    DATE_GARDE_MESSAGE_ID,
    TRANSITIONS,
    connect,
    controles_audit,
    est_reessayable,
    est_terminal,
    incrementer_quota,
    init_db,
    quota_aujourdhui,
    quota_disponible,
    repercuter_score,
    statut_actuel,
    transition,
    transition_autorisee,
)


# ---------------------------------------------------------------------------
# Tests de la machine a etats
# ---------------------------------------------------------------------------
class TestStatuts:
    """Tests sur les constantes de statuts et terminaux."""

    def test_statuts_terminaux_sans_transitions_sortantes(self):
        """Aucun statut terminal ne doit avoir de transitions sortantes."""
        for statut in STATUTS_TERMINAUX:
            assert len(TRANSITIONS[statut]) == 0, (
                f"{statut} est terminal mais a des transitions sortantes: {TRANSITIONS[statut]}"
            )

    def test_tous_statuts_valides_ont_des_transitions(self):
        """Tous les statuts valides doivent etre cles dans TRANSITIONS."""
        assert set(TRANSITIONS.keys()) == STATUTS_VALIDES

    def test_est_terminal(self):
        assert est_terminal(STATUT_REPONDU)
        assert est_terminal(STATUT_BOUNCE)
        assert est_terminal(STATUT_ERREUR_MX)
        # REFUSE n'est plus strictement terminal : deux relances MANUELLES
        # (REFUSE -> A_CRAWLER et REFUSE -> NOUVEAU) permettent de corriger un
        # refus dû à une ancienne politique du crawler (prospect radar avec
        # json_raw, ou repêchage sans URL connue vers find_urls).
        assert not est_terminal(STATUT_REFUSE)
        assert not est_terminal(STATUT_NOUVEAU)
        assert not est_terminal(STATUT_ENVOYE)
        assert not est_terminal(STATUT_RELANCE)

    def test_relance_manuelle_refuse(self):
        """REFUSE a deux arêtes sortantes manuelles : A_CRAWLER et NOUVEAU."""
        cibles = TRANSITIONS[STATUT_REFUSE]
        assert cibles == {STATUT_A_CRAWLER, STATUT_NOUVEAU}
        assert transition_autorisee(STATUT_REFUSE, STATUT_A_CRAWLER)
        assert transition_autorisee(STATUT_REFUSE, STATUT_NOUVEAU)
        # Aucune autre cible : surtout pas de retour direct vers l'envoi.
        assert not transition_autorisee(STATUT_REFUSE, STATUT_ENVOYE)
        assert not transition_autorisee(STATUT_REFUSE, STATUT_QUALIFIE)
        assert not transition_autorisee(STATUT_REFUSE, STATUT_CRAWLE)

    def test_garde_fou_terminaux_et_pas_de_retour_crawl_depuis_envoi(self):
        """Garde-fou : terminaux sans arête ; pas de A_CRAWLER depuis A_ENVOYER/ENVOYE."""
        # Les terminaux stricts n'ont aucune arête sortante.
        for statut in (STATUT_REPONDU, STATUT_BOUNCE, STATUT_ERREUR_MX):
            assert TRANSITIONS[statut] == frozenset(), (
                f"{statut} devrait être terminal sans arête sortante"
            )
            assert not transition_autorisee(statut, STATUT_A_CRAWLER)
        # Aucun chemin direct A_ENVOYER -> A_CRAWLER ni ENVOYE -> A_CRAWLER.
        assert STATUT_A_CRAWLER not in TRANSITIONS[STATUT_A_ENVOYER]
        assert STATUT_A_CRAWLER not in TRANSITIONS[STATUT_ENVOYE]
        assert not transition_autorisee(STATUT_A_ENVOYER, STATUT_A_CRAWLER)
        assert not transition_autorisee(STATUT_ENVOYE, STATUT_A_CRAWLER)

    def test_est_reessayable(self):
        assert est_reessayable(STATUT_ERREUR_CRAWL)
        assert est_reessayable(STATUT_ERREUR_LLM)
        assert not est_reessayable(STATUT_ERREUR_MX)
        assert not est_reessayable(STATUT_BOUNCE)
        assert not est_reessayable(STATUT_NOUVEAU)


# ---------------------------------------------------------------------------
# Tests des transitions
# ---------------------------------------------------------------------------
class TestTransitions:
    """Tests de transition() et transition_autorisee()."""

    def test_chemin_nominal_complet(self, db_conn, sample_prospect):
        """Chemin nominal : NOUVEAU -> ... -> REPONDU (toutes les transitions)."""
        pid = sample_prospect
        chemin = [
            STATUT_A_CRAWLER,
            STATUT_CRAWLE,
            STATUT_A_QUALIFIER,
            STATUT_QUALIFIE,
            STATUT_A_ENVOYER,
            STATUT_ENVOYE,
            STATUT_RELANCE,
            STATUT_REPONDU,
        ]
        for cible in chemin:
            ancien, nouveau = transition(db_conn, pid, cible)
            assert nouveau == cible
            assert statut_actuel(db_conn, pid) == cible

    def test_transition_avec_note(self, db_conn, sample_prospect):
        """La note est enregistree lors d'une transition."""
        pid = sample_prospect
        transition(db_conn, pid, STATUT_A_CRAWLER, note="note de test")
        row = db_conn.execute(
            "SELECT note FROM prospects WHERE id = ?", (pid,)
        ).fetchone()
        assert row["note"] == "note de test"

    def test_transition_sans_note_conserve_note_existante(self, db_conn, sample_prospect):
        """Sans note=None, la note existante n'est pas ecrasee."""
        pid = sample_prospect
        transition(db_conn, pid, STATUT_A_CRAWLER, note="premiere note")
        transition(db_conn, pid, STATUT_CRAWLE)  # note=None
        row = db_conn.execute(
            "SELECT note FROM prospects WHERE id = ?", (pid,)
        ).fetchone()
        assert row["note"] == "premiere note"

    def test_transition_interdite_leve_valueerror(self, db_conn, sample_prospect):
        """Les transitions interdites levent une ValueError."""
        pid = sample_prospect
        # NOUVEAU -> QUALIFIE est interdit
        for statut_interdit in [STATUT_QUALIFIE, STATUT_ENVOYE, STATUT_BOUNCE, STATUT_CRAWLE]:
            try:
                transition(db_conn, pid, statut_interdit)
                assert False, f"NOUVEAU -> {statut_interdit} aurait du echouer"
            except ValueError:
                pass

    def test_statut_inconnu_leve_valueerror(self, db_conn, sample_prospect):
        """Un statut inconnu leve une ValueError."""
        pid = sample_prospect
        try:
            transition(db_conn, pid, "INCONNU")
            assert False, "statut INCONNU aurait du echouer"
        except ValueError:
            pass

    def test_prospect_inexistant_leve_valueerror(self, db_conn):
        """Un prospect inexistant leve une ValueError."""
        try:
            transition(db_conn, 999999, STATUT_A_CRAWLER)
            assert False, "prospect 999999 aurait du echouer"
        except ValueError:
            pass

    def test_transition_autorisee(self):
        """transition_autorisee retourne True/False correctement."""
        assert transition_autorisee(STATUT_NOUVEAU, STATUT_A_CRAWLER)
        assert transition_autorisee(STATUT_ENVOYE, STATUT_RELANCE)
        assert transition_autorisee(STATUT_ENVOYE, STATUT_REPONDU)
        assert transition_autorisee(STATUT_ENVOYE, STATUT_REFUSE)
        assert transition_autorisee(STATUT_ENVOYE, STATUT_BOUNCE)
        assert transition_autorisee(STATUT_RELANCE, STATUT_REPONDU)
        assert transition_autorisee(STATUT_RELANCE, STATUT_REFUSE)
        assert transition_autorisee(STATUT_RELANCE, STATUT_BOUNCE)
        assert not transition_autorisee(STATUT_NOUVEAU, STATUT_QUALIFIE)
        assert not transition_autorisee(STATUT_NOUVEAU, STATUT_ENVOYE)
        assert not transition_autorisee(STATUT_BOUNCE, STATUT_RELANCE)
        assert not transition_autorisee(STATUT_REPONDU, STATUT_RELANCE)
        assert not transition_autorisee(STATUT_REFUSE, STATUT_ENVOYE)
        assert not transition_autorisee("INCONNU", STATUT_NOUVEAU)

    def test_transitions_envoye(self):
        """ENVOYE -> {RELANCE, REPONDU, REFUSE, BOUNCE} sont autorisees."""
        cibles = TRANSITIONS[STATUT_ENVOYE]
        assert STATUT_RELANCE in cibles
        assert STATUT_REPONDU in cibles
        assert STATUT_REFUSE in cibles
        assert STATUT_BOUNCE in cibles
        # Pas d'autres cibles depuis ENVOYE
        assert len(cibles) == 4

    def test_transitions_relance(self):
        """RELANCE -> {REPONDU, REFUSE, BOUNCE} sont autorisees."""
        cibles = TRANSITIONS[STATUT_RELANCE]
        assert STATUT_REPONDU in cibles
        assert STATUT_REFUSE in cibles
        assert STATUT_BOUNCE in cibles
        assert len(cibles) == 3

    def test_transitions_qualifie(self):
        """QUALIFIE -> {A_ENVOYER, REFUSE, A_CRAWLER} sont autorisees."""
        cibles = TRANSITIONS[STATUT_QUALIFIE]
        assert STATUT_A_ENVOYER in cibles
        assert STATUT_REFUSE in cibles
        assert STATUT_A_CRAWLER in cibles
        assert len(cibles) == 3

    def test_relance_manuelle_refuse_vers_nouveau_et_qualifie_vers_a_crawler(
        self, db_conn, sample_prospect
    ):
        """Arêtes manuelles via transition() : REFUSE -> NOUVEAU puis QUALIFIE -> A_CRAWLER."""
        pid = sample_prospect
        # Chemin jusqu'à REFUSE : NOUVEAU -> A_CRAWLER -> REFUSE.
        transition(db_conn, pid, STATUT_A_CRAWLER)
        transition(db_conn, pid, STATUT_REFUSE)
        # Arête manuelle REFUSE -> NOUVEAU (repêchage sans URL connue).
        ancien, nouveau = transition(db_conn, pid, STATUT_NOUVEAU)
        assert ancien == STATUT_REFUSE
        assert nouveau == STATUT_NOUVEAU
        assert statut_actuel(db_conn, pid) == STATUT_NOUVEAU
        # Chemin jusqu'à QUALIFIE : NOUVEAU -> A_CRAWLER -> CRAWLE -> A_QUALIFIER -> QUALIFIE.
        transition(db_conn, pid, STATUT_A_CRAWLER)
        transition(db_conn, pid, STATUT_CRAWLE)
        transition(db_conn, pid, STATUT_A_QUALIFIER)
        transition(db_conn, pid, STATUT_QUALIFIE)
        # Arête manuelle QUALIFIE -> A_CRAWLER (re-qualification sans e-mail).
        ancien, nouveau = transition(db_conn, pid, STATUT_A_CRAWLER)
        assert ancien == STATUT_QUALIFIE
        assert nouveau == STATUT_A_CRAWLER
        assert statut_actuel(db_conn, pid) == STATUT_A_CRAWLER

    def test_erreur_reessayable_crawl(self, db_conn, sample_prospect):
        """ERREUR_CRAWL -> A_CRAWLER (retry) est autorise."""
        pid = sample_prospect
        transition(db_conn, pid, STATUT_A_CRAWLER)
        transition(db_conn, pid, STATUT_ERREUR_CRAWL)
        assert est_reessayable(STATUT_ERREUR_CRAWL)
        ancien, nouveau = transition(db_conn, pid, STATUT_A_CRAWLER)
        assert nouveau == STATUT_A_CRAWLER

    def test_erreur_reessayable_llm(self, db_conn, sample_prospect):
        """ERREUR_LLM -> A_QUALIFIER (retry) est autorise."""
        pid = sample_prospect
        transition(db_conn, pid, STATUT_A_CRAWLER)
        transition(db_conn, pid, STATUT_CRAWLE)
        transition(db_conn, pid, STATUT_A_QUALIFIER)
        transition(db_conn, pid, STATUT_ERREUR_LLM)
        assert est_reessayable(STATUT_ERREUR_LLM)
        ancien, nouveau = transition(db_conn, pid, STATUT_A_QUALIFIER)
        assert nouveau == STATUT_A_QUALIFIER

    def test_bounce_terminal_pas_de_relance(self, db_conn, sample_prospect):
        """BOUNCE est terminal : RELANCE est interdit."""
        pid = sample_prospect
        for s in [STATUT_A_CRAWLER, STATUT_CRAWLE, STATUT_A_QUALIFIER,
                  STATUT_QUALIFIE, STATUT_A_ENVOYER, STATUT_BOUNCE]:
            transition(db_conn, pid, s)
        assert est_terminal(STATUT_BOUNCE)
        try:
            transition(db_conn, pid, STATUT_RELANCE)
            assert False, "BOUNCE -> RELANCE aurait du echouer"
        except ValueError:
            pass

    def test_erreur_mx_terminal(self, db_conn, sample_prospect):
        """ERREUR_MX est terminal : A_ENVOYER est interdit."""
        pid = sample_prospect
        for s in [STATUT_A_CRAWLER, STATUT_CRAWLE, STATUT_A_QUALIFIER,
                  STATUT_QUALIFIE, STATUT_A_ENVOYER, STATUT_ERREUR_MX]:
            transition(db_conn, pid, s)
        assert est_terminal(STATUT_ERREUR_MX)
        try:
            transition(db_conn, pid, STATUT_A_ENVOYER)
            assert False, "ERREUR_MX -> A_ENVOYER aurait du echouer"
        except ValueError:
            pass


# ---------------------------------------------------------------------------
# Tests du quota journalier
# ---------------------------------------------------------------------------
class TestQuota:
    """Tests des fonctions quota_aujourdhui, quota_disponible, incrementer_quota."""

    def test_quota_initial_a_zero(self, db_conn):
        """Le quota du jour commence a 0."""
        q = quota_aujourdhui(db_conn)
        assert q["count"] == 0
        assert q["quota_max"] > 0

    def test_quota_disponible_initial(self, db_conn):
        """quota_disponible = quota_max - 0 = quota_max."""
        q = quota_aujourdhui(db_conn)
        dispo = quota_disponible(db_conn)
        assert dispo == q["quota_max"]

    def test_incrementer_quota(self, db_conn):
        """incrementer_quota augmente le compteur."""
        q0 = quota_aujourdhui(db_conn)
        assert q0["count"] == 0
        n = incrementer_quota(db_conn, 1)
        assert n == 1
        q1 = quota_aujourdhui(db_conn)
        assert q1["count"] == 1
        n = incrementer_quota(db_conn, 5)
        assert n == 6
        q2 = quota_aujourdhui(db_conn)
        assert q2["count"] == 6

    def test_incrementer_quota_negatif_ignore(self, db_conn):
        """incrementer_quota avec n<=0 ne modifie pas le compteur."""
        incrementer_quota(db_conn, 3)
        n = incrementer_quota(db_conn, -1)
        assert n == 3
        q = quota_aujourdhui(db_conn)
        assert q["count"] == 3

    def test_quota_disponible_borne_inferieure(self, db_conn):
        """quota_disponible ne descend jamais sous 0."""
        q = quota_aujourdhui(db_conn)
        max_q = q["quota_max"]
        incrementer_quota(db_conn, max_q + 10)
        dispo = quota_disponible(db_conn)
        assert dispo == 0


# ---------------------------------------------------------------------------
# Tests d'initialisation et schema
# ---------------------------------------------------------------------------
class TestInitDb:
    """Tests de init_db (idempotence, tables, index, WAL, FK)."""

    def test_init_db_idempotent(self, tmp_db_path):
        """init_db peut etre appele plusieurs fois sans erreur."""
        path1 = init_db(tmp_db_path)
        assert path1.exists()
        path2 = init_db(tmp_db_path)
        assert path2 == path1

    def test_tables_presentes(self, initialized_db):
        """Les 7 tables requises sont presentes."""
        conn = connect(initialized_db)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            tables = {r["name"] for r in rows}
            attendues = {"entreprises", "prospects", "crawls", "qualifications",
                         "envois", "relances", "quota_journalier"}
            assert attendues.issubset(tables), f"Tables manquantes: {attendues - tables}"
        finally:
            conn.close()

    def test_index_presentes(self, initialized_db):
        """Les index sont crees (separement des CREATE TABLE)."""
        conn = connect(initialized_db)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            index_names = {r["name"] for r in rows}
            assert len(index_names) > 0
            # Verifier quelques index cles
            assert "idx_prospects_statut" in index_names
            assert "idx_envois_prospect_id" in index_names
            assert "idx_relances_prospect_id" in index_names
        finally:
            conn.close()

    def test_wal_mode(self, initialized_db):
        """Le mode journal est WAL."""
        conn = connect(initialized_db)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

    def test_foreign_keys_on(self, initialized_db):
        """PRAGMA foreign_keys = ON."""
        conn = connect(initialized_db)
        try:
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            assert int(fk) == 1
        finally:
            conn.close()

    def test_fk_cascade_suppression_entreprise(self, db_conn, sample_entreprise):
        """La suppression d'une entreprise cascade vers ses prospects (ON DELETE CASCADE)."""
        cur = db_conn.execute(
            "INSERT INTO prospects (entreprise_id, statut) VALUES (?, 'NOUVEAU')",
            (sample_entreprise,),
        )
        pid = int(cur.lastrowid)
        db_conn.commit()
        nb_avant = db_conn.execute(
            "SELECT COUNT(*) FROM prospects WHERE entreprise_id = ?", (sample_entreprise,)
        ).fetchone()[0]
        assert nb_avant >= 1
        db_conn.execute("DELETE FROM entreprises WHERE id = ?", (sample_entreprise,))
        db_conn.commit()
        nb_apres = db_conn.execute(
            "SELECT COUNT(*) FROM prospects WHERE entreprise_id = ?", (sample_entreprise,)
        ).fetchone()[0]
        assert nb_apres == 0

    def test_relances_unique_prospect_numero(self, db_conn, sample_prospect):
        """La contrainte UNIQUE (prospect_id, numero) sur relances est respectee."""
        db_conn.execute(
            "INSERT INTO relances (prospect_id, numero, sujet, statut) VALUES (?, 1, 'RE: Test', 'ENVOYE')",
            (sample_prospect,),
        )
        db_conn.commit()
        # Une deuxieme insertion avec le meme (prospect_id, numero) doit echouer
        try:
            db_conn.execute(
                "INSERT INTO relances (prospect_id, numero, sujet, statut) VALUES (?, 1, 'RE: Test 2', 'ENVOYE')",
                (sample_prospect,),
            )
            db_conn.commit()
            assert False, "L'insertion en doublon aurait du echouer (UNIQUE)"
        except Exception:
            db_conn.rollback()


# ---------------------------------------------------------------------------
# T3 — repercuter_score : propagation qualifications -> prospects.score
# (base SQLite temporaire, zero reseau, zero SMTP, zero IMAP)
# ---------------------------------------------------------------------------
import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]
_BACKFILL_PATH = _ROOT / "scripts" / "backfill_scores.py"


def _inserer_qualification_test(conn, prospect_id: int, score) -> int:
    """Insere une ligne qualifications sans LLM (score brut) et retourne son id."""
    cur = conn.execute(
        "INSERT INTO qualifications (prospect_id, model, score, recommande, argument) "
        "VALUES (?, 'modele-test', ?, 1, 'backfill test')",
        (prospect_id, score),
    )
    conn.commit()
    return int(cur.lastrowid)


def _lire_score_et_statut(conn, prospect_id: int):
    """Relit (score, statut) d'un prospect — lecture seule, ecrite nulle part ailleurs."""
    ligne = conn.execute(
        "SELECT score, statut FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    return ligne["score"], ligne["statut"]


class TestRepercuterScore:
    """Helper db.repercuter_score : ecrit prospects.score, jamais la colonne statut."""

    def test_ecrit_score_et_preserve_statut(self, db_conn, sample_prospect):
        """Le score est ecrit, le statut reste inchange (transition centralisee)."""
        transition(db_conn, sample_prospect, STATUT_A_CRAWLER)
        db_conn.commit()

        assert repercuter_score(sample_prospect, 85, db_conn) == 85
        score, statut = _lire_score_et_statut(db_conn, sample_prospect)
        assert int(score) == 85
        assert statut == STATUT_A_CRAWLER

        # score None -> NULL (prospect sans score exploitable).
        assert repercuter_score(sample_prospect, None, db_conn) is None
        score, statut = _lire_score_et_statut(db_conn, sample_prospect)
        assert score is None
        assert statut == STATUT_A_CRAWLER

    def test_bornes_et_erreurs(self, db_conn, sample_prospect):
        """Bornage 0-100, conversion str acceptee, ValueError sinon ou prospect absent."""
        assert repercuter_score(sample_prospect, 150, db_conn) == 100
        assert repercuter_score(sample_prospect, -7, db_conn) == 0
        assert repercuter_score(sample_prospect, "72", db_conn) == 72
        score, _ = _lire_score_et_statut(db_conn, sample_prospect)
        assert int(score) == 72

        with pytest.raises(ValueError):
            repercuter_score(sample_prospect, "hors-sol", db_conn)
        with pytest.raises(ValueError):
            repercuter_score(987654, 50, db_conn)  # prospect inexistant

    def test_backfill_simulation_puis_appliquer(self, db_conn, sample_prospect, sample_entreprise):
        """Le one-shot simule sans ecrire, ecrit avec la fonction appliquer, idempotent."""
        spec = importlib.util.spec_from_file_location("backfill_scores", _BACKFILL_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # Prospect A : deux qualifications, la plus recente (score 88) gagne.
        _inserer_qualification_test(db_conn, sample_prospect, 40)
        _inserer_qualification_test(db_conn, sample_prospect, 88)
        # Prospect B : seule qualification sans score -> jamais cible.
        cur = db_conn.execute(
            "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
            (sample_entreprise, STATUT_NOUVEAU),
        )
        prospect_b = int(cur.lastrowid)
        db_conn.commit()
        _inserer_qualification_test(db_conn, prospect_b, None)

        # Simulation : la selection voit 1 cible, aucune ecriture implicite.
        cibles = module.selection_cibles(db_conn)
        assert len(cibles) == 1
        assert int(cibles[0]["prospect_id"]) == sample_prospect
        assert int(cibles[0]["score"]) == 88
        assert _lire_score_et_statut(db_conn, sample_prospect)[0] is None

        # Application via repercuter_score : score ecrit, statut preserve.
        ecrits, erreurs = module.appliquer_backfill(db_conn)
        assert (ecrits, erreurs) == (1, 0)
        score, statut = _lire_score_et_statut(db_conn, sample_prospect)
        assert int(score) == 88
        assert statut == STATUT_NOUVEAU
        assert _lire_score_et_statut(db_conn, prospect_b)[0] is None

        # Idempotence : relance -> plus aucune cible.
        assert module.selection_cibles(db_conn) == []


# ---------------------------------------------------------------------------
# T5 — arete A_ENVOYER -> REFUSE + purge des A_ENVOYER poubelle
# (base SQLite temporaire, zero reseau, zero SMTP, zero IMAP)
# ---------------------------------------------------------------------------
_PURGE_PATH = _ROOT / "scripts" / "purge_a_envoyer.py"


def _charger_module_purge():
    """Charge ``scripts/purge_a_envoyer.py`` comme module (sans l'exécuter)."""
    spec = importlib.util.spec_from_file_location("purge_a_envoyer", _PURGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestAreteAEnvoyerRefuse:
    """Arête manuelle A_ENVOYER -> REFUSE (décision humaine, e-mail invalide)."""

    def test_arete_dans_graphe(self):
        """REFUSE rejoint les cibles de A_ENVOYER ; les autres garde-fous restent."""
        cibles = TRANSITIONS[STATUT_A_ENVOYER]
        assert STATUT_REFUSE in cibles
        assert transition_autorisee(STATUT_A_ENVOYER, STATUT_REFUSE)
        # Cibles historiques conservées, aucun retour au crawl depuis l'envoi.
        assert {STATUT_ENVOYE, STATUT_ERREUR_MX, STATUT_BOUNCE} <= cibles
        assert STATUT_A_CRAWLER not in cibles
        assert not transition_autorisee(STATUT_A_ENVOYER, STATUT_A_CRAWLER)
        # REFUSE ne repart jamais directement vers l'envoi.
        assert not transition_autorisee(STATUT_REFUSE, STATUT_ENVOYE)

    def test_transition_a_envoyer_vers_refuse_avec_note(self, db_conn, sample_prospect):
        """L'arête se joue via la transition centralisee, note « purge » enregistree."""
        pid = sample_prospect
        for cible in (STATUT_A_CRAWLER, STATUT_CRAWLE, STATUT_A_QUALIFIER,
                      STATUT_QUALIFIE, STATUT_A_ENVOYER):
            transition(db_conn, pid, cible)
        ancien, nouveau = transition(
            db_conn, pid, STATUT_REFUSE, note="purge email invalide (audit) : test T5"
        )
        assert (ancien, nouveau) == (STATUT_A_ENVOYER, STATUT_REFUSE)
        assert statut_actuel(db_conn, pid) == STATUT_REFUSE
        ligne = db_conn.execute(
            "SELECT note FROM prospects WHERE id = ?", (pid,)
        ).fetchone()
        assert ligne["note"].startswith("purge email invalide (audit)")
        # Le prospect purgé peut encore être repêché manuellement (REFUSE -> NOUVEAU).
        assert transition_autorisee(STATUT_REFUSE, STATUT_NOUVEAU)

    def test_jugement_poubelle_script_purge(self):
        """Les 4 regles de purge classent bien ; jamais un e-mail aligne sur l'entreprise."""
        module = _charger_module_purge()
        # Regle 1 : filtre extracteur (noreply, domaine jetable type yopmail).
        assert module._juger_email("noreply@acme.fr", "https://acme.fr")
        assert module._juger_email("x@yopmail.com", "https://acme.fr")
        # Regle 2 : domaine different du site de l'entreprise.
        motif = module._juger_email("jean.dupont@gmail.com", "https://acme.fr")
        assert motif and "domaine different" in motif
        # E-mail aligne sur le site : conforme quel que soit le TLD (.com compris).
        assert module._juger_email("contact@acme.com", "https://www.acme.com") is None
        assert module._juger_email("contact@acme.fr", "acme.fr/contact") is None
        # Regle 3 : exemple prenom.nom sur domaine generique, sans site connu.
        assert module._juger_email("jean.dupont@orange.fr", None)
        # Regle 4 : TLD hors France listee, sans site connu.
        assert module._juger_email("info@acme.xyz", "")
        # E-mail vide : hors perimetre (l'appelant l'ignore, ne le purgue pas).
        assert module._juger_email(None, "https://acme.fr") is None
        assert module._juger_email("", "https://acme.fr") is None

    def test_regle0_site_annuaire_purge_meme_aligne(self):
        """Regle 0 (audit 14/12) : e-mail aligne sur un site qui EST un annuaire/
        agregateur -> purgue (ex. FLEXIO vu via cbinsights.com)."""
        module = _charger_module_purge()
        motif = module._juger_email("info@cbinsights.com", "https://www.cbinsights.com")
        assert motif and "site annuaire" in motif
        motif = module._juger_email("sales@trackerproducts.com", "https://trackerproducts.com")
        assert motif and "site annuaire" in motif
        # Sous-domaine d'annuaire coverte aussi.
        assert module._juger_email("x@y.besancon.infoisinfo.fr", "https://besancon.infoisinfo.fr")
        # Non-regression : le site reel d'ACME reste conforme.
        assert module._juger_email("contact@acme.fr", "https://acme.fr") is None


# ---------------------------------------------------------------------------
# Controles capitalises de l'audit 2026-12-13 (controles 11 a 13 de doctor)
# ---------------------------------------------------------------------------
class TestControlesAudit:
    """Controles lecture seule de ``controles_audit`` (donnees inserees en direct)."""

    @staticmethod
    def _inserer(
        db_conn,
        site_url: str | None,
        statut: str,
        email: str | None = None,
        message_id: str | None = None,
        sent_at: str | None = None,
    ) -> int:
        """Insere entreprise + prospect (et un envoi si ``sent_at``), retourne l'id prospect."""
        cur = db_conn.execute(
            "INSERT INTO entreprises (nom, site_url, source) VALUES (?, ?, ?)",
            (f"ENT TEST {statut}", site_url, "test"),
        )
        entreprise_id = int(cur.lastrowid)
        cur = db_conn.execute(
            """
            INSERT INTO prospects (entreprise_id, statut, email_contact, message_id)
            VALUES (?, ?, ?, ?)
            """,
            (entreprise_id, statut, email, message_id),
        )
        prospect_id = int(cur.lastrowid)
        if sent_at is not None:
            db_conn.execute(
                "INSERT INTO envois (prospect_id, sujet, statut, sent_at) VALUES (?, ?, ?, ?)",
                (prospect_id, "sujet de test", "OK", sent_at),
            )
        db_conn.commit()
        return prospect_id

    def test_controle_site_annuaire_rouge_et_vert(self, db_conn):
        """Rouge : site_url d'annuaire (gal + sous-domaine). Vert : site reel et site vide."""
        rouge_gal = self._inserer(db_conn, "https://www.cbinsights.com/company/x", "CRAWLE")
        rouge_sous = self._inserer(db_conn, "besancon.infoisinfo.fr", "NOUVEAU")
        vert_site = self._inserer(db_conn, "https://www.acme-elec.fr/contact", "CRAWLE")
        vert_vide = self._inserer(db_conn, None, "NOUVEAU")
        vert_refuse = self._inserer(db_conn, "https://map-france.com/fiche", STATUT_REFUSE)

        res = controles_audit(db_conn)

        assert res["site_annuaire_erreur"] is None
        signales = {r["prospect_id"] for r in res["site_annuaire"]}
        assert signales == {rouge_gal, rouge_sous}
        assert vert_site not in signales and vert_vide not in signales
        # Statut terminal : l'URL annuaire est la preuve du refus, pas une anomalie.
        assert vert_refuse not in signales
        # Le domaine releve et l'annuaire apparie sont remontes pour l'affichage.
        releves = {r["prospect_id"]: r for r in res["site_annuaire"]}
        assert releves[rouge_gal]["domaine"] == "cbinsights.com"
        assert releves[rouge_sous]["domaine"] == "besancon.infoisinfo.fr"
        assert releves[rouge_sous]["annuaire"] == "infoisinfo.fr"

    def test_controle_a_envoyer_sans_email_rouge_et_vert(self, db_conn):
        """Rouge : A_ENVOYER sans email (NULL ou blanc). Vert : email present, autre statut."""
        rouge_null = self._inserer(db_conn, "https://acme1.fr", STATUT_A_ENVOYER)
        rouge_blank = self._inserer(db_conn, "https://acme2.fr", STATUT_A_ENVOYER, email="   ")
        vert_email = self._inserer(
            db_conn, "https://acme3.fr", STATUT_A_ENVOYER, email="contact@acme3.fr"
        )
        vert_statut = self._inserer(db_conn, "https://acme4.fr", STATUT_NOUVEAU)

        res = controles_audit(db_conn)

        assert res["a_envoyer_sans_email"] == [rouge_null, rouge_blank]
        assert vert_email not in res["a_envoyer_sans_email"]
        assert vert_statut not in res["a_envoyer_sans_email"]

    def test_controle_envoye_sans_message_id_rouge_et_vert(self, db_conn):
        """Rouge : ENVOYE posterieur a la garde sender. Vert : herite et message_id renseigne."""
        herite = self._inserer(
            db_conn, "https://legacy.fr", STATUT_ENVOYE,
            email="contact@legacy.fr", sent_at="2026-01-05 08:00:00",
        )
        recent = self._inserer(
            db_conn, "https://neuf.fr", STATUT_ENVOYE,
            email="contact@neuf.fr", sent_at=f"{DATE_GARDE_MESSAGE_ID} 21:00:00",
        )
        vert = self._inserer(
            db_conn, "https://ok.fr", STATUT_ENVOYE,
            email="contact@ok.fr", message_id="<abc123@ok.fr>",
            sent_at=f"{DATE_GARDE_MESSAGE_ID} 22:00:00",
        )

        res = controles_audit(db_conn)
        suivi = res["envoye_sans_message_id"]

        assert suivi["total"] == 2
        assert suivi["herites"] == 1
        assert suivi["recents"] == [recent]
        assert herite not in suivi["recents"]
        assert vert not in suivi["recents"]

