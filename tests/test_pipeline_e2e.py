"""T10 — test bout-en-bout du pipeline : sourcing -> find_urls -> crawl ->
qualif -> revue -> sender en simulation, base SQLite 100 % micee.

Un seul test pytest. Aucune requete reseau : chaque sortie reseau des etapes
est monkeypatchee (api_gouv, find_urls, fetcher/requests, client LLM, MX).
Les extracteurs, la machine a etats (transition centralisee via db.transition)
et les boucles reelles de prospection.pipeline sont executes tels quels.

Gardes :
  * base temporaire uniquement (fixture initialized_db) ;
  * sender appele avec son mode simulation par defaut (le drapeau d'envoi
    reel n'est jamais active ici — envoi reel hors perimeter) ;
  * comptes proteges (ids 3 et 8) et base de production non touches ;
  * aucun reseau, aucun SMTP, aucun IMAP.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import prospection.db as db
import prospection.pipeline as pipeline
from prospection.config import get_config
from prospection.crawl import fetcher
from prospection.db import (
    STATUT_A_CRAWLER,
    STATUT_A_ENVOYER,
    STATUT_A_QUALIFIER,
    STATUT_CRAWLE,
    STATUT_NOUVEAU,
    STATUT_QUALIFIE,
    connect,
    statut_actuel,
    transition as transition_reelle,
)
from prospection.llm import qualify
from prospection.llm.client import LLMResult
from prospection.mail import review, sender
from prospection.sourcing import api_gouv, find_urls

# ---------------------------------------------------------------------------
# Donnees fictives (entreprise inventee du Doubs, domaine fictif)
# ---------------------------------------------------------------------------
SIREN = "910025025"
SIRET = "91002502500017"
NOM_ENTREPRISE = "MICRO NUMERIQUE 25"
SITE_URL = "https://micronum25-exemple.fr"
EMAIL_CONTACT = "contact@micronum25-exemple.fr"

# Reponse API Entreprises factice : une SAS de 20-49 salaries (tranche 12,
# cible PME), etablissement actif du 25, NAF 62.01Z (dev logiciel).
PAYLOAD_API: dict[str, Any] = {
    "total_results": 1,
    "total_pages": 1,
    "results": [
        {
            "siren": SIREN,
            "nom_complet": NOM_ENTREPRISE,
            "nom_raison_sociale": NOM_ENTREPRISE,
            "nature_juridique": "5710",  # SAS (societe, jamais personne physique)
            "activite_principale": "62.01Z",
            "matching_etablissements": [
                {
                    "siret": SIRET,
                    "etat_administratif": "A",
                    "tranche_effectif_salarie": "12",
                    "activite_principale": "62.01Z",
                    "adresse": "5 RUE DES CELIBES 25000 BESANCON",
                    "code_postal": "25000",
                    "libelle_commune": "Besancon",
                    "departement": "25",
                }
            ],
        }
    ],
}

# HTML fictif servi pour chaque page crawlable : mots-cles informatique/
# logiciel/web (prefiltre lexical OK), liens internes cibles et une adresse
# e-mail que les extracteurs reels doivent trouver.
PAGE_HTML = (
    "<html><head><title>Micro Numerique 25 - agence de developpement "
    "logiciel a Besancon</title></head><body>"
    "<nav>"
    '<a href="/contact">Contact</a> '
    '<a href="/mentions-legales">Mentions legales</a> '
    '<a href="/recrutement">Recrutement</a>'
    "</nav>"
    "<main><h1>Micro Numerique 25</h1>"
    "<p>Nous developpons des applications web, des sites internet et des "
    "logiciels metier pour les PME du Doubs. Notre service informatique "
    "recherche regulierement un stagiaire developpement web.</p>"
    f'<a href="mailto:{EMAIL_CONTACT}">{EMAIL_CONTACT}</a>'
    "</main></body></html>"
)

# JSON de qualification factice : candidature pertinente, score 80 (>= seuil).
JSON_QUALIF = {
    "pertinent": 1,
    "score_pertinence": 80,
    "besoin_detecte": "developpement d'un site e-commerce et d'applications web",
    "objet": "Candidature stage developpement web (6 sem. - mai/juin 2027) "
    "- Alex Martin",
    "corps_mail": "Bonjour, votre agence recherche un stagiaire en "
    "developpement web ; mon profil BTS SIO option SLAM correspond.",
    "rationale": "PME du numerique du Doubs avec activite declaree de "
    "developpement logiciel et besoin de stage en informatique.",
}


# ---------------------------------------------------------------------------
# Aides de bouchonnage
# ---------------------------------------------------------------------------
def _config_simulation(db_path: Path, racine: Path):
    """Copie de la config reelle reanchorree sur la base et les dossiers temp.

    Aucun chemin de production ne subsiste : db_path, data_dir, logs_dir et
    root pointent vers le repertoire temporaire du test. Les secrets d'en-
    vironnement sont neutralises par une cle Tavily factice (aucun appel
    reseau n'est possible dans ce test de toute facon).
    """
    cfg = get_config()
    return dataclasses.replace(
        cfg,
        db_path=db_path,
        data_dir=racine / "data_sim",
        logs_dir=racine / "logs_sim",
        root=racine,
        sourcing=dataclasses.replace(
            cfg.sourcing, page_sleep_sec=0.0, codes_naf=["6201Z"]
        ),
        geographie=dataclasses.replace(cfg.geographie, departements=["25"]),
        crawl=dataclasses.replace(
            cfg.crawl, respect_robots=False, timeout_sec=5
        ),
        env=dataclasses.replace(cfg.env, tavily_api_key="cle-factice-de-test"),
    )


def _boucher_reseau(monkeypatch, journal: list[tuple[str, str]]) -> None:
    """Remplace toutes les sorties reseau du pipeline par des réponses factices."""

    # Etape 1 (api_gouv) : reponse JSON factice, zero HTTP.
    monkeypatch.setattr(api_gouv, "fetch_page", lambda *a, **k: dict(PAYLOAD_API))

    # Etape 2 (find_urls) : site fictif « trouve » sans moteur de recherche.
    monkeypatch.setattr(
        find_urls, "chercher_url_officielle", lambda nom, ville, **k: (SITE_URL, None)
    )
    monkeypatch.setattr(find_urls, "_tavily_api_key", lambda: "")

    # Etape 3 (crawl) : frontieres reseau du fetcher bouchonnees ; le reste
    # (robots off via config, extracteurs, markdown) est le code reel.
    def _scrapling_absent(url: str, timeout: int, user_agent: str):
        raise RuntimeError("scrapling desactive dans le test")

    def _requests_factice(url: str, timeout: int, user_agent: str):
        return (PAGE_HTML, 200, url)

    monkeypatch.setattr(fetcher, "_fetch_scrapling", _scrapling_absent)
    monkeypatch.setattr(fetcher, "_fetch_requests", _requests_factice)

    # Etape 4 (qualif) : appel LLM factice (meme contrat de retour que
    # client.chat_json, sans aucune connexion a un serveur).
    def _chat_json_factice(*args, **kwargs) -> LLMResult:
        return LLMResult(
            content=json.dumps(JSON_QUALIF, ensure_ascii=False),
            json=dict(JSON_QUALIF),
            tokens_in=210,
            tokens_out=60,
            model="modele-factice-e2e",
            provider="gateway",
        )

    monkeypatch.setattr(qualify, "chat_json", _chat_json_factice)

    # Delivrabilite : MX toujours valide (reponse factice, zero requete DNS).
    monkeypatch.setattr(
        sender, "verifier_mx", lambda email: (True, "MX factice (test)")
    )

    # Journal des transitions : les modules appeles passent tous par la
    # transition centralisee de db.py ; on la surveille sans la remplacer
    # ailleurs (les statuts ne sont jamais ecrits en direct).
    def _espion(conn, prospect_id: int, nouveau_statut: str, **kwargs):
        ancien = statut_actuel(conn, prospect_id)
        resultat = transition_reelle(conn, prospect_id, nouveau_statut, **kwargs)
        journal.append((ancien, nouveau_statut))
        return resultat

    for module in (fetcher, qualify, review):
        monkeypatch.setattr(module, "transition", _espion)


# ---------------------------------------------------------------------------
# Test bout-en-bout
# ---------------------------------------------------------------------------
def test_pipeline_bout_en_bout_mocks(initialized_db, tmp_path: Path, monkeypatch):
    """sourcing -> find_urls -> crawl -> qualif -> revue -> sender (simulation).

    Verifie la chaine de statuts NOUVEAU -> A_CRAWLER -> CRAWLE ->
    A_QUALIFIER -> QUALIFIE -> A_ENVOYER, la ligne qualifications creee avec
    son score repercute sur prospects.score, l'e-mail extrait par les
    extracteurs reels, et le sender en simulation qui compte le prospect.
    """
    cfg_sim = _config_simulation(Path(initialized_db), tmp_path)
    for module in (db, api_gouv, find_urls, fetcher, qualify, review, sender, pipeline):
        monkeypatch.setattr(module, "get_config", lambda: cfg_sim)

    journal: list[tuple[str, str]] = []
    _boucher_reseau(monkeypatch, journal)

    # --- Chaine reelle : pipeline.run avec un limit minimal ---------------
    # followups ignore (aucun ENVOYE), sources limitees a api_gouv + find_urls
    # (radar/LBA hors perimeter de ce test).
    pipeline.run(
        limit=1,
        dry_run=True,
        skip="followups",
        retry_urls=False,
        sources="api_gouv,find_urls",
    )

    # --- La chaine NOUVEAU -> A_CRAWLER -> CRAWLE -> A_QUALIFIER -> QUALIFIE
    expected_etapes = [
        (STATUT_NOUVEAU, STATUT_A_CRAWLER),
        (STATUT_A_CRAWLER, STATUT_CRAWLE),
        (STATUT_CRAWLE, STATUT_A_QUALIFIER),
        (STATUT_A_QUALIFIER, STATUT_QUALIFIE),
    ]
    assert journal == expected_etapes, f"chaine de statuts inattendue : {journal}"

    conn = connect(initialized_db)
    try:
        ligne = conn.execute(
            """
            SELECT p.id AS prospect_id, p.statut, p.score, p.email_contact,
                   e.site_url, e.source
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE e.siren = ?
            """,
            (SIREN,),
        ).fetchone()
        assert ligne is not None, "l'entreprise fictive du 25 n'a pas ete inseree"
        prospect_id = int(ligne["prospect_id"])

        # Sourcing + find_urls : entreprise inseree puis site_url enrichi.
        assert ligne["source"] == "api_gouv"
        assert ligne["site_url"] == SITE_URL

        # Crawl : statut CRAWLE puis QUALIFIE au total, e-mail extrait par
        # les extracteurs reels depuis le HTML fictif.
        assert ligne["statut"] == STATUT_QUALIFIE
        assert ligne["email_contact"] == EMAIL_CONTACT

        # Score LLM repercute sur prospects.score (helper de db.py).
        assert ligne["score"] == 80

        # Lignes crawls : au moins une page OK, markdown enregistre sous le
        # repertoire temporaire (jamais dans le depot).
        crawls = conn.execute(
            "SELECT statut, markdown_path FROM crawls WHERE prospect_id = ?",
            (prospect_id,),
        ).fetchall()
        assert len(crawls) >= 1
        assert all(c["statut"] == "OK" for c in crawls)
        # markdown_path est stocke en relatif depuis root : le fichier doit
        # exister sous le dossier temporaire du test, jamais dans le depot.
        for c in crawls:
            md = Path(c["markdown_path"])
            assert not md.is_absolute()
            assert (tmp_path / md).exists()
            assert "data_sim" in str(md)

        # Qualification : une ligne, score 80, recommande=1, modele factice.
        qualif = conn.execute(
            "SELECT score, recommande, model FROM qualifications "
            "WHERE prospect_id = ? ORDER BY id",
            (prospect_id,),
        ).fetchall()
        assert len(qualif) == 1
        assert qualif[0]["score"] == 80
        assert qualif[0]["recommande"] == 1
        assert qualif[0]["model"] == "modele-factice-e2e"

        # --- Revue humaine : QUALIFIE -> A_ENVOYER via la revue de review.py
        rows = review._lire_prospects_qualifies(conn, limit=5)
        assert len(rows) == 1
        action, statut = review._valider_prospect(conn, rows[0], dry_run=False)
        assert action == "valider"
        assert statut == STATUT_A_ENVOYER
        assert journal[-1] == (STATUT_QUALIFIE, STATUT_A_ENVOYER)

        assert statut_actuel(conn, prospect_id) == STATUT_A_ENVOYER
    finally:
        conn.close()

    # --- Sender en simulation (mode par defaut) : il compte le prospect ----
    stats = sender.run_sender(limit=5, dry_run=True, ignore_schedule=True)
    assert stats["vus"] == 1
    assert stats["simules"] == 1
    assert stats["envoyes"] == 0
    assert stats["erreurs_mx"] == 0
    assert stats["proteges"] == 0

    # La simulation ne modifie ni le statut, ni le journal des envois, ni le
    # quota : la base de test reste sur A_ENVOYER, tables envois et quota vides.
    conn = connect(initialized_db)
    try:
        assert statut_actuel(conn, prospect_id) == STATUT_A_ENVOYER
        assert conn.execute("SELECT COUNT(*) AS n FROM envois").fetchone()["n"] == 0
        envois_journal = conn.execute(
            "SELECT COUNT(*) AS n FROM envois WHERE prospect_id = ?", (prospect_id,)
        ).fetchone()["n"]
        assert envois_journal == 0
        quota = conn.execute(
            "SELECT count AS n FROM quota_journalier"
        ).fetchone()
        assert int(quota["n"]) == 0
    finally:
        conn.close()
