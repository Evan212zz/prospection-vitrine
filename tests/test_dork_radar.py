"""Tests du radar dork Tavily (sourcing/dork_radar.py).

Aucun réseau : requests.post, socket.getaddrinfo, time.sleep, random.uniform
et get_config sont patchés. Base SQLite temporaire uniquement.
Payloads Tavily simulés.

Le volet « ancrage France » (requête suffixée par ``France``, blocage des ``.ca``
et des motifs montréal/canada/québec) est couvert en sections 6 à 11.
"""
from __future__ import annotations

import json
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from prospection.sourcing import dork_radar as dr
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES


# ---------------------------------------------------------------------------
# Helpers de simulation
# ---------------------------------------------------------------------------
def _fake_config(db_path, api_key="sk-test-factice"):
    """Config factice : clé Tavily fictive + db_path vers la base temporaire."""
    return SimpleNamespace(db_path=db_path, env=SimpleNamespace(tavily_api_key=api_key))


def _resp_tavily(payload):
    """Réponse HTTP factice pour requests.post."""
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.json.return_value = payload
    return resp


def _dns_ok(hote, *args, **kwargs):
    """getaddrinfo simulé : tout résout sauf les hôtes en « mort »."""
    if str(hote).startswith("mort"):
        raise socket.gaierror("nom inconnu (simule)")
    return [(2, 1, 6, "", (str(hote), 0))]


# ---------------------------------------------------------------------------
# 1. _domaine_officiel + _existe_domaine (DNS patché)
# ---------------------------------------------------------------------------
class TestDomaineOfficiel:
    def test_slugs_ats_hors_ats_dns_et_jamais_url_ats(self):
        """Sous-domaine Recruitee, Taleez, WTTJ, hote hors ATS, échec DNS."""
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            # Recruitee : sous-domaine -> slug.
            site, slug = dr._domaine_officiel(
                {"url": "https://acme.recruitee.com/o/stage-developpeur"}
            )
            assert (site, slug) == ("https://acme.com", "acme")

            # Taleez : /offre/<id>/<slug>.
            site, slug = dr._domaine_officiel(
                {"url": "https://www.taleez.com/offre/123/acme"}
            )
            assert (site, slug) == ("https://acme.com", "acme")

            # WTTJ : /fr/companies/<slug>.
            site, slug = dr._domaine_officiel(
                {"url": "https://www.welcometothejungle.com/fr/companies/acme/jobs/dev"}
            )
            assert (site, slug) == ("https://acme.com", "acme")

            # Hote hors ATS : le domaine de l'URL est le candidat.
            site, slug = dr._domaine_officiel({"url": "https://acme-sa.fr/stage-dev"})
            assert (site, slug) == ("https://acme-sa.fr", "acme-sa.fr")

            # DNS en échec : site_url = None (jamais le domaine d'ATS).
            site, slug = dr._domaine_officiel(
                {"url": "https://mort.recruitee.com/o/stage"}
            )
            assert site is None and slug == "mort"
            site, slug = dr._domaine_officiel({"url": "https://mort.fr/stage"})
            assert site is None and slug == "mort.fr"

            # Host agrégateur exclu / ATS sans slug déterminable -> (None, None).
            assert dr._domaine_officiel(
                {"url": "https://fr.indeed.com/viewjob?k=stage"}
            ) == (None, None)
            assert dr._domaine_officiel({"url": "https://www.taleez.com/"}) == (None, None)

            # Aucun site_url produit ne peut être un domaine d'ATS.
            for url in (
                "https://acme.recruitee.com/o/x",
                "https://www.taleez.com/offre/123/acme",
                "https://www.welcometothejungle.com/fr/companies/acme/jobs/y",
            ):
                site = dr._domaine_officiel({"url": url})[0]
                assert site is None or not any(ats in site for ats in dr._ATS)

            # _existe_domaine directement (toujours sous DNS simulé).
            assert dr._existe_domaine("acme.com") is True
            assert dr._existe_domaine("mort.com") is False
            assert dr._existe_domaine("sans-point") is False
            assert dr._existe_domaine("") is False


