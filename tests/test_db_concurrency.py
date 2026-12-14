"""Tests anti « database is locked » (Hotfix 3).

Verrouille les trois corrections de la contention SQLite pendant ``run_crawl`` :

  1. ``db.connect`` applique systematiquement ``timeout=30.0``,
     ``PRAGMA busy_timeout = 30000`` et ``PRAGMA journal_mode = WAL`` a
     l'ouverture de chaque connexion.
  2. ``crawler_prospect`` ne laisse AUCUNE transaction d'ecriture ouverte
     pendant les attentes HTTP : le fetch d'une page s'execute connexion
     « inactive » et une autre connexion peut ecrire (busy_timeout court).
  3. Les ecritures concurrentes (threads, connexions distinctes, verrou
     d'ecrivain SQLite partage) se terminent sans ``OperationalError``.

Aucun acces reseau, aucune base de production : base SQLite temporaire
(fixtures ``conftest``).
"""
from __future__ import annotations

import itertools
import threading
from pathlib import Path

from prospection.crawl import fetcher
from prospection.crawl.fetcher import crawler_prospect
from prospection.db import (
    STATUT_A_CRAWLER,
    STATUT_CRAWLE,
    connect,
    incrementer_quota,
    transition,
)

_SIRET_SUIVANT = itertools.count(20_000_000_000_000)


def _insere_prospect(db_conn) -> int:
    """Insere entreprise + prospect NOUVEAU, retourne l'id du prospect."""
    siret = str(next(_SIRET_SUIVANT))
    cur = db_conn.execute(
        "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source, site_url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (siret, siret[:9], f"ENTREPRISE {siret}", "6201Z", "SARL", "test", "https://exemple.fr"),
    )
    cur = db_conn.execute(
        "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
        (int(cur.lastrowid), "NOUVEAU"),
    )
    db_conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 1. Parametres de connexion (db.connect)
