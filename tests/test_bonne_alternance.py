"""Tests de la source ``bonne_alternance`` (sourcing/bonne_alternance.py).

AUCUN reseau : ``requests.Session.get`` est remplace par un leurre qui leve si
un appel inattendu est emise, ``time.sleep`` (module et tenacity) est neutralise
et ``get_config`` pointe vers la base SQLite temporaire de ``conftest.py``.
Payloads LBA simules (``{"data": [...], "pagination": {...}}``), y compris la
reponse HTML du portail Next.js qui remplace aujourd'hui l'API historique.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from prospection.sourcing import bonne_alternance as lba


# ---------------------------------------------------------------------------
# Helpers de simulation
# ---------------------------------------------------------------------------
class Reponse:
    """Reponse HTTP factice : statut, Content-Type, payload JSON ou corps brut."""

    def __init__(
        self,
        payload: dict | None = None,
        status_code: int = 200,
        content_type: str = "application/json",
        corps: str = "",
    ) -> None:
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self._payload = payload
        self.text = corps

    def json(self) -> dict:
        if self._payload is None:
            raise json.JSONDecodeError("aucun objet JSON", self.text, 0)
        return self._payload


def _page(offres: list[dict], pages: int = 1) -> dict:
    """Payload LBA type : ``data`` + ``pagination``."""
    return {
        "data": offres,
        "pagination": {
            "page": 1,
            "pages": pages,
            "per_page": lba.PER_PAGE,
            "total_items": len(offres),
        },
    }


def _offre(
    ident: str,
    nom: str,
    siret: str,
    url: str | None = None,
    ville: str = "Dijon",
    code_postal: str = "21000",
) -> dict:
    """Offre LBA minimale (schema « entreprise » de l'API)."""
    entreprise: dict = {"name": nom, "siret": siret, "city": ville, "postal_code": code_postal}
    if url:
        entreprise["url"] = url
    return {"id": ident, "title": f"Offre {nom}", "entreprise": entreprise}


@pytest.fixture()
def reseau(monkeypatch):
    """Leurre reseau : remplace ``requests.Session.get``, neutralise les sleeps.

    ``file`` est la file d'attente des reponses simulees ; ``erreurs`` contient
    les exceptions a lever (simulation d'une erreur reseau). Un appel sans
    reponse ni erreur simulee est une erreur de test.
    """
    appels: list[dict] = []
    file: list[Reponse] = []
    erreurs: list[Exception] = []

    def fake_get(self, url, **kwargs):  # self = instance Session
        appels.append({"url": url, **kwargs})
        if erreurs:
            raise erreurs[0]
        if not file:
            raise AssertionError("appel reseau inattendu (aucune reponse simulee)")
        return file.pop(0)

    monkeypatch.setattr(requests.Session, "get", fake_get)
    monkeypatch.setattr(lba.time, "sleep", lambda secs: None)
    monkeypatch.setattr("tenacity.nap.sleep", lambda secs: None)
    return SimpleNamespace(appels=appels, file=file, erreurs=erreurs)


@pytest.fixture()
def cfg_fake(initialized_db, tmp_path, monkeypatch):
    """Config factice (base + data_dir temporaires) et jeton LBA de test."""
    cfg = SimpleNamespace(
        db_path=Path(initialized_db),
        data_dir=tmp_path / "data",
        geographie=SimpleNamespace(departements=["21", "25", "39", "70", "90"]),
        sourcing=SimpleNamespace(page_sleep_sec=0.0),
    )
    monkeypatch.setattr(lba, "get_config", lambda: cfg)
    monkeypatch.setenv("LBA_API_KEY", "jeton-de-test-0123456789")
    monkeypatch.delenv("LBA_BASE_URL", raising=False)
    return cfg


def _nb_lignes(conn, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


# ---------------------------------------------------------------------------
# 1. Garde-fou sans cle : statut skipped, zero requete
# ---------------------------------------------------------------------------
class TestSansCle:
    def test_skip_sans_cle(self, monkeypatch, reseau):
        """``LBA_API_KEY`` absente : statut ``skipped`` et AUCUNE requete."""
        monkeypatch.delenv("LBA_API_KEY", raising=False)
        stats = lba.run_sourcing(limit=5)

        assert stats["source"] == lba.SOURCE_NAME
        assert stats["status"] == "skipped"
        assert "LBA_API_KEY" in stats["reason"]
        assert (stats["inserees"], stats["doublons"], stats["pages"]) == (0, 0, 0)
        assert reseau.appels == []


# ---------------------------------------------------------------------------
# 2. Requete : URL, parametres ROME/departements, en-tete Bearer
# ---------------------------------------------------------------------------
class TestRequete:
    def test_params_requetes(self, cfg_fake, reseau):
        """URL = base + ENDPOINT, params ROME/departements, Authorization Bearer."""
        reseau.file.append(Reponse(_page([])))
        stats = lba.run_sourcing(limit=5)

        assert stats["status"] == "ok"
        assert (stats["inserees"], stats["doublons"], stats["pages"]) == (0, 0, 1)
        assert len(reseau.appels) == 1

        appel = reseau.appels[0]
        assert appel["url"] == f"{lba.API_BASE_DEFAUT}{lba.ENDPOINT}"
        params = appel["params"]
        assert params["rome_codes"] == "M1805,M1802,M1806"
        assert params["department_ids"] == "21,25,39,70,90"
        assert params["page"] == 1
        assert params["per_page"] == lba.PER_PAGE
        assert appel["timeout"] == lba.TIMEOUT_SEC
        assert appel["headers"]["Authorization"] == "Bearer jeton-de-test-0123456789"

    def test_base_surchargeable_par_env(self, cfg_fake, reseau, monkeypatch):
        """``LBA_BASE_URL`` (migration InserJeune) remplace la base par defaut."""
        monkeypatch.setenv("LBA_BASE_URL", "https://api.inserjeune.beta.gouv.fr/")
        reseau.file.append(Reponse(_page([])))
        stats = lba.run_sourcing(limit=5)

        assert stats["status"] == "ok"
        appel = reseau.appels[0]
        assert appel["url"] == "https://api.inserjeune.beta.gouv.fr/catalogue/v1/offers/search"

    def test_departements_surcharges_par_config(self, cfg_fake, reseau):
        """``config.geographie.departements`` non vide prime sur la constante."""
        cfg_fake.geographie.departements = ["39"]
        reseau.file.append(Reponse(_page([])))
        lba.run_sourcing(limit=5)

        assert reseau.appels[0]["params"]["department_ids"] == "39"

    def test_departements_defaut_si_config_vide(self, cfg_fake, reseau):
        """Departements de config vides : repli sur :data:`DEPARTEMENTS`."""
        cfg_fake.geographie.departements = []
        reseau.file.append(Reponse(_page([])))
        lba.run_sourcing(limit=5)

        assert reseau.appels[0]["params"]["department_ids"] == "21,25,39,70,90"


# ---------------------------------------------------------------------------
# 3. Insertion : prospects, json_raw, sauvegarde des pages brutes
# ---------------------------------------------------------------------------
class TestInsertion:
    def test_insertion_ok(self, cfg_fake, db_conn, reseau):
        """2 offres : 1 prospect NOUVEAU (avec URL), 1 entreprise sans prospect."""
        offres = [
            _offre("off-1", "ACME WEB SARL", "123 456 789 00012", url="https://www.acme-web.fr"),
            {
                "id": "off-2",
                "title": "Technicien reseau",
                "entreprise": {
                    "nom": "SANS SITE SARL",
                    "siret": "98765432100011",
                    "ville": "Besancon",
                    "code_postal": "25000",
                },
            },
        ]
        reseau.file.append(Reponse(_page(offres)))
        stats = lba.run_sourcing(limit=10)

        assert stats["status"] == "ok"
        assert stats["inserees"] == 2
        assert stats["doublons"] == 0
        assert stats["pages"] == 1
        assert stats["sans_url"] == 1

        # Cle de dedoublonnage propre a la source.
        une = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'lba:off-1'"
        ).fetchone()
        assert une is not None
        assert une["source"] == "bonne_alternance"
        assert une["siret"] == "12345678900012"
        assert une["site_url"] == "https://acme-web.fr"
        assert une["ville"] == "Dijon"
        assert une["code_postal"] == "21000"
        assert json.loads(une["json_raw"])["id"] == "off-1"

        # Prospect NOUVEAU seulement pour l'offre ayant un site.
        prospects = db_conn.execute(
            "SELECT p.statut AS statut, e.nom AS nom FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id "
            "WHERE e.source = 'bonne_alternance'"
        ).fetchall()
        assert len(prospects) == 1
        assert prospects[0]["statut"] == "NOUVEAU"
        assert prospects[0]["nom"] == "ACME WEB SARL"

        deux = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'lba:off-2'"
        ).fetchone()
        assert deux is not None
        assert deux["site_url"] is None
        assert db_conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = ?", (deux["id"],)
        ).fetchone()["n"] == 0

        # Page JSON brute sauvegardee dans data/sources/bonne_alternance/.
        repertoire = Path(cfg_fake.data_dir) / "sources" / "bonne_alternance"
        fichiers = sorted(repertoire.glob("page_*.json"))
        assert fichiers, "aucune page JSON brute sauvegardee"
        contenu = json.loads(fichiers[0].read_text(encoding="utf-8"))
        assert [o["id"] for o in contenu["data"]] == ["off-1", "off-2"]

    def test_dedup(self, cfg_fake, db_conn, reseau):
        """Second run : 2 doublons, 0 insertion, aucun prospect supplementaire."""
        offres = [
            _offre("off-1", "ACME WEB SARL", "12345678900012", url="https://acme-web.fr"),
            _offre("off-2", "SANS SITE SARL", "98765432100011"),
        ]
        reseau.file.append(Reponse(_page(offres)))
        premier = lba.run_sourcing(limit=10)
        reseau.file.append(Reponse(_page(offres)))
        second = lba.run_sourcing(limit=10)

        assert premier["inserees"] == 2 and premier["doublons"] == 0
        assert second["status"] == "ok"
        assert second["inserees"] == 0
        assert second["doublons"] == 2
        assert _nb_lignes(db_conn, "entreprises") == 2
        assert _nb_lignes(db_conn, "prospects") == 1