# ---------------------------------------------------------------------------
# 2. _tavily_search : ne lève jamais + payload vérifié
# ---------------------------------------------------------------------------
class TestTavilySearch:
    def test_payload_valide_et_pannes_ne_levent_jamais(self):
        """Timeout/HTTPError/JSON invalide/results non liste -> ([], erreur)."""
        ok = _resp_tavily({"results": [{"url": "https://acme.recruitee.com/o/x"}]})
        post = MagicMock(return_value=ok)
        with patch.object(dr.requests, "post", post):
            results, erreur = dr._tavily_search("q", "sk-test-factice")
        assert erreur is None and len(results) == 1
        kwargs = post.call_args.kwargs
        assert kwargs["json"]["search_depth"] == "advanced"
        assert kwargs["json"]["max_results"] == 20
        assert "indeed.com" in kwargs["json"]["exclude_domains"]
        assert "linkedin.com" in kwargs["json"]["exclude_domains"]
        # Exclusions géographiques transmises à l'API en plus des agrégateurs.
        for domaine in dr.EXCLUSIONS_GEOGRAPHIQUES:
            assert domaine in kwargs["json"]["exclude_domains"]
        assert "quebec.ca" in kwargs["json"]["exclude_domains"]
        assert "biximontreal.com" in kwargs["json"]["exclude_domains"]
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test-factice"

        # Timeout réseau.
        with patch.object(dr.requests, "post", side_effect=requests.Timeout("expire")):
            results, erreur = dr._tavily_search("q", "sk-test-factice")
        assert results == [] and erreur and "Timeout" in erreur

        # HTTPError (raise_for_status).
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.HTTPError("401")
        with patch.object(dr.requests, "post", return_value=resp):
            results, erreur = dr._tavily_search("q", "sk-test-factice")
        assert results == [] and erreur

        # resp.json() -> ValueError.
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = ValueError("pas du JSON")
        with patch.object(dr.requests, "post", return_value=resp):
            results, erreur = dr._tavily_search("q", "sk-test-factice")
        assert results == [] and "JSON" in erreur

        # champ results non liste.
        with patch.object(dr.requests, "post", return_value=_resp_tavily({"results": "oops"})):
            results, erreur = dr._tavily_search("q", "sk-test-factice")
        assert results == [] and erreur

        # Sans clé API : aucun appel, erreur posée.
        post2 = MagicMock()
        with patch.object(dr.requests, "post", post2):
            results, erreur = dr._tavily_search("q", "")
        assert results == [] and erreur
        post2.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Sans clé API -> skipped, zéro appel réseau, base intacte
# ---------------------------------------------------------------------------
class TestSansCleApi:
    def test_skipped_aucun_reseau_base_intacte(self, initialized_db, db_conn, monkeypatch):
        """TAVILY_API_KEY absente (config + env) -> status=skipped, rien d'appelé."""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        cfg = _fake_config(initialized_db, api_key="")
        post = MagicMock()
        dns = MagicMock()
        with patch.object(dr, "get_config", return_value=cfg), patch.object(
            dr.requests, "post", post
        ), patch.object(dr.socket, "getaddrinfo", dns), patch.object(dr.time, "sleep"):
            stats = dr.run_dork_radar(limit=5)
        assert stats["status"] == "skipped"
        assert stats["reason"] == "TAVILY_API_KEY absente"
        post.assert_not_called()
        dns.assert_not_called()
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0


# ---------------------------------------------------------------------------
# 4. dry_run=True : aucune écriture, traitees <= limit, pré-filtre lexical
# ---------------------------------------------------------------------------
class TestDryRun:
    def test_dry_run_aucune_ligne_limite_et_filtres(self, initialized_db, db_conn, monkeypatch):
        """Tavily simulé : 0 ligne en base, traitees borné, filtres non techniques."""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        resultats = [
            {"url": "https://acme.recruitee.com/o/jardinier",
             "title": "Jardinier paysagiste", "content": "plantation de rosiers"},
            {"url": "https://acme.recruitee.com/o/coiffeur",
             "title": "Coiffeur H/F", "content": "coupe et brushing"},
            {"url": "https://one.recruitee.com/o/stage-dev-web",
             "title": "Stage dev | One Studio", "content": "stage developpeur web"},
            {"url": "https://two.recruitee.com/o/stage-web",
             "title": "Stage informatique | Two Lab", "content": "stage web"},
            {"url": "https://three.recruitee.com/o/stage-dev",
             "title": "Stage | Three SAS", "content": "stage developpeur"},
        ]
        post = MagicMock(return_value=_resp_tavily({"results": resultats}))
        cfg = _fake_config(initialized_db)
        with patch.object(dr, "get_config", return_value=cfg), patch.object(
            dr.requests, "post", post
        ), patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok), patch.object(
            dr.time, "sleep"
        ), patch.object(dr.random, "uniform", return_value=0.0):
            stats = dr.run_dork_radar(limit=2, dry_run=True, villes=("Dole",))

        assert stats["dry_run"] is True
        assert stats["traitees"] <= 2 and stats["traitees"] == 2
        assert stats["filtres"] == 2  # les 2 résultats non techniques sont jetés
        assert stats["inserees"] == 0
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 0


