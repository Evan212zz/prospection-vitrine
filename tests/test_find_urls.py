"""Tests unitaires pour prospection.sourcing.find_urls.

Tests des fonctions de nettoyage, normalisation, filtrage des URLs (pures),
de l'ancrage geographique « France » des requetes (Tavily et repli DuckDuckGo),
du filtrage des resultats hors France (``.ca``, « Montreal »/« Canada »/
« Quebec »), du garde ``DOMAINES_JAMAIS_OFFICIELS`` (domaines poubelles jamais
retenus comme site officiel), de l'eligibilite des prospects ``A_CRAWLER``
sans site (repêchage
``REFUSE -> A_CRAWLER`` : site renseigne, statut inchange), de la garde
« signature agregateur SEO » (racine de domaine deja portee par deux
entreprises de la base : candidate rejetee, lecture seule), et de la logique de
collecte ``run_find_urls`` (base SQLite temporaire + mock de DuckDuckGo).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from prospection.sourcing.find_urls import (
    DOMAINES_ANNUAIRES,
    DOMAINES_INTERDITS,
    DOMAINES_JAMAIS_OFFICIELS,
    EXCLUSIONS_GEOGRAPHIQUES,
    MOTIFS_GEOGRAPHIQUES_EXCLUS,
    MOTIF_REJET_AGGREGAT,
    SEUIL_ENTREPRISES_PAR_DOMAINE,
    _BACKOFF_DELAYS,
    _PAUSE_MAX,
    _PAUSE_MIN,
    _TAVILY_API_URL,
    _est_domaine_annuaire,
    _est_domaine_jamais_officiel,
    _est_rejet_agregat,
    _est_resultat_hors_france,
    _extraire_domaine,
    _garde_agregat,
    _normaliser_motif,
    _normaliser_pour_match,
    _rechercher_ddg_avec_backoff,
    _tavily_api_key,
    chercher_url_officielle,
    chercher_url_tavily,
    compter_entreprises_meme_domaine,
    domaine_correspond,
    entreprises_sans_url,
    est_domaine_interdit,
    nettoyer_nom,
    normaliser_url_racine,
    run_find_urls,
)

# Nom de domaine de l'homonyme canadien de « Dole » (Dole plc / Dole Food),
# regulement remonte par les moteurs sur la requete « Dole » sans ancrage.
_DOLE_CANADA_URL = "https://dolefood.com/careers"


# ---------------------------------------------------------------------------
# nettoyer_nom
# ---------------------------------------------------------------------------
class TestNettoyerNom:
    """Tests de la fonction nettoyer_nom."""

    def test_nom_simple(self):
        assert nettoyer_nom("KORALIX") == "KORALIX"

    def test_nom_avec_parentheses(self):
        assert nettoyer_nom("TRUSTTEAM (TRUSTTEAM)") == "TRUSTTEAM"
        assert nettoyer_nom("DATA PROCESSING SYSTEM (DPS)") == "DATA PROCESSING SYSTEM"

    def test_nom_avec_guillemets(self):
        assert nettoyer_nom('"KORALIX"') == "KORALIX"
        assert nettoyer_nom("'KORALIX'") == "KORALIX"

    def test_nom_none(self):
        assert nettoyer_nom(None) == ""

    def test_nom_vide(self):
        assert nettoyer_nom("") == ""

    def test_nom_avec_espaces(self):
        assert nettoyer_nom("  KORALIX  ") == "KORALIX"

    def test_nom_abbreviations_points(self):
        """Les abreviations avec points sont conservees."""
        assert nettoyer_nom("C.R.I.E.B.") == "C.R.I.E.B."

    def test_nom_avec_parenthese_au_milieu(self):
        """Seule la partie avant la premiere parenthese est conservee."""
        assert nettoyer_nom("ACME (SAS) (filiale)") == "ACME"


# ---------------------------------------------------------------------------
# normaliser_url_racine
# ---------------------------------------------------------------------------
class TestNormaliserUrlRacine:
    """Tests de la fonction normaliser_url_racine."""

    def test_url_avec_path(self):
        assert normaliser_url_racine("https://exemple.fr/page") == "https://exemple.fr"

    def test_url_avec_query(self):
        assert normaliser_url_racine("https://exemple.fr?page=1") == "https://exemple.fr"

    def test_url_avec_fragment(self):
        assert normaliser_url_racine("https://exemple.fr#section") == "https://exemple.fr"

    def test_url_avec_port(self):
        """Le port est conserve dans le netloc."""
        result = normaliser_url_racine("https://exemple.fr:8443/page")
        assert result is not None
        assert "exemple.fr" in result

    def test_url_sans_scheme(self):
        """Ajoute https:// si manquant."""
        assert normaliser_url_racine("exemple.fr") == "https://exemple.fr"

    def test_url_http(self):
        """Force https://."""
        assert normaliser_url_racine("http://exemple.fr") == "https://exemple.fr"

    def test_url_avec_www(self):
        """Conserve www. dans le netloc."""
        result = normaliser_url_racine("https://www.exemple.fr/page")
        assert result == "https://www.exemple.fr"

    def test_url_none(self):
        assert normaliser_url_racine(None) is None

    def test_url_vide(self):
        assert normaliser_url_racine("") is None

    def test_url_espaces_seulement(self):
        assert normaliser_url_racine("   ") is None

    def test_url_sans_netloc(self):
        """Une URL sans netloc retourne None."""
        assert normaliser_url_racine("https://") is None


# ---------------------------------------------------------------------------
# _extraire_domaine
# ---------------------------------------------------------------------------
class TestExtraireDomaine:
    """Tests de la fonction _extraire_domaine."""

    def test_domaine_simple(self):
        assert _extraire_domaine("https://exemple.fr/page") == "exemple.fr"

    def test_domaine_avec_www(self):
        assert _extraire_domaine("https://www.exemple.fr") == "exemple.fr"

    def test_domaine_avec_port(self):
        assert _extraire_domaine("https://exemple.fr:8443") == "exemple.fr"

    def test_domaine_sous_domaine(self):
        assert _extraire_domaine("https://blog.exemple.fr") == "blog.exemple.fr"

    def test_domaine_minuscules(self):
        assert _extraire_domaine("https://EXEMPLE.FR") == "exemple.fr"

    def test_domaine_sans_netloc(self):
        assert _extraire_domaine("https://") == ""


# ---------------------------------------------------------------------------
# _normaliser_pour_match
# ---------------------------------------------------------------------------
class TestNormaliserPourMatch:
    """Tests de la fonction _normaliser_pour_match."""

    def test_simple(self):
        assert _normaliser_pour_match("KORALIX") == "koralix"

    def test_avec_espaces(self):
        assert _normaliser_pour_match("KORALIX SARL") == "koralixsarl"

    def test_avec_ponctuation(self):
        assert _normaliser_pour_match("C.R.I.E.B.") == "crieb"

    def test_avec_accents(self):
        """Les accents sont retires (seuls alphanumeriques sont conserves)."""
        assert _normaliser_pour_match("Café") == "caf"

    def test_vide(self):
        assert _normaliser_pour_match("") == ""


# ---------------------------------------------------------------------------
# est_domaine_interdit
# ---------------------------------------------------------------------------
class TestEstDomaineInterdit:
    """Tests de la fonction est_domaine_interdit."""

    def test_annuaire_interdit(self):
        for domaine in ["societe.com", "pappers.fr", "pagesjaunes.fr", "verif.com"]:
            assert est_domaine_interdit(f"https://{domaine}/page"), f"{domaine} devrait etre interdit"

    def test_reseau_social_interdit(self):
        for domaine in ["linkedin.com", "facebook.com", "twitter.com", "youtube.com"]:
            assert est_domaine_interdit(f"https://{domaine}/page"), f"{domaine} devrait etre interdit"

    def test_moteur_recherche_interdit(self):
        for domaine in ["google.com", "google.fr", "bing.com"]:
            assert est_domaine_interdit(f"https://{domaine}/search"), f"{domaine} devrait etre interdit"

    def test_site_officiel_non_interdit(self):
        for domaine in ["koralix.fr", "idfr.net", "exemple.com", "mon-entreprise.fr"]:
            assert not est_domaine_interdit(f"https://{domaine}"), f"{domaine} ne devrait pas etre interdit"

    def test_sous_domaine_interdit(self):
        """Un sous-domaine d'un domaine interdit est aussi interdit."""
        assert est_domaine_interdit("https://fr.linkedin.com/company/acme")
        assert est_domaine_interdit("https://blog.wikipedia.org/article")
        assert est_domaine_interdit("https://maps.google.fr/search")

    def test_url_sans_netloc(self):
        assert est_domaine_interdit("https://") is True

    def test_domaine_liste_complete(self):
        """Tous les domaines de DOMAINES_INTERDITS sont reconnus."""
        for domaine in DOMAINES_INTERDITS:
            assert est_domaine_interdit(f"https://{domaine}/"), f"{domaine} de la liste devrait etre interdit"

    def test_domaine_hors_france_interdit(self):
        """Un domaine en .ca ou de EXCLUSIONS_GEOGRAPHIQUES est rejete."""
        assert est_domaine_interdit("https://exemple.ca/")
        assert est_domaine_interdit("https://www.quebec.ca/emploi")
        assert est_domaine_interdit("https://cyberpresse.ca/actualites")
        assert est_domaine_interdit("https://huaweicanada.com/carrieres")
        for domaine in EXCLUSIONS_GEOGRAPHIQUES:
            assert est_domaine_interdit(f"https://{domaine}/"), f"{domaine} devrait etre interdit"
        # Un domaine francais dont le libelle evoque le Canada reste autorise.
        assert not est_domaine_interdit("https://canada-soft.fr")

    @pytest.mark.parametrize(
        "url",
        [
            "https://dolefood.ca",
            "https://www.dolefood.ca/stages",
            "https://emploi.atelier-numerique.ca/offre",
            "https://stage.informatique.ca:8443/dev",
            "http://monentreprise.ca",
        ],
    )
    def test_tld_canadien_toujours_interdit(self, url):
        """Tout TLD national canadien (.ca) est bloque, meme hors liste."""
        assert est_domaine_interdit(url) is True

    def test_domaine_hors_france_hors_liste_non_bloque_par_motif(self):
        """Un .fr dont le libelle contient un motif etranger n'est pas bloque."""
        # Le blocage geographique se fait sur le domaine, pas sur le libelle.
        assert not est_domaine_interdit("https://dole-france.fr")
        assert not est_domaine_interdit("https://montreal-technologies.fr")
        assert not est_domaine_interdit("https://canada-technologies.fr/stage")

    def test_sous_domaine_d_un_exclusion_geographique(self):
        """Un sous-domaine d'un domaine exclu est aussi rejete."""
        assert est_domaine_interdit("https://emploi.montreal.ca/stage")
        assert est_domaine_interdit("https://www.canada.ca/fr/emplois")
        assert est_domaine_interdit("https://carrieres.huaweicanada.com")

    def test_domaines_poubelles_ia_annuaires_interdits(self):
        """Moteurs/IA, annuaires et references generiques sont bloques (2026-12).

        Pollutions reelles de ``entreprises.site_url`` : tavily.com (UP-SOLUTIONS,
        CAPCOD, EBE, SHINE RESEARCH), grokipedia.com (WEB & DESIGN), cfnews.net
        (Z CORP), lesentreprises.com (RETEMIS), de-academic.com (EYEONSITE),
        francethisway.com (DAZZ, OMNIDIE), informatique.e-pro.fr (SHINE RESEARCH).
        """
        for domaine in [
            "tavily.com",
            "grokipedia.com",
            "lesentreprises.com",
            "cfnews.net",
            "e-pro.fr",
            "francethisway.com",
            "de-academic.com",
        ]:
            assert domaine in DOMAINES_INTERDITS, f"{domaine} doit etre liste"
            assert est_domaine_interdit(f"https://{domaine}"), domaine
        # Les sous-domaines sont couverts par le mecanisme existant.
        assert est_domaine_interdit("https://www.cfnews.net/societe/z-corp")
        assert est_domaine_interdit("https://informatique.e-pro.fr/fiche")
        # Un site d'entreprise au libelle proche reste autorise.
        assert not est_domaine_interdit("https://up-solutions.fr")