# ---------------------------------------------------------------------------
# 4. API indisponible : HTML, 4xx, erreur reseau -> erreur_api sans exception
# ---------------------------------------------------------------------------
class TestErreurApi:
    def test_erreur_api_html(self, cfg_fake, db_conn, reseau, caplog):
        """Le portail Next.js renvoie du HTML : statut ``erreur_api``, 0 insertion."""
        reseau.file.append(
            Reponse(
                payload=None,
                status_code=200,
                content_type="text/html; charset=utf-8",
                corps="<!DOCTYPE html><html>La Bonne Alternance</html>",
            )
        )
        stats = lba.run_sourcing(limit=5)

        assert stats["source"] == lba.SOURCE_NAME
        assert stats["status"] == "erreur_api"
        assert "non JSON" in stats["reason"]
        assert (stats["inserees"], stats["doublons"]) == (0, 0)
        assert stats["pages"] == 1
        assert _nb_lignes(db_conn, "entreprises") == 0
        assert "InserJeune" in caplog.text

    def test_erreur_api_json_decode(self, cfg_fake, reseau):
        """Content-Type JSON mais corps invalide : toujours ``erreur_api``."""
        reseau.file.append(
            Reponse(
                payload=None,
                status_code=200,
                content_type="application/json",
                corps="<!DOCTYPE html><html>portail</html>",
            )
        )
        stats = lba.run_sourcing(limit=5)

        assert stats["status"] == "erreur_api"
        assert "JSONDecodeError" in stats["reason"]

    def test_erreur_api_http_401(self, cfg_fake, reseau):
        """Statut >= 400 : ``erreur_api`` (jeton refuse), sans retry inutile."""
        reseau.file.append(Reponse(payload=None, status_code=401))
        stats = lba.run_sourcing(limit=5)

        assert stats["status"] == "erreur_api"
        assert "401" in stats["reason"]
        assert len(reseau.appels) == 1  # pas de retry sur un statut HTTP

    def test_erreur_api_reseau_avec_retry(self, cfg_fake, reseau):
        """Erreurs reseau : 3 essais tenacity puis ``erreur_api``, jamais d'exception."""
        reseau.erreurs.append(requests.ConnectionError("nom de domaine inconnu"))
        stats = lba.run_sourcing(limit=5)

        assert stats["status"] == "erreur_api"
        assert "erreur reseau" in stats["reason"]
        assert len(reseau.appels) == 3  # stop_after_attempt(3)


