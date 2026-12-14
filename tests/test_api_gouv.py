"""Tests unitaires pour prospection.sourcing.api_gouv.

Tests de la fonction ``normaliser_naf`` (pure, sans accès réseau), du filtre
des personnes physiques (nature juridique 1000) et du dedoublonnage par SIREN
(les 9 premiers chiffres du SIRET), et de la logique de collecte
``run_sourcing`` (base SQLite temporaire + mock de ``fetch_page``).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from prospection.sourcing import api_gouv
from prospection.sourcing.api_gouv import (
    LIBELLES_PERSONNE_PHYSIQUE,
    NATURES_PERSONNE_PHYSIQUE,
    NATURE_JURIDIQUE_MAP,
    PAGES_SANS_NOUVEAUTE_MAX,
    extraire_etablissements,
    inserer_prospect,
    normaliser_naf,
    run_sourcing,
    upsert_entreprise,
)


# ---------------------------------------------------------------------------
# Tests de normaliser_naf (purs, sans accès réseau)
# ---------------------------------------------------------------------------
class TestNormaliserNaf:
    """Tests de la fonction normaliser_naf."""

    def test_format_compact(self):
        """Format compact 6201Z -> 62.01Z."""
        assert normaliser_naf("6201Z") == "62.01Z"

    def test_format_deja_avec_point(self):
        """Un code avec point est retourne tel quel."""
        assert normaliser_naf("62.01Z") == "62.01Z"

    def test_format_deja_avec_point_minuscules(self):
        """Le code est normalise en majuscules."""
        assert normaliser_naf("62.01z") == "62.01Z"

    def test_format_compact_minuscules(self):
        """Le code est normalise en majuscules."""
        assert normaliser_naf("6201z") == "62.01Z"

    def test_avec_espaces(self):
        """Les espaces sont retires par strip()."""
        assert normaliser_naf("  6201Z  ") == "62.01Z"

    def test_code_court_non_modifie(self):
        """Un code court (< 5 chars) sans point est retourne tel quel."""
        assert normaliser_naf("6201") == "6201"
        assert normaliser_naf("62Z") == "62Z"

    def test_code_sans_chiffres_debut(self):
        """Un code ne commencant pas par 2 chiffres est retourne tel quel."""
        assert normaliser_naf("ABCDZ") == "ABCDZ"

    def test_code_vide(self):
        assert normaliser_naf("") == ""

    def test_code_none(self):
        """None n'est pas accepte (la fonction attend str)."""
        try:
            normaliser_naf(None)  # type: ignore
            assert False, "Devrait lever TypeError"
        except (AttributeError, TypeError):
            pass

    def test_format_5_chars(self):
        """Un code de 5+ chars commencant par 2 chiffres est normalise."""
        assert normaliser_naf("6202A") == "62.02A"

    def test_format_6_chars(self):
        """Un code de 6 chars commencant par 2 chiffres est normalise."""
        assert normaliser_naf("6203Z") == "62.03Z"

    def test_format_4_chars_avec_point(self):
        """Un code de 4 chars avec point est retourne tel quel."""
        assert normaliser_naf("62.0") == "62.0"

    def test_tous_codes_naf_config(self):
        """Tous les codes NAF du config.toml sont correctement normalisables."""
        codes = ["6201Z", "6202A", "6202B", "6203Z", "6209Z", "6311Z"]
        for code in codes:
            result = normaliser_naf(code)
            assert "." in result, f"{code} devrait contenir un point apres normalisation"
            assert result[2] == ".", f"{code} devrait avoir un point en position 2"
            assert result.endswith("Z") or result.endswith("A") or result.endswith("B"), (
                f"{code} devrait se terminer par une lettre"
            )


# ---------------------------------------------------------------------------
# Tests de la constante PAGES_SANS_NOUVEAUTE_MAX
# ---------------------------------------------------------------------------
class TestConstantes:
    """Tests des constantes du module."""

    def test_pages_sans_nouveaute_max(self):
        """PAGES_SANS_NOUVEAUTE_MAX doit etre 3 (max 3 pages consecutives sans nouveaute)."""
        assert PAGES_SANS_NOUVEAUTE_MAX == 3