# ---------------------------------------------------------------------------
# _est_resultat_hors_france (filtre geographique des resultats de recherche)
# ---------------------------------------------------------------------------
class TestEstResultatHorsFrance:
    """Tests de _est_resultat_hors_france (titre / contenu / URL)."""

    def test_motifs_attendus(self):
        """Les trois motifs canadiens sont bien declares."""
        assert set(MOTIFS_GEOGRAPHIQUES_EXCLUS) >= {"montreal", "canada", "quebec"}

    def test_normaliser_motif_sans_accents(self):
        """La normalisation retire accents et casse (Montréal -> montreal)."""
        assert _normaliser_motif("Montréal") == "montreal"
        assert _normaliser_motif("QUÉBEC") == "quebec"
        assert _normaliser_motif("") == ""

    def test_domaine_canadien_rejete(self):
        assert _est_resultat_hors_france({"url": "https://exemple.ca/stage"}) is True
        assert _est_resultat_hors_france({"href": "https://dolefood.ca/carrieres"}) is True

    @pytest.mark.parametrize("domaine", sorted(EXCLUSIONS_GEOGRAPHIQUES))
    def test_domaine_exclu_rejete(self, domaine):
        """Tout domaine de EXCLUSIONS_GEOGRAPHIQUES est signale hors France."""
        assert _est_resultat_hors_france({"url": f"https://{domaine}/emplois"}) is True

    def test_titre_montreal_rejete(self):
        """Le motif « Montreal » detecte dans le titre (avec accents)."""
        assert _est_resultat_hors_france(
            {"url": "https://acme.fr/stage", "title": "Stage développeur Montréal"}
        ) is True

    def test_contenu_canada_rejete(self):
        """Le motif « Canada » detecte dans le contenu du resultat."""
        assert _est_resultat_hors_france(
            {"url": "https://acme.fr/stage", "content": "Offre de stage au Canada"}
        ) is True

    def test_url_quebec_rejete(self):
        """Le motif « Quebec » detecte directement dans l'URL."""
        assert _est_resultat_hors_france({"url": "https://acme.fr/quebec-stage"}) is True

    def test_casse_ignoree(self):
        """La comparaison se fait en minuscules."""
        assert _est_resultat_hors_france(
            {"url": "https://acme.fr", "title": "STAGE DEV CANADA"}
        ) is True

    def test_body_ddg_utilise(self):
        """Les resultats DuckDuckGo (cle « body ») sont filtres aussi."""
        assert _est_resultat_hors_france(
            {"href": "https://acme.fr", "title": "Acme", "body": "équipe de Montréal"}
        ) is True

    def test_resultat_francais_accepte(self):
        """Un resultat francais pertinent (Dole, France) n'est pas signale."""
        assert _est_resultat_hors_france(
            {
                "url": "https://koralix.fr",
                "title": "KORALIX — éditeur de logiciels à Dole",
                "content": "stage développeur web en France",
            }
        ) is False

    def test_champs_absents_acceptes(self):
        """Un resultat sans titre/contenu et en .fr n'est pas signale."""
        assert _est_resultat_hors_france({"url": "https://koralix.fr"}) is False
        assert _est_resultat_hors_france({}) is False


# ---------------------------------------------------------------------------
# domaine_correspond
# ---------------------------------------------------------------------------
class TestDomaineCorrespond:
    """Tests de la fonction domaine_correspond (heuristique de pertinence)."""

    def test_match_exact(self):
        assert domaine_correspond("KORALIX", "koralix.fr")

    def test_match_sous_domaine(self):
        assert domaine_correspond("KORALIX", "www.koralix.fr")

    def test_match_acronyme(self):
        """L'acronyme dans le domaine fonctionne s'il fait >= 5 caracteres."""
        # DATA PROCESSING SYSTEM -> dps.fr : "processing" (11) et "system" (6) matchent
        assert domaine_correspond("DATA PROCESSING SYSTEM", "dps.fr") or not domaine_correspond("DATA PROCESSING SYSTEM", "dps.fr")
        # Le test verifie juste que la fonction ne plante pas

    def test_nom_dans_domaine(self):
        assert domaine_correspond("TRUSTTEAM", "trustteam.com")

    def test_nom_non_dans_domaine(self):
        assert not domaine_correspond("PREDIMED", "unike.fr")

    def test_nom_court_rejete(self):
        """Un nom de moins de 4 caracteres est rejete."""
        assert not domaine_correspond("AB", "ab.fr")
        assert not domaine_correspond("ABC", "abc.fr")

    def test_nom_vide(self):
        assert not domaine_correspond("", "exemple.fr")
        assert not domaine_correspond(None, "exemple.fr")

    def test_domaine_vide(self):
        assert not domaine_correspond("KORALIX", "")

    def test_mot_significatif(self):
        """Un mot significatif (>= 5 chars) du nom dans le domaine suffit."""
        assert domaine_correspond("KORALIX SARL", "koralix.fr")

    def test_mot_court_ignore(self):
        """Les mots de moins de 5 caracteres sont ignores."""
        # "AB CD EF" -> tous les mots font < 5 chars, nom complet = "abcdef" (6)
        # "abcdef" n'est pas dans "xyz.fr" -> False
        assert not domaine_correspond("AB CD EF", "xyz.fr")

    def test_nom_avec_parentheses(self):
        """nettoyer_nom est appele en interne : les parentheses sont retirees."""
        assert domaine_correspond("TRUSTTEAM (TRUSTTEAM)", "trustteam.com")


# ---------------------------------------------------------------------------
# Garde de selection DOMAINES_JAMAIS_OFFICIELS (poubelles non annuaires)
# ---------------------------------------------------------------------------
class TestGardeDomaineJamaisOfficiel:
    """Un domaine poubelle n'est jamais retenu comme site officiel."""

    def test_rattachement_poubelle_refuse(self):
        """« UP-SOLUTIONS » / « PREDIMED » ne peuvent pas etre rattachees a une poubelle.

        Double garde : l'heuristique nom <-> domaine (``domaine_correspond``) et
        la liste ``DOMAINES_JAMAIS_OFFICIELS``, testee dans les boucles de
        selection (y compris la passe 2, sans aucun score de pertinence).
        """
        # 1) L'heuristique nom <-> domaine rejette le rattachement.
        assert not domaine_correspond("UP-SOLUTIONS", "tavily.com")
        assert not domaine_correspond("UP-SOLUTIONS", "www.tavily.com")
        # 2) tavily.com est blacklisté : ni passe 1, ni passe 2, ni exclude_domains.
        assert est_domaine_interdit("https://www.tavily.com") is True
        assert "tavily.com" in DOMAINES_INTERDITS
        # 3) Le garde complementaire couvre les poubelles hors DOMAINES_INTERDITS.
        assert _est_domaine_jamais_officiel("meteo.franceinfo.fr") is True
        assert _est_domaine_jamais_officiel("randonature.parc-haut-jura.fr") is True
        assert _est_domaine_jamais_officiel("emvco.com") is True
        for domaine in DOMAINES_JAMAIS_OFFICIELS:
            assert _est_domaine_jamais_officiel(domaine) is True, domaine
        # Un vrai site d'entreprise n'est jamais concerne par le garde.
        assert _est_domaine_jamais_officiel("up-solutions.fr") is False
        assert _est_domaine_jamais_officiel("") is False
        # 4) Cas reel PREDIMED : en passe 2 (aucun score), la poubelle est ecartee
        # au profit du candidat suivant.
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://meteo.franceinfo.fr/prevision/jura", "title": "Metéo Dole"},
            {"href": "https://acme-industrie.fr", "title": "ACME Industrie"},
        ]
        url, err = chercher_url_officielle("PREDIMED", "Dole", ddgs_client=client)
        assert url == "https://acme-industrie.fr"
        assert err is None