# ---------------------------------------------------------------------------
# 5. dry_run=False : source_key, json_raw (cle extrait), doublon au 2e passage
# ---------------------------------------------------------------------------
class TestEcritureReelle:
    def test_source_key_json_raw_extrait_et_doublon(self, initialized_db, db_conn, monkeypatch):
        """Insertion réelle sur base temporaire, puis doublon_source_key au re-run."""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        resultat = {
            "url": "https://acme.recruitee.com/o/stage-developpeur-web",
            "title": "Stage Developpeur Web | ACME",
            "content": "stage developpeur web a Dole",
        }
        post = MagicMock(return_value=_resp_tavily({"results": [resultat]}))
        cfg = _fake_config(initialized_db)
        with patch.object(dr, "get_config", return_value=cfg), patch.object(
            dr.requests, "post", post
        ), patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok), patch.object(
            dr.time, "sleep"
        ), patch.object(dr.random, "uniform", return_value=0.0):
            s1 = dr.run_dork_radar(limit=1, dry_run=False, villes=("Dole",))
            s2 = dr.run_dork_radar(limit=1, dry_run=False, villes=("Dole",))

        assert s1["inserees"] == 1
        ligne = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'dork_radar:acme'"
        ).fetchone()
        assert ligne is not None
        assert ligne["site_url"] == "https://acme.com"
        assert not any(ats in ligne["site_url"] for ats in dr._ATS)

        payload = json.loads(ligne["json_raw"])
        assert "extrait" in payload
        assert payload["slug"] == "acme"

        statut = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (ligne["id"],)
        ).fetchone()["statut"]
        assert statut == "NOUVEAU"

        # 2e passage sur le même slug -> doublon, rien de dupliqué.
        assert s2["doublons"] == 1 and s2["inserees"] == 0
        assert s2["detail"][0]["motif"] == "doublon_source_key"
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 1
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 1


# ---------------------------------------------------------------------------
# 6. Ancrage France : chaque requete dork se termine par « France »
# ---------------------------------------------------------------------------
class TestAncrageFranceRequete:
    def test_requete_dole_se_termine_par_france(self):
        """« Dole » seule ramene du canadien : France doit etre en suffixe."""
        requete = dr._requete("Dole", "taleez.com")
        assert requete.endswith("France")
        assert requete.endswith("Dole France")
        assert not requete.startswith("France")  # ancrage en fin, pas en tete
        assert requete.count("France") == 1
        assert requete.split()[-1] == dr._ANCRAGE_GEOGRAPHIQUE == "France"
        assert requete == (
            '"stage" ("développeur" OR "informatique" OR "BTS SIO" OR "web") '
            "site:taleez.com Dole France"
        )

    def test_tous_couples_ville_ats_ancores_france(self):
        """Villes accentuees incluses : l'ancrage reste le dernier terme."""
        assert dr._ANCRAGE_GEOGRAPHIQUE == "France"
        for ville in dr._VILLES:
            ville_requete = dr._VILLES_REQUETE[ville]
            for ats in dr._ATS:
                requete = dr._requete(ville, ats)
                assert requete.endswith(f"{ville_requete} France")
                assert requete.split()[-1] == "France"
                assert f"site:{ats}" in requete
        # Forme accentuee conservee dans la requete, France toujours en suffixe.
        assert dr._requete("Besancon", "taleez.com").endswith("Besançon France")
        assert dr._requete("Montbeliard", "recruitee.com").endswith("Montbéliard France")


