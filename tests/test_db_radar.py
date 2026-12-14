"""Tests de la migration radar et des helpers db (json_raw, source_key, dédup).

Couvre : _migrer_radar (colonnes + index), normaliser_domaine,
inserer_prospect_radar (dédoublonnage siret -> source_key -> domaine,
motifs insere / insere_sans_url / doublon_*, protection de json_raw).

Base SQLite temporaire uniquement (fixtures conftest). Aucun réseau, aucun SMTP.
"""
from __future__ import annotations

import json

from prospection.db import (
    init_db,
    inserer_prospect_radar,
    lister_indexes,
    normaliser_domaine,
)


# ---------------------------------------------------------------------------
# 1. Migration : colonnes + index, idempotence de init_db
# ---------------------------------------------------------------------------
class TestMigrationRadar:
    def test_init_db_ajoute_colonnes_index_et_est_idempotent(self, initialized_db, db_conn):
        """init_db ajoute json_raw/source_key + 2 index ; 2e appel sans exception."""
        colonnes = {r[1] for r in db_conn.execute("PRAGMA table_info(entreprises)")}
        assert {"json_raw", "source_key"} <= colonnes

        index = lister_indexes(db_conn)
        assert "idx_entreprises_source_key" in index
        assert "idx_entreprises_site_url" in index
        uniques = {
            r["name"]: int(r["unique"])
            for r in db_conn.execute("PRAGMA index_list(entreprises)")
        }
        assert uniques["idx_entreprises_source_key"] == 1
        assert uniques["idx_entreprises_site_url"] == 0

        # Idempotence : second init_db ne lève pas et ne duplique rien.
        init_db(initialized_db)
        colonnes2 = {r[1] for r in db_conn.execute("PRAGMA table_info(entreprises)")}
        assert colonnes2 == colonnes
        assert lister_indexes(db_conn) == index


# ---------------------------------------------------------------------------
# 2. normaliser_domaine
# ---------------------------------------------------------------------------
class TestNormaliserDomaine:
    def test_normalisation_url_complete_et_cas_degrades(self):
        """Schéma/port/chemin/www retirés ; entrées vides ou invalides -> ''."""
        assert normaliser_domaine("HTTPS://WWW.Example.fr:8080/a?x=1") == "example.fr"
        assert normaliser_domaine("example.fr") == "example.fr"
        assert normaliser_domaine(None) == ""
        assert normaliser_domaine("") == ""
        assert normaliser_domaine("pas une url") == ""


# ---------------------------------------------------------------------------
# 3. Dédoublonnage : siret, puis source_key, puis domaine normalisé
# ---------------------------------------------------------------------------
class TestDeduplicationRadar:
    def test_dedup_siret_puis_source_key_puis_domaine(self, db_conn):
        """L'ordre de dédup est respecté et aucun doublon n'insère de ligne."""
        eid1, motif1 = inserer_prospect_radar(
            db_conn,
            nom="ALPHA SARL",
            source="dork_radar",
            source_key="dork_radar:alpha",
            site_url="https://alpha.fr",
            siret="11122233300011",
        )
        assert motif1 == "insere"

        # 1) même siret, tout le reste différent -> doublon_siret.
        eid2, motif2 = inserer_prospect_radar(
            db_conn,
            nom="ALPHA BIS",
            source="github_orgs",
            source_key="github_orgs:alpha-bis",
            site_url="https://beta.fr",
            siret="11122233300011",
        )
        assert motif2 == "doublon_siret" and eid2 == eid1

        # 2) pas de siret, même source_key -> doublon_source_key.
        eid3, motif3 = inserer_prospect_radar(
            db_conn,
            nom="ALPHA THREE",
            source="github_orgs",
            source_key="dork_radar:alpha",
            site_url="https://gamma.fr",
        )
        assert motif3 == "doublon_source_key" and eid3 == eid1

        # 3) clé inédite mais même domaine normalisé -> doublon_domaine.
        eid4, motif4 = inserer_prospect_radar(
            db_conn,
            nom="ALPHA FOUR",
            source="dork_radar",
            source_key="dork_radar:omega",
            site_url="https://www.alpha.fr/contact",
        )
        assert motif4 == "doublon_domaine" and eid4 == eid1

        nb = db_conn.execute("SELECT COUNT(*) AS n FROM entreprises").fetchone()["n"]
        assert nb == 1

        # Champs invalides -> motif "invalide", aucune écriture.
        eid5, motif5 = inserer_prospect_radar(
            db_conn, nom="  ", source="dork_radar", source_key=None
        )
        assert (eid5, motif5) == (None, "invalide")