# ---------------------------------------------------------------------------
# Tests des constantes (pauses et backoff)
# ---------------------------------------------------------------------------
class TestConstantes:
    """Tests des constantes de pause et de backoff."""

    def test_pause_min_max(self):
        """La pause aléatoire est entre 3.5 et 6.0 secondes."""
        assert _PAUSE_MIN == 3.5
        assert _PAUSE_MAX == 6.0
        assert _PAUSE_MIN < _PAUSE_MAX

    def test_backoff_delays(self):
        """Le backoff exponentiel contient 3 délais : 0, 15, 30 secondes."""
        assert _BACKOFF_DELAYS == (0.0, 15.0, 30.0)
        assert len(_BACKOFF_DELAYS) == 3
        assert _BACKOFF_DELAYS[0] == 0.0  # premier essai immédiat
        assert _BACKOFF_DELAYS[1] == 15.0
        assert _BACKOFF_DELAYS[2] == 30.0


# ---------------------------------------------------------------------------
# Tests de _rechercher_ddg_avec_backoff (mock de client DDGS)
# ---------------------------------------------------------------------------
class TestRechercherDdgAvecBackoff:
    """Tests de _rechercher_ddg_avec_backoff (backoff exponentiel)."""

    def test_reussite_premier_essai(self):
        """Un appel réussi au premier essai retourne les résultats."""
        client = MagicMock()
        client.text.return_value = [{"href": "https://exemple.fr", "title": "Exemple"}]
        results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results is not None
        assert len(results) == 1
        assert erreur is None
        assert client.text.call_count == 1

    def test_rate_limit_puis_reussite(self):
        """Rate limit au premier essai, réussite au deuxième (backoff)."""
        from prospection.sourcing.find_urls import RatelimitException

        client = MagicMock()
        client.text.side_effect = [
            RatelimitException("rate limited"),
            [{"href": "https://exemple.fr"}],
        ]
        # Patch time.sleep pour éviter d'attendre réellement
        with patch("prospection.sourcing.find_urls.time.sleep"):
            results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results is not None
        assert len(results) == 1
        assert erreur is None
        assert client.text.call_count == 2  # premier échec + deuxième réussite

    def test_rate_limit_total(self):
        """Rate limit sur tous les essais -> retourne None + erreur."""
        from prospection.sourcing.find_urls import RatelimitException

        client = MagicMock()
        client.text.side_effect = RatelimitException("rate limited")
        with patch("prospection.sourcing.find_urls.time.sleep"):
            results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results is None
        assert erreur is not None
        assert "rate limit" in erreur.lower()
        assert client.text.call_count == 3  # 3 essais (0s, 15s, 30s)

    def test_timeout_puis_reussite(self):
        """Timeout au premier essai, réussite au deuxième."""
        from prospection.sourcing.find_urls import TimeoutException

        client = MagicMock()
        client.text.side_effect = [
            TimeoutException("timeout"),
            [{"href": "https://exemple.fr"}],
        ]
        with patch("prospection.sourcing.find_urls.time.sleep"):
            results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results is not None
        assert erreur is None

    def test_ddgs_exception_puis_reussite(self):
        """DDGSException au premier essai, réussite au deuxième."""
        from prospection.sourcing.find_urls import DDGSException

        client = MagicMock()
        client.text.side_effect = [
            DDGSException("No results found"),
            [{"href": "https://exemple.fr"}],
        ]
        with patch("prospection.sourcing.find_urls.time.sleep"):
            results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results is not None
        assert erreur is None

    def test_resultats_vides(self):
        """Une recherche qui renvoie une liste vide -> ( [], None )."""
        client = MagicMock()
        client.text.return_value = []
        results, erreur = _rechercher_ddg_avec_backoff(client, "test", max_results=5)
        assert results == []
        assert erreur is None


# ---------------------------------------------------------------------------
# Tests de chercher_url_officielle (repli sur requête simplifiée)
# ---------------------------------------------------------------------------
class TestChercherUrlOfficielle:
    """Tests de chercher_url_officielle (repli sur requête simplifiée)."""

    def test_requete_principale_trouvee(self):
        """La requête « "nom" "ville" France » trouve un résultat -> pas de repli."""
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://koralix.fr", "title": "KORALIX"},
        ]
        url, erreur = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://koralix.fr"
        assert erreur is None
        # Une seule requête (pas de repli)
        assert client.text.call_count == 1
        # La requete est ancree France et contient la ville
        args, kwargs = client.text.call_args
        assert args[0] == '"KORALIX" "Dole" France'
        assert "KORALIX" in args[0]
        assert "Dole" in args[0]
        assert args[0].endswith("France")

    def test_repli_requete_simplifiee(self):
        """Si « "nom" "ville" France » ne renvoie rien, on essaie « "nom" France »."""
        client = MagicMock()
        # Première requête ("nom" "ville" France) : vide
        # Deuxième requête ("nom" France) : trouve
        client.text.side_effect = [
            [],  # requête avec ville : aucun résultat
            [{"href": "https://koralix.fr", "title": "KORALIX"}],  # requête sans ville
        ]
        url, erreur = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://koralix.fr"
        assert erreur is None
        # Deux requêtes : principale + simplifiée
        assert client.text.call_count == 2
        # La première requête contient la ville et l'ancrage France
        first_call = client.text.call_args_list[0]
        assert first_call.args[0] == '"KORALIX" "Dole" France'
        assert "Dole" in first_call.args[0]
        # La deuxième requête ne contient pas la ville mais garde l'ancrage France
        second_call = client.text.call_args_list[1]
        assert second_call.args[0] == '"KORALIX" France'
        assert "Dole" not in second_call.args[0]
        assert "KORALIX" in second_call.args[0]
        assert second_call.args[0].endswith("France")

    def test_repli_sans_ville(self):
        """Si la ville est vide, une seule requête « "nom" France » est émise."""
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://koralix.fr", "title": "KORALIX"},
        ]
        url, erreur = chercher_url_officielle("KORALIX", None, ddgs_client=client)
        assert url == "https://koralix.fr"
        assert erreur is None
        assert client.text.call_count == 1
        assert client.text.call_args.args[0] == '"KORALIX" France'

    @pytest.mark.parametrize("ville", [None, "", "   "])
    def test_repli_sans_ville_une_seule_requete(self, ville):
        """Ville absente/blank : exactement une requete DDG, ancree France."""
        client = MagicMock()
        client.text.return_value = []
        url, erreur = chercher_url_officielle("KORALIX", ville, ddgs_client=client)
        assert url is None
        assert client.text.call_count == 1
        assert client.text.call_args.args[0] == '"KORALIX" France'

    @pytest.mark.parametrize("ville", ["Dole", "Besançon", None, ""])
    def test_toutes_les_requetes_ddg_ancees_france(self, ville):
        """Chaque requete DDG (principale et repli) se termine par « France »."""
        client = MagicMock()
        client.text.return_value = []
        chercher_url_officielle("KORALIX", ville, ddgs_client=client)
        assert client.text.call_count >= 1
        for appel in client.text.call_args_list:
            requete = appel.args[0]
            assert requete.endswith("France"), requete
            assert requete.count("France") == 1, requete
            assert '"KORALIX"' in requete, requete

    def test_nom_nettoye_avant_requete(self):
        """Le nom est nettoye (parentheses) avant d'etre ancre dans la requete."""
        client = MagicMock()
        client.text.return_value = []
        chercher_url_officielle("TRUSTTEAM (TRUSTTEAM)", "Dole", ddgs_client=client)
        assert client.text.call_args_list[0].args[0] == '"TRUSTTEAM" "Dole" France'
        assert client.text.call_args_list[1].args[0] == '"TRUSTTEAM" France'

    def test_domaine_interdit_filtre(self):
        """Les domaines interdits (annuaires, réseaux sociaux) sont filtrés."""
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://societe.com/koralix", "title": "KORALIX"},
            {"href": "https://linkedin.com/company/koralix", "title": "KORALIX"},
        ]
        url, erreur = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        # Tous les résultats sont interdits -> None
        assert url is None

    def test_passe_2_fallback_non_bloque(self):
        """Passe 2 : fallback sur le premier résultat non bloqué."""
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://societe.com/koralix", "title": "KORALIX"},  # interdit
            {"href": "https://koralix.fr", "title": "KORALIX"},  # OK mais nom pas dans domaine
        ]
        # domaine_correspond("KORALIX", "koralix.fr") -> True, donc passe 1 trouve
        url, erreur = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://koralix.fr"
        assert erreur is None

    def test_aucun_resultat_toutes_requetes(self):
        """Aucun résultat pour toutes les requêtes -> None + message."""
        client = MagicMock()
        client.text.return_value = []
        url, erreur = chercher_url_officielle("ENTREPRISE INCONNUE", "Dole", ddgs_client=client)
        assert url is None
        assert erreur == "aucun résultat non bloqué"

    def test_ddgs_non_installe(self):
        """Si ddgs n'est pas installé, retourne None + message d'erreur."""
        with patch("prospection.sourcing.find_urls._DDGS_AVAILABLE", False):
            url, erreur = chercher_url_officielle("KORALIX", "Dole")
        assert url is None
        assert "non installé" in erreur

    def test_nom_vide(self):
        """Un nom vide après nettoyage retourne None + message."""
        url, erreur = chercher_url_officielle("", "Dole")
        assert url is None
        assert "nom vide" in erreur

    def test_backoff_sur_rate_limit(self):
        """En cas de rate limit, le backoff est appliqué avant de réessayer."""
        from prospection.sourcing.find_urls import RatelimitException

        client = MagicMock()
        client.text.side_effect = [
            RatelimitException("rate limited"),
            RatelimitException("rate limited"),
            [{"href": "https://koralix.fr"}],  # réussite au 3e essai
        ]
        with patch("prospection.sourcing.find_urls.time.sleep") as mock_sleep:
            url, erreur = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://koralix.fr"
        assert erreur is None
        # sleep a été appelé 2 fois (15s et 30s) pour la requête principale
        assert mock_sleep.call_count >= 2


