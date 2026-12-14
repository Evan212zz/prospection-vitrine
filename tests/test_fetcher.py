"""Tests unitaires pour prospection.crawl.fetcher (fonctions pures + crawl).

Tests des fonctions de normalisation d'URL, construction d'URL, slug de page,
verification robots.txt, selection des prospects, et du fallback Tavily de
recherche d'e-mail de secours (``crawler_prospect`` sur base SQLite temporaire).
Aucun acces reseau : le fetch des pages et les appels API sont simules.
"""
from __future__ import annotations

import itertools
import logging
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import pytest
import requests

from prospection.crawl import fetcher
from prospection.crawl.fetcher import (
    _chercher_email_secours,
    _construire_url,
    _domaine_from_url,
    _emails_via_secours,
    _est_lien_recrutement,
    _extraire_liens_internes,
    _normaliser_chemin_interne,
    _normaliser_site_url,
    _peut_crawler,
    _prioriser_pages_cibles,
    _prospects_a_crawler,
    _radar_avec_contenu,
    _slug_page,
    crawler_prospect,
)
from prospection.db import STATUT_CRAWLE, STATUT_ERREUR_CRAWL, STATUT_REFUSE


# ---------------------------------------------------------------------------
# _normaliser_site_url
# ---------------------------------------------------------------------------
class TestNormaliserSiteUrl:
    """Tests de la fonction _normaliser_site_url."""

    def test_url_avec_https(self):
        assert _normaliser_site_url("https://exemple.fr") == "https://exemple.fr"

    def test_url_avec_http(self):
        assert _normaliser_site_url("http://exemple.fr") == "http://exemple.fr"

    def test_url_sans_scheme(self):
        """Ajoute https:// si manquant."""
        assert _normaliser_site_url("exemple.fr") == "https://exemple.fr"

    def test_url_avec_path(self):
        """Ne garde que scheme + host (+ port)."""
        assert _normaliser_site_url("https://exemple.fr/page") == "https://exemple.fr"

    def test_url_avec_query(self):
        """Ne garde que scheme + host."""
        assert _normaliser_site_url("https://exemple.fr?page=1") == "https://exemple.fr"

    def test_url_avec_fragment(self):
        assert _normaliser_site_url("https://exemple.fr#section") == "https://exemple.fr"

    def test_url_avec_www(self):
        assert _normaliser_site_url("https://www.exemple.fr") == "https://www.exemple.fr"

    def test_url_avec_port(self):
        """Le port est conserve dans le netloc."""
        assert _normaliser_site_url("https://exemple.fr:8443") == "https://exemple.fr:8443"

    def test_url_avec_path_et_port(self):
        assert _normaliser_site_url("https://exemple.fr:8443/page") == "https://exemple.fr:8443"

    def test_url_avec_espaces(self):
        """Les espaces sont retires par strip()."""
        assert _normaliser_site_url("  https://exemple.fr  ") == "https://exemple.fr"

    def test_url_none(self):
        assert _normaliser_site_url(None) is None

    def test_url_vide(self):
        assert _normaliser_site_url("") is None

    def test_url_espaces_seulement(self):
        assert _normaliser_site_url("   ") is None

    def test_url_sans_netloc(self):
        """Une URL sans netloc retourne None."""
        assert _normaliser_site_url("https://") is None

    def test_url_avec_slash_final(self):
        """Un slash final est retire (on garde scheme://host)."""
        assert _normaliser_site_url("https://exemple.fr/") == "https://exemple.fr"

    def test_url_avec_slash_final_et_path(self):
        """Un path apres slash final est retire."""
        assert _normaliser_site_url("https://exemple.fr/contact/") == "https://exemple.fr"


# ---------------------------------------------------------------------------
# _construire_url
# ---------------------------------------------------------------------------
class TestConstruireUrl:
    """Tests de la fonction _construire_url."""

    def test_base_avec_path_absolu(self):
        assert _construire_url("https://exemple.fr", "/contact") == "https://exemple.fr/contact"

    def test_base_sans_slash_avec_path(self):
        assert _construire_url("https://exemple.fr", "/contact") == "https://exemple.fr/contact"

    def test_base_avec_slash_final(self):
        assert _construire_url("https://exemple.fr/", "/contact") == "https://exemple.fr/contact"

    def test_path_sans_slash_initial(self):
        """Un path sans / initial est automatiquement prefixe."""
        assert _construire_url("https://exemple.fr", "contact") == "https://exemple.fr/contact"

    def test_path_racine(self):
        assert _construire_url("https://exemple.fr", "/") == "https://exemple.fr/"

    def test_path_racine_vide(self):
        """Un path vide devient /."""
        result = _construire_url("https://exemple.fr", "")
        assert result == "https://exemple.fr/" or result == "https://exemple.fr"

    def test_base_avec_port(self):
        assert _construire_url("https://exemple.fr:8443", "/contact") == "https://exemple.fr:8443/contact"

    def test_path_avec_query(self):
        result = _construire_url("https://exemple.fr", "/contact?id=1")
        assert "exemple.fr" in result
        assert "contact" in result

    def test_path_mentions_legales(self):
        assert _construire_url("https://exemple.fr", "/mentions-legales") == "https://exemple.fr/mentions-legales"

    def test_path_recrutement(self):
        assert _construire_url("https://exemple.fr", "/recrutement") == "https://exemple.fr/recrutement"


# ---------------------------------------------------------------------------
# _slug_page
# ---------------------------------------------------------------------------
class TestSlugPage:
    """Tests de la fonction _slug_page."""

    def test_racine(self):
        assert _slug_page("/") == "home"

    def test_racine_vide(self):
        assert _slug_page("") == "home"

    def test_contact(self):
        assert _slug_page("/contact") == "contact"

    def test_mentions_legales(self):
        assert _slug_page("/mentions-legales") == "mentions-legales"

    def test_recrutement(self):
        assert _slug_page("/recrutement") == "recrutement"

    def test_avec_slash_final(self):
        assert _slug_page("/contact/") == "contact"

    def test_espaces(self):
        assert _slug_page("  /contact  ") == "contact"

    def test_majuscules(self):
        """Le slug est en minuscules."""
        assert _slug_page("/Contact") == "contact"

    def test_avec_underscore(self):
        """Les underscores sont remplaces par des tirets."""
        assert _slug_page("/contact_us") == "contact-us"

    def test_avec_espaces_dans_path(self):
        """Les espaces dans le path sont remplaces par des tirets."""
        assert _slug_page("/contact us") == "contact-us"

    def test_path_complexe(self):
        """Un path complexe est normalise."""
        assert _slug_page("/a/b/c") == "a-b-c"

    def test_path_avec_accents(self):
        """Les accents sont retires (re.sub [^a-z0-9])."""
        # é -> retire (pas dans [a-z0-9])
        result = _slug_page("/café")
        assert "caf" in result

    def test_path_avec_points(self):
        """Les points sont remplaces par des tirets."""
        result = _slug_page("/page.html")
        assert "page" in result

    def test_path_avec_tirets_multiples(self):
        """Les tirets multiples sont conserves (re.sub ne les collapse pas)."""
        # /a--b -> a--b (les tirets multiples ne sont pas collapses par [^a-z0-9]+)
        # En fait, [^a-z0-9]+ remplace les sequences de non-alphanumeriques par un seul tiret
        result = _slug_page("/a--b")
        assert result == "a-b"

    def test_path_avec_tirets_debut_fin(self):
        """Les tirets au debut et a la fin sont retires (strip)."""
        assert _slug_page("/-contact-") == "contact"

    def test_path_que_ponctuation(self):
        """Un path avec seulement de la ponctuation retourne 'page'."""
        assert _slug_page("/---") == "page"
        assert _slug_page("/...") == "page"