# ---------------------------------------------------------------------------
# 5. Limite et pagination
# ---------------------------------------------------------------------------
class TestLimite:
    def test_limit_stoppe_la_pagination(self, cfg_fake, db_conn, reseau):
        """5 offres mais limit=2 : 2 insertions, pagination stoppee net."""
        offres = [
            _offre(
                f"off-{i}",
                f"ENTREPRISE {i:02d}",
                f"123456{i:08d}",
                url=f"https://acme{i:02d}.fr",
            )
            for i in range(1, 6)
        ]
        reseau.file.append(Reponse(_page(offres, pages=4)))
        stats = lba.run_sourcing(limit=2)

        assert stats["inserees"] == 2
        assert stats["pages"] == 1
        assert len(reseau.appels) == 1  # limite atteinte : aucune page 2 demandee
        assert _nb_lignes(db_conn, "entreprises") == 2

    def test_pagination_pleines_jusqua_limit(self, cfg_fake, db_conn, reseau):
        """Pages pleines (per_page offres) : la pagination continue jusqu'a la limite."""
        pleine = [
            _offre(
                f"off-{i}",
                f"ENTREPRISE {i:02d}",
                f"123456{i:08d}",
                url=f"https://acme{i:02d}.fr",
            )
            for i in range(1, lba.PER_PAGE + 1)
        ]
        suite = [
            _offre(
                f"off-{i}",
                f"ENTREPRISE {i:02d}",
                f"123456{i:08d}",
                url=f"https://acme{i:02d}.fr",
            )
            for i in range(lba.PER_PAGE + 1, 2 * lba.PER_PAGE + 1)
        ]
        reseau.file.append(Reponse(_page(pleine, pages=4)))
        reseau.file.append(Reponse(_page(suite, pages=4)))
        stats = lba.run_sourcing(limit=30)

        assert stats["pages"] == 2
        assert stats["inserees"] == 30
        assert len(reseau.appels) == 2


