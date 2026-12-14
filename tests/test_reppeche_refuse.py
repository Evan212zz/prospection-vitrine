"""Tests du one-shot de repêchage ``scripts/reppeche_refuse.py``.

Le script est charge par chemin (il n'est pas dans le paquet ``prospection``)
et resout le chemin de la base via ``db.get_config()`` : celui-ci est donc
patche pour pointer vers une base SQLite temporaire (jamais la base de
production ``prospection.db``).

Couverture :
  - REGIME SOURCING (cible ``NOUVEAU``, et non plus ``A_CRAWLER`` qui etait
    une impasse sans URL) : REFUSE sans site web -> NOUVEAU via ``db.transition`` ;
  - personnes physiques / entrepreneurs individuels jamais repêches ;
  - doublons de SIREN : seul le plus petit id est repêché, l'autre reste REFUSE
    (ligne ``[doublon]`` + compteur JSON ``nb_doublons_siren``) ; un SIREN vide
    desactive le filtre ;
  - REGIME REPRISE CRAWL (IDs manuels 59, 60, 63, 64, 67) : ``REFUSE``,
    ``ERREUR_CRAWL`` et ``QUALIFIE`` -> ``A_CRAWLER`` par arete directe ;
    deja en ``A_CRAWLER`` ou dans un statut non relançable -> ignore ;
    ID inexistant journalise en [absent] ;
  - comptes protégés KORALIX / NIMBUS.FR jamais transitionnes ;
  - statuts terminaux (BOUNCE / ERREUR_MX) jamais selectionnes ni transitionnes ;
  - dry-run par defaut : aucun statut ni aucune note ne changent ;
  - erreur de transition capturee -> code de sortie non nul.

Aucun réseau, aucun SMTP, aucune écriture hors base temporaire.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

# Ajouter src/ au path (comme conftest.py) pour importer prospection.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

SCRIPT_PATH = ROOT / "scripts" / "reppeche_refuse.py"

IDS_MANUELS_ATTENDUS = (59, 60, 63, 64, 67)


# ---------------------------------------------------------------------------
# Chargement du script et isolation de la base
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def script():
    """Charge ``scripts/reppeche_refuse.py`` comme module (sans l'exécuter)."""
    spec = importlib.util.spec_from_file_location("reppeche_refuse", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def run_script(script, initialized_db: Path, monkeypatch):
    """Retourne ``run(args)`` : invoque main() avec get_config() détourné.

    Le script resout le chemin de la base via ``prospection.db.get_config()``
    (et appelle ``init_db``/``connect`` sans argument explicite en mode apply) :
    on patche donc ``get_config`` pour que ``db_path`` pointe vers la base
    temporaire initialisee par la fixture ``initialized_db``.
    """
    from prospection import db as db_module

    def _fake_get_config() -> SimpleNamespace:
        return SimpleNamespace(
            db_path=Path(initialized_db),
            envoi=SimpleNamespace(quota_journalier=35),
        )

    monkeypatch.setattr(db_module, "get_config", _fake_get_config)

    def run(args: list[str] | None = None):
        return CliRunner().invoke(script.main, args or [])

    return run


@contextmanager
def _no_transition(db_module):
    """Contexte où ``db.transition`` lève : force le chemin d'erreur du script."""

    def _explose(*args, **kwargs):
        raise ValueError("transition volontairement bloquée (test)")

    original = db_module.transition
    db_module.transition = _explose
    try:
        yield
    finally:
        db_module.transition = original


# ---------------------------------------------------------------------------
# Helpers d'insertion (INSERT directs = données d'entrée, jamais des transitions)
# ---------------------------------------------------------------------------
def _inserer_entreprise(
    conn: sqlite3.Connection,
    nom: str,
    site_url: str | None = None,
    type_entreprise: str | None = "SARL",
    siret: str | None = None,
    siren: str | None = None,
) -> int:
    """Insère une entreprise de test et retourne son id (donnée d'entrée)."""
    cur = conn.execute(
        "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
        "site_url, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (siret, siren, nom, "6201Z", type_entreprise, site_url, "test"),
    )
    return int(cur.lastrowid)


def _inserer_prospect(
    conn: sqlite3.Connection,
    entreprise_id: int,
    statut: str,
    note: str | None = None,
    prospect_id: int | None = None,
) -> int:
    """Insère un prospect au statut voulu (donnée d'entrée, pas une transition)."""
    sql = (
        "INSERT INTO prospects (id, entreprise_id, statut, note) VALUES (?, ?, ?, ?)"
        if prospect_id is not None
        else "INSERT INTO prospects (entreprise_id, statut, note) VALUES (?, ?, ?)"
    )
    args = (
        (prospect_id, entreprise_id, statut, note)
        if prospect_id is not None
        else (entreprise_id, statut, note)
    )
    cur = conn.execute(sql, args)
    return int(cur.lastrowid)


def _lire(conn: sqlite3.Connection, prospect_id: int) -> tuple[str, str | None]:
    """Retourne ``(statut, note)`` courants d'un prospect.

    Lecture par index de tuple : la requete selectionne exactement
    ``statut, note`` dans cet ordre, ce qui rend le helper independant de
    ``conn.row_factory`` (tuple brut ou ``sqlite3.Row``).
    """
    row = conn.execute(
        "SELECT statut, note FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    return str(row[0]), row[1]


def _charger_json(result) -> dict:
    """Extrait le resume JSON emis par ``--json``."""
    output = result.output
    return json.loads(output[output.index("{"):])


# ---------------------------------------------------------------------------
# Dry-run par défaut : aucune écriture
# ---------------------------------------------------------------------------
class TestDryRunDefaut:
    def test_dry_run_statuts_et_notes_intacts(self, run_script, initialized_db):
        """Sans ``--apply``, rien n'est écrit : statuts et notes inchangés."""
        conn = sqlite3.connect(str(initialized_db))
        conn.row_factory = sqlite3.Row
        try:
            eid = _inserer_entreprise(conn, "SOCIETE SECHE SARL", site_url=None)
            pid = _inserer_prospect(conn, eid, "REFUSE", note="refus LLM")
            conn.commit()

            # CliRunner détourne stdout : les print() du script atterrissent
            # dans result.output (jamais dans capsys).
            result = run_script([])
            assert result.exit_code == 0, result.output

            assert "mode : dry-run" in result.output
            assert "[dry-run]" in result.output
            assert "[ok]" not in result.output

            statut, note = _lire(conn, pid)
            assert statut == "REFUSE"
            assert note == "refus LLM"
        finally:
            conn.close()

    def test_dry_run_json_aucune_ecriture(self, run_script, initialized_db):
        """Avec ``--json`` en dry-run : le résumé annonce 0 transition appliquée."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "SOCIETE SECHE 2 SARL", site_url=None)
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            result = run_script(["--json"])
            assert result.exit_code == 0, result.output

            payload = _charger_json(result)
            assert payload["mode"] == "dry-run"
            assert payload["transition_appliquees"] == 0
            assert [c["id"] for c in payload["cibles"]] == [pid]
            assert payload["cibles"][0]["regime"] == "sourcing"
            assert payload["cibles"][0]["statut"] == "REFUSE"

            statut, _ = _lire(conn, pid)
            assert statut == "REFUSE"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# --apply : régime sourcing, REFUSE sans site web -> NOUVEAU
# ---------------------------------------------------------------------------
class TestRegimeSourcing:
    def test_apply_refuse_sans_url_vers_nouveau(self, script, run_script, initialized_db):
        """Un REFUSE sans site_url et ``SAS`` passe en NOUVEAU (retour sourcing)."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(
                conn, "SANS SITE SAS", site_url=None, type_entreprise="SAS"
            )
            pid = _inserer_prospect(conn, eid, "REFUSE", note="ancien refus")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert "[ok]" in result.output

            statut, note = _lire(conn, pid)
            assert statut == "NOUVEAU"
            assert note == script.NOTE_REPECHE
        finally:
            conn.close()

    def test_apply_url_blanche_vers_nouveau(self, run_script, initialized_db):
        """Une URL réduite à du blanc compte comme absente -> repêché en NOUVEAU."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "URL BLANCHE SARL", site_url="   ")
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert _lire(conn, pid)[0] == "NOUVEAU"
        finally:
            conn.close()

    def test_transition_passe_par_db_transition(
        self, script, run_script, initialized_db, monkeypatch
    ):
        """Toute écriture de statut transite par ``prospection.db.transition``."""
        from prospection import db as db_module

        appels: list[tuple[int, str]] = []
        originale = db_module.transition

        def _espion(conn, prospect_id, nouveau_statut, **kwargs):
            appels.append((int(prospect_id), str(nouveau_statut)))
            return originale(conn, prospect_id, nouveau_statut, **kwargs)

        monkeypatch.setattr(db_module, "transition", _espion)
        # Le script garde sa propre référence au module db : le patch de
        # l'attribut de module est bien vu à l'appel (accès différé).
        assert script.db.transition is _espion

        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "ESPIOUNEE SARL", site_url=None)
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert appels == [(pid, "NOUVEAU")]
        finally:
            conn.close()

    def test_apply_refuse_avec_url_non_transitionne(self, run_script, initialized_db):
        """Un REFUSE dont le site est connu n'est pas repêché."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "SITE CONNU SARL", site_url="https://connu.fr")
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            statut, note = _lire(conn, pid)
            assert statut == "REFUSE"
            assert note is None
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Personnes physiques / entrepreneurs individuels
# ---------------------------------------------------------------------------
class TestIndividuelsIgnores:
    def test_type_entreprise_individuel_ignore(self, run_script, initialized_db):
        """``type_entreprise`` évocateur -> ignoré même avec --apply."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(
                conn, "M. DUPONT", site_url=None, type_entreprise="Entrepreneur individuel"
            )
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert _lire(conn, pid)[0] == "REFUSE"
            assert "personne physique" in result.output
        finally:
            conn.close()

    def test_note_individuel_ignore(self, run_script, initialized_db):
        """La note du prospect (refus sourcing) suffit à écarter l'individuel."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "MME MARTIN", site_url=None)
            pid = _inserer_prospect(conn, eid, "REFUSE", note="Refusé : Entrepreneur individuel")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert _lire(conn, pid)[0] == "REFUSE"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Doublons de SIREN (multi-etablissements)
# ---------------------------------------------------------------------------
class TestDoublonsSiren:
    def test_doublon_siren_seul_plus_petit_id_est_repeche(self, run_script, initialized_db):
        """Deux lignes de même SIREN : seule la plus petite id repart en NOUVEAU."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid_a = _inserer_entreprise(
                conn, "MULTI ETAB A SARL", site_url=None,
                siret="12345678900012", siren="123456789",
            )
            pid_a = _inserer_prospect(conn, eid_a, "REFUSE")

            eid_b = _inserer_entreprise(
                conn, "MULTI ETAB B SARL", site_url=None,
                siret="12345678900029", siren="123456789",
            )
            pid_b = _inserer_prospect(conn, eid_b, "REFUSE")
            assert pid_a < pid_b
            conn.commit()

            result = run_script(["--apply", "--json"])
            assert result.exit_code == 0, result.output

            assert _lire(conn, pid_a)[0] == "NOUVEAU"
            assert _lire(conn, pid_b)[0] == "REFUSE"

            assert "[doublon]" in result.output
            payload = _charger_json(result)
            assert payload["nb_doublons_siren"] == 1
            assert [d["id"] for d in payload["doublons_siren"]] == [pid_b]
            assert payload["doublons_siren"][0]["doublon_siren"] == "123456789"
        finally:
            conn.close()

    def test_siren_vide_jamais_filtre(self, run_script, initialized_db):
        """SIREN absent du dossier : le filtre anti-doublon ne s'applique pas."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            pids: list[int] = []
            for nom in ("SIREN VIDE 1 SARL", "SIREN VIDE 2 SARL"):
                eid = _inserer_entreprise(conn, nom, site_url=None, siret=None, siren=None)
                pids.append(_inserer_prospect(conn, eid, "REFUSE"))
            conn.commit()

            result = run_script(["--apply", "--json"])
            assert result.exit_code == 0, result.output

            payload = _charger_json(result)
            assert payload["nb_doublons_siren"] == 0
            assert [c["id"] for c in payload["cibles"]] == pids
            assert all(_lire(conn, pid)[0] == "NOUVEAU" for pid in pids)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# IDs manuels 59, 60, 63, 64, 67 : régime reprise crawl
# ---------------------------------------------------------------------------
class TestIdsManuels:
    def test_manuels_refuse_erreur_crawl_qualifie_vers_acrawler(
        self, script, run_script, initialized_db
    ):
        """#59 REFUSE (URL connue), #60 ERREUR_CRAWL, #63 QUALIFIE -> A_CRAWLER."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid_59 = _inserer_entreprise(
                conn, "MANUEL 59 SARL", site_url="https://manuel59.fr"
            )
            _inserer_prospect(conn, eid_59, "REFUSE", prospect_id=59)

            eid_60 = _inserer_entreprise(conn, "MANUEL 60 SARL", site_url="https://manuel60.fr")
            _inserer_prospect(conn, eid_60, "ERREUR_CRAWL", prospect_id=60)

            eid_63 = _inserer_entreprise(conn, "MANUEL 63 SARL", site_url="https://manuel63.fr")
            _inserer_prospect(conn, eid_63, "QUALIFIE", prospect_id=63)
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            for ident in (59, 60, 63):
                statut, note = _lire(conn, ident)
                assert statut == "A_CRAWLER"
                assert note == script.NOTE_REPRISE
        finally:
            conn.close()

    def test_id_manuel_deja_acrawler_ignore(self, run_script, initialized_db):
        """Un ID manuel déjà en A_CRAWLER est ignoré (aucune transition)."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "DEJA CRAWL SARL", site_url="https://crawl.fr")
            _inserer_prospect(conn, eid, "A_CRAWLER", note="file d'attente", prospect_id=59)
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            statut, note = _lire(conn, 59)
            assert statut == "A_CRAWLER"
            assert note == "file d'attente"
            assert "[ignore] #59" in result.output
        finally:
            conn.close()

    def test_id_manuel_statut_hors_perimetre_ignore(self, run_script, initialized_db):
        """Un ID manuel dans un autre statut (ENVOYE) n'est pas touché."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "DEJA ENVOYE SARL", site_url=None)
            _inserer_prospect(conn, eid, "ENVOYE", prospect_id=63)
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert _lire(conn, 63)[0] == "ENVOYE"
        finally:
            conn.close()

    def test_id_manuel_absent_journalise(self, run_script, initialized_db):
        """Un ID manuel inexistant dans la base est journalisé en [absent]."""
        result = run_script([])
        assert result.exit_code == 0, result.output

        for ident in IDS_MANUELS_ATTENDUS:
            assert f"[absent] #{ident}" in result.output


# ---------------------------------------------------------------------------
# Comptes protégés KORALIX / NIMBUS.FR
# ---------------------------------------------------------------------------
class TestProteges:
    def test_koralix_et_idfr_jamais_transitionnes(self, run_script, initialized_db):
        """KORALIX et NIMBUS.FR restent REFUSE malgré --apply et URL vide."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid_koralix = _inserer_entreprise(conn, "KORALIX", site_url=None)
            pid_koralix = _inserer_prospect(conn, eid_koralix, "REFUSE")

            eid_idfr = _inserer_entreprise(conn, "NIMBUS.FR", site_url=None)
            pid_idfr = _inserer_prospect(conn, eid_idfr, "REFUSE")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            assert _lire(conn, pid_koralix)[0] == "REFUSE"
            assert _lire(conn, pid_idfr)[0] == "REFUSE"
        finally:
            conn.close()

    def test_protege_meme_si_id_manuel(self, run_script, initialized_db):
        """La protection KORALIX prime même si le prospect porte un ID manuel."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "KORALIX", site_url=None)
            _inserer_prospect(conn, eid, "REFUSE", prospect_id=64)
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output
            assert _lire(conn, 64)[0] == "REFUSE"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Statuts terminaux : jamais de relance (garde-fou AGENTS.md)
# ---------------------------------------------------------------------------
class TestStatutsFroids:
    def test_bounce_erreur_mx_jamais_transitionnes(self, run_script, initialized_db):
        """BOUNCE et ERREUR_MX (URL vide) ne sont ni listés ni transitionnés."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid_b = _inserer_entreprise(conn, "BOUNCEE SARL", site_url=None)
            pid_b = _inserer_prospect(conn, eid_b, "BOUNCE")

            eid_m = _inserer_entreprise(conn, "MX EN ERREUR SARL", site_url=None)
            pid_m = _inserer_prospect(conn, eid_m, "ERREUR_MX")
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            assert _lire(conn, pid_b)[0] == "BOUNCE"
            assert _lire(conn, pid_m)[0] == "ERREUR_MX"
        finally:
            conn.close()

    def test_terminal_sur_id_manuel_ignore(self, run_script, initialized_db):
        """Un BOUNCE portant un ID manuel est ignoré et journalisé, jamais relancé."""
        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "BOUNCEE MANUELLE SARL", site_url=None)
            _inserer_prospect(conn, eid, "BOUNCE", prospect_id=67)
            conn.commit()

            result = run_script(["--apply"])
            assert result.exit_code == 0, result.output

            statut, note = _lire(conn, 67)
            assert statut == "BOUNCE"
            assert note is None
            assert "[absent] #67" not in result.output
            assert "terminal" in result.output
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Erreur de transition -> code de sortie non nul
# ---------------------------------------------------------------------------
class TestErreurTransition:
    def test_erreur_transition_sortie_non_nulle(
        self, script, run_script, initialized_db
    ):
        """Une levee dans ``db.transition`` est capturée et force exit_code = 1."""
        from prospection import db as db_module

        conn = sqlite3.connect(str(initialized_db))
        try:
            eid = _inserer_entreprise(conn, "PANIQUEE SARL", site_url=None)
            pid = _inserer_prospect(conn, eid, "REFUSE")
            conn.commit()

            with _no_transition(db_module):
                assert script.db.transition is db_module.transition
                result = run_script(["--apply"])

            assert result.exit_code == 1
            assert "[erreur]" in result.output
            # La transition ayant échoué, le statut doit rester REFUSE.
            assert _lire(conn, pid)[0] == "REFUSE"
        finally:
            conn.close()