# ---------------------------------------------------------------------------
class TestParametresConnexion:
    """Chaque connexion porte timeout 30 s (busy_timeout 30000) + WAL.

    NOTE : depuis Python 3.12, ``sqlite3.Connection`` n'expose plus l'attribut
    ``timeout`` — le delai d'attente du verrou d'ecrivain est observable via
    ``PRAGMA busy_timeout`` (que ``connect(timeout=30.0)`` initialisait deja a
    30 000 ms et que db.connect reafirme explicitement).
    """

    def test_busy_timeout_30s(self, db_conn):
        valeur = db_conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert int(valeur) == 30000

    def test_pragma_journal_mode_wal(self, db_conn):
        mode = db_conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    def test_pragma_foreign_keys_on(self, db_conn):
        assert int(db_conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1

    def test_pragmas_appliques_meme_sur_base_rouverte(self, initialized_db):
        """WAL etant persistant, busy_timeout doit etre reafirme a chaque connexion."""
        conn = connect(initialized_db)
        try:
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 30000
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 2. crawler_prospect : aucune transaction ouverte pendant le « reseau »
# ---------------------------------------------------------------------------
class TestCrawlSansTransactionPendantHttp:
    """Le fetch des pages se deroule sans verrou d'ecrivain SQLite en main."""

    def _crawl_avec_sonde(
        self,
        db_conn,
        initialized_db: Path,
        monkeypatch,
        tmp_path: Path,
    ) -> int:
        """Crawle un prospect avec un faux fetch qui SONDE la base pendant l'attente.

        La sonde verifie a chaque « appel HTTP » que :
          * la connexion de crawl ne porte aucune transaction ouverte ;
          * une autre connexion peut ecrire et commiter en 250 ms (sans
            busy_timeout de 30 s, l'ancien code — transition + DELETE non
            commitees avant le fetch — declencherait ici
            ``sqlite3.OperationalError: database is locked``).
        """
        prospect_id = _insere_prospect(db_conn)
        entreprise_id = int(
            db_conn.execute(
                "SELECT entreprise_id FROM prospects WHERE id = ?", (prospect_id,)
            ).fetchone()[0]
        )
        sons = {"n": 0}

        def _page_factice(url, rp, user_agent, timeout):
            # Point de controle : on est « en attente HTTP », la transaction
            # de marquage A_CRAWLER doit deja etre commitee.
            sons["n"] += 1
            assert not db_conn.in_transaction, (
                f"transaction SQLite encore ouverte pendant le fetch de {url} "
                "(cause du database is locked)"
            )
            sonde = connect(initialized_db)
            try:
                sonde.execute("PRAGMA busy_timeout = 250")
                sonde.execute(
                    "UPDATE entreprises SET ville = ? WHERE id = ?",
                    ("Sonde", entreprise_id),
                )
                sonde.commit()
            finally:
                sonde.close()
            return {
                "statut": "OK",
                "http_code": 200,
                "html": '<html><body><a href="mailto:contact@exemple.fr">contact</a></body></html>',
                "final_url": url,
                "erreur": None,
                "methode": "test",
            }

        monkeypatch.setattr(fetcher, "_crawler_page", _page_factice)
        result = crawler_prospect(
            db_conn,
            {"id": prospect_id, "statut": "NOUVEAU"},
            {
                "site_url": "https://exemple.fr",
                "nom": "ENTREPRISE SONDE",
                "ville": "Dole",
                "code_postal": "39000",
                "source": "test",
                "a_json_raw": False,
            },
            crawls_dir=tmp_path / "crawls",
            root=tmp_path,
            pages_cibles=["/", "/contact"],
            user_agent="ConcurrencyTests/1.0",
            timeout_sec=5,
            respect_robots=False,
            max_tokens=200,
            sleep_entre_pages=0.0,
        )
        assert result["statut_final"] == STATUT_CRAWLE
        assert sons["n"] == 2
        return prospect_id

    def test_aucune_transaction_ouverte_pendant_le_fetch(
        self, db_conn, initialized_db, monkeypatch, tmp_path
    ):
        """Chaque page « fetchee » trouve la connexion de crawl sans transaction."""
        self._crawl_avec_sonde(db_conn, initialized_db, monkeypatch, tmp_path)

    def test_ecritures_finale_visible_d_une_autre_connexion(
        self, db_conn, initialized_db, monkeypatch, tmp_path
    ):
        """La phase finale de crawl est COMMITEE : visible hors de la connexion."""
        prospect_id = self._crawl_avec_sonde(db_conn, initialized_db, monkeypatch, tmp_path)
        sonde = connect(initialized_db)
        try:
            row = sonde.execute(
                "SELECT statut, email_contact FROM prospects WHERE id = ?",
                (prospect_id,),
            ).fetchone()
            crawls = sonde.execute(
                "SELECT COUNT(*) AS n FROM crawls WHERE prospect_id = ?",
                (prospect_id,),
            ).fetchone()
        finally:
            sonde.close()
        assert row["statut"] == STATUT_CRAWLE
        assert row["email_contact"] == "contact@exemple.fr"
        assert int(crawls["n"]) == 2


# ---------------------------------------------------------------------------
# 3. Garde anti-course : statut re-lu sous verrou avant tout crawl
# ---------------------------------------------------------------------------
class TestGardePriseEnMainConcurrente:
    """Un prospect deja traite par un worker concurrent est ignore, jamais casse."""

    def test_prospect_deja_crawle_ignore_sans_ecriture(
        self, db_conn, initialized_db, monkeypatch, tmp_path
    ):
        """Snapshot perime NOUVEAU + base deja CRAWLE -> IGNORE, base intacte.

        Sans le garde, l'ancien code leve un ValueError « Transition interdite :
        CRAWLE -> A_CRAWLER » en phase de marquage (et run_crawl le transforme
        en ERREUR_CRAWL) : ici le prospect reste CRAWLE, aucun fetch, aucune
        ligne crawls.
        """
        prospect_id = _insere_prospect(db_conn)
        # Le prospect a ete traite (ici par un autre worker) : NOUVEAU ->
        # A_CRAWLER -> CRAWLE, transitions legitimes via db.transition.
        transition(db_conn, prospect_id, STATUT_A_CRAWLER, commit=True)
        transition(db_conn, prospect_id, STATUT_CRAWLE, commit=True)

        appels = {"n": 0}

        def _page_interdite(url, rp, user_agent, timeout):
            appels["n"] += 1
            raise AssertionError(
                "un prospect deja pris en main ne doit declencher AUCUN fetch"
            )

        monkeypatch.setattr(fetcher, "_crawler_page", _page_interdite)

        # Instantane perime (la selection _prospects_a_crawler datait d'avant
        # le crawl du worker concurrent).
        result = crawler_prospect(
            db_conn,
            {"id": prospect_id, "statut": "NOUVEAU"},
            {
                "site_url": "https://exemple.fr",
                "nom": "ENTREPRISE COURSE",
                "ville": "Dole",
                "code_postal": "39000",
                "source": "test",
                "a_json_raw": False,
            },
            crawls_dir=tmp_path / "crawls",
            root=tmp_path,
            pages_cibles=["/"],
            user_agent="ConcurrencyTests/1.0",
            timeout_sec=5,
            respect_robots=False,
            max_tokens=200,
            sleep_entre_pages=0.0,
        )
        # Le garde doit sortir AVANT tout appel reseau : la fonction factice
        # n'a jamais ete appelee.
        assert result["statut_final"] == "IGNORE_DEJA_PRIS_EN_MAIN"
        assert appels["n"] == 0
        row = db_conn.execute(
            "SELECT statut, note FROM prospects WHERE id = ?", (prospect_id,)
        ).fetchone()
        assert row["statut"] == STATUT_CRAWLE  # intact, pas d'ERREUR_CRAWL de rattrapage
        nb_crawls = db_conn.execute(
            "SELECT COUNT(*) AS n FROM crawls WHERE prospect_id = ?",
            (prospect_id,),
        ).fetchone()[0]
        assert int(nb_crawls) == 0

    def test_reprise_a_crawler_toujours_autorisee(
        self, db_conn, initialized_db, monkeypatch, tmp_path
    ):
        """Snapshot perime NOUVEAU mais base A_CRAWLER -> le crawl reprend (reprise)."""
        prospect_id = _insere_prospect(db_conn)
        transition(db_conn, prospect_id, STATUT_A_CRAWLER, commit=True)

        def _page_ok(url, rp, user_agent, timeout):
            return {
                "statut": "OK",
                "http_code": 200,
                "html": '<a href="mailto:contact@exemple.fr">contact</a>',
                "final_url": url,
                "erreur": None,
                "methode": "test",
            }

        monkeypatch.setattr(fetcher, "_crawler_page", _page_ok)
        result = crawler_prospect(
            db_conn,
            {"id": prospect_id, "statut": "NOUVEAU"},
            {
                "site_url": "https://exemple.fr",
                "nom": "ENTREPRISE REPRISE",
                "ville": "Dole",
                "code_postal": "39000",
                "source": "test",
                "a_json_raw": False,
            },
            crawls_dir=tmp_path / "crawls",
            root=tmp_path,
            pages_cibles=["/"],
            user_agent="ConcurrencyTests/1.0",
            timeout_sec=5,
            respect_robots=False,
            max_tokens=200,
            sleep_entre_pages=0.0,
        )
        assert result["statut_final"] == STATUT_CRAWLE
        row = db_conn.execute(
            "SELECT statut FROM prospects WHERE id = ?", (prospect_id,)
        ).fetchone()
        assert row["statut"] == STATUT_CRAWLE


# ---------------------------------------------------------------------------
# 4. Ecritures concurrentes multi-threads sans « database is locked »
# ---------------------------------------------------------------------------
class TestEcrituresConcurrentes:
    """Threads simultanes (transition + crawls + quota) : zero OperationalError."""

    def test_threads_transition_et_crawls_sans_lock_error(self, initialized_db):
        nb_threads = 6
        par_thread = 5  # writes commits par thread

        # Preparation : un prospect NOUVEAU par thread (connexion principale).
        prep = connect(initialized_db)
        try:
            prospect_ids = [_insere_prospect(prep) for _ in range(nb_threads)]
        finally:
            prep.close()

        erreurs: list[Exception] = []
        pret = threading.Barrier(nb_threads)

        def _worker(pid: int) -> None:
            try:
                conn = connect(initialized_db)
                try:
                    pret.wait(timeout=10)
                    transition(conn, pid, STATUT_A_CRAWLER, commit=True)
                    for _ in range(par_thread):
                        conn.execute(
                            "INSERT INTO crawls (prospect_id, page_path, url, statut) "
                            "VALUES (?, '/', 'https://exemple.fr/', 'OK')",
                            (pid,),
                        )
                        conn.commit()
                    incrementer_quota(conn)
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001 — consignee pour l'assertion
                erreurs.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(pid,)) for pid in prospect_ids
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert all(not t.is_alive() for t in threads), "thread bloque (verrou non libere)"

        lock_errors = [
            e for e in erreurs
            if isinstance(e, Exception) and "database is locked" in str(e).lower()
        ]
        assert not lock_errors, f"database is locked : {lock_errors!r}"
        assert not erreurs, f"autres erreurs SQLite : {erreurs!r}"

        # Cohérence finale : tous les prospects A_CRAWLER, toutes les lignes écrites.
        controle = connect(initialized_db)
        try:
            statuts = controle.execute(
                "SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut"
            ).fetchall()
            nb_crawls = controle.execute("SELECT COUNT(*) AS n FROM crawls").fetchone()[0]
            quota = controle.execute(
                "SELECT count FROM quota_journalier ORDER BY date DESC LIMIT 1"
            ).fetchone()
        finally:
            controle.close()
        assert {r["statut"] for r in statuts} == {STATUT_A_CRAWLER}
        assert int(nb_crawls) == nb_threads * par_thread
        assert int(quota["count"]) == nb_threads

    def test_verrou_db_serialise_deux_phases_ecriture(self, initialized_db):
        """_VERROU_DB sérialise bien les écritures de deux threads de crawl."""
        assert isinstance(fetcher._VERROU_DB, type(threading.Lock()))

        verrou = fetcher._VERROU_DB
        pris = threading.Event()
        relache = threading.Event()
        ordre: list[str] = []

        def _detenteur() -> None:
            with verrou:
                pris.set()
                relache.wait(timeout=10)
                ordre.append("detenteur")

        def _attente() -> None:
            pris.wait(timeout=10)
            with verrou:
                ordre.append("attente")

        t1 = threading.Thread(target=_detenteur)
        t2 = threading.Thread(target=_attente)
        t1.start()
        t2.start()
        pris.wait(timeout=10)
        relache.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert ordre == ["detenteur", "attente"], (
            "_VERROU_DB ne sérialise pas les phases d'écriture SQLite"
        )