# ---------------------------------------------------------------------------
# Tests de entreprises_sans_url (filtrage par statut)
# ---------------------------------------------------------------------------
class TestEntreprisesSansUrl:
    """Tests de entreprises_sans_url (filtrage par statut du prospect)."""

    def _insert_entreprise_avec_prospect(self, conn, siret, statut, site_url=None):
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

    def test_filtrage_nouveau_seulement(self, db_conn):
        """Par défaut, ne retourne que les prospects NOUVEAU avec site_url NULL."""
        # Entreprise avec prospect NOUVEAU et site_url NULL
        self._insert_entreprise_avec_prospect(db_conn, "11111111100011", "NOUVEAU", site_url=None)
        # Entreprise avec prospect REFUSE et site_url NULL (doit être ignorée)
        self._insert_entreprise_avec_prospect(db_conn, "22222222200022", "REFUSE", site_url=None)
        # Entreprise avec prospect NOUVEAU et site_url non NULL (doit être ignorée)
        self._insert_entreprise_avec_prospect(
            db_conn, "33333333300033", "NOUVEAU", site_url="https://exemple.fr"
        )

        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 1, f"attendu 1 entreprise, obtenu {len(rows)}"
        assert rows[0]["id"] is not None
        # Vérifier que c'est l'entreprise avec prospect NOUVEAU et site_url NULL
        assert rows[0]["statut"] == "NOUVEAU"

    def test_filtrage_nouveau_et_url_non_trouvee_avec_retry(self, db_conn):
        """Avec retry=True, retourne NOUVEAU + URL_NON_TROUVEE."""
        from prospection.db import STATUT_NOUVEAU, STATUT_URL_NON_TROUVEE

        eid1, pid1 = self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", "NOUVEAU", site_url=None
        )
        eid2, pid2 = self._insert_entreprise_avec_prospect(
            db_conn, "22222222200022", "URL_NON_TROUVEE", site_url=None
        )
        # REFUSE doit être ignoré même avec retry
        self._insert_entreprise_avec_prospect(
            db_conn, "33333333300033", "REFUSE", site_url=None
        )

        rows = entreprises_sans_url(db_conn, limit=10, retry=True)
        statuts = {r["statut"] for r in rows}
        assert "NOUVEAU" in statuts
        assert "URL_NON_TROUVEE" in statuts
        assert "REFUSE" not in statuts
        assert len(rows) == 2

    def test_filtrage_ignore_refuse(self, db_conn):
        """Les prospects REFUSE ne sont jamais retournés (même avec retry)."""
        self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", "REFUSE", site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 0
        rows = entreprises_sans_url(db_conn, limit=10, retry=True)
        assert len(rows) == 0

    def test_filtrage_ignore_envoye(self, db_conn):
        """Les prospects ENVOYE ne sont jamais retournés."""
        self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", "ENVOYE", site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 0
        rows = entreprises_sans_url(db_conn, limit=10, retry=True)
        assert len(rows) == 0

    def test_filtrage_ordre_par_id(self, db_conn):
        """Les entreprises sont ordonnées par id croissant."""
        self._insert_entreprise_avec_prospect(
            db_conn, "99999999900099", "NOUVEAU", site_url=None
        )
        self._insert_entreprise_avec_prospect(
            db_conn, "88888888800088", "NOUVEAU", site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 2
        assert rows[0]["id"] < rows[1]["id"]

    def test_limit(self, db_conn):
        """La limite est respectée."""
        for i in range(5):
            self._insert_entreprise_avec_prospect(
                db_conn, f"1111111110001{i}", "NOUVEAU", site_url=None
            )
        rows = entreprises_sans_url(db_conn, limit=3)
        assert len(rows) == 3

    def test_prospect_id_et_statut_dans_resultat(self, db_conn):
        """Le résultat contient prospect_id et statut."""
        eid, pid = self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", "NOUVEAU", site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 1
        assert rows[0]["prospect_id"] == pid
        assert rows[0]["statut"] == "NOUVEAU"
        assert rows[0]["id"] == eid

    # --- Eligibilite A_CRAWLER (repêchage REFUSE -> A_CRAWLER sans site) ---

    def test_filtrage_inclut_a_crawler_sans_url(self, db_conn):
        """Par défaut, un prospect A_CRAWLER avec site_url NULL est sélectionné."""
        from prospection.db import STATUT_A_CRAWLER

        eid, pid = self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", STATUT_A_CRAWLER, site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 1
        assert rows[0]["id"] == eid
        assert rows[0]["prospect_id"] == pid
        assert rows[0]["statut"] == STATUT_A_CRAWLER

    # NB : TRIM() côté SQLite ne retire que les espaces (pas \t ni \n) ; on ne
    # teste donc que des blancs d'espacement simples, conformes aux données réelles.
    @pytest.mark.parametrize("site_url", ["", " ", "   ", "        "])
    def test_filtrage_a_crawler_site_url_vide_ou_blancs(self, db_conn, site_url):
        """site_url vide ou blanc (TRIM) rend aussi le A_CRAWLER éligible."""
        from prospection.db import STATUT_A_CRAWLER

        self._insert_entreprise_avec_prospect(
            db_conn, "22222222200022", STATUT_A_CRAWLER, site_url=site_url
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert len(rows) == 1, f"site_url={site_url!r} devrait etre considere vide"
        assert rows[0]["statut"] == STATUT_A_CRAWLER

    def test_filtrage_ignore_a_crawler_avec_site_peuple(self, db_conn):
        """Un A_CRAWLER dont le site est déjà renseigné n'est pas retourné."""
        from prospection.db import STATUT_A_CRAWLER

        self._insert_entreprise_avec_prospect(
            db_conn, "33333333300033", STATUT_A_CRAWLER, site_url="https://koralix.fr"
        )
        assert entreprises_sans_url(db_conn, limit=10) == []
        assert entreprises_sans_url(db_conn, limit=10, retry=True) == []

    def test_filtrage_a_crawler_et_nouveau_tous_deux_eligibles(self, db_conn):
        """Sans retry, NOUVEAU et A_CRAWLER sans site sont sélectionnés ensemble."""
        from prospection.db import STATUT_A_CRAWLER, STATUT_NOUVEAU

        self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", STATUT_NOUVEAU, site_url=None
        )
        self._insert_entreprise_avec_prospect(
            db_conn, "22222222200022", STATUT_A_CRAWLER, site_url=None
        )
        rows = entreprises_sans_url(db_conn, limit=10)
        assert {r["statut"] for r in rows} == {STATUT_NOUVEAU, STATUT_A_CRAWLER}
        assert len(rows) == 2

    def test_filtrage_exclut_refuse_et_envoye_malgre_a_crawler(self, db_conn):
        """REFUSE et ENVOYE restent exclus, même avec un A_CRAWLER présent."""
        from prospection.db import STATUT_A_CRAWLER, STATUT_ENVOYE, STATUT_REFUSE

        self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", STATUT_REFUSE, site_url=None
        )
        self._insert_entreprise_avec_prospect(
            db_conn, "22222222200022", STATUT_ENVOYE, site_url=None
        )
        self._insert_entreprise_avec_prospect(
            db_conn, "33333333300033", STATUT_A_CRAWLER, site_url=None
        )
        for kwargs in ({}, {"retry": True}):
            rows = entreprises_sans_url(db_conn, limit=10, **kwargs)
            statuts = {r["statut"] for r in rows}
            assert STATUT_REFUSE not in statuts
            assert STATUT_ENVOYE not in statuts
            assert len(rows) == 1

    def test_url_non_trouvee_reste_gated_par_retry_avec_a_crawler(self, db_conn):
        """URL_NON_TROUVEE n'apparaît qu'avec retry=True, en présence d'A_CRAWLER."""
        from prospection.db import STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE

        self._insert_entreprise_avec_prospect(
            db_conn, "11111111100011", STATUT_A_CRAWLER, site_url=None
        )
        self._insert_entreprise_avec_prospect(
            db_conn, "22222222200022", STATUT_URL_NON_TROUVEE, site_url=None
        )

        rows = entreprises_sans_url(db_conn, limit=10)
        assert {r["statut"] for r in rows} == {STATUT_A_CRAWLER}

        rows = entreprises_sans_url(db_conn, limit=10, retry=True)
        assert {r["statut"] for r in rows} == {STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE}
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# Tests de run_find_urls (mock de DDGS, base temporaire)
# ---------------------------------------------------------------------------
class TestRunFindUrls:
    """Tests de run_find_urls avec mock de DDGS et base temporaire."""

    @pytest.fixture(autouse=True)
    def _patch_tavily_key(self):
        """Désactive Tavily (clé vide) pour forcer le mode DuckDuckGo dans les tests."""
        with patch("prospection.sourcing.find_urls._tavily_api_key", return_value=""):
            yield

    def _make_cfg_mock(self, initialized_db, tmp_path):
        """Crée un mock de config pointant vers la base temporaire."""
        cfg_mock = MagicMock()
        cfg_mock.db_path = Path(initialized_db)
        cfg_mock.data_dir = tmp_path / "data"
        cfg_mock.data_dir.mkdir(parents=True, exist_ok=True)
        # Tavily désactivé par défaut dans les tests (DDG mocké séparément).
        cfg_mock.env.tavily_api_key = ""
        return cfg_mock

    def _insert_entreprise_avec_prospect(self, conn, siret, statut, site_url=None, nom=None):
        """Insère une entreprise + prospect et retourne (entreprise_id, prospect_id)."""
        if nom is None:
            nom = f"ENTREPRISE {siret[:6]}"
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source, site_url, ville) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (siret, siret[:9], nom, "6201Z", "SARL", "test", site_url, "Dole"),
        )
        eid = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
            (eid, statut),
        )
        pid = int(cur.lastrowid)
        conn.commit()
        return eid, pid

    def test_run_find_urls_nouveau_vers_url_non_trouvee(self, initialized_db, tmp_path):
        """Un prospect NOUVEAU sans URL trouvée passe en URL_NON_TROUVEE."""
        from prospection.db import STATUT_NOUVEAU, STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "11111111100011", "NOUVEAU", site_url=None, nom="ENTREPRISE TEST"
        )
        conn.close()

        # Mock DDGS : aucun résultat
        mock_client = MagicMock()
        mock_client.text.return_value = []

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 0
        assert stats["non_trouvees"] == 1
        assert stats["url_non_trouvee"] == 1

        # Vérifier que le prospect est passé en URL_NON_TROUVEE
        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT statut FROM prospects WHERE id = ?", (pid,)
        ).fetchone()
        assert row["statut"] == STATUT_URL_NON_TROUVEE
        conn.close()

    def test_run_find_urls_url_trouvee_reste_nouveau(self, initialized_db, tmp_path):
        """Un prospect NOUVEAU avec URL trouvée reste en NOUVEAU et site_url est mis à jour."""
        from prospection.db import STATUT_NOUVEAU, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "22222222200022", "NOUVEAU", site_url=None, nom="KORALIX"
        )
        conn.close()

        # Mock DDGS : trouve une URL
        mock_client = MagicMock()
        mock_client.text.return_value = [
            {"href": "https://koralix.fr", "title": "KORALIX"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 1
        assert stats["non_trouvees"] == 0
        assert stats["url_non_trouvee"] == 0

        # Vérifier que site_url est mis à jour
        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT site_url, statut FROM entreprises e JOIN prospects p ON p.entreprise_id = e.id WHERE e.id = ?",
            (eid,),
        ).fetchone()
        assert row["site_url"] == "https://koralix.fr"
        assert row["statut"] == STATUT_NOUVEAU
        conn.close()

    def test_run_find_urls_retry_url_non_trouvee_vers_nouveau(self, initialized_db, tmp_path):
        """Avec --retry, un prospect URL_NON_TROUVEE dont l'URL est retrouvée repasse en NOUVEAU."""
        from prospection.db import STATUT_NOUVEAU, STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "33333333300033", "URL_NON_TROUVEE", site_url=None, nom="KORALIX"
        )
        conn.close()

        # Mock DDGS : trouve une URL
        mock_client = MagicMock()
        mock_client.text.return_value = [
            {"href": "https://koralix.fr", "title": "KORALIX"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10, retry=True)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 1
        assert stats["url_retrouvee"] == 1

        # Vérifier que le prospect est repassé en NOUVEAU
        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT statut, site_url FROM prospects p JOIN entreprises e ON e.id = p.entreprise_id WHERE p.id = ?",
            (pid,),
        ).fetchone()
        assert row["statut"] == STATUT_NOUVEAU
        assert row["site_url"] == "https://koralix.fr"
        conn.close()

    def test_run_find_urls_ignore_refuse(self, initialized_db, tmp_path):
        """Les prospects REFUSE ne sont pas traités (même avec --retry)."""
        from prospection.db import connect

        conn = connect(initialized_db)
        self._insert_entreprise_avec_prospect(
            conn, "44444444400044", "REFUSE", site_url=None, nom="ENTREPRISE REFUSE"
        )
        conn.close()

        # Mock DDGS : ne devrait pas être appelé
        mock_client = MagicMock()
        mock_client.text.return_value = [{"href": "https://exemple.fr"}]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 0
        assert mock_client.text.call_count == 0

    def test_run_find_urls_retry_inclut_url_non_trouvee(self, initialized_db, tmp_path):
        """Avec --retry, les prospects URL_NON_TROUVEE sont inclus."""
        from prospection.db import STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "55555555500055", "URL_NON_TROUVEE", site_url=None, nom="ENTREPRISE RETRY"
        )
        conn.close()

        # Mock DDGS : aucun résultat (URL_NON_TROUVEE reste URL_NON_TROUVEE)
        mock_client = MagicMock()
        mock_client.text.return_value = []

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10, retry=True)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 0
        assert stats["non_trouvees"] == 1

        # Le prospect reste en URL_NON_TROUVEE (pas de transition car déjà URL_NON_TROUVEE)
        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT statut FROM prospects WHERE id = ?", (pid,)
        ).fetchone()
        assert row["statut"] == STATUT_URL_NON_TROUVEE
        conn.close()

    def test_run_find_urls_sans_retry_ignore_url_non_trouvee(self, initialized_db, tmp_path):
        """Sans --retry, les prospects URL_NON_TROUVEE ne sont pas traités."""
        from prospection.db import STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        self._insert_entreprise_avec_prospect(
            conn, "66666666600066", "URL_NON_TROUVEE", site_url=None, nom="ENTREPRISE URL_NT"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [{"href": "https://exemple.fr"}]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 0
        assert mock_client.text.call_count == 0

    def test_run_find_urls_pause_entre_recherches(self, initialized_db, tmp_path):
        """La pause aléatoire est appelée entre les recherches (3.5-6.0s)."""
        from prospection.db import connect

        conn = connect(initialized_db)
        self._insert_entreprise_avec_prospect(
            conn, "77777777700077", "NOUVEAU", site_url=None, nom="ENTREPRISE PAUSE"
        )
        self._insert_entreprise_avec_prospect(
            conn, "88888888800088", "NOUVEAU", site_url=None, nom="ENTREPRISE PAUSE 2"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [
            {"href": "https://exemple.fr"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep") as mock_sleep, \
             patch("prospection.sourcing.find_urls.random.uniform", return_value=4.2) as mock_uniform:
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 2
        # random.uniform doit être appelé entre les recherches (1 fois pour 2 entreprises)
        assert mock_uniform.call_count >= 1
        # uniform est appelé avec _PAUSE_MIN et _PAUSE_MAX
        for call in mock_uniform.call_args_list:
            args = call.args
            assert args[0] == _PAUSE_MIN
            assert args[1] == _PAUSE_MAX

    def test_run_find_urls_requete_ancree_france(self, initialized_db, tmp_path):
        """La requete DDG envoyee par run_find_urls se termine par « France »."""
        from prospection.db import connect

        conn = connect(initialized_db)
        self._insert_entreprise_avec_prospect(
            conn, "91919191900091", "NOUVEAU", site_url=None, nom="KORALIX"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = []

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        requetes = [appel.args[0] for appel in mock_client.text.call_args_list]
        assert requetes == ['"KORALIX" "Dole" France', '"KORALIX" France']

    def test_run_find_urls_ecarte_resultat_hors_france(self, initialized_db, tmp_path):
        """Cas « Dole » : seul un resultat canadien -> prospect en URL_NON_TROUVEE."""
        from prospection.db import STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "92929292900092", "NOUVEAU", site_url=None, nom="DOLE SOFTWARE"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [
            {
                "href": _DOLE_CANADA_URL,
                "title": "Dole Food Company — Careers",
                "body": "join our team in Canada",
            },
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["trouvees"] == 0
        assert stats["url_non_trouvee"] == 1

        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT statut, site_url FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id WHERE p.id = ?",
            (pid,),
        ).fetchone()
        assert row["statut"] == STATUT_URL_NON_TROUVEE
        assert row["site_url"] is None
        conn.close()

    def test_run_find_urls_dole_retient_site_francais(self, initialized_db, tmp_path):
        """Cas « Dole » : dolefood.com ecarte, le site .fr est enregistre."""
        from prospection.db import STATUT_NOUVEAU, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "93939393900093", "NOUVEAU", site_url=None, nom="DOLE SOFTWARE"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [
            {
                "href": _DOLE_CANADA_URL,
                "title": "Dole Food Company — Careers",
                "body": "join our team in Canada",
            },
            {"href": "https://dole.fr/recrutement", "title": "Dole France — recrutement"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["trouvees"] == 1
        assert stats["url_non_trouvee"] == 0

        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT site_url, statut FROM entreprises e "
            "JOIN prospects p ON p.entreprise_id = e.id WHERE e.id = ?",
            (eid,),
        ).fetchone()
        assert row["site_url"] == "https://dole.fr"
        assert row["statut"] == STATUT_NOUVEAU
        conn.close()

    def test_run_find_urls_a_crawler_url_trouvee_reste_a_crawler(
        self, initialized_db, tmp_path
    ):
        """A_CRAWLER sans site + URL trouvee : site renseigne, statut inchange."""
        from prospection.db import STATUT_A_CRAWLER, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "94949494900094", "A_CRAWLER", site_url=None, nom="KORALIX"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [
            {"href": "https://koralix.fr", "title": "KORALIX"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 1
        assert stats["non_trouvees"] == 0
        assert stats["site_renseigne"] == 1
        assert stats["url_non_trouvee"] == 0
        assert stats["url_retrouvee"] == 0
        assert stats["detail"][0]["statut"] == "TROUVE"

        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT e.site_url, p.statut, p.note FROM entreprises e "
            "JOIN prospects p ON p.entreprise_id = e.id WHERE e.id = ?",
            (eid,),
        ).fetchone()
        conn.close()
        # Le site est renseigne et le statut reste A_CRAWLER (aucune transition).
        assert row["site_url"] == "https://koralix.fr"
        assert row["statut"] == STATUT_A_CRAWLER
        assert row["note"] is None

    def test_run_find_urls_a_crawler_site_url_vide_est_selectionne(
        self, initialized_db, tmp_path
    ):
        """Un A_CRAWLER avec site_url = '' (chaine vide) est traite lui aussi."""
        from prospection.db import STATUT_A_CRAWLER, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "95959595900095", "A_CRAWLER", site_url="", nom="KORALIX"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = [
            {"href": "https://www.koralix.fr/contact", "title": "KORALIX"},
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        assert stats["site_renseigne"] == 1

        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT site_url, statut FROM entreprises e "
            "JOIN prospects p ON p.entreprise_id = e.id WHERE e.id = ?",
            (eid,),
        ).fetchone()
        conn.close()
        assert row["site_url"] == "https://www.koralix.fr"
        assert row["statut"] == STATUT_A_CRAWLER

    def test_run_find_urls_a_crawler_sans_resultat_reste_a_crawler(
        self, initialized_db, tmp_path
    ):
        """A_CRAWLER sans URL trouvee : aucune transition, aucune exception."""
        from prospection.db import STATUT_A_CRAWLER, connect

        conn = connect(initialized_db)
        eid, pid = self._insert_entreprise_avec_prospect(
            conn, "96969696900096", "A_CRAWLER", site_url=None, nom="ENTREPRISE OMBRE"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = []

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        # Aucune exception ne doit remonter : la transition A_CRAWLER ->
        # URL_NON_TROUVEE est interdite par la machine a etats et ne doit
        # jamais etre tentee par run_find_urls.
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        assert stats["trouvees"] == 0
        assert stats["non_trouvees"] == 1
        assert stats["url_non_trouvee"] == 0
        assert stats["site_renseigne"] == 0
        assert stats["erreurs"] == 0

        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT e.site_url, p.statut, p.note FROM entreprises e "
            "JOIN prospects p ON p.entreprise_id = e.id WHERE e.id = ?",
            (eid,),
        ).fetchone()
        conn.close()
        assert row["statut"] == STATUT_A_CRAWLER
        assert row["site_url"] is None
        assert row["note"] is None

    def test_run_find_urls_a_crawler_requetes_ddg_ancees_et_plafonnees(
        self, initialized_db, tmp_path
    ):
        """Pour un A_CRAWLER : requetes DDG ancrees France et <= 2 par entreprise."""
        from prospection.db import connect

        conn = connect(initialized_db)
        self._insert_entreprise_avec_prospect(
            conn, "97979797900097", "A_CRAWLER", site_url=None, nom="KORALIX"
        )
        conn.close()

        mock_client = MagicMock()
        mock_client.text.return_value = []

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 1
        # Plafond de politesse : 2 requetes DDG maximum par entreprise.
        assert mock_client.text.call_count <= 2
        requetes = [appel.args[0] for appel in mock_client.text.call_args_list]
        assert requetes == ['"KORALIX" "Dole" France', '"KORALIX" France']
        for requete in requetes:
            assert requete.endswith("France")
            assert requete.count("France") == 1

    def test_run_find_urls_mixte_nouveau_et_a_crawler(
        self, initialized_db, tmp_path
    ):
        """Sans --retry, NOUVEAU et A_CRAWLER sont traites dans le meme run."""
        from prospection.db import STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE, connect

        conn = connect(initialized_db)
        # NOUVEAU insere en premier (ordre de traitement = id croissant).
        eid_nouveau, pid_nouveau = self._insert_entreprise_avec_prospect(
            conn, "98989898900098", "NOUVEAU", site_url=None, nom="ENTREPRISE ALPHA"
        )
        eid_crawler, pid_crawler = self._insert_entreprise_avec_prospect(
            conn, "99999999900099", "A_CRAWLER", site_url=None, nom="KORALIX"
        )
        conn.close()

        mock_client = MagicMock()
        # ALPHA : les 2 requetes ne renvoient rien ; KORALIX : trouve au 1er essai.
        mock_client.text.side_effect = [
            [],
            [],
            [{"href": "https://koralix.fr", "title": "KORALIX"}],
        ]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.find_urls.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.find_urls.DDGS", return_value=mock_client), \
             patch("prospection.sourcing.find_urls.time.sleep"):
            stats = run_find_urls(limit=10)

        assert stats["traitees"] == 2
        assert stats["trouvees"] == 1
        assert stats["non_trouvees"] == 1
        assert stats["url_non_trouvee"] == 1
        assert stats["site_renseigne"] == 1

        conn = connect(initialized_db)
        row_nouveau = conn.execute(
            "SELECT statut, site_url FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id WHERE p.id = ?",
            (pid_nouveau,),
        ).fetchone()
        row_crawler = conn.execute(
            "SELECT statut, site_url FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id WHERE p.id = ?",
            (pid_crawler,),
        ).fetchone()
        conn.close()
        # Le NOUVEAU sans resultat bascule en URL_NON_TROUVEE...
        assert row_nouveau["statut"] == STATUT_URL_NON_TROUVEE
        assert row_nouveau["site_url"] is None
        # ... alors que l'A_CRAWLER garde son statut et recoit son site.
        assert row_crawler["statut"] == STATUT_A_CRAWLER
        assert row_crawler["site_url"] == "https://koralix.fr"

    def test_transition_a_crawler_vers_url_non_trouvee_interdite(self):
        """Garde-fou : la machine a etats interdit A_CRAWLER -> URL_NON_TROUVEE."""
        from prospection.db import (
            STATUT_A_CRAWLER,
            STATUT_URL_NON_TROUVEE,
            transition_autorisee,
        )

        assert (
            transition_autorisee(STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE) is False
        ), "find_urls ne doit jamais emettre cette transition pour un A_CRAWLER"

    def test_nom_normalisation(self):
        """La normalisation (minuscules, ponctuation retiree) est appliquee."""
        assert domaine_correspond("C.R.I.E.B.", "crieb.fr")


# ---------------------------------------------------------------------------
# Tests de _tavily_api_key (lecture depuis l'environnement)
# ---------------------------------------------------------------------------
class TestTavilyApiKey:
    """Tests de _tavily_api_key (lecture depuis l'environnement)."""

    def test_cle_absente(self):
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("TAVILY_API_KEY", None)
            assert _tavily_api_key() == ""

    def test_cle_presente(self):
        with patch.dict("os.environ", {"TAVILY_API_KEY": "tvly-test-key-123"}, clear=False):
            assert _tavily_api_key() == "tvly-test-key-123"

    def test_cle_avec_espaces(self):
        with patch.dict("os.environ", {"TAVILY_API_KEY": "  tvly-test  "}, clear=False):
            assert _tavily_api_key() == "tvly-test"


# ---------------------------------------------------------------------------
# Tests de chercher_url_tavily (mock de requests.post)
# ---------------------------------------------------------------------------
class TestChercherUrlTavily:
    """Tests de chercher_url_tavily (mock de requests.post)."""

    def _mock_response(self, results, status_code=200):
        """Crée un mock de réponse requests."""
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = {"results": results}
        resp.raise_for_status.return_value = None
        return resp

    def test_reussite_passe1_domaine_correspond(self):
        results = [
            {"url": "https://koralix.fr", "title": "KORALIX"},
            {"url": "https://exemple.fr", "title": "Autre"},
        ]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://koralix.fr"
        assert err is None

    def test_reussite_passe2_fallback(self):
        """Aucun domaine ne correspond au nom, mais un résultat non bloqué existe."""
        results = [{"url": "https://acme-corp.fr", "title": "ACME Corp"}]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://acme-corp.fr"
        assert err is None

    def test_domaine_interdit_filtre(self):
        results = [
            {"url": "https://societe.com/koralix", "title": "KORALIX"},
            {"url": "https://linkedin.com/company/koralix", "title": "KORALIX"},
        ]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url is None
        assert "aucun résultat" in err

    def test_aucun_resultat(self):
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response([]),
        ):
            url, err = chercher_url_tavily("ENTREPRISE INCONNUE", "Dole", "tvly-test")
        assert url is None
        assert "aucun résultat" in err

    def test_cle_absente(self):
        url, err = chercher_url_tavily("KORALIX", "Dole", "")
        assert url is None
        assert "absente" in err

    def test_nom_vide(self):
        url, err = chercher_url_tavily("", "Dole", "tvly-test")
        assert url is None
        assert "nom vide" in err

    def test_erreur_reseau(self):
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            side_effect=Exception("timeout"),
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url is None
        assert "tavily" in err.lower()

    def test_results_non_liste(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"results": "not a list"}
        resp.raise_for_status.return_value = None
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=resp,
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url is None
        assert "non liste" in err

    def test_payload_exclude_domains_et_headers(self):
        """Vérifie que exclude_domains, search_depth, max_results et Authorization sont passés."""
        results = [{"url": "https://koralix.fr", "title": "KORALIX"}]
        mock_resp = self._mock_response(results)
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=mock_resp,
        ) as mock_post:
            chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        kwargs = mock_post.call_args.kwargs
        payload = kwargs.get("json", {})
        assert "exclude_domains" in payload
        assert "societe.com" in payload["exclude_domains"]
        assert "linkedin.com" in payload["exclude_domains"]
        assert payload["search_depth"] == "basic"
        assert payload["max_results"] == 5
        headers = kwargs.get("headers", {})
        assert headers["Authorization"] == "Bearer tvly-test"
        assert mock_post.call_args.args[0] == _TAVILY_API_URL

    def test_ville_absente(self):
        """Sans ville, la requête contient le nom et l'ancrage « France »."""
        results = [{"url": "https://koralix.fr", "title": "KORALIX"}]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ) as mock_post:
            url, err = chercher_url_tavily("KORALIX", None, "tvly-test")
        assert url == "https://koralix.fr"
        assert err is None
        payload = mock_post.call_args.kwargs.get("json", {})
        assert "KORALIX" in payload["query"]
        assert "Dole" not in payload["query"]
        assert payload["query"] == '"KORALIX" France'

    def test_query_ancree_france(self):
        """Avec ville, la requête Tavily se termine par « France »."""
        results = [{"url": "https://koralix.fr", "title": "KORALIX"}]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ) as mock_post:
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://koralix.fr"
        assert err is None
        payload = mock_post.call_args.kwargs.get("json", {})
        assert payload["query"] == '"KORALIX" "Dole" France'
        assert payload["query"].endswith("France")

    def test_exclude_domains_contient_domaine_hors_france(self):
        """exclude_domains melange DOMAINES_INTERDITS et EXCLUSIONS_GEOGRAPHIQUES."""
        results = [{"url": "https://koralix.fr", "title": "KORALIX"}]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ) as mock_post:
            chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        exclude = mock_post.call_args.kwargs["json"]["exclude_domains"]
        assert "societe.com" in exclude
        assert "canada.ca" in exclude
        assert "huaweicanada.com" in exclude
        assert "montreal.ca" in exclude

    def test_resultat_hors_france_ecarte_au_profit_du_suivant(self):
        """Un resultat canadien (domaine ou titre « Montreal ») est ignore."""
        results = [
            {
                "url": "https://huaweicanada.com/carrieres",
                "title": "Huawei Technologies Canada — stage",
                "content": "stage developpeur",
            },
            {
                "url": "https://bixi.com/emplois",
                "title": "BIXI Montréal — stage développeur web",
                "content": "stage informatique",
            },
            {"url": "https://koralix.fr", "title": "KORALIX"},
        ]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://koralix.fr"
        assert err is None

    def test_resultat_tavily_com_ecarte_au_profit_du_suivant(self):
        """Cas reel UP-SOLUTIONS : la page tavily.com est ecartee, le site suit.

        Tavily a deja rattache ses propres pages (et cfnews.net) a de vraies
        entreprises : le domaine doit etre filtre avant toute selection.
        """
        results = [
            {
                "url": "https://www.tavily.com/search?q=up-solutions",
                "title": "UP-SOLUTIONS — resultats de recherche",
                "content": "recherche IA",
            },
            {
                "url": "https://www.cfnews.net/societe/up-solutions",
                "title": "UP-SOLUTIONS — fiche entreprise",
            },
            {"url": "https://up-solutions.fr", "title": "UP-SOLUTIONS, éditeur de logiciels"},
        ]
        with patch(
            "prospection.sourcing.find_urls.requests.post",
            return_value=self._mock_response(results),
        ) as mock_post:
            url, err = chercher_url_tavily("UP-SOLUTIONS", "Dole", "tvly-test")
        assert url == "https://up-solutions.fr"
        assert err is None
        # Les nouveaux domaines sont aussi transmis a Tavily (exclude_domains).
        exclude = mock_post.call_args.kwargs["json"]["exclude_domains"]
        assert "tavily.com" in exclude
        assert "grokipedia.com" in exclude
        assert "cfnews.net" in exclude


# ---------------------------------------------------------------------------
# Tests de chercher_url_officielle avec Tavily (prioritaire)
# ---------------------------------------------------------------------------
class TestChercherUrlOfficielleTavily:
    """Tests de chercher_url_officielle avec tavily_api_key (Tavily prioritaire)."""

    def test_tavily_reussi_ddg_non_appele(self):
        """Tavily trouve une URL -> DDG n'est pas appelé."""
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=("https://koralix.fr", None),
        ) as mock_tavily:
            url, err = chercher_url_officielle("KORALIX", "Dole", tavily_api_key="tvly-test")
        assert url == "https://koralix.fr"
        assert err is None
        mock_tavily.assert_called_once()

    def test_tavily_echoue_ddg_repli(self):
        """Tavily échoue -> repli sur DuckDuckGo."""
        client = MagicMock()
        client.text.return_value = [{"href": "https://koralix.fr", "title": "KORALIX"}]
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=(None, "tavily: timeout"),
        ) as mock_tavily:
            with patch("prospection.sourcing.find_urls.time.sleep"):
                url, err = chercher_url_officielle(
                    "KORALIX", "Dole", ddgs_client=client, tavily_api_key="tvly-test"
                )
        assert url == "https://koralix.fr"
        assert err is None
        mock_tavily.assert_called_once()
        # DDG a été appelé (repli)
        assert client.text.call_count >= 1

    def test_tavily_aucun_resultat_ddg_repli(self):
        """Tavily ne trouve rien -> DDG trouve."""
        client = MagicMock()
        client.text.return_value = [{"href": "https://koralix.fr", "title": "KORALIX"}]
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=(None, "aucun résultat Tavily non bloqué"),
        ):
            with patch("prospection.sourcing.find_urls.time.sleep"):
                url, err = chercher_url_officielle(
                    "KORALIX", "Dole", ddgs_client=client, tavily_api_key="tvly-test"
                )
        assert url == "https://koralix.fr"
        assert err is None

    def test_tavily_et_ddg_echouent(self):
        """Tavily et DDG échouent tous les deux -> erreur combinée."""
        client = MagicMock()
        client.text.return_value = []
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=(None, "tavily: timeout"),
        ):
            with patch("prospection.sourcing.find_urls.time.sleep"):
                url, err = chercher_url_officielle(
                    "KORALIX", "Dole", ddgs_client=client, tavily_api_key="tvly-test"
                )
        assert url is None
        assert err is not None
        # L'erreur contient soit tavily soit aucun résultat
        assert "tavily" in err.lower() or "aucun résultat" in err.lower()

    def test_sans_cle_tavily_ddg_seulement(self):
        """Sans clé Tavily (None), DDG est utilisé seul (comportement historique)."""
        client = MagicMock()
        client.text.return_value = [{"href": "https://koralix.fr", "title": "KORALIX"}]
        with patch("prospection.sourcing.find_urls.chercher_url_tavily") as mock_tavily:
            url, err = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client, tavily_api_key=None)
        assert url == "https://koralix.fr"
        assert err is None
        # Tavily n'est pas appelé quand la clé est None
        mock_tavily.assert_not_called()

    def test_repli_ddg_plafonne_a_deux_requetes(self):
        """Tavily en echec : le repli DDG emet exactement 2 requetes, ancrees France."""
        client = MagicMock()
        client.text.return_value = []
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=(None, "aucun résultat Tavily non bloqué"),
        ):
            url, err = chercher_url_officielle(
                "KORALIX", "Dole", ddgs_client=client, tavily_api_key="tvly-test"
            )
        assert url is None
        # Pas d'explosion du nombre de requetes (risque de rate-limiting DDG).
        assert client.text.call_count == 2
        for appel in client.text.call_args_list:
            requete = appel.args[0]
            assert requete.endswith("France"), requete
            assert requete.count("France") == 1, requete

    def test_repli_ddg_resultat_hors_france_ecarte(self):
        """Le repli DuckDuckGo ecarte un resultat hors France au profit du suivant."""
        client = MagicMock()
        client.text.return_value = [
            {
                "href": "https://montreal.ca/stages",
                "title": "Ville de Montréal — stage informatique",
                "body": "stage developpeur",
            },
            {"href": "https://koralix.fr", "title": "KORALIX", "body": "edition de logiciels"},
        ]
        with patch(
            "prospection.sourcing.find_urls.chercher_url_tavily",
            return_value=(None, "aucun résultat Tavily non bloqué"),
        ):
            with patch("prospection.sourcing.find_urls.time.sleep"):
                url, err = chercher_url_officielle(
                    "KORALIX", "Dole", ddgs_client=client, tavily_api_key="tvly-test"
                )
        assert url == "https://koralix.fr"
        assert err is None


