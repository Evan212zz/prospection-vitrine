"""Tests de la source github_orgs (sourcing/github_orgs.py).

Aucun réseau : requests.get, time.sleep, random.uniform et get_config sont
patchés. Payloads GitHub simulés (search/users, orgs, repos, languages).
Base SQLite temporaire uniquement. Le jeton simulé ne doit jamais fuiter
dans la sortie console ni dans les logs.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from prospection.sourcing import github_orgs as go
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES


# ---------------------------------------------------------------------------
# Helpers de simulation
# ---------------------------------------------------------------------------
class Resp:
    """Réponse HTTP factice pour requests.get."""

    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("pas de JSON")
        return self._payload


def _fake_config(db_path):
    """Config factice pointant vers la base temporaire."""
    return SimpleNamespace(db_path=db_path)


def _patches(cfg, get_mock):
    """Contexte de patches réseau pour les appels sortants."""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        with patch.object(go, "get_config", return_value=cfg), patch.object(
            go.requests, "get", get_mock
        ), patch.object(go.time, "sleep"), patch.object(go.random, "uniform", return_value=0.0):
            yield

    return _ctx()


# ---------------------------------------------------------------------------
# 1. _site_url_from_blog
# ---------------------------------------------------------------------------
class TestSiteUrlFromBlog:
    def test_domaine_officiel_accepte_plateformes_rejetees(self):
        """blog valide -> https://<domaine> ; plateformes, html_url, vide -> None."""
        assert go._site_url_from_blog("https://www.x.fr/products") == "https://x.fr"
        for blog in (
            "github.com",
            "https://github.com/orgs/acme",          # html_url : jamais utilisé
            "https://fr.linkedin.com/company/acme",
            "https://x.com/acme",
            "https://www.welcometothejungle.com/fr/companies/acme",
            "",
            None,
            "pas un site",
        ):
            assert go._site_url_from_blog(blog) is None


# ---------------------------------------------------------------------------
# 1b. _organisation_a_ignorer : organisations publiques/universitaires
# ---------------------------------------------------------------------------
class TestOrganisationAIgnorer:
    """IUT, universités, CNRS, INRAE, mairies, conseils, académies : ignorés."""

    @pytest.mark.parametrize(
        "nom,login",
        [
            ("IUT Lens", "iut-lens"),
            ("Université de Franche-Comté", "univ-fcomte"),
            ("universite de lyon", None),
            ("Institut Agro Dijon", "institut-agro-dijon"),
            ("CNRS", "cnrs"),
            ("INRAE", "inrae"),
            ("Mairie de Dole", "mairie-dole"),
            ("Conseil départemental du Jura", "jura-conseil"),
            ("Académie de Besançon", "academie-besancon"),
        ],
    )
    def test_organisations_publiques_ignorees(self, nom, login):
        assert go._organisation_a_ignorer(nom, login)

    @pytest.mark.parametrize(
        "nom,login",
        [
            ("Atelier Demo", "AtelierDemo"),
            ("Calado", "Calado"),
            ("Ovale Studio", "ovalestudio"),
            ("ACME ORG", "AcmeOrg"),
            (None, None),
            ("", ""),
        ],
    )
    def test_entreprises_tech_non_ignorees(self, nom, login):
        assert not go._organisation_a_ignorer(nom, login)


# ---------------------------------------------------------------------------
# 2. _top_langages : forks/archived ignorés, top 5 par octets, budget <= 4
# ---------------------------------------------------------------------------
class TestTopLangages:
    def test_top5_par_octets_budget_appels(self):
        """1 appel repos + 3 languages max ; forks et archived jamais interrogés."""
        repos = [
            {"name": "alpha", "fork": False, "archived": False},
            {"name": "forked", "fork": True, "archived": False},
            {"name": "archived", "fork": False, "archived": True},
            {"name": "beta", "fork": False, "archived": False},
            {"name": "gamma", "fork": False, "archived": False},
            {"name": "delta", "fork": False, "archived": False},
        ]
        langues = {
            "alpha": {"Python": 1000, "JavaScript": 500, "CSS": 10},
            "beta": {"Python": 300, "Go": 200},
            "gamma": {"TypeScript": 150, "Shell": 40},
        }
        appels = []

        def fake_get(url, headers=None, params=None, timeout=None):
            appels.append(url)
            if url.endswith("/repos"):
                return Resp(200, repos)
            if url.endswith("/languages"):
                depot = url.split("/repos/acmeorg/")[1].split("/")[0]
                return Resp(200, langues[depot])
            raise AssertionError(f"URL GitHub inattendue : {url}")

        with _patches(SimpleNamespace(db_path=":memory:"), fake_get):
            top, erreur = go._top_langages("acmeorg", "")

        assert top == ["Python", "JavaScript", "Go", "TypeScript", "Shell"]
        assert "CSS" not in top  # 6 langages detectes : top 5 par octets seulement
        assert len(appels) <= 4  # 1 repos + 3 languages au plus
        assert any("/repos" in u for u in appels)
        assert all("forked" not in u and "archived" not in u for u in appels)