# ---------------------------------------------------------------------------
# _peut_crawler
# ---------------------------------------------------------------------------
class TestPeutCrawler:
    """Tests de la fonction _peut_crawler."""

    def test_rp_none_autorise(self):
        """Un RobotFileParser None autorise tout."""
        assert _peut_crawler(None, "https://exemple.fr/", "MyBot") is True

    def test_rp_allow_all(self):
        """Un RobotFileParser avec allow_all autorise tout."""
        rp = RobotFileParser()
        rp.allow_all = True
        assert _peut_crawler(rp, "https://exemple.fr/", "MyBot") is True

    def test_rp_disallow_all(self):
        """Un RobotFileParser qui disallow tout autorise quand meme avec allow_all."""
        rp = RobotFileParser()
        rp.disallow_all = True
        # can_fetch avec disallow_all retourne False
        result = _peut_crawler(rp, "https://exemple.fr/", "MyBot")
        assert result is False

    def test_rp_parse_allow(self):
        """Un robots.txt qui autorise tout."""
        rp = RobotFileParser()
        rp.parse(["User-agent: *", "Allow: /"])
        assert _peut_crawler(rp, "https://exemple.fr/contact", "MyBot") is True

    def test_rp_parse_disallow(self):
        """Un robots.txt qui interdit /contact."""
        rp = RobotFileParser()
        rp.parse(["User-agent: *", "Disallow: /contact"])
        result = _peut_crawler(rp, "https://exemple.fr/contact", "MyBot")
        assert result is False

    def test_rp_parse_disallow_autre(self):
        """Un robots.txt qui interdit /admin mais pas /contact."""
        rp = RobotFileParser()
        rp.parse(["User-agent: *", "Disallow: /admin"])
        assert _peut_crawler(rp, "https://exemple.fr/contact", "MyBot") is True
        result = _peut_crawler(rp, "https://exemple.fr/admin", "MyBot")
        assert result is False

    def test_rp_user_agent_specifique(self):
        """Un robots.txt avec un user-agent specifique."""
        rp = RobotFileParser()
        rp.parse(["User-agent: BadBot", "Disallow: /", "User-agent: *", "Allow: /"])
        # BadBot est interdit
        assert _peut_crawler(rp, "https://exemple.fr/", "BadBot") is False
        # Les autres sont autorises
        assert _peut_crawler(rp, "https://exemple.fr/", "GoodBot") is True

    def test_rp_exception_autorise(self):
        """Une exception dans can_fetch autorise tout (pragmatique)."""
        class FakeRP:
            def can_fetch(self, user_agent, url):
                raise Exception("fake error")

        rp = FakeRP()
        assert _peut_crawler(rp, "https://exemple.fr/", "MyBot") is True


# ---------------------------------------------------------------------------
# _est_lien_recrutement
# ---------------------------------------------------------------------------
class TestEstLienRecrutement:
    """Tests de _est_lien_recrutement (mots-clés recrutement)."""

    def test_recrutement(self):
        assert _est_lien_recrutement("/recrutement") is True

    def test_nous_rejoindre(self):
        assert _est_lien_recrutement("/nous-rejoindre") is True

    def test_career(self):
        assert _est_lien_recrutement("/career") is True

    def test_jobs(self):
        assert _est_lien_recrutement("/jobs") is True

    def test_jobs_avec_sous_path(self):
        assert _est_lien_recrutement("/jobs/software-engineer") is True

    def test_stage(self):
        assert _est_lien_recrutement("/stage") is True

    def test_carriere(self):
        assert _est_lien_recrutement("/carriere") is True

    def test_contact_non_recrutement(self):
        assert _est_lien_recrutement("/contact") is False

    def test_mentions_legales_non_recrutement(self):
        assert _est_lien_recrutement("/mentions-legales") is False

    def test_home_non_recrutement(self):
        assert _est_lien_recrutement("/") is False

    def test_vide(self):
        assert _est_lien_recrutement("") is False

    def test_none(self):
        assert _est_lien_recrutement(None) is False

    def test_insensible_casse(self):
        assert _est_lien_recrutement("/Recrutement") is True
        assert _est_lien_recrutement("/CAREER") is True
        assert _est_lien_recrutement("/Jobs/Software") is True


# ---------------------------------------------------------------------------
# _normaliser_chemin_interne
# ---------------------------------------------------------------------------
class TestNormaliserCheminInterne:
    """Tests de _normaliser_chemin_interne."""

    def test_chemin_absolu_interne(self):
        assert _normaliser_chemin_interne("/contact", "https://exemple.fr") == "/contact"

    def test_chemin_relatif(self):
        assert _normaliser_chemin_interne("contact", "https://exemple.fr") == "/contact"

    def test_chemin_avec_query(self):
        """La query est retirée."""
        result = _normaliser_chemin_interne("/contact?id=1", "https://exemple.fr")
        assert result == "/contact"

    def test_chemin_avec_fragment(self):
        """Le fragment est retiré."""
        result = _normaliser_chemin_interne("/contact#section", "https://exemple.fr")
        assert result == "/contact"

    def test_chemin_avec_slash_final(self):
        """Le slash final est retiré (sauf racine)."""
        assert _normaliser_chemin_interne("/recrutement/", "https://exemple.fr") == "/recrutement"

    def test_racine(self):
        assert _normaliser_chemin_interne("/", "https://exemple.fr") == "/"

    def test_lien_externe(self):
        """Un lien vers un autre domaine retourne None."""
        assert _normaliser_chemin_interne("https://autre.fr/page", "https://exemple.fr") is None

    def test_mailto(self):
        assert _normaliser_chemin_interne("mailto:contact@exemple.fr", "https://exemple.fr") is None

    def test_tel(self):
        assert _normaliser_chemin_interne("tel:+33123456789", "https://exemple.fr") is None

    def test_javascript(self):
        assert _normaliser_chemin_interne("javascript:void(0)", "https://exemple.fr") is None

    def test_ancre(self):
        assert _normaliser_chemin_interne("#section", "https://exemple.fr") is None

    def test_vide(self):
        assert _normaliser_chemin_interne("", "https://exemple.fr") is None

    def test_none(self):
        assert _normaliser_chemin_interne(None, "https://exemple.fr") is None

    def test_url_absolue_meme_domaine(self):
        """Une URL absolue sur le même domaine est normalisée en chemin."""
        result = _normaliser_chemin_interne("https://exemple.fr/jobs", "https://exemple.fr")
        assert result == "/jobs"

    def test_url_absolue_sous_domaine(self):
        """Un sous-domaine est considéré comme externe."""
        result = _normaliser_chemin_interne("https://blog.exemple.fr/page", "https://exemple.fr")
        assert result is None

    def test_chemin_profond(self):
        assert _normaliser_chemin_interne("/nous-rejoindre/postes", "https://exemple.fr") == "/nous-rejoindre/postes"