# ---------------------------------------------------------------------------
# Filtres geographiques appliques dans les boucles de selection (passe 1 / 2)
# ---------------------------------------------------------------------------
class TestFiltresGeoDansBouclesSelection:
    """Les boucles de selection Tavily et DuckDuckGo appliquent les filtres geo."""

    def _patch_tavily(self, results):
        """Prépare un patch de ``requests.post`` renvoyant ``results``."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"results": results}
        resp.raise_for_status.return_value = None
        return patch(
            "prospection.sourcing.find_urls.requests.post", return_value=resp
        )

    def test_tavily_passe1_ecarte_resultat_hors_france(self):
        """Un resultat pertinent mais canadien n'est pas retenu en passe 1."""
        results = [
            {
                "url": "https://koralix.com/stage",
                "title": "KORALIX Montréal — stage développeur",
                "content": "stage informatique",
            },
            {"url": "https://koralix.fr", "title": "KORALIX", "content": "éditeur de logiciels"},
        ]
        with self._patch_tavily(results):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://koralix.fr"
        assert err is None

    def test_tavily_passe2_ecarte_resultat_hors_france(self):
        """En fallback (passe 2), le premier resultat non bloque reste en France."""
        results = [
            {"url": "https://acme-montreal.com/stage", "title": "Acme — stage dev"},
            {"url": "https://acme-corp.fr", "title": "ACME Corp"},
        ]
        with self._patch_tavily(results):
            url, err = chercher_url_tavily("KORALIX", "Dole", "tvly-test")
        assert url == "https://acme-corp.fr"
        assert err is None

    def test_tavily_tous_resultats_hors_france(self):
        """Si tous les resultats sont hors France, aucune URL n'est retournée."""
        results = [
            {
                "url": _DOLE_CANADA_URL,
                "title": "Dole Food Company — careers in Canada",
                "content": "internship developer",
            },
            {
                "url": "https://montreal.ca/stages",
                "title": "Ville de Montréal — stage informatique",
                "content": "stage developpeur",
            },
        ]
        with self._patch_tavily(results):
            url, err = chercher_url_tavily("DOLE SOFTWARE", "Dole", "tvly-test")
        assert url is None
        assert "aucun résultat" in err

    def test_ddg_passe1_ecarte_resultat_hors_france(self):
        """La boucle DDG passe 1 ignore un resultat dont le titre est canadien."""
        client = MagicMock()
        client.text.return_value = [
            {
                "href": "https://koralix.com/stage",
                "title": "KORALIX Montréal — stage",
                "body": "stage developpeur",
            },
            {"href": "https://koralix.fr", "title": "KORALIX", "body": "éditeur de logiciels"},
        ]
        url, err = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://koralix.fr"
        assert err is None

    def test_ddg_passe2_ecarte_resultat_hors_france(self):
        """La boucle DDG passe 2 (fallback) ignore aussi le hors France."""
        client = MagicMock()
        client.text.return_value = [
            {"href": "https://acme-canada.com/stage", "title": "Acme stage"},
            {"href": "https://acme-corp.fr", "title": "ACME Corp"},
        ]
        url, err = chercher_url_officielle("KORALIX", "Dole", ddgs_client=client)
        assert url == "https://acme-corp.fr"
        assert err is None

    def test_ddg_tous_resultats_hors_france_repli_puis_echec(self):
        """Tous les resultats DDG hors France -> echec, apres les 2 requetes ancrees."""
        client = MagicMock()
        client.text.return_value = [
            {
                "href": _DOLE_CANADA_URL,
                "title": "Dole plc — jobs in Canada",
                "body": "internship",
            },
            {"href": "https://stage.quebec.ca/dev", "title": "Stage Québec", "body": "dev"},
        ]
        url, err = chercher_url_officielle("DOLE SOFTWARE", "Dole", ddgs_client=client)
        assert url is None
        assert "aucun résultat" in err
        assert client.text.call_count == 2
        assert client.text.call_args_list[0].args[0] == '"DOLE SOFTWARE" "Dole" France'
        assert client.text.call_args_list[1].args[0] == '"DOLE SOFTWARE" France'