# ---------------------------------------------------------------------------
# Tests de upsert_entreprise et inserer_prospect (base temporaire)
# ---------------------------------------------------------------------------
class TestUpsertEtProspect:
    """Tests de upsert_entreprise et inserer_prospect (base temporaire)."""

    def _make_etab(self, siret: str = "12345678900012") -> dict:
        """Crée un dict établissement normalisé pour les tests."""
        return {
            "siret": siret,
            "siren": "123456789",
            "nom": "TEST ENTREPRISE SARL",
            "code_naf": "6201Z",
            "type_entreprise": "SARL",
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "ville": "Dole",
            "departement": "39",
            "telephone": None,
            "site_url": None,
            "source": "api_gouv",
        }

    def test_upsert_nouvelle_entreprise(self, db_conn):
        """upsert_entreprise insère une nouvelle entreprise et retourne (id, True)."""
        etab = self._make_etab()
        eid, is_new = upsert_entreprise(db_conn, etab)
        assert is_new is True
        assert eid > 0
        db_conn.commit()

    def test_upsert_doublon_retourne_false(self, db_conn):
        """upsert_entreprise retourne (id, False) pour un doublon (même SIRET)."""
        etab = self._make_etab()
        eid1, is_new1 = upsert_entreprise(db_conn, etab)
        assert is_new1 is True
        db_conn.commit()
        eid2, is_new2 = upsert_entreprise(db_conn, etab)
        assert is_new2 is False
        assert eid1 == eid2
        db_conn.commit()

    def test_inserer_prospect_nouveau(self, db_conn):
        """inserer_prospect crée un prospect NOUVEAU et retourne True."""
        etab = self._make_etab()
        eid, _ = upsert_entreprise(db_conn, etab)
        db_conn.commit()
        created = inserer_prospect(db_conn, eid)
        assert created is True
        row = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (eid,)
        ).fetchone()
        assert row["statut"] == "NOUVEAU"
        db_conn.commit()

    def test_inserer_prospect_idempotent(self, db_conn):
        """inserer_prospect est idempotent : retourne False si un prospect existe déjà."""
        etab = self._make_etab()
        eid, _ = upsert_entreprise(db_conn, etab)
        db_conn.commit()
        created1 = inserer_prospect(db_conn, eid)
        assert created1 is True
        created2 = inserer_prospect(db_conn, eid)
        assert created2 is False
        # Un seul prospect
        rows = db_conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = ?", (eid,)
        ).fetchone()
        assert rows["n"] == 1
        db_conn.commit()

    def test_inserer_prospect_apres_doublon(self, db_conn):
        """inserer_prospect est appelé même pour les doublons (entreprise existante)."""
        etab = self._make_etab()
        # Premier insert
        eid1, is_new1 = upsert_entreprise(db_conn, etab)
        inserer_prospect(db_conn, eid1)
        db_conn.commit()
        # Doublon : même SIRET
        eid2, is_new2 = upsert_entreprise(db_conn, etab)
        assert is_new2 is False
        assert eid1 == eid2
        # inserer_prospect sur le doublon : idempotent, ne crée pas de doublon
        created = inserer_prospect(db_conn, eid2)
        assert created is False
        rows = db_conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = ?", (eid2,)
        ).fetchone()
        assert rows["n"] == 1
        db_conn.commit()