# ---------------------------------------------------------------------------
# _extraire_liens_internes
# ---------------------------------------------------------------------------
class TestExtraireLiensInternes:
    """Tests de _extraire_liens_internes."""

    def test_html_simple(self):
        html = '<a href="/recrutement">Recrutement</a><a href="/contact">Contact</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert "/recrutement" in liens
        assert "/contact" in liens

    def test_deduplication(self):
        html = '<a href="/recrutement">A</a><a href="/recrutement">B</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert liens.count("/recrutement") == 1

    def test_liens_externes_exclus(self):
        html = '<a href="https://autre.fr/page">Externe</a><a href="/interne">Interne</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert "/interne" in liens
        assert "https://autre.fr/page" not in liens
        assert all(not l.startswith("https://") for l in liens)

    def test_mailto_exclu(self):
        html = '<a href="mailto:contact@exemple.fr">Email</a><a href="/recrutement">Recrutement</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert "/recrutement" in liens
        assert all("mailto" not in l for l in liens)

    def test_racine_exclue(self):
        """La racine '/' n'est pas incluse (déjà dans pages_cibles)."""
        html = '<a href="/">Accueil</a><a href="/recrutement">Recrutement</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert "/" not in liens
        assert "/recrutement" in liens

    def test_html_vide(self):
        assert _extraire_liens_internes("", "https://exemple.fr") == []
        assert _extraire_liens_internes(None, "https://exemple.fr") == []

    def test_liens_relatifs(self):
        html = '<a href="jobs">Jobs</a><a href="recrutement">Recrutement</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert "/jobs" in liens
        assert "/recrutement" in liens

    def test_ordre_decouverte_preserve(self):
        html = '<a href="/jobs">A</a><a href="/recrutement">B</a><a href="/carriere">C</a>'
        liens = _extraire_liens_internes(html, "https://exemple.fr")
        assert liens[0] == "/jobs"
        assert liens[1] == "/recrutement"
        assert liens[2] == "/carriere"


# ---------------------------------------------------------------------------
# _prioriser_pages_cibles
# ---------------------------------------------------------------------------
class TestPrioriserPagesCibles:
    """Tests de _prioriser_pages_cibles."""

    PAGES_CIBLES = ["/", "/contact", "/mentions-legales", "/recrutement"]

    def test_sans_html_pages_configures(self):
        """Sans HTML, retourne les pages cibles (recrutement d'abord)."""
        result = _prioriser_pages_cibles(None, "https://exemple.fr", self.PAGES_CIBLES)
        assert "/" in result
        assert "/recrutement" in result
        assert "/contact" in result
        assert "/mentions-legales" in result
        assert len(result) <= 4
        # /recrutement (mot-clé) avant /contact et /mentions-legales
        assert result.index("/recrutement") < result.index("/contact")

    def test_html_vide_pages_configures(self):
        result = _prioriser_pages_cibles("", "https://exemple.fr", self.PAGES_CIBLES)
        assert "/" in result
        assert len(result) <= 4

    def test_decouverte_lien_recrutement(self):
        """Un lien de recrutement découvert est inséré avant les pages non-recrutement."""
        html = '<a href="/jobs">Jobs</a><a href="/nous-rejoindre">Nous rejoindre</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES, max_pages=6)
        assert "/" in result
        assert "/jobs" in result
        assert "/nous-rejoindre" in result
        assert "/recrutement" in result
        assert "/contact" in result
        assert len(result) <= 6
        # /jobs et /nous-rejoindre (découverts) avant /contact et /mentions-legales
        assert result.index("/jobs") < result.index("/contact")
        assert result.index("/nous-rejoindre") < result.index("/contact")

    def test_decouverte_remplace_mentions_legales(self):
        """Avec 4 pages max, /mentions-legales est remplacé par un lien découvert."""
        html = '<a href="/jobs">Jobs</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES, max_pages=4)
        assert "/" in result
        assert "/jobs" in result
        assert "/recrutement" in result
        assert "/contact" in result
        # /mentions-legales est exclu car max_pages=4 atteint
        assert "/mentions-legales" not in result
        assert len(result) == 4

    def test_max_pages_respecte(self):
        html = '<a href="/jobs">A</a><a href="/carriere">B</a><a href="/nous-rejoindre">C</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES, max_pages=3)
        assert len(result) <= 3

    def test_home_toujours_premier(self):
        """La homepage '/' est toujours en première position si dans pages_cibles."""
        html = '<a href="/jobs">Jobs</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES)
        assert result[0] == "/"

    def test_home_absente(self):
        """Si '/' n'est pas dans pages_cibles, il n'est pas ajouté."""
        pages = ["/contact", "/recrutement"]
        result = _prioriser_pages_cibles(None, "https://exemple.fr", pages)
        assert "/" not in result
        assert "/contact" in result
        assert "/recrutement" in result

    def test_deduplication(self):
        """Un lien découvert déjà dans pages_cibles n'est pas dupliqué."""
        html = '<a href="/recrutement">Recrutement</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES)
        assert result.count("/recrutement") == 1

    def test_lien_externe_ignore(self):
        """Les liens externes sont ignorés par _prioriser_pages_cibles."""
        html = '<a href="https://autre.fr/jobs">Jobs externe</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES)
        assert "https://autre.fr/jobs" not in result
        assert all(not l.startswith("https://") for l in result)

    def test_lien_non_recrutement_ignore(self):
        """Les liens internes sans mot-clé recrutement ne sont pas ajoutés."""
        html = '<a href="/blog">Blog</a><a href="/services">Services</a>'
        result = _prioriser_pages_cibles(html, "https://exemple.fr", self.PAGES_CIBLES)
        assert "/blog" not in result
        assert "/services" not in result

    def test_ordre_recrutement_dabord(self):
        """Les pages recrutement configurées viennent avant les non-recrutement."""
        result = _prioriser_pages_cibles(None, "https://exemple.fr", self.PAGES_CIBLES)
        # /recrutement (mot-clé) avant /contact et /mentions-legales
        assert result.index("/recrutement") < result.index("/contact")
        assert result.index("/recrutement") < result.index("/mentions-legales")