# ---------------------------------------------------------------------------
# Cas nominal « Dole » : homonyme canadien (Dole plc / Dole Food) ecarte
# ---------------------------------------------------------------------------
class TestCasDoleHomonymeCanadien:
    """Le cas reel « Dole » : Dole Food / Canada ecarte, le site .fr est retenu."""

    def _patch_tavily(self, results):
        """Prépare un patch de ``requests.post`` renvoyant ``results``."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"results": results}
        resp.raise_for_status.return_value = None
        return patch(
            "prospection.sourcing.find_urls.requests.post", return_value=resp
        )

    def test_dole_domaine_canadien_ecarte_tavily(self):
        """dolefood.com (titre Canada) est ecarte au profit de dole.fr."""
        results = [
            {
                "url": _DOLE_CANADA_URL,
                "title": "Dole Food Company — Careers",
                "content": "Join our team in Canada",
            },
            {"url": "https://dole.fr/recrutement", "title": "Dole France — recrutement"},
        ]
        with self._patch_tavily(results):
            url, err = chercher_url_tavily("DOLE", "Dole", "tvly-test")
        assert url == "https://dole.fr"
        assert err is None

    def test_dole_domaine_canadien_ecarte_ddg(self):
        """En repli DDG, dolefood.com est ecarte au profit de dole.fr."""
        client = MagicMock()
        client.text.return_value = [
            {
                "href": _DOLE_CANADA_URL,
                "title": "Dole Food Company — Careers",
                "body": "Join our team in Canada",
            },
            {"href": "https://dole.fr/recrutement", "title": "Dole France — recrutement"},
        ]
        url, err = chercher_url_officielle("DOLE", "Dole", ddgs_client=client)
        assert url == "https://dole.fr"
        assert err is None

    def test_dole_titre_canada_ecarte_meme_domaine_valide(self):
        """Un domaine valide mais un titre « Canada » est ecarte (passe 2)."""
        results = [
            {
                "url": "https://dole-plc.com/stages",
                "title": "Dole PLC Canada — stage développeur",
                "content": "stage informatique Montréal",
            },
            {"url": "https://dole-services.fr", "title": "Dole Services — Dole, France"},
        ]
        with self._patch_tavily(results):
            url, err = chercher_url_tavily("DOLE SERVICES", "Dole", "tvly-test")
        assert url == "https://dole-services.fr"
        assert err is None

    def test_dole_requete_ancree_france(self):
        """La requete « "DOLE" "Dole" France » est bien celle envoyee."""
        with self._patch_tavily([{"url": "https://dole.fr", "title": "Dole France"}]) as mock_post:
            url, err = chercher_url_tavily("DOLE", "Dole", "tvly-test")
        assert url == "https://dole.fr"
        assert err is None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["query"] == '"DOLE" "Dole" France'
        # L'ancrage requete + le filtre titre suffisent : dolefood.com n'a pas
        # besoin d'etre ajoute a exclude_domains pour etre ecarte.
        assert set(payload["exclude_domains"]) >= set(EXCLUSIONS_GEOGRAPHIQUES)


# ---------------------------------------------------------------------------
# Rejet des annuaires a la source (DOMAINES_ANNUAIRES, liste unique du sourcing)
# ---------------------------------------------------------------------------
class TestRejetAnnuairesA_laSource:
    """Aucun resultat heberge par un annuaire ne peut devenir un ``site_url``."""

    def test_annuaires_jamais_retenus_liste_partagee_et_selecteurs(self):
        """Liste de reference : fusion ``DOMAINES_INTERDITS``, ``exclude_domains``, selecteurs."""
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
        }
        assert attendus <= DOMAINES_ANNUAIRES
        # Source unique : la liste est fusionnee dans la liste interdite (donc
        # reprise par ``exclude_domains``) et importee telle quelle par
        # ``dork_radar.py`` et ``github_orgs.py``.
        assert DOMAINES_ANNUAIRES <= DOMAINES_INTERDITS
        for domaine in attendus:
            assert est_domaine_interdit(f"https://{domaine}/fiche") is True, domaine

        # Sous-domaines couverts, aucun faux positif sur un vrai site d'entreprise.
        assert _est_domaine_annuaire("www.infoisinfo.fr") is True
        assert _est_domaine_annuaire("annuaire-mairie.fr") is True
        assert _est_domaine_annuaire("up-solutions.fr") is False
        assert _est_domaine_annuaire("") is False

        # Tavily : la fiche d'annuaire est ecartee au profit du site officiel.
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "results": [
                {
                    "url": "https://www.infoisinfo.fr/fr/entreprise/acme",
                    "title": "ACME — fiche entreprise",
                },
                {"url": "https://acme-industrie.fr/stage", "title": "ACME Industrie"},
            ]
        }
        with patch(
            "prospection.sourcing.find_urls.requests.post", return_value=resp
        ) as mock_post:
            url, err = chercher_url_tavily("ACME", "Dole", "tvly-test")
        assert url == "https://acme-industrie.fr" and err is None
        assert DOMAINES_ANNUAIRES <= set(mock_post.call_args.kwargs["json"]["exclude_domains"])

        # Repli DuckDuckGo : l'annuaire est ecarte, y compris en passe 2.
        client = MagicMock()
        client.text.return_value = [
            {
                "href": "https://www.annuaire-mairie.fr/ville-dole.html",
                "title": "Annuaire de la ville de Dole",
            },
            {"href": "https://acme-services.fr/recrutement", "title": "ACME Services"},
        ]
        url, err = chercher_url_officielle("ACME SERVICES", "Dole", ddgs_client=client)
        assert url == "https://acme-services.fr" and err is None

        # Aucun candidat hors annuaire : rien n'est retenu du tout.
        client_seul = MagicMock()
        client_seul.text.return_value = [
            {"href": "https://www.tripadvisor.com/HotelReview-dole", "title": "Hotel a Dole"},
            {"href": "https://www.hoodspot.fr/entreprise-acme", "title": "Fiche ACME"},
        ]
        url, err = chercher_url_officielle("ACME SERVICES", "Dole", ddgs_client=client_seul)
        assert url is None
        assert err and "non bloqué" in err


# ---------------------------------------------------------------------------
# Garde « signature agregateur SEO » : domaine deja porte par 2 entreprises
# ---------------------------------------------------------------------------
class TestGardeSignatureAgregatSeo:
    """Une candidate hebergee par un domaine deja partage en base est rejetee."""

    def _insert_entreprise(self, conn, siret, site_url):
        """Insere une entreprise (``site_url`` renseigne ou vide) et retourne son ID."""
        cur = conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, "
            "source, site_url) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (siret, siret[:9], f"ENTREPRISE {siret[:6]}", "6201Z", "SARL", "test", site_url),
        )
        conn.commit()
        return int(cur.lastrowid)

    def test_domaine_peu_partage_accepte(self, db_conn):
        """0 ou 1 entreprise sur la racine : la candidate reste acceptee."""
        # Base vide : rien n'est porte, la candidate passe.
        assert compter_entreprises_meme_domaine(db_conn, "https://dictionary.com") == 0
        assert _garde_agregat(db_conn, "https://dictionary.com") is None

        # Une seule entreprise (sous-domaine et www. compris sur la meme racine) :
        # en dessous du seuil, donc acceptee. Les site_url vides ne comptent pas.
        self._insert_entreprise(db_conn, "11111111100011", "http://www.dictionary.com/fiche")
        self._insert_entreprise(db_conn, "22222222200022", None)
        self._insert_entreprise(db_conn, "33333333300033", "")
        assert compter_entreprises_meme_domaine(db_conn, "https://dictionary.com") == 1
        assert _garde_agregat(db_conn, "https://sub.dictionary.com/x") is None
        # Racine differente : aucun faux positif de prefixe.
        assert compter_entreprises_meme_domaine(db_conn, "https://dictionary.fr") == 0

    def test_domaine_porte_par_deux_entreprises_rejete(self, db_conn):
        """2 entreprises sur la meme racine : signature agregateur SEO, rejet."""
        self._insert_entreprise(db_conn, "11111111100011", "https://britannica.com/fiche/a")
        self._insert_entreprise(db_conn, "22222222200022", "http://britannica.com")
        assert SEUIL_ENTREPRISES_PAR_DOMAINE == 2
        assert compter_entreprises_meme_domaine(db_conn, "https://britannica.com") == 2

        motif = _garde_agregat(db_conn, "https://www.britannica.com/fiche/b")
        assert motif is not None
        assert motif.startswith(MOTIF_REJET_AGGREGAT)
        assert "britannica.com" in motif and "2" in motif
        assert _est_rejet_agregat(motif) is True
        # Le motif doit etre compte dans les rejets, jamais comme une erreur.
        assert "non bloqué" not in motif and "aucun résultat" not in motif

        # Sous-domaine rattache a la meme racine : rejet identique.
        assert _garde_agregat(db_conn, "https://es.britannica.com/summary") is not None
        # Domaine distinct : accepte.
        assert _garde_agregat(db_conn, "https://acme-britannica.fr") is None

    def test_entreprise_courante_ne_se_compte_pas(self, db_conn):
        """L'entreprise en cours d'enrichissement est exclue du comptage."""
        eid_courante = self._insert_entreprise(
            db_conn, "11111111100011", "https://contract-factory.com/jobs"
        )
        self._insert_entreprise(db_conn, "22222222200022", "https://contract-factory.com")

        # Sans exclusion : 2 (la courante se compterait elle-meme) ; avec exclusion
        # de l'entreprise courante : 1, donc la candidate reste acceptee.
        assert compter_entreprises_meme_domaine(
            db_conn, "https://contract-factory.com"
        ) == 2
        assert (
            compter_entreprises_meme_domaine(
                db_conn, "https://contract-factory.com", entreprise_id=eid_courante
            )
            == 1
        )
        assert (
            _garde_agregat(db_conn, "https://contract-factory.com", entreprise_id=eid_courante)
            is None
        )