# ---------------------------------------------------------------------------
# Filtre personne physique + dedoublonnage par SIREN (rejet a la source)
# ---------------------------------------------------------------------------
class TestFiltreNatureEtDedupSiren:
    """Filtre des personnes physiques et dedoublonnage par unite legale."""

    def _make_etab_api(
        self,
        siret: str,
        etat_administratif: str = "A",
        departement: str = "39",
    ) -> dict:
        """Crée un établissement brut tel que renvoyé par l'API."""
        return {
            "siret": siret,
            "etat_administratif": etat_administratif,
            "activite_principale": "62.01Z",
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "libelle_commune": "Dole",
            "departement": departement,
        }

    def _make_unite(
        self,
        sirets: list[str],
        nom: str = "UP-SOLUTIONS",
        nature_juridique: str = "5710",
        siren: str | None = ...,
    ) -> dict:
        """Crée une unité légale API avec un ou plusieurs établissements actifs.

        ``siren=...`` : dérive du premier SIRET (comportement réel de l'API) ;
        ``siren=None`` : force l'absence de SIRET dans le payload.
        """
        siren_val = sirets[0][:9] if siren is ... else siren
        return {
            "nom_complet": nom,
            "siren": siren_val,
            "nature_juridique": nature_juridique,
            "activite_principale": "62.01Z",
            "matching_etablissements": [self._make_etab_api(s) for s in sirets],
            "siege": self._make_etab_api(sirets[0]),
        }

    def test_entrepreneur_individuel_rejete_a_la_source(self):
        """Un etablissement en nature juridique 1000 (EI) est rejete sans insertion."""
        unite = self._make_unite(
            ["12345678900011"], nom="MON ACTIVITE", nature_juridique="1000"
        )
        assert extraire_etablissements(unite, "39") == []

    @pytest.mark.parametrize(
        "nature",
        ["1000", " 1000 ", "1000\n", " 1000", "1000 "],
    )
    def test_nature_personne_physique_rejetee_quel_que_soit_le_formatage(self, nature):
        """Le code 1000 est rejete meme avec des espaces/retours autour (strip)."""
        unite = self._make_unite(
            ["12345678900011", "12345678900029"],
            nom="MON ACTIVITE",
            nature_juridique=nature,
        )
        assert extraire_etablissements(unite, "39") == [], (
            f"nature={nature!r} devrait etre rejetee comme personne physique"
        )

    def test_siege_seul_en_personne_physique_est_aussi_rejete(self):
        """Le rejet precede la lecture des etablissements : le siege EI passe pas."""
        unite = self._make_unite(["12345678900011"], nature_juridique="1000")
        # Pas de matching_etablissements : seul le siege actif reste candidat.
        unite["matching_etablissements"] = []
        assert extraire_etablissements(unite, "39") == []

    @pytest.mark.parametrize("payload", ["cle_absente", "none", "vide"])
    def test_nature_absente_ou_none_n_est_pas_prise_pour_un_ei(self, db_conn, payload):
        """None / cle absente / chaine vide : pas de crash, et aucun libelle EI."""
        unite = self._make_unite(["12345678900011"], nature_juridique="5710")
        if payload == "cle_absente":
            unite.pop("nature_juridique", None)
        elif payload == "none":
            unite["nature_juridique"] = None
        else:
            unite["nature_juridique"] = ""

        etabs = extraire_etablissements(unite, "39")

        # Une nature inconnue n'est pas une personne physique : l'etablissement
        # est conserve (on ne rejette que les codes de NATURES_PERSONNE_PHYSIQUE).
        assert len(etabs) == 1
        assert etabs[0]["type_entreprise"] not in LIBELLES_PERSONNE_PHYSIQUE
        # Le garde-fou d'insertion ne se declenche donc pas : insertion normale.
        eid, is_new = upsert_entreprise(db_conn, etabs[0])
        assert is_new is True
        assert eid > 0
        db_conn.commit()

    def test_nature_none_ne_genere_pas_le_libelle_entrepreneur_individuel(self):
        """Cle presente avec valeur None : jamais le libelle EI (garde-fou ``or ""``)."""
        # Le payload de l'API peut porter ``nature_juridique: null``. Si la
        # normalisation produisait le libelle « Entrepreneur individuel », le
        # garde-fou d'insertion refuserait a tort une personne morale.
        unite = self._make_unite(["12345678900011"], nature_juridique=None)
        etabs = extraire_etablissements(unite, "39")
        assert len(etabs) == 1
        libelle_ei = NATURE_JURIDIQUE_MAP["1000"]
        assert etabs[0]["type_entreprise"] != libelle_ei
        assert etabs[0]["type_entreprise"] not in LIBELLES_PERSONNE_PHYSIQUE

    def test_siren_identique_un_seul_etablissement_retenu(self):
        """Deux etablissements actifs du meme SIREN -> un seul retenu (cas UP-SOLUTIONS)."""
        unite = self._make_unite(["81420955700015", "81420955700023"])
        etabs = extraire_etablissements(unite, "39")
        assert len(etabs) == 1, f"attendu 1 etablissement, obtenu {len(etabs)}"
        assert etabs[0]["siret"] == "81420955700015"
        assert etabs[0]["siren"] == "814209557"

    def test_siren_absent_derive_du_siret(self):
        """Sans SIRET dans le payload, le SIREN est derive des 9 premiers caracteres."""
        unite = self._make_unite(
            ["98765432100017", "98765432100025"], siren=None
        )
        etabs = extraire_etablissements(unite, "39")
        assert len(etabs) == 1
        assert etabs[0]["siren"] == "987654321"

    def test_upsert_siren_deja_present_ne_cree_pas_de_ligne(self, db_conn):
        """Meme SIREN sous un SIRET different -> id existant, False, aucune ligne en plus."""
        premier = {
            "siret": "81420955700015",
            "siren": "814209557",
            "nom": "UP-SOLUTIONS",
            "code_naf": "6201Z",
            "type_entreprise": "SAS",
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "ville": "Dole",
            "departement": "39",
            "telephone": None,
            "site_url": "https://up-solutions.fr",
            "source": "api_gouv",
        }
        second = dict(premier, siret="81420955700023", site_url=None)

        eid1, is_new1 = upsert_entreprise(db_conn, premier)
        db_conn.commit()
        eid2, is_new2 = upsert_entreprise(db_conn, second)
        db_conn.commit()

        assert is_new1 is True
        assert is_new2 is False
        assert eid2 == eid1
        rows = db_conn.execute(
            "SELECT COUNT(*) AS n FROM entreprises WHERE siren = ?",
            ("814209557",),
        ).fetchone()
        assert rows["n"] == 1, f"attendu 1 entreprise, obtenu {rows['n']}"
        # La ligne existante n'est jamais ecrasee (site_url conserve).
        ligne = db_conn.execute(
            "SELECT siret, site_url FROM entreprises WHERE id = ?", (eid1,)
        ).fetchone()
        assert ligne["siret"] == "81420955700015"
        assert ligne["site_url"] == "https://up-solutions.fr"

    def _make_etab_insert(
        self,
        siret: str,
        siren: str | None = None,
        type_entreprise: str = "SAS",
        nature_juridique: str | None = None,
    ) -> dict:
        """Dict établissement au format produit par ``_normaliser_etab``."""
        etab = {
            "siret": siret,
            "siren": siren or siret[:9],
            "nom": "TEST MORALE",
            "code_naf": "6201Z",
            "type_entreprise": type_entreprise,
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "ville": "Dole",
            "departement": "39",
            "telephone": None,
            "site_url": None,
            "source": "api_gouv",
        }
        if nature_juridique is not None:
            etab["nature_juridique"] = nature_juridique
        return etab

    def _compter(self, db_conn, table: str) -> int:
        """Compte les lignes d'une table (vérifie qu'aucune insertion n'a eu lieu)."""
        return int(db_conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

    def test_upsert_refuse_nature_personne_physique(self, db_conn):
        """nature_juridique=1000 -> ValueError, aucune entreprise ni prospect inséré."""
        etab = self._make_etab_insert("70000000100011", nature_juridique="1000")
        with pytest.raises(ValueError, match="Entrepreneur individuel"):
            upsert_entreprise(db_conn, etab)
        assert self._compter(db_conn, "entreprises") == 0
        assert self._compter(db_conn, "prospects") == 0

    def test_upsert_refuse_libelle_entrepreneur_individuel(self, db_conn):
        """Sans code mais avec le libellé EI en type_entreprise -> ValueError aussi."""
        etab = self._make_etab_insert(
            "70000000200019", type_entreprise="Entrepreneur individuel"
        )
        with pytest.raises(ValueError, match="Entrepreneur individuel"):
            upsert_entreprise(db_conn, etab)
        assert self._compter(db_conn, "entreprises") == 0
        assert self._compter(db_conn, "prospects") == 0

    def test_upsert_refuse_un_ei_qui_contournerait_le_filtre_source(
        self, db_conn, monkeypatch
    ):
        """Garde-fou d'insertion : un EI passé en direct est refusé même si le
        filtre de ``extraire_etablissements`` était désactivé (régression)."""
        monkeypatch.setattr(api_gouv, "NATURES_PERSONNE_PHYSIQUE", frozenset())
        unite = self._make_unite(["70000000300027"], nature_juridique="1000")
        etabs = extraire_etablissements(unite, "39")
        assert len(etabs) == 1, "le filtre source est neutralisé par monkeypatch"
        assert etabs[0]["type_entreprise"] == "Entrepreneur individuel"
        with pytest.raises(ValueError, match="Entrepreneur individuel"):
            upsert_entreprise(db_conn, etabs[0])
        assert self._compter(db_conn, "entreprises") == 0

    @pytest.mark.parametrize(
        "type_entreprise", ["SAS", "SARL", "SASU", "SA", "SNC", "SCOP"]
    )
    def test_upsert_accepte_toujours_les_formes_sociales(self, db_conn, type_entreprise):
        """Non-régression : les personnes morales classiques restent insérées."""
        etab = self._make_etab_insert(
            "70000000400035", type_entreprise=type_entreprise, nature_juridique="5710"
        )
        eid, is_new = upsert_entreprise(db_conn, etab)
        assert is_new is True
        assert eid > 0
        assert inserer_prospect(db_conn, eid) is True
        db_conn.commit()
        assert self._compter(db_conn, "entreprises") == 1
        assert self._compter(db_conn, "prospects") == 1

    def test_dedup_siren_deux_siret_un_seul_prospect(self, db_conn):
        """Deux SIRET d'un meme SIREN -> 1 entreprise, 1 prospect, 2e = doublon."""
        premier = self._make_etab_insert("81420955700015", type_entreprise="SAS")
        second = self._make_etab_insert("81420955700023", type_entreprise="SAS")

        eid1, is_new1 = upsert_entreprise(db_conn, premier)
        inserer_prospect(db_conn, eid1)
        db_conn.commit()

        eid2, is_new2 = upsert_entreprise(db_conn, second)
        inserer_prospect(db_conn, eid2)
        db_conn.commit()

        assert is_new1 is True
        assert is_new2 is False, "le second SIRET doit etre compte comme doublon"
        assert eid1 == eid2
        assert self._compter(db_conn, "entreprises") == 1
        assert self._compter(db_conn, "prospects") == 1

    def test_carte_personne_physique_sans_forme_sociale(self):
        """NATURES_PERSONNE_PHYSIQUE ne contient que des codes de personne physique."""
        assert "1000" in NATURES_PERSONNE_PHYSIQUE
        codes_sociaux = {
            "5379", "5389", "5498", "5499",  # SARL
            "5599",  # SA
            "5710", "5720",  # SAS
            "5758", "5759",  # SASU
            "6533", "6534", "6538", "6543", "6544",  # SNC, SCS, SCA, SCOP
        }
        assert not (NATURES_PERSONNE_PHYSIQUE & codes_sociaux)
        assert NATURES_PERSONNE_PHYSIQUE <= set(NATURE_JURIDIQUE_MAP)


# ---------------------------------------------------------------------------
# Tests de run_sourcing (mock de fetch_page, base temporaire)
# ---------------------------------------------------------------------------
class TestRunSourcing:
    """Tests de run_sourcing avec mock de fetch_page et base temporaire."""

    def _make_cfg_mock(self, initialized_db, tmp_path):
        """Crée un mock de config pointant vers la base temporaire."""
        cfg_mock = MagicMock()
        cfg_mock.db_path = Path(initialized_db)
        cfg_mock.data_dir = tmp_path / "data"
        cfg_mock.data_dir.mkdir(parents=True, exist_ok=True)
        cfg_mock.geographie.departements = ["39"]
        cfg_mock.sourcing.codes_naf = ["6201Z"]
        cfg_mock.sourcing.page_sleep_sec = 0.0
        return cfg_mock

    def _make_result(
        self,
        siret: str,
        nom: str = "TEST SARL",
        nature_juridique: str = "5710",
    ) -> dict:
        """Crée un résultat API (un établissement actif dans le département 39).

        ``nature_juridique`` vaut ``"5710"`` (SAS) par defaut : les tests existants
        ne sont pas affectes, on peut le surcharger pour tester le filtre EI.
        """
        return {
            "nom_complet": nom,
            "siren": siret[:9],
            "nature_juridique": nature_juridique,
            "activite_principale": "62.01Z",
            "matching_etablissements": [
                {
                    "siret": siret,
                    "etat_administratif": "A",
                    "activite_principale": "62.01Z",
                    "adresse": "1 rue Test",
                    "code_postal": "39000",
                    "libelle_commune": "Dole",
                    "departement": "39",
                }
            ],
            "siege": {
                "siret": siret,
                "etat_administratif": "A",
                "activite_principale": "62.01Z",
                "adresse": "1 rue Test",
                "code_postal": "39000",
                "libelle_commune": "Dole",
                "departement": "39",
            },
        }

    def _make_page(
        self,
        results: list,
        total_results: int | None = None,
        total_pages: int = 1,
    ) -> dict:
        """Crée une page de résultats API."""
        if total_results is None:
            total_results = len(results)
        return {
            "results": results,
            "total_results": total_results,
            "total_pages": total_pages,
            "page": 1,
            "per_page": 25,
        }

    def test_limite_sur_inserees_non_traitees(self, initialized_db, tmp_path):
        """La limite porte sur les entreprises insérées (inserees), pas traitées."""
        # 3 entreprises différentes -> 3 insérées. Chaque unite legale a son
        # propre SIREN (les 9 premiers caracteres du SIRET) : un SIREN deja en
        # base sous un autre SIRET serait desormais rejete comme doublon.
        results = [
            self._make_result("12345670100011", "ENTREPRISE A"),
            self._make_result("12345670200012", "ENTREPRISE B"),
            self._make_result("12345670300013", "ENTREPRISE C"),
            self._make_result("12345670400014", "ENTREPRISE D"),
            self._make_result("12345670500015", "ENTREPRISE E"),
        ]
        page = self._make_page(results)

        call_count = 0

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            nonlocal call_count
            call_count += 1
            return page

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=3,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        assert stats["inserees"] == 3, f"attendu 3 insérées, obtenu {stats['inserees']}"
        assert stats["traitees"] >= 3, f"traitees devrait être >= 3, obtenu {stats['traitees']}"
        assert stats["doublons"] == 0

    def test_doublons_ne_arretent_pas_la_collecte(self, initialized_db, tmp_path):
        """Une page de doublons ne coupe pas toute la collecte : on continue."""
        # Page 1 : 2 nouveaux établissements (deux unités légales distinctes)
        page1_results = [
            self._make_result("11111110100011", "ENTREPRISE A"),
            self._make_result("11111110200012", "ENTREPRISE B"),
        ]
        # total_pages=4 pour que la collecte continue après la page 1
        page1 = self._make_page(page1_results, total_results=10, total_pages=4)

        # Pages 2, 3, 4 : 0 nouveaux (doublons de la page 1)
        page_vide = self._make_page(page1_results, total_results=10, total_pages=4)

        pages = [page1, page_vide, page_vide, page_vide]
        call_idx = 0

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            nonlocal call_idx
            idx = min(call_idx, len(pages) - 1)
            call_idx += 1
            return pages[idx]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        # On doit avoir inséré 2 entreprises (les 2 de la page 1)
        assert stats["inserees"] == 2, f"attendu 2 insérées, obtenu {stats['inserees']}"
        # On doit avoir traité plus que 2 (doublons inclus)
        assert stats["traitees"] > 2, f"traitees devrait être > 2, obtenu {stats['traitees']}"
        # On doit avoir des doublons
        assert stats["doublons"] > 0, f"doublons devrait être > 0, obtenu {stats['doublons']}"
        # On ne doit pas avoir arrêté après la première page de doublons
        # (la collecte a continué sur les pages 2, 3, 4 puis s'est arrêtée
        # après 3 pages consécutives sans nouveauté)
        assert stats["pages"] >= 2, f"pages devrait être >= 2, obtenu {stats['pages']}"

    def test_trois_pages_sans_nouveaute_passe_au_couple_suivant(self, initialized_db, tmp_path):
        """3 pages consécutives sans nouveauté -> passage au couple suivant."""
        # Couple 1 (dep=39, naf=6201Z) : page 1 avec 1 nouveau, puis 3 pages de doublons
        couple1_page1 = self._make_page(
            [self._make_result("22222222200011", "ENTREPRISE COUPLE1")],
            total_results=10,
            total_pages=4,
        )
        couple1_doublon = self._make_page(
            [self._make_result("22222222200011", "ENTREPRISE COUPLE1")],
            total_results=10,
            total_pages=4,
        )

        # Couple 2 (dep=39, naf=6202A) : page 1 avec 1 nouveau
        couple2_page1 = self._make_page(
            [self._make_result("33333333300021", "ENTREPRISE COUPLE2")],
            total_results=5,
        )

        # Simuler fetch_page : retourne les pages dans l'ordre
        # Couple 1 : page 1 (nouveau), page 2 (doublon), page 3 (doublon), page 4 (doublon)
        # -> 3 pages consécutives sans nouveauté -> passage au couple 2
        # Couple 2 : page 1 (nouveau)
        pages = [
            couple1_page1,  # couple 1, page 1 (1 nouveau)
            couple1_doublon,  # couple 1, page 2 (0 nouveau)
            couple1_doublon,  # couple 1, page 3 (0 nouveau)
            couple1_doublon,  # couple 1, page 4 (0 nouveau) -> 3 sans nouveauté
            couple2_page1,  # couple 2, page 1 (1 nouveau)
        ]
        call_idx = 0

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            nonlocal call_idx
            idx = min(call_idx, len(pages) - 1)
            call_idx += 1
            return pages[idx]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z", "6202A"],
                page_sleep_sec=0,
            )

        # 2 entreprises insérées (1 par couple)
        assert stats["inserees"] == 2, f"attendu 2 insérées, obtenu {stats['inserees']}"
        # 2 combinaisons traitées
        assert stats["combinaisons"] == 2, f"attendu 2 combinaisons, obtenu {stats['combinaisons']}"
        # Au moins 4 pages téléchargées (couple 1: 4 pages, couple 2: 1 page)
        assert stats["pages"] >= 4, f"pages devrait être >= 4, obtenu {stats['pages']}"

    def test_inserer_prospect_pour_doublons(self, initialized_db, tmp_path):
        """inserer_prospect est appelé même pour les doublons (entreprise existante)."""
        # Pré-insérer une entreprise sans prospect
        from prospection.db import connect

        conn = connect(initialized_db)
        conn.execute(
            "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("99999999900099", "999999999", "DOUBLON TEST", "6201Z", "SARL", "api_gouv"),
        )
        conn.commit()
        # Vérifier qu'il n'y a pas de prospect
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = (SELECT id FROM entreprises WHERE siret = ?)",
            ("99999999900099",),
        ).fetchone()
        assert row["n"] == 0
        conn.close()

        # Page avec le doublon (même SIRET)
        page = self._make_page(
            [self._make_result("99999999900099", "DOUBLON TEST")],
            total_results=1,
        )

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            return page

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=5,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        # L'entreprise est un doublon (0 insérée)
        assert stats["inserees"] == 0
        assert stats["doublons"] >= 1
        # Mais un prospect NOUVEAU a été créé (inserer_prospect appelé pour le doublon)
        assert stats["prospects_crees"] >= 1, (
            f"prospects_crees devrait être >= 1, obtenu {stats['prospects_crees']}"
        )
        # Vérifier en base
        conn = connect(initialized_db)
        row = conn.execute(
            "SELECT p.statut FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id "
            "WHERE e.siret = ?",
            ("99999999900099",),
        ).fetchone()
        assert row is not None, "un prospect devrait exister pour le doublon"
        assert row["statut"] == "NOUVEAU"
        conn.close()

    def test_prospects_nouveau_sans_url_compteur(self, initialized_db, tmp_path):
        """Le compteur prospects_nouveau_sans_url est correct."""
        from prospection.db import connect

        conn = connect(initialized_db)
        # Insérer 2 entreprises sans site_url avec prospect NOUVEAU
        for i in range(2):
            conn.execute(
                "INSERT INTO entreprises (siret, siren, nom, code_naf, type_entreprise, source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (f"55555550{i}0001{i}", f"55555550{i}", f"ENTREPRISE {i}", "6201Z", "SARL", "test"),
            )
            eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO prospects (entreprise_id, statut) VALUES (?, 'NOUVEAU')",
                (eid,),
            )
        conn.commit()

        # Page vide (aucun résultat) -> 0 insérée, 0 traitée
        page_vide = self._make_page([], total_results=0)

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            return page_vide

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        # Aucune entreprise insérée (page vide)
        assert stats["inserees"] == 0
        # Mais le compteur prospects_nouveau_sans_url doit être 2
        assert stats["prospects_nouveau_sans_url"] == 2, (
            f"attendu 2 prospects NOUVEAU sans site_url, obtenu {stats['prospects_nouveau_sans_url']}"
        )
        conn.close()

    def test_page_vide_arret_combinaison(self, initialized_db, tmp_path):
        """Une page vide (0 établissement) arrête la combinaison mais pas la collecte."""
        page_vide = self._make_page([], total_results=0)
        page_pleine = self._make_page(
            [self._make_result("77777777700071", "ENTREPRISE PLEINE")],
            total_results=1,
        )

        # Couple 1 : page vide -> arrêt de la combinaison
        # Couple 2 : page pleine -> 1 insérée
        pages = [page_vide, page_pleine]
        call_idx = 0

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            nonlocal call_idx
            idx = min(call_idx, len(pages) - 1)
            call_idx += 1
            return pages[idx]

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch("prospection.sourcing.api_gouv.get_config", return_value=cfg_mock), \
             patch("prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page):
            stats = run_sourcing(
                limit=5,
                departements=["39"],
                codes_naf=["6201Z", "6202A"],
                page_sleep_sec=0,
            )

        # 1 entreprise insérée (couple 2)
        assert stats["inserees"] == 1, f"attendu 1 insérée, obtenu {stats['inserees']}"
        assert stats["combinaisons"] == 2

    def _make_result_siren(
        self,
        siret: str,
        siren: str,
        nom: str = "UP-SOLUTIONS",
        nature_juridique: str = "5710",
    ) -> dict:
        """Résultat API dont le SIRET est indépendant des 9 premiers du SIRET.

        Reproduit un etablissement secondaire : l'API peut decrire la meme unite
        legale sur une autre page, avec un SIRET different du siege.
        """
        etab = {
            "siret": siret,
            "etat_administratif": "A",
            "activite_principale": "62.01Z",
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "libelle_commune": "Dole",
            "departement": "39",
        }
        return {
            "nom_complet": nom,
            "siren": siren,
            "nature_juridique": nature_juridique,
            "activite_principale": "62.01Z",
            "matching_etablissements": [etab],
            "siege": etab,
        }

    def test_dedup_siren_en_memoire_ne_cree_pas_de_prospect_secondaire(
        self, initialized_db, tmp_path
    ):
        """Set mémoire du run : un 2e SIRET du même SIREN ne passe ni upsert ni prospect."""
        from prospection.db import connect

        page1 = self._make_page(
            [self._make_result_siren("81420955700015", "814209557")],
            total_results=2,
            total_pages=2,
        )
        page2 = self._make_page(
            [self._make_result_siren("81420955700023", "814209557")],
            total_results=2,
            total_pages=2,
        )
        pages = {1: page1, 2: page2}

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            return pages.get(page_num, self._make_page([], total_results=0))

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch(
            "prospection.sourcing.api_gouv.get_config", return_value=cfg_mock
        ), patch(
            "prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page
        ), patch(
            "prospection.sourcing.api_gouv.upsert_entreprise",
            wraps=api_gouv.upsert_entreprise,
        ) as mock_upsert, patch(
            "prospection.sourcing.api_gouv.inserer_prospect",
            wraps=api_gouv.inserer_prospect,
        ) as mock_prospect:
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        assert mock_upsert.call_count == 1, (
            f"upsert_entreprise ne doit etre appele qu'une fois, "
            f"obtenu {mock_upsert.call_count}"
        )
        assert mock_prospect.call_count == 1, (
            f"inserer_prospect ne doit pas etre appele pour l'etablissement "
            f"secondaire, obtenu {mock_prospect.call_count}"
        )
        assert stats["inserees"] == 1
        assert stats["doublons"] >= 1, "le 2e SIRET doit etre compte comme doublon"
        assert stats["prospects_crees"] == 1

        conn = connect(initialized_db)
        n_ent = conn.execute(
            "SELECT COUNT(*) AS n FROM entreprises WHERE siren = ?", ("814209557",)
        ).fetchone()["n"]
        n_pros = conn.execute(
            "SELECT COUNT(*) AS n FROM prospects p "
            "JOIN entreprises e ON e.id = p.entreprise_id "
            "WHERE e.siren = ?",
            ("814209557",),
        ).fetchone()["n"]
        conn.close()
        assert n_ent == 1, f"attendu 1 entreprise, obtenu {n_ent}"
        assert n_pros == 1, f"attendu 1 prospect, obtenu {n_pros}"

    def test_dedup_siren_deux_unites_meme_page_une_seule_insertion(
        self, initialized_db, tmp_path
    ):
        """Deux unites legales d'un meme SIREN sur la meme page -> 1 insertion."""
        from prospection.db import connect

        page = self._make_page(
            [
                self._make_result_siren("86310542000018", "863105420", nom="GROUPE A"),
                self._make_result_siren("86310542000026", "863105420", nom="GROUPE A"),
            ],
            total_results=2,
        )

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            return page

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch(
            "prospection.sourcing.api_gouv.get_config", return_value=cfg_mock
        ), patch(
            "prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page
        ), patch(
            "prospection.sourcing.api_gouv.inserer_prospect",
            wraps=api_gouv.inserer_prospect,
        ) as mock_prospect:
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        assert stats["inserees"] == 1, f"attendu 1 insérée, obtenu {stats['inserees']}"
        assert stats["doublons"] >= 1
        assert mock_prospect.call_count == 1, (
            f"inserer_prospect ne doit pas etre appele pour le doublon SIREN, "
            f"obtenu {mock_prospect.call_count}"
        )

        conn = connect(initialized_db)
        ligne = conn.execute(
            "SELECT COUNT(*) AS n FROM entreprises WHERE siren = ?", ("863105420",)
        ).fetchone()
        conn.close()
        assert ligne["n"] == 1

    def test_run_rejette_les_unites_personne_physique(self, initialized_db, tmp_path):
        """Un run mixte EI + personne morale n'insère que la personne morale."""
        from prospection.db import connect

        page = self._make_page(
            [
                self._make_result("44444444400011", "ELISE DUPONT", nature_juridique="1000"),
                self._make_result("44444444500029", "KARIM B", nature_juridique="1000"),
                self._make_result("44444444600037", "SAS TECH 39", nature_juridique="5710"),
            ],
            total_results=3,
        )

        def fake_fetch_page(session, dep, naf_api, page_num, per_page=25):
            return page

        cfg_mock = self._make_cfg_mock(initialized_db, tmp_path)
        with patch(
            "prospection.sourcing.api_gouv.get_config", return_value=cfg_mock
        ), patch(
            "prospection.sourcing.api_gouv.fetch_page", side_effect=fake_fetch_page
        ):
            stats = run_sourcing(
                limit=10,
                departements=["39"],
                codes_naf=["6201Z"],
                page_sleep_sec=0,
            )

        assert stats["inserees"] == 1, (
            f"seule la personne morale devrait être insérée, obtenu {stats['inserees']}"
        )
        conn = connect(initialized_db)
        nom = conn.execute(
            "SELECT nom FROM entreprises ORDER BY id LIMIT 1"
        ).fetchone()["nom"]
        n_ei = conn.execute(
            "SELECT COUNT(*) AS n FROM entreprises WHERE type_entreprise = ?",
            ("Entrepreneur individuel",),
        ).fetchone()["n"]
        conn.close()
        assert nom == "SAS TECH 39"
        assert n_ei == 0


# ---------------------------------------------------------------------------
# Filtre PME : rejet des etablissements de grands groupes (tranche d'effectif)
# ---------------------------------------------------------------------------
class TestFiltreTrancheEffectif:
    """Filtre des tranches INSEE 41/42/51/52 (500 salaries et plus), sans reseau."""

    def _make_etab(
        self,
        siret: str,
        tranche: object = ...,
        departement: str = "39",
    ) -> dict:
        """Etablissement brut API actif, tranche d'effectif configurable.

        ``tranche=...`` : cle absente du payload ; toute autre valeur est ecrite
        telle quelle (``None`` ou ``""`` inclus) pour reproduire l'API.
        """
        etab = {
            "siret": siret,
            "etat_administratif": "A",
            "activite_principale": "62.01Z",
            "adresse": "1 rue Test",
            "code_postal": "39000",
            "libelle_commune": "Dole",
            "departement": departement,
        }
        if tranche is not ...:
            etab["tranche_effectif_salarie"] = tranche
        return etab

    def _make_unite(self, etabs: list[dict], nom: str = "TEST PME") -> dict:
        """Unite legale API : matching_etablissements + siege = premier etab."""
        return {
            "nom_complet": nom,
            "siren": etabs[0]["siret"][:9] if etabs else None,
            "nature_juridique": "5710",
            "activite_principale": "62.01Z",
            "matching_etablissements": etabs,
            "siege": etabs[0] if etabs else {},
        }

    def test_tranche_pme_conservee(self):
        """Tranche '12' (10-19 salaries) : l'etablissement est garde."""
        unite = self._make_unite([self._make_etab("12345678900012", tranche="12")])
        etabs = extraire_etablissements(unite, "39")
        assert [e["siret"] for e in etabs] == ["12345678900012"]

    def test_tranche_grand_groupe_rejetee(self):
        """Tranche '51' (2000-4999) : rejet du secondaire et du siege."""
        # Siege = meme etablissement '51' : les deux branches sont testees.
        unite = self._make_unite([self._make_etab("98765432100051", tranche="51")])
        assert extraire_etablissements(unite, "39") == []
        # Non insere : le SIREN d'un grand groupe ne masque pas la PME voisine.
        unite_ok = self._make_unite(
            [
                self._make_etab("98765432100051", tranche="51"),
                self._make_etab("12345678900012", tranche="12"),
            ]
        )
        etabs = extraire_etablissements(unite_ok, "39")
        assert [e["siret"] for e in etabs] == ["12345678900012"]

    def test_tranche_absente_none_ou_vide_conservee(self):
        """Cle absente, None ou chaine vide : PME sans donnee d'effectif gardee."""
        for siret, tranche in (
            ("11111110100011", ...),  # cle absente
            ("11111110200029", None),  # cle presente, valeur None
            ("11111110300037", ""),  # cle presente, valeur vide
        ):
            unite = self._make_unite([self._make_etab(siret, tranche=tranche)])
            etabs = extraire_etablissements(unite, "39")
            assert [e["siret"] for e in etabs] == [siret], (
                f"tranche={tranche!r} ne doit pas entrainer de rejet"
            )