# ---------------------------------------------------------------------------
# _prospects_a_crawler (filtrage site_url vide)
# ---------------------------------------------------------------------------
class TestProspectsACrawlerSiteUrlVide:
    """Tests de _prospects_a_crawler : filtrage des prospects NOUVEAU sans site_url."""

    def _insert(self, conn, siret, statut, site_url=None):
        """Insère une entreprise + prospect et retourne (entreprise_id, prospect_id)."""
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source, site_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (siret, siret[:9], f"ENTREPRISE {siret[:6]}", "6201Z", "SARL", "test", site_url),
        )
        eid = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
            (eid, statut),
        )
        pid = int(cur.lastrowid)
        conn.commit()
        return eid, pid

    def test_nouveau_sans_site_url_ignore(self, db_conn):
        """Un prospect NOUVEAU sans site_url est ignoré."""
        self._insert(db_conn, "11111111100011", "NOUVEAU", site_url=None)
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 0

    def test_nouveau_avec_site_url_selectionne(self, db_conn):
        """Un prospect NOUVEAU avec site_url est sélectionné."""
        eid, pid = self._insert(db_conn, "22222222200022", "NOUVEAU", site_url="https://exemple.fr")
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 1
        assert rows[0]["prospect_id"] == pid
        assert rows[0]["site_url"] == "https://exemple.fr"

    def test_nouveau_site_url_vide_ignore(self, db_conn):
        """Un prospect NOUVEAU avec site_url vide (TRIM) est ignoré."""
        self._insert(db_conn, "33333333300033", "NOUVEAU", site_url="   ")
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 0

    def test_nouveau_site_url_chaine_vide_ignore(self, db_conn):
        """Un prospect NOUVEAU avec site_url='' est ignoré."""
        self._insert(db_conn, "44444444400044", "NOUVEAU", site_url="")
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 0

    def test_a_crawler_sans_site_url_selectionne(self, db_conn):
        """Un prospect A_CRAWLER sans site_url est sélectionné (reprise)."""
        eid, pid = self._insert(db_conn, "55555555500055", "A_CRAWLER", site_url=None)
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 1
        assert rows[0]["prospect_id"] == pid

    def test_nouveau_et_a_crawler_avec_site_url(self, db_conn):
        """NOUVEAU et A_CRAWLER avec site_url sont tous sélectionnés."""
        self._insert(db_conn, "66666666600066", "NOUVEAU", site_url="https://a.fr")
        self._insert(db_conn, "77777777700077", "A_CRAWLER", site_url="https://b.fr")
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 2

    def test_refuse_ignore(self, db_conn):
        """Les prospects REFUSE ne sont jamais sélectionnés."""
        self._insert(db_conn, "88888888800088", "REFUSE", site_url="https://exemple.fr")
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 0

    def test_limit_respecte(self, db_conn):
        """La limite est respectée."""
        for i in range(5):
            self._insert(db_conn, f"9999999990001{i}", "NOUVEAU", site_url=f"https://ex{i}.fr")
        rows = _prospects_a_crawler(db_conn, limit=3)
        assert len(rows) == 3

    def test_prospects_a_crawler_expose_source_et_a_json_raw(self, db_conn):
        """La sélection expose 'source' et 'a_json_raw' pour la décision radar."""
        eid, pid = self._insert(db_conn, "99999999900099", "NOUVEAU", site_url="https://x.fr")
        db_conn.execute(
            "UPDATE entreprises SET json_raw = '{\"source\": \"github_orgs\"}' WHERE id = ?",
            (eid,),
        )
        db_conn.commit()
        rows = _prospects_a_crawler(db_conn, limit=10)
        assert len(rows) == 1
        assert rows[0]["source"]
        assert bool(rows[0]["a_json_raw"]) is True


# ---------------------------------------------------------------------------
# _radar_avec_contenu : fallback json_raw pour sources radar
# ---------------------------------------------------------------------------
class TestRadarAvecContenu:
    """Le fallback radar s'applique seulement aux sources radar avec json_raw."""

    def test_github_orgs_avec_json_raw(self):
        assert _radar_avec_contenu({"source": "github_orgs", "a_json_raw": True})

    def test_dork_radar_avec_json_raw(self):
        assert _radar_avec_contenu({"source": "dork_radar", "a_json_raw": True})

    def test_sans_json_raw(self):
        assert not _radar_avec_contenu({"source": "github_orgs", "a_json_raw": False})
        assert not _radar_avec_contenu({"source": "dork_radar"})

    def test_source_non_radar_jamais(self):
        assert not _radar_avec_contenu({"source": "api_gouv", "a_json_raw": True})
        assert not _radar_avec_contenu({"source": "bonne_alternance", "a_json_raw": True})
        assert not _radar_avec_contenu({"source": None, "a_json_raw": True})


# ---------------------------------------------------------------------------
# _domaine_from_url : domaine utilise pour la requete de secours
# ---------------------------------------------------------------------------
class TestDomaineFromUrl:
    """Le domaine construit la requete Tavily '"@" site:<domaine>'."""

    def test_scheme_et_www_retires(self):
        assert _domaine_from_url("https://www.exemple.fr/contact") == "exemple.fr"

    def test_port_retire(self):
        assert _domaine_from_url("https://exemple.fr:8443") == "exemple.fr"

    def test_sans_scheme(self):
        assert _domaine_from_url("exemple.fr") == "exemple.fr"

    def test_vide_et_none(self):
        assert _domaine_from_url("") == ""
        assert _domaine_from_url(None) == ""

    def test_url_sans_host(self):
        assert _domaine_from_url("https://") == ""


# ---------------------------------------------------------------------------
# Fallback Tavily : harnais de test (fetch pages + API simules, base temporaire)
# ---------------------------------------------------------------------------
# Cle strictement factice : elle sert a verifier qu'elle n'est ecrite ni dans
# une note, ni dans un log, ni dans la table crawls. Aucun secret reel.
CLE_TAVILY_FACTION = "tvly-cle-factive-0123456789"

PAGES_CIBLES_CRAWL: list[str] = ["/", "/contact", "/mentions-legales", "/recrutement"]

# Pannes simulees de l'API Tavily : aucune ne doit remonter ni changer le statut.
PANNES_TAVILY: tuple[str, ...] = (
    "http_500",
    "http_401",
    "json_invalide",
    "results_non_liste",
    "contenu_non_str",
    "reseau",
    "aucun_resultat",
)

# Pannes produisant effectivement un log de diagnostic.
PANNES_TAVILY_LOGGEES: tuple[str, ...] = ("http_500", "http_401", "json_invalide", "reseau")

# Homepage sans e-mail mais avec beaucoup de liens de recrutement (plafond 4 pages).
_HOME_SANS_EMAIL_LIENS = (
    "<html><body>"
    '<a href="/jobs">Jobs</a><a href="/carriere">Carriere</a>'
    '<a href="/stage">Stage</a><a href="/nous-rejoindre">Nous rejoindre</a>'
    '<a href="/emploi">Emploi</a><a href="/offres">Offres</a>'
    "</body></html>"
)

_SIRET_SUIVANT = itertools.count(1)


class ReponseTavily:
    """Reponse HTTP factice pour l'API Tavily (statut + payload maitrises)."""

    def __init__(
        self,
        payload: dict | None = None,
        status_code: int = 200,
        json_valide: bool = True,
    ):
        self._payload: dict = {} if payload is None else payload
        self.status_code = status_code
        self._json_valide = json_valide

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        if not self._json_valide:
            raise ValueError("payload JSON invalide")
        return self._payload