# ---------------------------------------------------------------------------
# 3. 403 / 429 -> rate limit, arrêt des appels, aucune exception
# ---------------------------------------------------------------------------
class TestRateLimit:
    def test_403_puis_429_arret_propre(self, initialized_db, monkeypatch, capsys):
        """403 et 429 : message « rate limit GitHub atteint », plus d'appels."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        appels = []

        def make(status):
            def fake_get(url, headers=None, params=None, timeout=None):
                appels.append(url)
                return Resp(status, None)
            return fake_get

        for status in (403, 429):
            appels.clear()
            capsys.readouterr()
            with _patches(_fake_config(initialized_db), make(status)):
                stats = go.run_github_orgs(limit=3, dry_run=True, locations=("Dijon", "Jura"))
            assert stats["rate_limited"] is True
            assert stats["erreurs"] == 1
            assert len(appels) == 1  # arrêt immédiat : aucun appel de plus
            sortie = capsys.readouterr().out
            assert go._ERREUR_RATE_LIMIT in sortie
            assert "arret propre" in sortie.lower() or "Rate limit" in sortie


# ---------------------------------------------------------------------------
# 4. dry_run=True -> 0 INSERT ; dry_run=False -> source_key, prospect, doublon
# ---------------------------------------------------------------------------
class TestDryRunEtInsertion:
    def test_cycle_complet_dry_run_insertion_doublon(self, initialized_db, db_conn, monkeypatch):
        """Simulation sans écriture, insertion réelle, puis doublon_source_key."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        details = {
            "AcmeOrg": {
                "login": "AcmeOrg", "name": "ACME ORG",
                "blog": "https://www.acme.fr/products", "public_repos": 4,
                "followers": 12, "html_url": "https://github.com/AcmeOrg",
            },
            "soloorg": {
                "login": "soloorg", "name": "Solo Dev",
                "blog": "", "public_repos": 2,
                "followers": 1, "html_url": "https://github.com/soloorg",
            },
        }
        repos = {
            "AcmeOrg": [{"name": "kit", "fork": False, "archived": False}],
            "soloorg": [{"name": "outils", "fork": False, "archived": False}],
        }
        langues = {"AcmeOrg/kit": {"Python": 500}, "soloorg/outils": {"Go": 90}}

        def fake_get(url, headers=None, params=None, timeout=None):
            if "search/users" in url:
                return Resp(200, {"items": [{"login": "AcmeOrg"}, {"login": "soloorg"}]})
            if url.endswith("/languages"):
                cle = url.split("/repos/")[1].replace("/languages", "")
                return Resp(200, langues[cle])
            if url.endswith("/repos"):
                login = url.split("/users/")[1].split("/")[0]
                return Resp(200, repos[login])
            if "/orgs/" in url:
                login = url.split("/orgs/")[1]
                return Resp(200, details[login])
            raise AssertionError(f"URL GitHub inattendue : {url}")

        cfg = _fake_config(initialized_db)
        with _patches(cfg, fake_get):
            s_dry = go.run_github_orgs(limit=10, dry_run=True, locations=("Dijon",))
        # dry_run : aucune ligne en base.
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0
        with _patches(cfg, fake_get):
            s_run = go.run_github_orgs(limit=10, dry_run=False, locations=("Dijon",))
        with _patches(cfg, fake_get):
            s_re = go.run_github_orgs(limit=10, dry_run=False, locations=("Dijon",))

        # Insertion réelle : clé = github_orgs:<login lowercased>.
        acme = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'github_orgs:acmeorg'"
        ).fetchone()
        assert acme is not None and acme["site_url"] == "https://acme.fr"
        prospect = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (acme["id"],)
        ).fetchone()
        assert prospect is not None and prospect["statut"] == "NOUVEAU"

        solo = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'github_orgs:soloorg'"
        ).fetchone()
        assert solo is not None and not solo["site_url"]
        assert db_conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = ?", (solo["id"],)
        ).fetchone()["n"] == 0  # pas de prospect sans site_url
        assert s_run["inserees"] == 2 and s_run["sans_url"] == 1

        # 2e run : doublons sur la clé de source, rien de dupliqué.
        assert s_re["doublons"] == 2 and s_re["inserees"] == 0
        motifs = {d["motif"] for d in s_re["detail"]}
        assert motifs == {"doublon_source_key"}
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 2
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 1