# ---------------------------------------------------------------------------
# 7. _est_exclu : .ca et .qc.ca bloques, .fr accepte
# ---------------------------------------------------------------------------
class TestExclusionDomaineEtranger:
    def test_tld_ca_bloque_tld_fr_accepte(self):
        """Tout .ca (y compris .qc.ca) est exclu ; un .fr ne l'est jamais."""
        for hote in (
            "bixi.ca",
            "www.bixi.ca",
            "bixi.com.ca",
            "bixi.qc.ca",
            "www.emploi.qc.ca",
            "montreal.ca",
            "quebec.qc.ca",
            "ca",
        ):
            assert dr._est_exclu(hote) is True, hote
        for hote in ("acme.fr", "www.acme.fr", "acme-sa.fr", "stage.acme.fr", "acme.com"):
            assert dr._est_exclu(hote) is False, hote
        assert dr._est_exclu("") is False

    def test_liste_geographique_et_agregateurs_exclus_en_sous_domaine(self):
        """EXCLUSIONS_GEOGRAPHIQUES + agregateurs, avec leurs sous-domaines."""
        for domaine in dr.EXCLUSIONS_GEOGRAPHIQUES:
            assert dr._est_exclu(domaine) is True, domaine
            assert dr._est_exclu(f"www.{domaine}") is True, domaine
            assert dr._est_exclu(f"offres.{domaine}") is True, domaine
        for domaine in dr._EXCLUDE_DOMAINS:
            assert dr._est_exclu(domaine) is True, domaine
        # Un voisinage de chaine ne suffit pas : « bixi-montreal.com » n'est pas
        # « biximontreal.com » (c'est le filtre de motifs qui le prend en charge).
        assert dr._est_exclu("bixi-montreal.com") is False
        assert dr._contient_motif_hors_france("bixi-montreal.com") is True


# ---------------------------------------------------------------------------
# 8. _contient_motif_hors_france : casse et accents ignores
# ---------------------------------------------------------------------------
class TestMotifsHorsFrance:
    def test_motifs_detectes_casse_et_accents_ignores(self):
        """Montréal / Canada / Québec detectes, avec ou sans accents."""
        assert dr.MOTIFS_GEOGRAPHIQUES_EXCLUS == ("montreal", "canada", "quebec")
        for texte in (
            "BIXI Montréal",
            "BIXI Montreal",
            "montréal",
            "MONTRÉAL",
            "Stage dev à Montréal",
            "Huawei Technologies Canada",
            "CANADA",
            "canada",
            "Québec",
            "QUEBEC",
            "québec-informatique",
            "montreal-technologies.com",
        ):
            assert dr._contient_motif_hors_france(texte) is True, texte

    def test_textes_francais_non_signales(self):
        """Rien de ce qui est français (villes, « France ») n'est signalé."""
        for texte in (
            "Stage développeur web à Dole, France",
            "ACME SAS - Dijon - stage informatique",
            "Besançon Montbéliard Belfort",
            "les-dole.fr",
            "",
        ):
            assert dr._contient_motif_hors_france(texte) is False, texte
        # Le TLD .ca ne releve pas de ce helper : c'est _est_exclu qui le bloque.
        assert dr._contient_motif_hors_france("https://bixi.com.ca/stage-dev") is False
        assert dr._est_exclu("bixi.com.ca") is True


# ---------------------------------------------------------------------------
# 9. _domaine_officiel : rejet .ca, hote geographique, slug d'ATS geographique
# ---------------------------------------------------------------------------
def _url_ats(ats: str, slug: str) -> str:
    """URL d'offre plausible pour l'ATS et le slug entreprise donnes."""
    if ats == "recruitee.com":
        return f"https://{slug}.recruitee.com/o/stage-developpeur"
    if ats == "teamtailor.com":
        return f"https://{slug}.teamtailor.com/jobs/stage-developpeur"
    if ats == "taleez.com":
        return f"https://www.taleez.com/offre/123/{slug}"
    return f"https://www.welcometothejungle.com/fr/companies/{slug}/jobs/stage"