class PostTavilyEspion:
    """Remplace ``requests.post`` : compte les appels, renvoie la reponse donnee."""

    def __init__(
        self,
        reponse: ReponseTavily | None = None,
        exception: Exception | None = None,
    ):
        self.appels: list[tuple[str, dict]] = []
        self._reponse = reponse
        self._exception = exception

    def __call__(self, url: str, **kwargs) -> ReponseTavily:
        self.appels.append((url, kwargs))
        if self._exception is not None:
            raise self._exception
        assert self._reponse is not None
        return self._reponse


class PagesCrawlFactices:
    """Remplace ``fetcher._crawler_page`` : HTML maitrise par chemin, appels comptes."""

    def __init__(
        self,
        html: str = "",
        statut: str = "OK",
        http_code: int = 200,
        erreur: str | None = None,
        html_par_chemin: dict[str, str] | None = None,
    ):
        self.appels: list[str] = []
        self._html = html
        self._statut = statut
        self._http_code = http_code
        self._erreur = erreur
        self._html_par_chemin = dict(html_par_chemin or {})

    def __call__(self, url: str, rp, user_agent: str, timeout: int) -> dict:
        self.appels.append(url)
        chemin = urlsplit(url).path or "/"
        return {
            "statut": self._statut,
            "http_code": self._http_code,
            "html": self._html_par_chemin.get(chemin, self._html),
            "final_url": url,
            "erreur": self._erreur,
            "methode": "factice",
        }


def _payload_tavily(*contenus: str) -> dict:
    """Payload Tavily minimal : un resultat par contenu fourni."""
    return {"results": [{"url": "https://exemple.fr/contact", "content": c} for c in contenus]}


def _reponse_pour_panne(panne: str) -> tuple[ReponseTavily | None, Exception | None]:
    """Construit ``(reponse, exception)`` simulant la panne Tavily demandee."""
    if panne == "http_500":
        return ReponseTavily({"detail": "erreur serveur"}, status_code=500), None
    if panne == "http_401":
        return ReponseTavily({"detail": "non autorise"}, status_code=401), None
    if panne == "json_invalide":
        return ReponseTavily(None, json_valide=False), None
    if panne == "results_non_liste":
        return ReponseTavily({"results": {"pas_une_liste": True}}), None
    if panne == "contenu_non_str":
        return ReponseTavily(
            {"results": [{"content": 12345}, {"content": None}, {"raw_content": ["liste"]}]}
        ), None
    if panne == "aucun_resultat":
        return ReponseTavily({"results": []}), None
    if panne == "reseau":
        return None, requests.exceptions.ConnectionError("connexion reinitialisee")
    raise AssertionError(f"panne Tavily inconnue : {panne}")


def _espion_post(monkeypatch, reponse: ReponseTavily | None = None) -> PostTavilyEspion:
    """Installe l'espion ``requests.post`` dans le module fetcher."""
    spy = PostTavilyEspion(reponse=reponse)
    monkeypatch.setattr(fetcher.requests, "post", spy)
    return spy


def _espion_panne(monkeypatch, panne: str) -> PostTavilyEspion:
    """Installe un ``requests.post`` simulant la panne Tavily demandee."""
    reponse, exception = _reponse_pour_panne(panne)
    spy = PostTavilyEspion(reponse=reponse, exception=exception)
    monkeypatch.setattr(fetcher.requests, "post", spy)
    return spy


def _pages_factice(monkeypatch, **kwargs) -> PagesCrawlFactices:
    """Installe le fetch de page factice et retourne l'enregistreur d'appels."""
    fake = PagesCrawlFactices(**kwargs)
    monkeypatch.setattr(fetcher, "_crawler_page", fake)
    return fake


def _compter_insertions_crawl(monkeypatch) -> dict[str, int]:
    """Compte les lignes inserees dans ``crawls`` (le secours ne doit rien inserer)."""
    compteur = {"n": 0}
    originale = fetcher._inserer_crawl

    def _espion(conn, *args, **kwargs):
        compteur["n"] += 1
        return originale(conn, *args, **kwargs)

    monkeypatch.setattr(fetcher, "_inserer_crawl", _espion)
    return compteur


def _insere_prospect(
    db_conn,
    site_url: str | None = "https://exemple.fr",
    statut: str = "NOUVEAU",
    source: str = "api_gouv",
    json_raw: str | None = None,
) -> tuple[int, int]:
    """Insere entreprise + prospect, retourne ``(prospect_id, entreprise_id)``."""
    siret = str(10_000_000_000_000 + next(_SIRET_SUIVANT))
    cur = db_conn.execute(
        "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source, site_url, json_raw) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (siret, siret[:9], f"ENTREPRISE {siret}", "6201Z", "SARL", source, site_url, json_raw),
    )
    entreprise_id = int(cur.lastrowid)
    cur = db_conn.execute(
        "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
        (entreprise_id, statut),
    )
    prospect_id = int(cur.lastrowid)
    db_conn.commit()
    return prospect_id, entreprise_id


def _crawl(
    db_conn,
    tmp_path,
    prospect_id: int,
    entreprise_id: int,
    tavily_api_key: str | None = None,
    pages_cibles: list[str] | None = None,
) -> dict:
    """Lance ``crawler_prospect`` sans reseau (robots ignore, pause a zero).

    Les transitions de statut sont celles de ``crawler_prospect`` (qui passe
    obligatoirement par ``prospection.db.transition``).
    """
    ligne_p = db_conn.execute(
        "SELECT statut FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    ligne_e = db_conn.execute(
        "SELECT site_url, nom, ville, code_postal, source, "
        "(json_raw IS NOT NULL AND TRIM(json_raw) != '') AS a_json_raw "
        "FROM entreprises WHERE id = ?",
        (entreprise_id,),
    ).fetchone()
    return crawler_prospect(
        db_conn,
        {"id": prospect_id, "statut": ligne_p["statut"]},
        {
            "site_url": ligne_e["site_url"],
            "nom": ligne_e["nom"],
            "ville": ligne_e["ville"],
            "code_postal": ligne_e["code_postal"],
            "source": ligne_e["source"],
            "a_json_raw": bool(ligne_e["a_json_raw"]),
        },
        crawls_dir=tmp_path / "crawls",
        root=tmp_path,
        pages_cibles=list(pages_cibles or PAGES_CIBLES_CRAWL),
        user_agent="ProspectionTests/1.0",
        timeout_sec=5,
        respect_robots=False,
        max_tokens=200,
        sleep_entre_pages=0.0,
        tavily_api_key=tavily_api_key,
    )


def _prospect_en_base(db_conn, prospect_id: int) -> tuple[str, str | None, str | None]:
    """Retourne ``(statut, email_contact, note)`` du prospect en base."""
    row = db_conn.execute(
        "SELECT statut, email_contact, note FROM prospects WHERE id = ?",
        (prospect_id,),
    ).fetchone()
    return row["statut"], row["email_contact"], row["note"]