# ---------------------------------------------------------------------------
# 6. Normalisation défensive (le schéma LBA varie)
# ---------------------------------------------------------------------------
class TestNormalisation:
    def test_schema_anglais_complet(self):
        offre = _offre("off-1", "ACME", "123 456 789 00012", url="acme.fr/contact")
        norm = lba._normaliser_offre(offre)
        assert norm is not None
        assert norm["nom"] == "ACME"
        assert norm["source_key"] == "lba:off-1"
        assert norm["siret"] == "12345678900012"
        assert norm["site_url"] == "https://acme.fr"
        assert json.loads(norm["json_raw"]) == offre

    def test_schema_francais_et_defaut_titre(self):
        offre = {
            "id": "off-9",
            "titre": "Developpeur d'applications",
            "entreprise": {"raison_sociale": "", "siret": "50012345600011"},
            "location": {"ville": "Dole", "code_postal": "39000", "departement": "39"},
        }
        norm = lba._normaliser_offre(offre)
        assert norm is not None
        assert norm["nom"] == "Developpeur d'applications"  # defaut : titre de l'offre
        assert norm["ville"] == "Dole"
        assert norm["code_postal"] == "39000"
        assert norm["departement"] == "39"
        assert norm["site_url"] is None

    def test_offres_ignorables(self):
        """Sans identifiant NI SIRET, sans nom, ou non-objet : ``None``."""
        assert lba._normaliser_offre({"title": "Offre sans cle"}) is None
        assert lba._normaliser_offre({"id": "x", "entreprise": {"siret": "12"}}) is None
        assert lba._normaliser_offre("pas un dict") is None
        assert lba._normaliser_offre(None) is None

    def test_cle_de_repli_sur_siret(self):
        norm = lba._normaliser_offre(
            {"entreprise": {"name": "SANS ID SARL", "siret": "81420955700015"}}
        )
        assert norm is not None
        assert norm["source_key"] == "lba:siret:81420955700015"

    def test_site_url_invalide_rejete(self):
        norm = lba._normaliser_offre(
            _offre("off-7", "LIEN POURRI SARL", "12345678900012", url="#")
        )
        assert norm is not None
        assert norm["site_url"] is None


# ---------------------------------------------------------------------------
# 7. Integration pipeline (5e source de l'etape 1)
# ---------------------------------------------------------------------------
class TestPipelineIntegration:
    def test_source_enregistree_dans_le_pipeline(self):
        from prospection import pipeline

        assert "bonne_alternance" in pipeline.SOURCES_ETAPE_1
        assert len(pipeline.SOURCES_ETAPE_1) == 5
        assert "bonne_alternance" in pipeline._normaliser_sources("all")
        assert pipeline._normaliser_sources("bonne_alternance") == {"bonne_alternance"}
        assert hasattr(pipeline, "_etape_bonne_alternance")

    def test_resume_pipeline_affiche_la_source(self, capsys):
        """Le tableau de resume du pipeline contient la ligne bonne_alternance."""
        from prospection import pipeline

        pipeline._resume_pipeline(
            {"bonne_alternance": {"inserees": 3, "doublons": 1}}, 1.0
        )
        sortie = capsys.readouterr().out
        assert "bonne_alternance" in sortie
        assert "inserees=3, doublons=1" in sortie