class TestDomaineOfficielAncrageFrance:
    def test_url_ca_rejetee_sans_appel_dns(self):
        """Une URL en .ca ne produit ni site_url ni slug, et aucun DNS."""
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            for url in (
                "https://bixi.ca/stage-developpeur",
                "https://www.huawei.ca/stage",
                "https://emploi.quebec.qc.ca/stage-dev",
                "https://acme.com.ca/stage",
            ):
                assert dr._domaine_officiel({"url": url}) == (None, None), url
        dns.assert_not_called()

    def test_hote_porteur_d_un_motif_geo_rejete(self):
        """Hote contenant montreal/canada/quebec : (None, None) meme en .fr."""
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            for url in (
                "https://montreal-informatique.fr/stage-dev",
                "https://acme-canada.fr/stage-dev",
                "https://quebec-logiciel.fr/stage-dev",
                "https://www.montreal-tech.com/stage",
            ):
                assert dr._domaine_officiel({"url": url}) == (None, None), url
        dns.assert_not_called()

    def test_slug_ats_porteur_d_un_motif_geo_rejete(self):
        """Sous-domaine ATS geo : rejet total ; slug (chemin) geo : slug sans site_url."""
        # ATS ou le candidat entreprise est porte par le sous-domaine : le motif
        # geo contamine l'hote, donc le candidat entier est jete -> (None, None).
        ats_sous_domaine = ("recruitee.com", "teamtailor.com")
        # ATS ou le candidat est porte par le chemin : le slug peut rester comme
        # trace, mais jamais de site_url (aucune resolution sur un domaine geo).
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            for motif in dr.MOTIFS_GEOGRAPHIQUES_EXCLUS:
                slug = f"{motif}-technologies"
                for ats in dr._ATS:
                    site, slug_obtenu = dr._domaine_officiel({"url": _url_ats(ats, slug)})
                    if ats in ats_sous_domaine:
                        assert (site, slug_obtenu) == (None, None), (ats, motif)
                    else:
                        assert site is None, (ats, motif)
                        assert slug_obtenu == slug, (ats, motif)
        # Le filtre geographique s'applique AVANT la resolution DNS : 0 requete.
        dns.assert_not_called()

    def test_site_url_retenue_jamais_hors_france(self):
        """Aucun site_url produit ne porte de motif geo ni de TLD .ca."""
        dns = MagicMock(side_effect=_dns_ok)
        urls = [
            _url_ats(ats, f"{motif}-technologies")
            for motif in dr.MOTIFS_GEOGRAPHIQUES_EXCLUS
            for ats in dr._ATS
        ] + [
            "https://bixi.ca/stage",
            "https://montreal-informatique.fr/stage",
            "https://acme.recruitee.com/o/stage-developpeur",
            "https://acme-sa.fr/stage-dev",
        ]
        with patch.object(dr.socket, "getaddrinfo", dns):
            for url in urls:
                site = dr._domaine_officiel({"url": url})[0]
                if site is None:
                    continue
                assert not dr._contient_motif_hors_france(site), url
                assert not site.endswith(".ca"), url
                assert not any(ats in site for ats in dr._ATS), url


# ---------------------------------------------------------------------------
# 10. _traiter_resultat : payload canadien filtre, aucune insertion
# ---------------------------------------------------------------------------
class TestFiltreGeographiqueTraitement:
    def test_bixi_montreal_et_huawei_canada_jamais_inseres(self, db_conn):
        """Payloads « BIXI Montréal » / « Huawei Technologies Canada » jetes."""
        resultats = [
            {
                "url": "https://bixi-montreal.recruitee.com/o/stage-developpeur-web",
                "title": "Stage Développeur Web | BIXI Montréal",
                "content": "stage développeur web à Montréal, Québec",
            },
            {
                "url": "https://huawei-canada.teamtailor.com/jobs/stage-informatique",
                "title": "Stage Informatique | Huawei Technologies Canada",
                "content": "stage informatique développeur, Canada",
            },
            {
                "url": "https://www.taleez.com/offre/456/montreal-technologies",
                "title": "Stage web | Montréal Technologies",
                "content": "stage développeur web fullstack",
            },
            {
                "url": "https://www.welcometothejungle.com/fr/companies/"
                      "quebec-systemes/jobs/stage-dev",
                "title": "Stage dev | Québec Systèmes",
                "content": "stage développeur web, offre à Québec",
            },
            {
                "url": "https://bixi.ca/stage-developpeur-web",
                "title": "Stage Développeur Web | BIXI",
                "content": "stage développeur web montréal",
            },
        ]
        stats = dr._stats_init(dry_run=False)
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            for result in resultats:
                dr._traiter_resultat(
                    db_conn,
                    stats,
                    result,
                    query="stage site:recruitee.com Dole France",
                    ville="Dole",
                    ville_requete="Dole",
                    dry_run=False,
                )

        assert stats["filtres"] == len(resultats)
        assert stats["traitees"] == 0
        assert stats["inserees"] == 0
        assert stats["doublons"] == 0
        assert stats["erreurs"] == 0
        assert stats["detail"] == []
        db_conn.commit()
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 0
        # Aucun candidat canadien ne déclenche de résolution DNS.
        dns.assert_not_called()

    def test_hote_hors_france_rejete_malgre_texte_technique(self, db_conn):
        """Hote .ca : texte technique quand meme, seul le filtre hote peut jetter."""
        stats = dr._stats_init(dry_run=False)
        with patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok):
            dr._traiter_resultat(
                db_conn,
                stats,
                {"url": "https://www.huawei.ca/carrieres/stage",
                 "title": "Stage Développeur Web | Huawei",
                 "content": "stage développeur web, offre en alternance"},
                query="q", ville="Dole", ville_requete="Dole", dry_run=False,
            )
        assert stats["filtres"] == 1 and stats["traitees"] == 0 and stats["inserees"] == 0
        assert stats["erreurs"] == 0 and stats["detail"] == []

    def test_resultat_francais_pertinent_toujours_accepte(self, db_conn):
        """Non-régression : un candidat français reste inséré."""
        stats = dr._stats_init(dry_run=False)
        with patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok):
            dr._traiter_resultat(
                db_conn,
                stats,
                {
                    "url": "https://acme.recruitee.com/o/stage-developpeur-web",
                    "title": "Stage Développeur Web | ACME",
                    "content": "stage développeur web à Dole, France",
                },
                query="stage site:recruitee.com Dole France",
                ville="Dole",
                ville_requete="Dole",
                dry_run=False,
            )
        db_conn.commit()

        assert stats["traitees"] == 1 and stats["inserees"] == 1
        assert stats["filtres"] == 0 and stats["erreurs"] == 0
        assert stats["detail"][0]["motif"] == "insere"
        assert stats["detail"][0]["site_url"] == "https://acme.com"
        ligne = db_conn.execute(
            "SELECT * FROM entreprises WHERE source_key = 'dork_radar:acme'"
        ).fetchone()
        assert ligne is not None
        assert ligne["site_url"] == "https://acme.com"
        prospect = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (ligne["id"],)
        ).fetchone()
        assert prospect is not None and prospect["statut"] == "NOUVEAU"