# ---------------------------------------------------------------------------
# 5. Jeton : module fonctionnel sans token ; jamais affiché avec un token
# ---------------------------------------------------------------------------
class TestJetonGithub:
    def test_sans_token_tourne_avec_token_header_present_jamais_affiche(
        self, initialized_db, monkeypatch, capsys, caplog
    ):
        """Sans jeton : tourne sans Authorization. Avec : Bearer présent, jamais visible."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        entetes_vus = []
        appels = []

        def fake_get(url, headers=None, params=None, timeout=None):
            appels.append(url)
            entetes_vus.append(dict(headers or {}))
            return Resp(200, {"items": []})

        cfg = _fake_config(initialized_db)
        with _patches(cfg, fake_get):
            stats1 = go.run_github_orgs(limit=1, dry_run=True, locations=("Dijon",))
        assert stats1["traitees"] == 0  # le module tourne sans jeton
        assert entetes_vus and "Authorization" not in entetes_vus[0]
        assert "GITHUB_TOKEN absent" in capsys.readouterr().out

        jeton = "ghp_JETONSECRET_NAPPARAIT_JAMAIS"
        monkeypatch.setenv("GITHUB_TOKEN", jeton)
        def fake_get_429(url, headers=None, params=None, timeout=None):
            entetes_vus.append(dict(headers or {}))
            return Resp(429, None)

        with caplog.at_level(logging.DEBUG, logger="prospection.sourcing.github_orgs"), \
                _patches(cfg, fake_get_429):
            stats2 = go.run_github_orgs(limit=1, dry_run=True, locations=("Dijon",))
        assert entetes_vus[-1].get("Authorization") == f"Bearer {jeton}"

        # Le jeton n'apparaît dans AUCUNE sortie console ni log.
        assert jeton not in capsys.readouterr().out
        assert jeton not in capsys.readouterr().err
        assert jeton not in caplog.text


# ---------------------------------------------------------------------------
# 6. Rejet des annuaires a la source (liste unique importee de find_urls)
# ---------------------------------------------------------------------------
class TestRejetAnnuairesBlog:
    """Un champ ``blog`` pointant vers un annuaire ne devient jamais ``site_url``."""

    def test_annuaires_rejetes_et_liste_partagee(self):
        """Les annuaires de reference donnent ``site_url = None`` (liste importee)."""
        # Liste UNIQUE : importee de find_urls, pas re-definie dans ce module.
        assert go.DOMAINES_ANNUAIRES is DOMAINES_ANNUAIRES

        attendus = {
            "infoisinfo.fr",
            "annuaire-mairie.fr",
            "map-france.com",
            "entreprises.lefigaro.fr",
            "tripadvisor.com",
            "lesechos.fr",
            "tracxn.com",
            "fr-hotels.com",
            "hoodspot.fr",
            "118712.fr",
            # Ajouts 14/12 (anti-doublons SEO, voir DOMAINES_ANNUAIRES).
            "britannica.com",
            "contract-factory.com",
            "northdata.com",
            "annuairefrancais.fr",
            "comersis.com",
            "dataprospects.fr",
        }
        assert attendus <= DOMAINES_ANNUAIRES
        for annuaire in sorted(attendus):
            assert go._est_domaine_annuaire(annuaire) is True, annuaire
            assert go._site_url_from_blog(f"https://{annuaire}/fiche/acme") is None, annuaire
            assert go._site_url_from_blog(f"www.{annuaire}/fiche") is None, annuaire

        # Les sous-domaines sont couverts eux aussi.
        assert go._site_url_from_blog("https://www.infoisinfo.fr/fr/company/acme") is None

        # Non-regression : le site reel d'une organisation reste accepte.
        assert go._site_url_from_blog("https://calado.com/blog") == "https://calado.com"
        assert go._est_domaine_annuaire("calado.com") is False
        assert go._est_domaine_annuaire("") is False


# ---------------------------------------------------------------------------
# 7. Nom « texte-alt » rejete (audit 14/12 : entreprises nommees « logo »)
# ---------------------------------------------------------------------------
class TestNomOrganisation:
    """``_nom_organisation`` : un champ ``name`` parasite retombe sur le login."""

    @pytest.mark.parametrize(
        "name_brut",
        ["logo", "Logo", " LOGO ", "icon", "image", "banner", "sans titre", "n/a"],
    )
    def test_noms_altimet_rejetes_vers_login(self, name_brut):
        assert go._nom_organisation({"name": name_brut}, "acme-dev") == "acme-dev"

    def test_noms_valides_conservés(self):
        assert go._nom_organisation({"name": "Le Calado"}, "calado") == "Le Calado"
        # name absent/vide : repli historique sur le login.
        assert go._nom_organisation({}, "acme-org") == "acme-org"
        assert go._nom_organisation({"name": "   "}, "acme-org") == "acme-org"
        # Un nom qui CONTIENT « logo » n'est pas rejete (uniquement l'egalite).
        assert go._nom_organisation({"name": "LogoTech SAS"}, "logotech") == "LogoTech SAS"