# ---------------------------------------------------------------------------
# 4. insere crée un prospect NOUVEAU ; insere_sans_url n'en crée aucun
# ---------------------------------------------------------------------------
class TestInsereAvecOuSansUrl:
    def test_insere_cree_prospect_nouveau_sans_url_aucun(self, db_conn):
        """Avec site_url : prospect NOUVEAU. Sans site_url : entreprise seule."""
        eid1, motif1 = inserer_prospect_radar(
            db_conn,
            nom="SITE TROUVE",
            source="dork_radar",
            source_key="dork_radar:avec-url",
            site_url="https://avec-url.fr",
        )
        assert motif1 == "insere"
        prospect = db_conn.execute(
            "SELECT statut FROM prospects WHERE entreprise_id = ?", (eid1,)
        ).fetchone()
        assert prospect is not None and prospect["statut"] == "NOUVEAU"

        eid2, motif2 = inserer_prospect_radar(
            db_conn,
            nom="SITE INCONNU",
            source="dork_radar",
            source_key="dork_radar:sans-url",
            site_url=None,
        )
        assert motif2 == "insere_sans_url"
        entreprise = db_conn.execute(
            "SELECT id FROM entreprises WHERE id = ?", (eid2,)
        ).fetchone()
        assert entreprise is not None
        nb_prospects = db_conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE entreprise_id = ?", (eid2,)
        ).fetchone()["n"]
        assert nb_prospects == 0
        total = db_conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"]
        assert total == 1


# ---------------------------------------------------------------------------
# 5. json_raw d'une ligne existante non vide n'est JAMAIS écrasé
# ---------------------------------------------------------------------------
class TestProtectionJsonRaw:
    def test_json_raw_non_vide_jamais_ecrase_vide_comble(self, db_conn):
        """Sur doublon (siret/source_key/domaine), un json_raw déjà présent reste."""
        eid, _ = inserer_prospect_radar(
            db_conn,
            nom="GARDE ORIGINALE",
            source="dork_radar",
            source_key="dork_radar:garde",
            site_url="https://garde.fr",
            siret="99988877700011",
            json_raw=json.dumps({"orig": 1}),
        )

        base = {"nom": "TENTATIVE", "source": "github_orgs"}
        # doublon_siret puis doublon_source_key puis doublon_domaine :
        inserer_prospect_radar(
            db_conn, source_key="github_orgs:x1", siret="99988877700011",
            json_raw=json.dumps({"ecrase": 2}), **base,
        )
        inserer_prospect_radar(
            db_conn, source_key="dork_radar:garde",
            json_raw=json.dumps({"ecrase": 3}), **base,
        )
        inserer_prospect_radar(
            db_conn, source_key="dork_radar:autre", site_url="https://garde.fr/contact",
            json_raw=json.dumps({"ecrase": 4}), **base,
        )
        brut = db_conn.execute(
            "SELECT json_raw FROM entreprises WHERE id = ?", (eid,)
        ).fetchone()["json_raw"]
        assert brut == json.dumps({"orig": 1})

        # json_raw vide : la trace est comblée au premier passage utile.
        eid2, _ = inserer_prospect_radar(
            db_conn, nom="TRACE VIDE", source="dork_radar",
            source_key="dork_radar:vide", site_url=None,
        )
        inserer_prospect_radar(
            db_conn, nom="TRACE VIDE", source="dork_radar",
            source_key="dork_radar:vide", site_url=None,
            json_raw=json.dumps({"comble": 5}),
        )
        brut2 = db_conn.execute(
            "SELECT json_raw FROM entreprises WHERE id = ?", (eid2,)
        ).fetchone()["json_raw"]
        assert brut2 == json.dumps({"comble": 5})