# ---------------------------------------------------------------------------
# 11. Bout en bout : run_dork_radar sur payload Tavily canadien
# ---------------------------------------------------------------------------
class TestRadarResultatsHorsFrance:
    def test_run_dork_radar_jette_les_resultats_canadiens(
        self, initialized_db, db_conn, monkeypatch
    ):
        """Tavily simulé 100 % canadien : 0 insertion, filtres = 4, base intacte."""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        resultats = [
            {
                "url": "https://bixi-montreal.recruitee.com/o/stage-developpeur-web",
                "title": "Stage Développeur Web | BIXI Montréal",
                "content": "stage développeur web à Montréal",
            },
            {
                "url": "https://huawei-canada.teamtailor.com/jobs/stage-informatique",
                "title": "Stage Informatique | Huawei Technologies Canada",
                "content": "stage informatique développeur, Canada",
            },
            {
                "url": "https://www.taleez.com/offre/789/montreal-technologies",
                "title": "Stage web | Montréal Technologies",
                "content": "stage développeur web fullstack",
            },
            {
                "url": "https://quebec-systemes.recruitee.com/o/stage-dev",
                "title": "Stage dev | Québec Systèmes",
                "content": "stage développeur web à Québec",
            },
        ]
        # Payload renvoye une seule fois : les autres requetes ATS rentrent vides,
        # ce qui evite de recompter les memes candidats a chaque requete.
        reponses = [_resp_tavily({"results": resultats})] + [
            _resp_tavily({"results": []}) for _ in dr._ATS[1:]
        ]
        post = MagicMock(side_effect=reponses)
        cfg = _fake_config(initialized_db)
        with patch.object(dr, "get_config", return_value=cfg), patch.object(
            dr.requests, "post", post
        ), patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok), patch.object(
            dr.time, "sleep"
        ), patch.object(dr.random, "uniform", return_value=0.0):
            stats = dr.run_dork_radar(limit=10, dry_run=False, villes=("Dole",))

        assert stats["traitees"] == 0
        assert stats["inserees"] == 0
        assert stats["doublons"] == 0
        assert stats["filtres"] == len(resultats)
        assert stats["requetes"] == len(dr._ATS)  # limite jamais atteinte
        assert post.call_count == len(dr._ATS)
        # La requete envoyee est bien ancreee France pour chaque ATS.
        for appel in post.call_args_list:
            assert appel.kwargs["json"]["query"].endswith("Dole France")
        db_conn.commit()
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 0

    def test_run_dork_radar_mixte_seulement_le_francais_passe(
        self, initialized_db, db_conn, monkeypatch
    ):
        """Payload mele canadien/francais : seul le candidat francais est insere."""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        resultats = [
            {
                "url": "https://bixi-montreal.recruitee.com/o/stage-developpeur-web",
                "title": "Stage Développeur Web | BIXI Montréal",
                "content": "stage développeur web à Montréal",
            },
            {
                "url": "https://acme.recruitee.com/o/stage-developpeur-web",
                "title": "Stage Développeur Web | ACME",
                "content": "stage développeur web à Dole, France",
            },
        ]
        reponses = [_resp_tavily({"results": resultats})] + [
            _resp_tavily({"results": []}) for _ in dr._ATS[1:]
        ]
        post = MagicMock(side_effect=reponses)
        cfg = _fake_config(initialized_db)
        with patch.object(dr, "get_config", return_value=cfg), patch.object(
            dr.requests, "post", post
        ), patch.object(dr.socket, "getaddrinfo", side_effect=_dns_ok), patch.object(
            dr.time, "sleep"
        ), patch.object(dr.random, "uniform", return_value=0.0):
            stats = dr.run_dork_radar(limit=10, dry_run=False, villes=("Dole",))

        assert stats["inserees"] == 1 and stats["traitees"] == 1
        assert stats["filtres"] == 1 and stats["doublons"] == 0
        assert stats["requetes"] == len(dr._ATS)
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 1
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 1
        ligne = db_conn.execute("SELECT id, nom, site_url FROM entreprises").fetchone()
        assert ligne["site_url"] == "https://acme.com"
        assert not dr._contient_motif_hors_france(ligne["nom"])
        statut = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (ligne["id"],)
        ).fetchone()["statut"]
        assert statut == "NOUVEAU"