def _crawls_en_base(db_conn, prospect_id: int) -> list[dict]:
    """Retourne les lignes ``crawls`` du prospect (ordre d'insertion)."""
    rows = db_conn.execute(
        "SELECT page_path, url, statut, http_code, contenu_hash, markdown_path, erreur "
        "FROM crawls WHERE prospect_id = ? ORDER BY id",
        (prospect_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Fallback Tavily : cle absente -> aucun appel, REFUSE
# ---------------------------------------------------------------------------
class TestSecoursTavilySansCle:
    """Sans cle API, le secours n'est pas appele : le prospect reste REFUSE."""

    def test_cle_none_aucun_appel_post(self, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        assert _emails_via_secours("https://exemple.fr", None) == []
        assert spy.appels == []

    def test_cle_vide_aucun_appel_post(self, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        assert _emails_via_secours("https://exemple.fr", "") == []
        assert spy.appels == []

    def test_domaine_vide_aucun_appel_post(self, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        assert _emails_via_secours("", CLE_TAVILY_FACTION) == []
        assert _emails_via_secours(None, CLE_TAVILY_FACTION) == []
        assert spy.appels == []

    def test_prospect_sans_cle_statut_refuse(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=None)
        assert result["statut_final"] == STATUT_REFUSE
        assert result["email_contact"] is None
        assert result["pages_ok"] > 0
        assert spy.appels == []
        statut, email, _ = _prospect_en_base(db_conn, pid)
        assert statut == STATUT_REFUSE
        assert email is None

    def test_prospect_cle_vide_statut_refuse(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key="")
        assert result["statut_final"] == STATUT_REFUSE
        assert spy.appels == []

    def test_prospect_sans_argument_cle_refuse(self, db_conn, tmp_path, monkeypatch):
        """Le parametre ``tavily_api_key`` a son defaut (None) ne declenche rien."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid)
        assert result["statut_final"] == STATUT_REFUSE
        assert spy.appels == []


# ---------------------------------------------------------------------------
# Fallback Tavily : secours concluant -> CRAWLE avec mention du secours
# ---------------------------------------------------------------------------
class TestSecoursTavilyConcluant:
    """Un e-mail obtenu par recherche de secours fait passer en CRAWLE."""

    def test_email_secours_passe_en_crawle(self, db_conn, tmp_path, monkeypatch):
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("Pour postuler : contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "contact@exemple.fr"
        assert result["emails"] == ["contact@exemple.fr"]
        assert result["pages_ok"] > 0
        assert "secours" in result["note"]
        assert "tavily" in result["note"].lower()

        statut, email, note = _prospect_en_base(db_conn, pid)
        assert statut == STATUT_CRAWLE
        assert email == "contact@exemple.fr"
        assert note is not None and "secours" in note

    def test_prospect_en_reprise_a_crawler(self, db_conn, tmp_path, monkeypatch):
        """Un prospect A_CRAWLER (reprise) beneficie du meme secours."""
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("rh@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn, statut="A_CRAWLER")
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "rh@exemple.fr"

    def test_un_seul_appel_par_prospect(self, db_conn, tmp_path, monkeypatch):
        """Malgre 4 pages sans e-mail, le secours est appele au plus une fois."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        pages = _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert len(pages.appels) == len(PAGES_CIBLES_CRAWL)
        assert len(spy.appels) == 1

    def test_requete_et_payload_tavily(self, monkeypatch):
        """La requete cible le domaine, la cle est dans le corps JSON uniquement."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        texte = _chercher_email_secours("exemple.fr", CLE_TAVILY_FACTION)
        assert "contact@exemple.fr" in texte

        url, kwargs = spy.appels[0]
        assert url == "https://api.tavily.com/search"
        assert kwargs["json"]["query"] == '"@" site:exemple.fr'
        assert kwargs["json"]["api_key"] == CLE_TAVILY_FACTION
        assert kwargs["json"]["max_results"] <= 5
        assert 0 < kwargs["timeout"] <= 30
        assert CLE_TAVILY_FACTION not in str(kwargs.get("headers", {}))

    def test_domaine_normalise_avec_www(self, db_conn, tmp_path, monkeypatch):
        """``www.`` et le scheme sont retires de la requete de secours."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("info@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn, site_url="https://www.exemple.fr")
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert spy.appels[0][1]["json"]["query"] == '"@" site:exemple.fr'

    def test_email_obfusque_detecte(self, db_conn, tmp_path, monkeypatch):
        """Le texte de secours passe par l'extraction complete (obfuscation incluse)."""
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact [at] exemple [dot] fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "contact@exemple.fr"

    def test_agregation_plafonnee(self, monkeypatch):
        """Le texte agrege reste plafonne, meme avec des resultats volumineux."""
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily(*(["x" * 8000] * 5))))
        texte = _chercher_email_secours("exemple.fr", CLE_TAVILY_FACTION)
        assert len(texte) <= fetcher._MAX_CARACTERES_SECOURS + 10


# ---------------------------------------------------------------------------
# Fallback Tavily : pannes API -> REFUSE, jamais ERREUR_CRAWL
# ---------------------------------------------------------------------------
class TestSecoursTavilyEnPanne:
    """Aucune panne Tavily ne remonte et ne modifie la decision REFUSE."""

    @pytest.mark.parametrize("panne", PANNES_TAVILY)
    def test_chercher_email_secours_renvoie_vide(self, monkeypatch, panne):
        _espion_panne(monkeypatch, panne)
        assert _chercher_email_secours("exemple.fr", CLE_TAVILY_FACTION) == ""

    @pytest.mark.parametrize("panne", PANNES_TAVILY)
    def test_emails_via_secours_ne_leve_rien(self, monkeypatch, panne):
        _espion_panne(monkeypatch, panne)
        assert _emails_via_secours("https://exemple.fr", CLE_TAVILY_FACTION) == []

    @pytest.mark.parametrize("panne", PANNES_TAVILY)
    def test_prospect_refuse_et_jamais_erreur_crawl(self, db_conn, tmp_path, monkeypatch, panne):
        spy = _espion_panne(monkeypatch, panne)
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(db_conn)
        # Aucun appel ne doit lever d'exception : l'appel reussit ou le test echoue.
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_REFUSE
        assert result["statut_final"] != STATUT_ERREUR_CRAWL
        assert result["email_contact"] is None
        assert result["pages_ok"] > 0
        assert len(spy.appels) == 1

        statut, email, note = _prospect_en_base(db_conn, pid)
        assert statut == STATUT_REFUSE
        assert email is None
        assert note is not None and "aucun email" in note.lower()


# ---------------------------------------------------------------------------
# Fallback Tavily : panne d'extraction injectee -> REFUSE
# ---------------------------------------------------------------------------
class TestSecoursExtractionEnPanne:
    """Une panne d'extraction du texte de secours est avalee (REFUSE)."""

    @staticmethod
    def _explose(*args, **kwargs):
        raise RuntimeError("extraction en panne")

    def test_extraire_emails_en_panne_retour_vide(self, monkeypatch):
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        monkeypatch.setattr(fetcher, "extraire_emails", self._explose)
        assert _emails_via_secours("https://exemple.fr", CLE_TAVILY_FACTION) == []

    def test_classer_emails_en_panne_retour_vide(self, monkeypatch):
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        monkeypatch.setattr(fetcher, "classer_emails", self._explose)
        assert _emails_via_secours("https://exemple.fr", CLE_TAVILY_FACTION) == []

    def test_prospect_refuse_quand_extraction_explose(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        # Pages OK mais vides : l'extraction n'est invoquee que dans le secours.
        _pages_factice(monkeypatch, html="", statut="OK")
        monkeypatch.setattr(fetcher, "extraire_emails", self._explose)
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_REFUSE
        assert result["statut_final"] != STATUT_ERREUR_CRAWL
        assert len(spy.appels) == 1
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_REFUSE

    def test_prospect_refuse_quand_secours_retourne_des_non_emails(self, db_conn, tmp_path, monkeypatch):
        """Un texte de secours sans e-mail exploitable laisse le prospect REFUSE."""
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("aucune adresse ici")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_REFUSE
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_REFUSE


# ---------------------------------------------------------------------------
# Fallback Tavily : non-declenchement (0 page OK, radar, e-mail deja trouve)
# ---------------------------------------------------------------------------
class TestSecoursNonDeclenche:
    """Le secours n'intervient que sans e-mail et avec au moins une page OK."""

    def test_aucune_page_ok_erreur_crawl_sans_appel(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="", statut="ERREUR", http_code=None, erreur="timeout")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_ERREUR_CRAWL
        assert result["pages_ok"] == 0
        assert spy.appels == []
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_ERREUR_CRAWL

    def test_pages_bloquees_robots_sans_appel(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(
            monkeypatch, html="", statut="ROBOTS_BLOQUE", http_code=None, erreur="robots.txt disallow"
        )
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_ERREUR_CRAWL
        assert result["pages_bloquees"] > 0
        assert spy.appels == []

    def test_email_trouve_par_le_crawl_aucun_appel(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("autre@exemple.fr")))
        _pages_factice(
            monkeypatch,
            html='<html><body><a href="mailto:contact@exemple.fr">contact</a></body></html>',
        )
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "contact@exemple.fr"
        assert spy.appels == []

    def test_fiche_radar_prioritaire_aucun_appel(self, db_conn, tmp_path, monkeypatch):
        """0 page OK + fiche radar : repli json_raw immediat, aucun appel Tavily.

        CORRECTIF 2026-12 : des qu'au moins une page est OK, le secours Tavily
        est tente AVANT le repli radar (voir TestSecoursTavilySurProspectRadar).
        Ce test garde donc le cas ou le secours n'est pas declenchable : ici
        aucune page n'est OK, le repli radar s'applique sans appel API.
        """
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="", statut="ERREUR", http_code=None, erreur="timeout")
        pid, eid = _insere_prospect(
            db_conn, source="github_orgs", json_raw='{"org": "acme", "langages": ["Python"]}'
        )
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["pages_ok"] == 0
        assert result["email_contact"] is None
        assert "radar" in result["note"]
        assert spy.appels == []

    def test_fiche_radar_malgre_crawl_en_echec_aucun_appel(self, db_conn, tmp_path, monkeypatch):
        """0 page OK + fiche radar : CRAWLE sur la fiche, aucun appel Tavily."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="", statut="ERREUR", http_code=None, erreur="SSL")
        pid, eid = _insere_prospect(
            db_conn, source="dork_radar", json_raw='{"ats": "recruitee", "q": "stage"}'
        )
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["pages_ok"] == 0
        assert spy.appels == []

    def test_source_non_radar_ne_beneficie_pas_du_fallback(self, db_conn, tmp_path, monkeypatch):
        """Sans fiche radar exploitable, le secours Tavily est bien tente."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn, source="api_gouv", json_raw='{"irrelevant": 1}')
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_CRAWLE
        assert len(spy.appels) == 1


# ---------------------------------------------------------------------------
# Fallback Tavily : prospect radar -> secours tente AVANT le repli json_raw
# ---------------------------------------------------------------------------
class TestSecoursTavilySurProspectRadar:
    """Sans e-mail sur ses pages, un prospect radar est d'abord cherche via Tavily."""

    def test_secours_concluant_renseigne_le_prospect_radar(self, db_conn, tmp_path, monkeypatch):
        """Fiche radar + secours concluant : CRAWLE avec email_contact renseigne."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(
            db_conn, source="dork_radar", json_raw='{"ats": "recruitee", "q": "stage dev"}'
        )
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "contact@exemple.fr"
        assert result["emails"] == ["contact@exemple.fr"]
        assert result["pages_ok"] > 0
        assert "secours" in result["note"] and "tavily" in result["note"].lower()
        assert "radar" in result["note"]
        assert len(spy.appels) == 1

        statut, email, note = _prospect_en_base(db_conn, pid)
        assert statut == STATUT_CRAWLE
        assert email == "contact@exemple.fr"
        assert note is not None and "secours" in note and "radar" in note
        assert CLE_TAVILY_FACTION not in (note or "")

    def test_secours_sans_resultat_repli_radar_inchange(self, db_conn, tmp_path, monkeypatch):
        """Secours qui ne renvoie rien : comportement radar strictement identique."""
        spy = _espion_post(monkeypatch, ReponseTavily({"results": []}))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(
            db_conn, source="github_orgs", json_raw='{"org": "acme", "langages": ["Python"]}'
        )
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] is None
        assert result["emails"] == []
        assert result["note"].startswith("aucun email")
        assert "fallback radar json_raw" in result["note"]
        assert len(spy.appels) == 1

        statut, email, note = _prospect_en_base(db_conn, pid)
        assert statut == STATUT_CRAWLE
        assert email is None
        assert note is not None and "contenu radar github_orgs disponible" in note

    def test_sans_cle_aucun_appel_repli_radar(self, db_conn, tmp_path, monkeypatch):
        """Cle API absente : zero appel ``requests.post``, repli radar inchange."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil sans adresse</body></html>")
        pid, eid = _insere_prospect(
            db_conn, source="dork_radar", json_raw='{"ats": "recruitee", "q": "stage dev"}'
        )
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=None)

        assert spy.appels == []
        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] is None
        assert result["note"].startswith("aucun email")
        assert "fallback radar json_raw" in result["note"]
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_CRAWLE