# ---------------------------------------------------------------------------
# 12. Rejet des annuaires a la source (liste unique trouvee dans find_urls)
# ---------------------------------------------------------------------------
class TestRejetAnnuaires:
    """Un domaine d'annuaire ne devient jamais une entreprise insérée (T6)."""

    def test_annuaire_rejete_avant_insertion_et_compteur(self, db_conn):
        """Hote annuaire et slug d'ATS annuaire : 0 insertion, annuaire_rejete = 2."""
        # La liste n'est pas dupliquee : c'est l'objet de find_urls.
        assert dr.DOMAINES_ANNUAIRES is DOMAINES_ANNUAIRES
        assert dr._est_domaine_annuaire("www.infoisinfo.fr") is True
        assert dr._est_domaine_annuaire("entreprises.lefigaro.fr") is True
        assert dr._est_domaine_annuaire("acme.fr") is False
        assert dr._est_domaine_annuaire("lefigaro.fr") is False  # seul le sous-domaine fiche

        resultats = [
            # 1) Hote annuaire hors ATS (cas reel des ERREUR_CRAWL).
            {
                "url": "https://www.infoisinfo.fr/fr/entreprise/acme",
                "title": "Stage Développeur Web | ACME",
                "content": "stage développeur web à Dole, France",
            },
            # 2) Slug d'ATS qui designe un annuaire de la liste.
            {
                "url": "https://www.welcometothejungle.com/fr/companies/tripadvisor/jobs/stage",
                "title": "Stage Développeur Web | Tripadvisor",
                "content": "stage développeur web à Dole, France",
            },
        ]
        stats = dr._stats_init(dry_run=False)
        assert "annuaire_rejete" in stats
        dns = MagicMock(side_effect=_dns_ok)
        with patch.object(dr.socket, "getaddrinfo", dns):
            for result in resultats:
                dr._traiter_resultat(
                    db_conn,
                    stats,
                    result,
                    query="stage site:welcometothejungle.com Dole France",
                    ville="Dole",
                    ville_requete="Dole",
                    dry_run=False,
                )

        assert stats["annuaire_rejete"] == 2
        assert stats["traitees"] == 0
        assert stats["inserees"] == 0 and stats["doublons"] == 0
        assert stats["erreurs"] == 0
        assert stats["detail"] == []
        db_conn.commit()
        assert db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"] == 0
        assert db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"] == 0
        # Rejet avant toute resolution DNS : aucun appel reseau.
        dns.assert_not_called()