# ---------------------------------------------------------------------------
# Fallback Tavily : couts maitrises (aucune ligne crawls, plafond 4 pages)
# ---------------------------------------------------------------------------
class TestSecoursCoutsControles:
    """Le secours n'insere aucune ligne ``crawls`` et ne depasse pas 4 pages."""

    def test_aucune_ligne_crawls_issue_du_secours(self, db_conn, tmp_path, monkeypatch):
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        pages = _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        compteur = _compter_insertions_crawl(monkeypatch)
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_CRAWLE
        lignes = _crawls_en_base(db_conn, pid)
        # Une ligne par page crawlee, jamais de ligne pour l'appel de secours.
        assert compteur["n"] == len(lignes) == len(pages.appels) <= 4
        for ligne in lignes:
            assert ligne["url"].startswith("https://exemple.fr")
            assert "tavily" not in str(ligne).lower()
        assert spy.appels[0][0] == "https://api.tavily.com/search"

    def test_plafond_quatre_pages_malgre_liens_decouverts(self, db_conn, tmp_path, monkeypatch):
        """Six liens de recrutement decouverts ne depassent pas les 4 pages cibles."""
        spy = _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        pages = _pages_factice(
            monkeypatch, html="", statut="OK", html_par_chemin={"/": _HOME_SANS_EMAIL_LIENS}
        )
        compteur = _compter_insertions_crawl(monkeypatch)
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert len(pages.appels) <= 4
        assert len(set(pages.appels)) == len(pages.appels)  # homepage fetchee une fois
        assert compteur["n"] == len(pages.appels)
        assert result["pages_ok"] <= 4
        assert len(spy.appels) == 1

    def test_secours_ne_charge_aucune_page_du_site_cible(self, db_conn, tmp_path, monkeypatch):
        """Le secours passe par l'API uniquement : aucune URL tierce crawlée."""
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        pages = _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert all("tavily" not in url.lower() for url in pages.appels)
        assert all(url.startswith("https://exemple.fr") for url in pages.appels)


# ---------------------------------------------------------------------------
# Fallback Tavily : la cle API ne fuit jamais (notes, logs, table crawls)
# ---------------------------------------------------------------------------
class TestCleApiJamaisExposee:
    """La cle API ne doit apparaitre dans aucune note, log ni ligne ``crawls``."""

    @pytest.mark.parametrize("panne", PANNES_TAVILY_LOGGEES)
    def test_cle_absente_des_logs(self, db_conn, tmp_path, monkeypatch, caplog, panne):
        _espion_panne(monkeypatch, panne)
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        with caplog.at_level(logging.DEBUG, logger="prospection.crawl.fetcher"):
            result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)
        assert result["statut_final"] == STATUT_REFUSE
        assert CLE_TAVILY_FACTION not in caplog.text

    def test_cle_absente_des_notes_et_crawls_en_panne(self, db_conn, tmp_path, monkeypatch):
        _espion_panne(monkeypatch, "http_500")
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert CLE_TAVILY_FACTION not in str(result)
        _, _, note = _prospect_en_base(db_conn, pid)
        assert CLE_TAVILY_FACTION not in (note or "")
        for ligne in _crawls_en_base(db_conn, pid):
            assert CLE_TAVILY_FACTION not in str(ligne)

    def test_cle_absente_des_notes_en_succes(self, db_conn, tmp_path, monkeypatch):
        _espion_post(monkeypatch, ReponseTavily(_payload_tavily("contact@exemple.fr")))
        _pages_factice(monkeypatch, html="<html><body>Accueil</body></html>")
        pid, eid = _insere_prospect(db_conn)
        result = _crawl(db_conn, tmp_path, pid, eid, tavily_api_key=CLE_TAVILY_FACTION)

        assert result["statut_final"] == STATUT_CRAWLE
        assert CLE_TAVILY_FACTION not in str(result)
        _, _, note = _prospect_en_base(db_conn, pid)
        assert CLE_TAVILY_FACTION not in (note or "")
        for ligne in _crawls_en_base(db_conn, pid):
            assert CLE_TAVILY_FACTION not in str(ligne)


# ---------------------------------------------------------------------------
# Hotfix 3 bis : pre-marquage A_CRAWLER idempotent (reprise du meme prospect)
# ---------------------------------------------------------------------------
class TestPreMarquageIdempotent:
    """Le marquage relit le statut en base et ne transite jamais deux fois.

    Rejoue les deux traceback vus en production : « Transition interdite :
    A_CRAWLER -> A_CRAWLER » au pre-marquage, puis « Transition interdite :
    ERREUR_CRAWL -> CRAWLE » a la finalisation du meme prospect.
    """

    @staticmethod
    def _espion_transition(monkeypatch) -> list[str]:
        """Enregistre les statuts cibles passes a ``prospection.db.transition``."""
        appelees: list[str] = []
        vraie = fetcher.transition

        def _espion(conn, prospect_id, nouveau_statut, **kwargs):
            appelees.append(nouveau_statut)
            return vraie(conn, prospect_id, nouveau_statut, **kwargs)

        monkeypatch.setattr(fetcher, "transition", _espion)
        return appelees

    def test_deja_a_crawler_crawl_normal_sans_valueerror(
        self, db_conn, tmp_path, monkeypatch
    ):
        """Prospect déjà A_CRAWLER : crawl mene a son terme, aucune re-transition."""
        appelees = self._espion_transition(monkeypatch)
        _pages_factice(monkeypatch, html="<html><body>contact@exemple.fr</body></html>")
        pid, eid = _insere_prospect(db_conn, statut="A_CRAWLER")

        result = _crawl(db_conn, tmp_path, pid, eid)  # ne doit pas lever de ValueError

        assert result["statut_final"] == STATUT_CRAWLE
        assert result["email_contact"] == "contact@exemple.fr"
        assert appelees == [STATUT_CRAWLE]  # jamais A_CRAWLER -> A_CRAWLER
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_CRAWLE

    def test_nouveau_transition_a_crawler_puis_crawle(
        self, db_conn, tmp_path, monkeypatch
    ):
        """Prospect NOUVEAU : NOUVEAU -> A_CRAWLER (marquage) puis -> CRAWLE."""
        appelees = self._espion_transition(monkeypatch)
        _pages_factice(monkeypatch, html="<html><body>contact@exemple.fr</body></html>")
        pid, eid = _insere_prospect(db_conn, statut="NOUVEAU")

        result = _crawl(db_conn, tmp_path, pid, eid)

        assert appelees == [fetcher.STATUT_A_CRAWLER, STATUT_CRAWLE]
        assert result["statut_final"] == STATUT_CRAWLE
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_CRAWLE

    def test_erreur_crawl_non_traite_sans_tenter_crawle(
        self, db_conn, tmp_path, monkeypatch
    ):
        """Prospect ERREUR_CRAWL : ignore, aucune tentative ERREUR_CRAWL -> CRAWLE."""
        appelees = self._espion_transition(monkeypatch)
        pages = _pages_factice(
            monkeypatch, html="<html><body>contact@exemple.fr</body></html>"
        )
        pid, eid = _insere_prospect(db_conn, statut="ERREUR_CRAWL")

        result = _crawl(db_conn, tmp_path, pid, eid)

        assert result["statut_final"] == fetcher._PRE_MARQUAGE_ECHEC
        assert "ERREUR_CRAWL" in result["note"]
        assert appelees == []  # aucune transition, donc aucune finalisation CRAWLE
        assert pages.appels == []  # aucune page chargee
        assert _crawls_en_base(db_conn, pid) == []
        assert _prospect_en_base(db_conn, pid)[0] == STATUT_ERREUR_CRAWL
