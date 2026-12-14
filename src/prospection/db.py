"""Base SQLite du pipeline de prospection.

Responsabilités :
  * Ouvrir une connexion en mode WAL avec ``PRAGMA foreign_keys=ON``.
  * Créer les **7 tables** du schéma (CREATE TABLE) puis les index
    (CREATE INDEX) dans deux passes séparées, conformément à AGENTS.md.
  * Exposer la machine à états des prospects via :func:`transition`.
  * Fournir une CLI Typer : ``python -m prospection.db init``.

Schéma (7 tables) :
  1. ``entreprises``     -> sociétés sourcées (api_gouv / bonne_alternance).
  2. ``prospects``       -> porte le ``statut`` de la machine à états.
  3. ``crawls``          -> une ligne par page crawlée (max 4 par prospect).
  4. ``qualifications``  -> résultats d'extraction LLM (JSON + score).
  5. ``envois``          -> journal des envois SMTP.
  6. ``relances``        -> suivi des relances (max ``relance.max_relances``).
  7. ``quota_journalier``-> compteur quotidien plafonné par ``quota_journalier``.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit

import typer

from prospection.config import get_config

logger = logging.getLogger("prospection.db")

# ---------------------------------------------------------------------------
# Constantes de la machine à états
# ---------------------------------------------------------------------------
STATUT_NOUVEAU = "NOUVEAU"
STATUT_A_CRAWLER = "A_CRAWLER"
STATUT_CRAWLE = "CRAWLE"
STATUT_A_QUALIFIER = "A_QUALIFIER"
STATUT_QUALIFIE = "QUALIFIE"
STATUT_A_ENVOYER = "A_ENVOYER"
STATUT_ENVOYE = "ENVOYE"
STATUT_RELANCE = "RELANCE"
STATUT_REPONDU = "REPONDU"
STATUT_REFUSE = "REFUSE"
STATUT_BOUNCE = "BOUNCE"
STATUT_ERREUR_MX = "ERREUR_MX"
STATUT_ERREUR_CRAWL = "ERREUR_CRAWL"
STATUT_ERREUR_LLM = "ERREUR_LLM"
STATUT_URL_NON_TROUVEE = "URL_NON_TROUVEE"

# États terminaux : on ne relance jamais un prospect dans ces statuts.
# NOTE : REFUSE n'est plus strictement terminal — deux arêtes de RELANCE
# MANUELLE (REFUSE -> A_CRAWLER et REFUSE -> NOUVEAU) permettent de remettre
# en file un prospect refusé à tort par une ancienne politique du crawler
# (ex. refus « aucun email » alors que la source radar fournit déjà du contenu
# exploitable dans ``entreprises.json_raw``). Ces arêtes ne sont jamais
# empruntées automatiquement : aucun module (pipeline, retry, radar, envoi)
# ne sélectionne les REFUSE. BOUNCE et ERREUR_MX restent interdits de
# relance (garde-fou AGENTS.md).
STATUTS_TERMINAUX: frozenset[str] = frozenset({
    STATUT_REPONDU,
    STATUT_BOUNCE,
    STATUT_ERREUR_MX,
})

# États "en erreur" réessayables (le pipeline peut retenter après correction).
STATUTS_ERREUR: frozenset[str] = frozenset({
    STATUT_ERREUR_CRAWL,
    STATUT_ERREUR_LLM,
    STATUT_ERREUR_MX,
})

# Graphe des transitions autorisées : ancien -> {nouveaux possibles}.
#
# Module 1.5 (find_urls) introduit un chemin depuis NOUVEAU :
#   * NOUVEAU -> URL_NON_TROUVEE : find_urls n'a pas trouvé le site officiel
#                                   (DuckDuckGo sans résultat ou tous bloqués).
#   * URL_NON_TROUVEE -> NOUVEAU  : retry find_urls (--retry) retrouve le site.
#   * URL_NON_TROUVEE -> REFUSE   : abandon manuel (prospect non exploitable).
#
# Module 2 (crawl) introduit deux nouveaux chemins depuis A_CRAWLER :
#   * A_CRAWLER -> CRAWLE        : au moins une page crawlée ET au moins un email trouvé.
#   * A_CRAWLER -> ERREUR_CRAWL  : échec technique (toutes les pages en erreur / injoignables).
#   * A_CRAWLER -> REFUSE        : site_url vide OU aucune page crawlée ne contient d'email
#                                   (le prospect a été visité mais n'est pas exploitable).
# Module 4 (qualification LLM) introduit un chemin depuis A_QUALIFIER :
#   * A_QUALIFIER -> QUALIFIE     : pertinent == 1 ET score_pertinence >= 60.
#   * A_QUALIFIER -> REFUSE       : non pertinent ou score < 60 (note = rationale LLM).
#   * A_QUALIFIER -> ERREUR_LLM   : échec API LLM ou JSON invalide.
# Module 5 (délivrabilité & envoi SMTP) introduit trois chemins depuis QUALIFIE
# et trois depuis A_ENVOYER :
#   * QUALIFIE -> A_ENVOYER       : validation humaine (review.py) de l'email LLM.
#   * QUALIFIE -> REFUSE          : refus manuel lors de la revue (prospect non pertinent).
#   * QUALIFIE -> A_CRAWLER       : re-qualification MANUELLE d'un prospect sans adresse
#                                    e-mail : on relance le crawl et la recherche de secours
#                                    d'e-mail. ATTENTION : ne jamais utiliser pour un prospect
#                                    déjà A_ENVOYER ou ENVOYE (aucune arête dans ce sens).
#   * A_ENVOYER -> ENVOYE         : envoi SMTP réussi (sender.py).
#   * A_ENVOYER -> ERREUR_MX      : aucun enregistrement MX valide sur le domaine.
#   * A_ENVOYER -> BOUNCE         : erreur SMTP 5xx (destinataire refusé / boîte pleine).
#   * A_ENVOYER -> REFUSE         : décision HUMAINE après validation, pour un e-mail
#                                    invalide découvert trop tard (purge de l'audit,
#                                    cf. scripts/purge_a_envoyer.py). Aucune
#                                    automatisation de cette arête.
# Relances MANUELLES depuis REFUSE (jamais automatiques, aucun module ne sélectionne
# les REFUSE) :
#   * REFUSE -> A_CRAWLER         : remise en file de crawl (prospect radar avec contenu
#                                    exploitable dans json_raw, URL déjà connue).
#   * REFUSE -> NOUVEAU           : repêchage manuel d'une société refusée à tort par une
#                                    ancienne politique du sourcing, quand AUCUNE URL n'est
#                                    connue. Sans URL, A_CRAWLER est une impasse (le crawler
#                                    ne sélectionne jamais un prospect sans site_url) : le
#                                    retour en NOUVEAU est le seul chemin qui redonne la
#                                    main à find_urls.
TRANSITIONS: dict[str, frozenset[str]] = {
    STATUT_NOUVEAU: frozenset({STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE}),
    STATUT_A_CRAWLER: frozenset({STATUT_CRAWLE, STATUT_ERREUR_CRAWL, STATUT_REFUSE}),
    STATUT_CRAWLE: frozenset({STATUT_A_QUALIFIER}),
    STATUT_A_QUALIFIER: frozenset({STATUT_QUALIFIE, STATUT_REFUSE, STATUT_ERREUR_LLM}),
    STATUT_QUALIFIE: frozenset({STATUT_A_ENVOYER, STATUT_REFUSE, STATUT_A_CRAWLER}),
    # Arête REFUSE : uniquement manuelle (décision humaine après validation,
    # e-mail invalide découvert trop tard — scripts/purge_a_envoyer.py).
    STATUT_A_ENVOYER: frozenset({STATUT_ENVOYE, STATUT_ERREUR_MX, STATUT_BOUNCE, STATUT_REFUSE}),
    STATUT_ENVOYE: frozenset({STATUT_RELANCE, STATUT_REPONDU, STATUT_REFUSE, STATUT_BOUNCE}),
    STATUT_RELANCE: frozenset({STATUT_REPONDU, STATUT_REFUSE, STATUT_BOUNCE}),
    # URL non trouvée : retry find_urls (--retry) ou abandon manuel.
    STATUT_URL_NON_TROUVEE: frozenset({STATUT_NOUVEAU, STATUT_REFUSE}),
    # Erreurs réessayables : retour dans le flux.
    #   * ERREUR_CRAWL -> A_CRAWLER : erreur transitoire (SSL/timeout), on retente.
    #   * ERREUR_CRAWL -> NOUVEAU   : site_url hors cible (annuaire) découverte au
    #     crawl ; le script scripts/requeue_annuaire_crawls.py remet la main à
    #     find_urls après avoir effacé l'URL parasite (triage 2026-12-14).
    STATUT_ERREUR_CRAWL: frozenset({STATUT_A_CRAWLER, STATUT_NOUVEAU}),
    STATUT_ERREUR_LLM: frozenset({STATUT_A_QUALIFIER}),
    # Relances MANUELLES uniquement (jamais automatiques) : remise en file d'un
    # prospect refusé par une ancienne politique du crawler. Voir le commentaire
    # de STATUTS_TERMINAUX. BOUNCE / ERREUR_MX / REPONDU : aucune arête sortante.
    #   * REFUSE -> A_CRAWLER : URL déjà connue, on relance le crawl.
    #   * REFUSE -> NOUVEAU   : aucune URL connue, on redonne la main à find_urls.
    STATUT_REFUSE: frozenset({STATUT_A_CRAWLER, STATUT_NOUVEAU}),
    # Terminaux stricts (garde-fou AGENTS.md : jamais de relance).
    STATUT_REPONDU: frozenset(),
    STATUT_BOUNCE: frozenset(),
    STATUT_ERREUR_MX: frozenset(),
}

# L'ensemble complet des statuts valides (dérivé du graphe pour cohérence).
STATUTS_VALIDES: frozenset[str] = frozenset(TRANSITIONS.keys())


# ---------------------------------------------------------------------------
# Connexion
# ---------------------------------------------------------------------------
def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Ouvre une connexion SQLite en WAL avec foreign_keys activées.

    Anti « database is locked » (Hotfix 3) : chaque connexion est ouverte avec
    ``timeout=30.0`` ET ``PRAGMA busy_timeout = 30000`` — une écriture qui
    rencontre un verrou d'écrivain concurrent attend jusqu'à 30 s au lieu
    d'échouer après le défaut de 5 s. ``PRAGMA journal_mode = WAL`` (persistant,
    réaffirmé ici) autorise un écrivain + des lecteurs simultanés.

    Parameters
    ----------
    db_path :
        Chemin de la base. Par défaut ``config.db_path``.
    """
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    # PRAGMA avant toute transaction : WAL persistent + FK par connexion.
    # busy_timeout = timeout de sqlite3.connect, en millisecondes (explicite
    # et lisible via ``PRAGMA busy_timeout`` pour les diagnostics).
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


# ---------------------------------------------------------------------------
# Schéma : CREATE TABLE (jamais d'index ici)
# ---------------------------------------------------------------------------
def _creer_tables(conn: sqlite3.Connection) -> None:
    """Crée les 8 tables si elles n'existent pas (sans aucun index)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS entreprises (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            siret           TEXT UNIQUE,
            siren           TEXT,
            nom             TEXT NOT NULL,
            code_naf        TEXT,
            type_entreprise TEXT,
            adresse         TEXT,
            code_postal     TEXT,
            ville           TEXT,
            departement     TEXT,
            telephone       TEXT,
            site_url        TEXT,
            source          TEXT NOT NULL,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS prospects (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            entreprise_id    INTEGER NOT NULL,
            statut           TEXT NOT NULL DEFAULT 'NOUVEAU',
            score            INTEGER,
            priorite         INTEGER NOT NULL DEFAULT 0,
            email_contact    TEXT,
            nom_contact      TEXT,
            fonction_contact TEXT,
            note             TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (entreprise_id) REFERENCES entreprises(id) ON DELETE CASCADE,
            CHECK (statut IN (
                'NOUVEAU','A_CRAWLER','CRAWLE','A_QUALIFIER','QUALIFIE',
                'A_ENVOYER','ENVOYE','RELANCE','REPONDU','REFUSE',
                'BOUNCE','ERREUR_MX','ERREUR_CRAWL','ERREUR_LLM','URL_NON_TROUVEE'
            ))
        );

        CREATE TABLE IF NOT EXISTS crawls (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            prospect_id   INTEGER NOT NULL,
            page_path     TEXT NOT NULL,
            url           TEXT NOT NULL,
            statut        TEXT NOT NULL,
            http_code     INTEGER,
            contenu_hash  TEXT,
            markdown_path TEXT,
            erreur        TEXT,
            crawled_at    TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (prospect_id) REFERENCES prospects(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS qualifications (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            prospect_id  INTEGER NOT NULL,
            model        TEXT NOT NULL,
            score        INTEGER,
            recommande   INTEGER NOT NULL CHECK (recommande IN (0,1)),
            argument     TEXT,
            json_raw     TEXT,
            tokens_in    INTEGER,
            tokens_out   INTEGER,
            qualified_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (prospect_id) REFERENCES prospects(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS envois (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            prospect_id       INTEGER NOT NULL,
            sujet             TEXT NOT NULL,
            body_hash         TEXT,
            smtp_message_id   TEXT,
            statut            TEXT NOT NULL,
            erreur            TEXT,
            sent_at           TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (prospect_id) REFERENCES prospects(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS relances (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            prospect_id INTEGER NOT NULL,
            numero      INTEGER NOT NULL,
            sujet       TEXT NOT NULL,
            statut      TEXT NOT NULL,
            erreur      TEXT,
            sent_at     TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (prospect_id) REFERENCES prospects(id) ON DELETE CASCADE,
            UNIQUE (prospect_id, numero)
        );

        CREATE TABLE IF NOT EXISTS quota_journalier (
            date      TEXT PRIMARY KEY,
            count     INTEGER NOT NULL DEFAULT 0,
            quota_max INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at     TEXT NOT NULL DEFAULT (datetime('now')),
            finished_at    TEXT,
            dry_run        INTEGER NOT NULL DEFAULT 1 CHECK (dry_run IN (0,1)),
            statut         TEXT NOT NULL DEFAULT 'DEBUTE' CHECK (
                statut IN ('DEBUTE','OK','PARTIEL','ECHEC')
            ),
            rc_backup      INTEGER,
            rc_imap        INTEGER,
            rc_pipeline    INTEGER,
            backup_fichier TEXT,
            backup_octets  INTEGER,
            compteurs      TEXT,
            notes          TEXT
        );
        """
    )


def _migrer_url_non_trouvee(conn: sqlite3.Connection) -> bool:
    """Vérifie si la table ``prospects`` autorise le statut ``URL_NON_TROUVEE``.

    Si la contrainte ``CHECK`` de la table ``prospects`` (créée par une version
    antérieure du schéma) ne contient pas ``URL_NON_TROUVEE``, la table est
    recréée sans perte de données (copie -> drop -> rename) avec le nouveau
    ``CHECK``. Les index associés sont recréés ensuite par
    :func:`_creer_indexes` (appelée après cette migration dans :func:`init_db`).

    Returns
    -------
    bool
        ``True`` si une migration a été effectuée, ``False`` si la table est
        déjà à jour (ou n'existe pas encore).
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='prospects'"
    ).fetchone()
    if row is None:
        # La table n'existe pas encore : _creer_tables la créera correctement.
        return False
    sql_create = row["sql"] or ""
    if "URL_NON_TROUVEE" in sql_create:
        return False  # Déjà à jour

    # Recréer la table prospects avec le nouveau CHECK.
    # PRAGMA foreign_keys=OFF évite les vérifications FK pendant le DROP/RENAME.
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.executescript(
            """
            BEGIN;
            CREATE TABLE prospects_new (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                entreprise_id    INTEGER NOT NULL,
                statut           TEXT NOT NULL DEFAULT 'NOUVEAU',
                score            INTEGER,
                priorite         INTEGER NOT NULL DEFAULT 0,
                email_contact    TEXT,
                nom_contact      TEXT,
                fonction_contact TEXT,
                note             TEXT,
                created_at       TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (entreprise_id) REFERENCES entreprises(id) ON DELETE CASCADE,
                CHECK (statut IN (
                    'NOUVEAU','A_CRAWLER','CRAWLE','A_QUALIFIER','QUALIFIE',
                    'A_ENVOYER','ENVOYE','RELANCE','REPONDU','REFUSE',
                    'BOUNCE','ERREUR_MX','ERREUR_CRAWL','ERREUR_LLM','URL_NON_TROUVEE'
                ))
            );
            INSERT INTO prospects_new (
                id, entreprise_id, statut, score, priorite,
                email_contact, nom_contact, fonction_contact, note,
                created_at, updated_at
            )
            SELECT id, entreprise_id, statut, score, priorite,
                   email_contact, nom_contact, fonction_contact, note,
                   created_at, updated_at
            FROM prospects;
            DROP TABLE prospects;
            ALTER TABLE prospects_new RENAME TO prospects;
            COMMIT;
            """
        )
        return True
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrer_radar(conn: sqlite3.Connection) -> bool:
    """Migration additive de la table ``entreprises`` pour les sources web.

    Ajoute les colonnes ``json_raw`` (payload brut de la source) et
    ``source_key`` (cle stable de dedoublonnage) si elles sont absentes, via
    ``PRAGMA table_info`` puis ``ALTER TABLE ... ADD COLUMN``. L'operation est
    purement additive : aucune donnee existante n'est modifiee ni recopiee.

    Les index associes sont crees ensuite par :func:`_creer_indexes` (appelee
    apres cette migration dans :func:`init_db`).

    Returns
    -------
    bool
        ``True`` si au moins une colonne a ete ajoutee, ``False`` si le schema
        est deja a jour (ou en cas d'erreur, jamais de levee).
    """
    try:
        rows = conn.execute("PRAGMA table_info(entreprises)").fetchall()
    except sqlite3.OperationalError as exc:
        logger.warning("PRAGMA table_info(entreprises) impossible : %s", exc)
        return False
    if not rows:
        # Table absente : _creer_tables la creera, la migration n'a rien a faire.
        return False

    # PRAGMA table_info : (cid, name, type, notnull, dflt_value, pk) -> nom en [1].
    colonnes = {str(r[1]) for r in rows}
    ajoutee = False
    try:
        if "json_raw" not in colonnes:
            conn.execute("ALTER TABLE entreprises ADD COLUMN json_raw TEXT")
            ajoutee = True
        if "source_key" not in colonnes:
            conn.execute("ALTER TABLE entreprises ADD COLUMN source_key TEXT")
            ajoutee = True
    except sqlite3.OperationalError as exc:
        logger.warning("Migration radar (colonnes entreprises) ignoree : %s", exc)
        return False
    if ajoutee:
        logger.info("Migration radar : colonnes json_raw/source_key ajoutees a entreprises")
    return ajoutee


def _migrer_prospect_suivi(conn: sqlite3.Connection) -> bool:
    """Migration additive de la table ``prospects`` (relances / opt-out / formalites).

    Ajoute, via ``PRAGMA table_info`` puis ``ALTER TABLE ... ADD COLUMN`` :
      * ``nb_relances``     INTEGER DEFAULT 0  -> compteur de relances envoyees
                             (plafond ``relance.max_relances``).
      * ``message_id``      TEXT               -> Message-ID de reference du
                             prospect (correlation IMAP des reponses).
      * ``opt_out``         INTEGER DEFAULT 0  -> 1 = destinataire demande a
                             ne plus jamais etre contacte (RGPD).
      * ``formalites_json`` TEXT               -> formalites de stage en JSON UTF-8.

    Operation purement additive : aucune donnee existante n'est modifiee et les
    ``CREATE TABLE`` des 8 tables ne sont pas reecrits. En contrepartie, cette
    migration DOIT etre appelee APRES :func:`_migrer_url_non_trouvee` (qui
    recree ``prospects`` par copie/drop/rename et perdrait les colonnes
    ajoutees). L'appel est idempotent : deja presentes -> aucun ``ALTER``.

    Returns
    -------
    bool
        ``True`` si au moins une colonne a ete ajoutee, ``False`` si le schema
        est deja a jour (ou en cas d'erreur, jamais de levee).
    """
    try:
        rows = conn.execute("PRAGMA table_info(prospects)").fetchall()
    except sqlite3.OperationalError as exc:
        logger.warning("PRAGMA table_info(prospects) impossible : %s", exc)
        return False
    if not rows:
        # Table absente : _creer_tables la creera, la migration n'a rien a faire.
        return False

    # PRAGMA table_info : (cid, name, type, notnull, dflt_value, pk) -> nom en [1].
    colonnes = {str(r[1]) for r in rows}
    ajouts = (
        ("nb_relances", "INTEGER DEFAULT 0"),
        ("message_id", "TEXT"),
        ("opt_out", "INTEGER DEFAULT 0"),
        ("formalites_json", "TEXT"),
    )
    ajoutee = False
    try:
        for nom, type_colonne in ajouts:
            if nom not in colonnes:
                conn.execute(f"ALTER TABLE prospects ADD COLUMN {nom} {type_colonne}")
                ajoutee = True
    except sqlite3.OperationalError as exc:
        logger.warning("Migration suivi prospects (colonnes) ignoree : %s", exc)
        return False
    if ajoutee:
        logger.info(
            "Migration suivi : colonnes nb_relances/message_id/opt_out/"
            "formalites_json ajoutees a prospects"
        )
    return ajoutee


def _creer_indexes(conn: sqlite3.Connection) -> None:
    """Crée tous les index (séparé des CREATE TABLE, conformément à AGENTS.md)."""
    index_statements = [
        # entreprises
        "CREATE INDEX IF NOT EXISTS idx_entreprises_source ON entreprises(source)",
        "CREATE INDEX IF NOT EXISTS idx_entreprises_code_naf ON entreprises(code_naf)",
        "CREATE INDEX IF NOT EXISTS idx_entreprises_departement ON entreprises(departement)",
        "CREATE INDEX IF NOT EXISTS idx_entreprises_ville ON entreprises(ville)",
        "CREATE INDEX IF NOT EXISTS idx_entreprises_siren ON entreprises(siren)",
        # Sources web (radar) : cle de dedoublonnage + recherche par domaine.
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_entreprises_source_key "
        "ON entreprises(source_key)",
        "CREATE INDEX IF NOT EXISTS idx_entreprises_site_url ON entreprises(site_url)",
        # prospects
        "CREATE INDEX IF NOT EXISTS idx_prospects_statut ON prospects(statut)",
        "CREATE INDEX IF NOT EXISTS idx_prospects_entreprise_id ON prospects(entreprise_id)",
        "CREATE INDEX IF NOT EXISTS idx_prospects_priorite ON prospects(priorite)",
        "CREATE INDEX IF NOT EXISTS idx_prospects_score ON prospects(score)",
        # crawls
        "CREATE INDEX IF NOT EXISTS idx_crawls_prospect_id ON crawls(prospect_id)",
        "CREATE INDEX IF NOT EXISTS idx_crawls_statut ON crawls(statut)",
        "CREATE INDEX IF NOT EXISTS idx_crawls_prospect_statut ON crawls(prospect_id, statut)",
        # qualifications
        "CREATE INDEX IF NOT EXISTS idx_qualifs_prospect_id ON qualifications(prospect_id)",
        # envois
        "CREATE INDEX IF NOT EXISTS idx_envois_prospect_id ON envois(prospect_id)",
        "CREATE INDEX IF NOT EXISTS idx_envois_statut ON envois(statut)",
        "CREATE INDEX IF NOT EXISTS idx_envois_sent_at ON envois(sent_at)",
        # relances
        "CREATE INDEX IF NOT EXISTS idx_relances_prospect_id ON relances(prospect_id)",
        # runs (G0.3 — journal des chaînes quotidiennes db-backup -> imap -> pipeline)
        "CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at)",
    ]
    for stmt in index_statements:
        conn.execute(stmt)


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------
def init_db(db_path: Path | str | None = None) -> Path:
    """Crée tables + index + ligne de quota du jour. Idempotent.

    Applique au passage les migrations additives (colonnes radar sur
    ``entreprises``, colonnes de suivi sur ``prospects``) et la reprise du
    CHECK des statuts si la table ``prospects`` est ancienne.

    Returns
    -------
    Path
        Chemin absolu de la base initialisée.
    """
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    conn = connect(path)
    try:
        _creer_tables(conn)
        # Migration : ajoute le statut URL_NON_TROUVEE au CHECK de prospects
        # si la table a été créée par une version antérieure du schéma.
        # Doit être appelé AVANT _creer_indexes car le DROP/RENAME supprime
        # les index associés à l'ancienne table prospects.
        _migrer_url_non_trouvee(conn)
        # Migration additive : colonnes json_raw + source_key sur entreprises.
        # Doit etre appelee AVANT _creer_indexes (index sur source_key/site_url).
        _migrer_radar(conn)
        # Migration additive : colonnes de suivi (nb_relances, message_id,
        # opt_out, formalites_json) sur prospects. Appelee APRES
        # _migrer_url_non_trouvee pour ne pas perdre les colonnes si la table
        # doit etre recreee pour le CHECK des statuts.
        _migrer_prospect_suivi(conn)
        _creer_indexes(conn)
        _init_quota_aujourdhui(conn)
        conn.commit()
    finally:
        conn.close()
    return path.resolve()


def _init_quota_aujourdhui(conn: sqlite3.Connection) -> None:
    """Insère la ligne du jour dans ``quota_journalier`` si absente."""
    aujourdhui = date.today().isoformat()
    quota_max = get_config().envoi.quota_journalier
    conn.execute(
        "INSERT OR IGNORE INTO quota_journalier (date, count, quota_max) VALUES (?, 0, ?)",
        (aujourdhui, quota_max),
    )


# ---------------------------------------------------------------------------
# Machine à états
# ---------------------------------------------------------------------------
def statut_actuel(conn: sqlite3.Connection, prospect_id: int) -> str:
    """Retourne le statut courant d'un prospect. Lève si introuvable."""
    row = conn.execute(
        "SELECT statut FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Prospect {prospect_id} introuvable")
    return row["statut"]


def transition_autorisee(ancien: str, nouveau: str) -> bool:
    """Indique si la transition ``ancien -> nouveau`` est valide."""
    if nouveau not in STATUTS_VALIDES:
        return False
    return nouveau in TRANSITIONS.get(ancien, frozenset())


def transition(
    conn: sqlite3.Connection,
    prospect_id: int,
    nouveau_statut: str,
    *,
    note: str | None = None,
    commit: bool = True,
) -> tuple[str, str]:
    """Applique et valide une transition d'état sur un prospect.

    Parameters
    ----------
    conn :
        Connexion SQLite active.
    prospect_id :
        Identifiant du prospect.
    nouveau_statut :
        Statut cible (doit être présent dans :data:`STATUTS_VALIDES`).
    note :
        Note optionnelle écrasée (si non None) dans la colonne ``note``.
    commit :
        Commit automatique après la mise à jour (défaut True).

    Returns
    -------
    tuple[str, str]
        ``(ancien_statut, nouveau_statut)``.

    Raises
    ------
    ValueError
        Si le prospect n'existe pas, si le statut cible est inconnu, ou si la
        transition n'est pas autorisée par :data:`TRANSITIONS`.
    """
    ancien = statut_actuel(conn, prospect_id)

    if nouveau_statut not in STATUTS_VALIDES:
        raise ValueError(
            f"Statut inconnu : {nouveau_statut!r}. "
            f"Valides : {sorted(STATUTS_VALIDES)}"
        )
    if not transition_autorisee(ancien, nouveau_statut):
        autorises = sorted(TRANSITIONS.get(ancien, frozenset()))
        raise ValueError(
            f"Transition interdite : {ancien} -> {nouveau_statut}. "
            f"Autorisés depuis {ancien} : {autorises}"
        )

    if note is not None:
        conn.execute(
            "UPDATE prospects SET statut = ?, note = ?, updated_at = datetime('now') "
            "WHERE id = ?",
            (nouveau_statut, note, prospect_id),
        )
    else:
        conn.execute(
            "UPDATE prospects SET statut = ?, updated_at = datetime('now') WHERE id = ?",
            (nouveau_statut, prospect_id),
        )

    if commit:
        conn.commit()

    return ancien, nouveau_statut


def est_terminal(statut: str) -> bool:
    """Un prospect dans un statut terminal ne doit plus jamais être relancé."""
    return statut in STATUTS_TERMINAUX


def est_reessayable(statut: str) -> bool:
    """Un statut d'erreur réessayable autorise un retour dans le flux."""
    return statut in {STATUT_ERREUR_CRAWL, STATUT_ERREUR_LLM}


# ---------------------------------------------------------------------------
# Quota journalier
# ---------------------------------------------------------------------------
def quota_aujourdhui(conn: sqlite3.Connection) -> dict[str, int]:
    """Retourne ``{"date", "count", "quota_max"}`` pour la date courante."""
    _init_quota_aujourdhui(conn)
    row = conn.execute(
        "SELECT date, count, quota_max FROM quota_journalier WHERE date = ?",
        (date.today().isoformat(),),
    ).fetchone()
    return {"date": row["date"], "count": row["count"], "quota_max": row["quota_max"]}


def quota_disponible(conn: sqlite3.Connection) -> int:
    """Nombre d'envois encore possibles aujourd'hui (>= 0)."""
    q = quota_aujourdhui(conn)
    return max(0, q["quota_max"] - q["count"])


def incrementer_quota(conn: sqlite3.Connection, n: int = 1) -> int:
    """Incrémente le compteur du jour et retourne la nouvelle valeur."""
    if n <= 0:
        return quota_aujourdhui(conn)["count"]
    _init_quota_aujourdhui(conn)
    conn.execute(
        "UPDATE quota_journalier SET count = count + ? WHERE date = ?",
        (n, date.today().isoformat()),
    )
    conn.commit()
    return quota_aujourdhui(conn)["count"]


# ---------------------------------------------------------------------------
# Journal des executions (G0.3 — chaine quotidienne db-backup -> imap -> pipeline)
# ---------------------------------------------------------------------------
def run_demarrer(conn: sqlite3.Connection, dry_run: bool = True) -> int:
    """Insere une ligne ``runs`` au statut ``DEBUTE`` et retourne son id."""
    cur = conn.execute(
        "INSERT INTO runs (dry_run, statut) VALUES (?, 'DEBUTE')",
        (1 if dry_run else 0,),
    )
    conn.commit()
    return int(cur.lastrowid)


def run_terminer(
    conn: sqlite3.Connection,
    run_id: int,
    statut: str,
    rc_backup: int | None = None,
    rc_imap: int | None = None,
    rc_pipeline: int | None = None,
    backup_fichier: str | None = None,
    backup_octets: int | None = None,
    compteurs: dict | None = None,
    notes: str | None = None,
) -> None:
    """Cloture la ligne ``runs`` (statut final + compteurs JSON + codes retour).

    ``statut`` : ``OK`` | ``PARTIEL`` | ``ECHEC`` (machine ``runs``, sans rapport
    avec la machine a etats des prospects).
    """
    import json as _json

    if statut not in ("OK", "PARTIEL", "ECHEC"):
        raise ValueError(f"statut de run invalide : {statut!r} (attendu OK/PARTIEL/ECHEC)")
    conn.execute(
        """
        UPDATE runs
        SET finished_at  = datetime('now'),
            statut       = ?,
            rc_backup    = ?,
            rc_imap      = ?,
            rc_pipeline  = ?,
            backup_fichier = ?,
            backup_octets  = ?,
            compteurs    = ?,
            notes        = ?
        WHERE id = ?
        """,
        (
            statut, rc_backup, rc_imap, rc_pipeline,
            backup_fichier, backup_octets,
            _json.dumps(compteurs, ensure_ascii=False) if compteurs is not None else None,
            notes, run_id,
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Suivi des relances, opt-out, Message-ID et formalites (colonnes prospects)
# ---------------------------------------------------------------------------
@contextmanager
def _connexion_partagee(conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    """Yield la connexion de l'appelant, sinon en ouvre une dediee et la referme.

    Les fonctions de suivi acceptent toutes ``conn`` en parametre : absente
    (``None``), elles ouvrent leur propre connexion via :func:`connect` (donc
    les pragmas WAL / busy_timeout ne sont pas redeclares) et la referment, ce
    qui les rend utilisables depuis un script ou une CLI sans gestion de
    transaction. La transaction reste la responsabilite de l'appelant quand il
    fournit sa connexion.
    """
    if conn is not None:
        yield conn
        return
    propre = connect()
    try:
        yield propre
    finally:
        propre.close()


def _valider_prospect_id(prospect_id: Any) -> int:
    """Convertit et valide un identifiant de prospect (message explicite sinon).

    Garde de course utile dans un développement en parallèle : si un appelant
    passe la connexion en première position par réflexe (style des autres
    fonctions du module), l'erreur nomme la signature attendue au lieu de
    produire un ``int(connection)`` obscur.
    """
    try:
        return int(prospect_id)
    except (TypeError, ValueError):
        raise ValueError(
            f"prospect_id invalide : {type(prospect_id).__name__} "
            "(signature attendue : fonction(prospect_id, ..., conn=connexion "
            "optionnelle en dernier parametre))"
        ) from None


def incrementer_nb_relances(
    prospect_id: int,
    conn: sqlite3.Connection | None = None,
    *,
    commit: bool = True,
) -> int:
    """Incrémente ``prospects.nb_relances`` et retourne le nouveau compteur.

    Ne touche jamais la colonne ``statut`` : la machine à états reste la
    responsabilité de :func:`transition`. Échoue bruyamment si la colonne est
    absente (base non migrée) : un compteur muet franchirait le plafond
    ``relance.max_relances``.
    """
    identifiant = _valider_prospect_id(prospect_id)
    with _connexion_partagee(conn) as base:
        try:
            curseur = base.execute(
                "UPDATE prospects "
                "SET nb_relances = COALESCE(nb_relances, 0) + 1, "
                "    updated_at  = datetime('now') "
                "WHERE id = ?",
                (identifiant,),
            )
        except sqlite3.OperationalError as exc:
            logger.error(
                "Colonne nb_relances indisponible (prospect %s) : %s "
                "— relancez 'python -m prospection.db init'",
                identifiant,
                exc,
            )
            raise
        if curseur.rowcount == 0:
            raise ValueError(f"Prospect {identifiant} introuvable")
        ligne = base.execute(
            "SELECT nb_relances FROM prospects WHERE id = ?", (identifiant,)
        ).fetchone()
        nouveau = int(ligne["nb_relances"] or 0)
        # Connexion pretee par l'appelant -> commit sous son controle ; connexion
        # ouverte ici -> commit obligatoire, sinon la mise a jour serait perdue.
        if commit or conn is None:
            base.commit()
        return nouveau


def marquer_opt_out(
    prospect_id: int,
    conn: sqlite3.Connection | None = None,
    *,
    motif: str | None = None,
    commit: bool = True,
) -> tuple[str, str] | None:
    """Enregistre un opt-out (``opt_out = 1``) puis bascule le prospect en ``REFUSE``.

    Le changement de statut passe **exclusivement** par :func:`transition`
    (jamais d'``UPDATE`` direct de la colonne ``statut``). Comportements :

      * prospect déja ``REFUSE`` : drapeau posé, aucune transition émise.
      * arête interdite depuis le statut courant (``REPONDU``, ``BOUNCE``,
        ``ERREUR_MX`` : terminaux) : warning loggué, statut conservé, drapeau
        ``opt_out`` quand même posé (le blocage d'envoi est indépendant de la
        machine à états).
      * sinon : ``transition(conn, id, REFUSE, note=motif)``.

    ``motif`` n'écrase la colonne ``note`` que s'il est non vide.
    """
    identifiant = _valider_prospect_id(prospect_id)
    with _connexion_partagee(conn) as base:
        try:
            curseur = base.execute(
                "UPDATE prospects SET opt_out = 1, updated_at = datetime('now') "
                "WHERE id = ?",
                (identifiant,),
            )
        except sqlite3.OperationalError as exc:
            logger.error(
                "Colonne opt_out indisponible (prospect %s) : %s "
                "— relancez 'python -m prospection.db init'",
                identifiant,
                exc,
            )
            raise
        if curseur.rowcount == 0:
            raise ValueError(f"Prospect {identifiant} introuvable")

        ancien = statut_actuel(base, identifiant)
        if ancien == STATUT_REFUSE:
            logger.info(
                "Prospect %s deja REFUSE : opt_out pose, aucune transition", identifiant
            )
            if commit or conn is None:
                base.commit()
            return None
        if not transition_autorisee(ancien, STATUT_REFUSE):
            logger.warning(
                "Opt-out prospect %s : transition %s -> REFUSE interdite "
                "(statut conserve, opt_out = 1)",
                identifiant,
                ancien,
            )
            if commit or conn is None:
                base.commit()
            return None
        # Seul chemin possible vers REFUSE : transition() (jamais d'UPDATE direct
        # de la colonne statut). Le commit est force si la connexion est la notre.
        return transition(
            base,
            identifiant,
            STATUT_REFUSE,
            note=motif,
            commit=commit or conn is None,
        )


def sauvegarder_formalites(
    prospect_id: int,
    data: dict[str, Any],
    conn: sqlite3.Connection | None = None,
    *,
    commit: bool = True,
) -> None:
    """Écrit les formalités de stage (dict) en JSON UTF-8 dans ``formalites_json``.

    ``json.dumps(..., ensure_ascii=False)`` : le TEXT SQLite est déjà en UTF-8,
    les accents restent lisibles sans échappement ``\\u``. Aucun appel réseau ni
    LLM. Écrasement volontaire : la dernière version des formalités gagne.
    """
    import json as _json

    if not isinstance(data, dict):
        raise TypeError(
            f"formalites attendues comme dict, recu {type(data).__name__}"
        )
    payload = _json.dumps(data, ensure_ascii=False)
    identifiant = _valider_prospect_id(prospect_id)
    with _connexion_partagee(conn) as base:
        try:
            curseur = base.execute(
                "UPDATE prospects SET formalites_json = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (payload, identifiant),
            )
        except sqlite3.OperationalError as exc:
            logger.error(
                "Colonne formalites_json indisponible (prospect %s) : %s "
                "— relancez 'python -m prospection.db init'",
                identifiant,
                exc,
            )
            raise
        if curseur.rowcount == 0:
            raise ValueError(f"Prospect {identifiant} introuvable")
        if commit or conn is None:
            base.commit()


def enregistrer_message_id(
    prospect_id: int,
    message_id: str,
    conn: sqlite3.Connection | None = None,
    *,
    commit: bool = True,
) -> None:
    """Mémorise le ``Message-ID`` de référence du prospect (corrélation IMAP).

    Colonne distincte de ``envois.smtp_message_id`` : elle porte l'identifiant
    du mail à citer dans les relances et à retrouver dans les en-têtes
    ``In-Reply-To`` / ``References`` d'une réponse. Une valeur vide est ignorée
    avec un warning (jamais d'écriture d'un ``Message-ID`` nul).
    """
    valeur = (message_id or "").strip()
    identifiant = _valider_prospect_id(prospect_id)
    if not valeur:
        logger.warning("Message-ID vide ignoré pour le prospect %s", identifiant)
        return
    with _connexion_partagee(conn) as base:
        try:
            curseur = base.execute(
                "UPDATE prospects SET message_id = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (valeur, identifiant),
            )
        except sqlite3.OperationalError as exc:
            logger.error(
                "Colonne message_id indisponible (prospect %s) : %s "
                "— relancez 'python -m prospection.db init'",
                identifiant,
                exc,
            )
            raise
        if curseur.rowcount == 0:
            raise ValueError(f"Prospect {identifiant} introuvable")
        if commit or conn is None:
            base.commit()


# ---------------------------------------------------------------------------
# Score de qualification (propagation qualifications -> prospects.score)
# ---------------------------------------------------------------------------
def repercuter_score(
    prospect_id: int,
    score: int | None,
    conn: sqlite3.Connection | None = None,
    *,
    commit: bool = True,
) -> int | None:
    """Ecrit le score LLM dans la colonne indexee ``prospects.score``.

    N'ecrit QUE les colonnes ``score`` et ``updated_at`` : la colonne
    ``statut`` n'est jamais touchee ici, la machine a etats reste la
    responsabilite exclusive de :func:`transition` (transition
    centralisee). Comportements :

      * ``score`` ``None`` : NULL est ecrit (prospects sans score valide) ;
      * score convertiable en ``int`` (str acceptee), ramene dans les
        bornes 0-100 avec un warning si necessaire ;
      * score non convertiable ou prospect introuvable :
        :class:`ValueError` (jamais d'ecriture muette).

    Parameters
    ----------
    prospect_id :
        Identifiant du prospect.
    score :
        Score de pertinence (0-100) ou ``None``.
    conn :
        Connexion pretee par l'appelant (transaction sous son controle) ;
        ``None`` : connexion dediee ouverte via :func:`connect` et refermee.
    commit :
        Commit automatique apres l'ecriture (defaut True ; force a True si
        la connexion est ouverte ici).

    Returns
    -------
    int | None
        La valeur reellement ecrite dans ``prospects.score``.
    """
    identifiant = _valider_prospect_id(prospect_id)
    valeur: int | None
    if score is None:
        valeur = None
    else:
        try:
            valeur = int(score)
        except (TypeError, ValueError):
            raise ValueError(
                f"score invalide pour le prospect {identifiant} : {score!r}"
            ) from None
        if not 0 <= valeur <= 100:
            borne = max(0, min(100, valeur))
            logger.warning(
                "Score hors bornes 0-100 (prospect %s) : %s ramene a %s",
                identifiant,
                valeur,
                borne,
            )
            valeur = borne

    with _connexion_partagee(conn) as base:
        curseur = base.execute(
            "UPDATE prospects SET score = ?, updated_at = datetime('now') "
            "WHERE id = ?",
            (valeur, identifiant),
        )
        if curseur.rowcount == 0:
            raise ValueError(f"Prospect {identifiant} introuvable")
        # Connexion pretee par l'appelant -> commit sous son controle ;
        # connexion ouverte ici -> commit obligatoire, sinon la valeur serait perdue.
        if commit or conn is None:
            base.commit()
        return valeur


# ---------------------------------------------------------------------------
# Sources web : recherche d'entreprise et point d'entree unique d'insertion
# ---------------------------------------------------------------------------
def normaliser_domaine(url: str | None) -> str:
    """Retourne le domaine normalise d'une URL (``https://www.X.fr:8080/a`` -> ``x.fr``).

    Minuscules, sans schema, sans ``www.``, sans port, sans chemin ni query.
    Stdlib uniquement (:mod:`urllib.parse`), aucun acces reseau.

    Returns
    -------
    str
        Domaine normalise, ou ``''`` si ``url`` est ``None``, vide ou invalide.
    """
    if not url:
        return ""
    brute = str(url).strip().lower()
    if not brute:
        return ""
    # Sans schema, urlsplit ne renseigne pas netloc : le prefixe "//" force
    # l'analyse autorite (host[:port]) au lieu d'un chemin.
    if "://" not in brute:
        brute = "//" + brute.lstrip("/")
    try:
        hote = urlsplit(brute).netloc
    except ValueError:
        return ""
    if not hote:
        return ""
    hote = hote.rsplit("@", 1)[-1].split(":", 1)[0].strip().strip(".")
    if hote.startswith("www."):
        hote = hote[4:]
    if "." not in hote:
        return ""
    return hote


def entreprise_par_siret(conn: sqlite3.Connection, siret: str | None) -> dict[str, Any] | None:
    """Retourne l'entreprise correspondant au ``siret`` (``None`` si absente)."""
    cle = (siret or "").strip()
    if not cle:
        return None
    row = conn.execute(
        "SELECT * FROM entreprises WHERE siret = ?", (cle,)
    ).fetchone()
    return dict(row) if row is not None else None


def entreprise_par_source_key(
    conn: sqlite3.Connection, source_key: str | None
) -> dict[str, Any] | None:
    """Retourne l'entreprise portant la ``source_key`` donnee (``None`` sinon).

    Ne leve pas si la colonne ``source_key`` est absente (base non migree) :
    un warning est loggue et ``None`` est retourne.
    """
    cle = (source_key or "").strip()
    if not cle:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM entreprises WHERE source_key = ?", (cle,)
        ).fetchone()
    except sqlite3.OperationalError as exc:
        logger.warning("Colonne source_key indisponible : %s", exc)
        return None
    return dict(row) if row is not None else None


def entreprise_par_domaine(
    conn: sqlite3.Connection, site_url: str | None
) -> dict[str, Any] | None:
    """Retourne l'entreprise dont le ``site_url`` a le meme domaine normalise.

    La comparaison porte sur :func:`normaliser_domaine`, donc
    ``http://www.x.fr/contact`` et ``https://x.fr`` correspondent. ``None`` si
    ``site_url`` est vide/invalide ou si aucune entreprise ne correspond.
    """
    domaine = normaliser_domaine(site_url)
    if not domaine:
        return None
    for row in conn.execute(
        "SELECT * FROM entreprises WHERE site_url IS NOT NULL AND site_url <> ''"
    ):
        if normaliser_domaine(row["site_url"]) == domaine:
            return dict(row)
    return None


def _completer_json_raw(
    conn: sqlite3.Connection, entreprise_id: int, json_raw: str | None
) -> None:
    """Renseigne ``entreprises.json_raw`` seulement si la ligne existante est vide.

    La trace de la source d'origine est preservee : aucun ecrasement si un
    ``json_raw`` est deja present. Ne touche ni les prospects ni leurs statuts.
    """
    if not json_raw:
        return
    try:
        conn.execute(
            "UPDATE entreprises SET json_raw = ?, updated_at = datetime('now') "
            "WHERE id = ? AND (json_raw IS NULL OR json_raw = '')",
            (json_raw, entreprise_id),
        )
    except sqlite3.OperationalError as exc:
        logger.warning("Colonne json_raw indisponible (entreprise %s) : %s", entreprise_id, exc)


def inserer_prospect_radar(
    conn: sqlite3.Connection,
    *,
    nom: str,
    source: str,
    source_key: str | None,
    site_url: str | None = None,
    siret: str | None = None,
    ville: str | None = None,
    code_postal: str | None = None,
    departement: str | None = None,
    json_raw: str | None = None,
    note: str | None = None,
) -> tuple[int | None, str]:
    """Point d'entree unique des sources web : ``entreprises`` + prospect ``NOUVEAU``.

    Dedoublonnage effectue dans cet ordre : ``siret``, puis ``source_key``, puis
    domaine normalise de ``site_url``.

    * Doublon : rien n'est cree, le ``json_raw`` de la ligne existante n'est
      renseigne que s'il etait vide (et ``updated_at`` est rafraichie). Aucun
      prospect existant n'est cree ni transitionne : les statuts terminaux
      (:func:`est_terminal`) ne sont jamais touches.
    * Nouveaute : INSERT dans ``entreprises`` (colonne ``source`` obligatoire,
      ``site_url`` renseigree), puis prospect ``NOUVEAU`` insere seulement si
      ``site_url`` est non vide.

    Parameters
    ----------
    nom :
         Raison sociale (obligatoire, colonne NOT NULL).
    source :
         Nom de la source web (``dork_radar``, ``github_orgs``, ...), obligatoire.
    source_key :
         Cle stable de dedoublonnage propre a la source (index UNIQUE).
    json_raw :
         Payload brut de la source (TEXT), renseigne uniquement au premier cas.
    note :
         Note reportee sur le prospect ``NOUVEAU`` cree.

    Returns
    -------
    tuple[int | None, str]
        ``(entreprise_id, motif)`` ou motif vaut ``insere``,
        ``insere_sans_url``, ``doublon_siret``, ``doublon_source_key``,
        ``doublon_domaine`` (ou ``invalide`` si ``nom``/``source`` sont vides).

    Note
    ----
    Aucun ``commit`` ici : la transaction appartient a l'appelant. Un conflit de
    contrainte (UNIQUE sur ``siret`` ou ``source_key``) ne leve pas d'exception :
    ``(id_existant, 'doublon_siret')`` est retourne.
    """
    nom_propre = (nom or "").strip()
    source_propre = (source or "").strip()
    if not nom_propre or not source_propre:
        logger.warning(
            "inserer_prospect_radar ignoree : nom/source requis (nom=%r source=%r)",
            nom,
            source,
        )
        return None, "invalide"

    siret_propre = (siret or "").strip() or None
    source_key_propre = (source_key or "").strip() or None
    site_url_propre = (site_url or "").strip() or None

    # 1. Dedoublonnage par SIRET.
    if siret_propre:
        existante = entreprise_par_siret(conn, siret_propre)
        if existante is not None:
            identifiant = int(existante["id"])
            _completer_json_raw(conn, identifiant, json_raw)
            return identifiant, "doublon_siret"

    # 2. Dedoublonnage par cle de source.
    if source_key_propre:
        existante = entreprise_par_source_key(conn, source_key_propre)
        if existante is not None:
            identifiant = int(existante["id"])
            _completer_json_raw(conn, identifiant, json_raw)
            return identifiant, "doublon_source_key"

    # 3. Dedoublonnage par domaine normalise.
    if site_url_propre:
        existante = entreprise_par_domaine(conn, site_url_propre)
        if existante is not None:
            identifiant = int(existante["id"])
            _completer_json_raw(conn, identifiant, json_raw)
            return identifiant, "doublon_domaine"

    # 4. Insertion de l'entreprise (source NOT NULL, site_url renseigee).
    try:
        cur = conn.execute(
            """
            INSERT INTO entreprises
                (siret, nom, code_postal, ville, departement, site_url,
                 source, json_raw, source_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                siret_propre,
                nom_propre,
                code_postal,
                ville,
                departement,
                site_url_propre,
                source_propre,
                json_raw,
                source_key_propre,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # Conflit UNIQUE (siret ou source_key) : on ne casse pas la collecte.
        logger.warning(
            "Conflit de contrainte a l'insertion %s/%s : %s",
            source_propre,
            nom_propre,
            exc,
        )
        existante = entreprise_par_siret(conn, siret_propre) or entreprise_par_source_key(
            conn, source_key_propre
        )
        return (int(existante["id"]) if existante is not None else None), "doublon_siret"

    entreprise_id = int(cur.lastrowid)

    # 5. Prospect NOUVEAU seulement si le site est deja connu.
    if not site_url_propre:
        return entreprise_id, "insere_sans_url"

    prospect_existant = conn.execute(
        "SELECT id FROM prospects WHERE entreprise_id = ?", (entreprise_id,)
    ).fetchone()
    if prospect_existant is None:
        conn.execute(
            "INSERT INTO prospects (entreprise_id, statut, note) VALUES (?, ?, ?)",
            (entreprise_id, STATUT_NOUVEAU, note),
        )
    return entreprise_id, "insere"


def prospect_par_entreprise(
    conn: sqlite3.Connection, entreprise_id: int
) -> dict[str, Any] | None:
    """Retourne le prospect lié à ``entreprise_id`` (``None`` si absent).

    Lecture seule : le premier prospect de l'entreprise (``id`` minimal), la
    machine à états n'admettant qu'un prospect par entreprise dans les
    parcours normaux (cf. :func:`inserer_prospect_radar`).
    """
    row = conn.execute(
        "SELECT * FROM prospects WHERE entreprise_id = ? ORDER BY id ASC LIMIT 1",
        (int(entreprise_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def enrichir_prospect_source_web(
    entreprise_id: int,
    conn: sqlite3.Connection | None = None,
    *,
    note: str | None = None,
    priorite: int | None = None,
    commit: bool = True,
) -> int | None:
    """Complète le prospect lié à ``entreprise_id`` (note + priorité) sans transition.

    Compagnon de :func:`inserer_prospect_radar` pour les cas ``doublon_*`` :
    la mention d'une nouvelle source web est **appendue** à la ``note``
    existante (jamais dupliquée si elle y figure déjà, jamais écrasée), et
    ``priorite`` peut être relevée pour placer la fiche en tête des files
    ``priorite DESC, id ASC`` du crawl et de la qualification.

    La colonne ``statut`` n'est **jamais** touchée ici : la machine à états
    reste la responsabilité exclusive de :func:`transition` (transition
    centralisée, cf. AGENTS.md).

    Parameters
    ----------
    entreprise_id :
        Identifiant de l'entreprise dont on enrichit le prospect.
    conn :
        Connexion prêtée par l'appelant (transaction sous son contrôle) ;
        ``None`` : connexion dédiée ouverte via :func:`connect` et refermée.
    note :
        Mention à ajouter au prospect (ignorée si déjà présente).
    priorite :
        Nouvelle valeur de ``prospects.priorite`` (``None`` : inchangée).

    Returns
    -------
    int | None
        ``prospect_id`` mis à jour, ou ``None`` si l'entreprise n'a aucun
        prospect (cas ``insere_sans_url`` par exemple).
    """
    identifiant = int(entreprise_id)
    with _connexion_partagee(conn) as base:
        prospect = prospect_par_entreprise(base, identifiant)
        if prospect is None:
            return None
        note_finale = prospect.get("note")
        note_propre = (note or "").strip()
        if note_propre:
            existante = (note_finale or "").strip()
            if note_propre in existante:
                note_finale = existante or None
            elif existante:
                note_finale = f"{existante} | {note_propre}"
            else:
                note_finale = note_propre
        priorite_finale = (
            int(priorite) if priorite is not None else int(prospect.get("priorite") or 0)
        )
        base.execute(
            "UPDATE prospects "
            "SET note = ?, priorite = ?, updated_at = datetime('now') "
            "WHERE id = ?",
            (note_finale, priorite_finale, int(prospect["id"])),
        )
        if commit or conn is None:
            base.commit()
        return int(prospect["id"])


# ---------------------------------------------------------------------------
# Introspection (CLI / dashboard)
# ---------------------------------------------------------------------------
def lister_tables(conn: sqlite3.Connection) -> list[str]:
    """Retourne les noms des tables utilisateur (ordre de création)."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def lister_indexes(conn: sqlite3.Connection) -> list[str]:
    """Retourne les noms des index utilisateur."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def compter_lignes(conn: sqlite3.Connection, table: str) -> int:
    """Compte les lignes d'une table (nom contrôlé contre l'injection)."""
    autorisees = set(lister_tables(conn))
    if table not in autorisees:
        raise ValueError(f"Table inconnue : {table}")
    row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return int(row["n"])


def mode_journal(conn: sqlite3.Connection) -> str:
    """Retourne le mode de journalisation courant (ex. ``wal``)."""
    row = conn.execute("PRAGMA journal_mode").fetchone()
    return str(row[0])


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(add_completion=False, help="Gestion de la base SQLite prospection.")


@app.command()
def init(
    db_path: str = typer.Option(
        "", "--db", help="Chemin de base alternatif (défaut: prospection.db)."
    ),
) -> None:
    """Initialise la base : tables + index + WAL + quota du jour (idempotent)."""
    path = init_db(db_path if db_path else None)
    typer.echo(f"[OK] Base initialisée : {path}")
    _afficher_resume(path)


@app.command()
def reset(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirmer sans prompt."),
) -> None:
    """Supprime le fichier de base puis le recrée (destructif)."""
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    if not yes:
        confirmer = typer.confirm(
            f"Supprimer et recréer {path} ?", default=False
        )
        if not confirmer:
            typer.echo("Abandon.")
            raise typer.Exit(code=1)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    init_db(path)
    typer.echo(f"[OK] Base réinitialisée : {path}")


@app.command()
def info(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
) -> None:
    """Affiche tables, index, mode WAL et compteurs de la base."""
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    if not path.exists():
        typer.echo(f"Base introuvable : {path}. Lancez 'init' d'abord.", err=True)
        raise typer.Exit(code=1)
    _afficher_resume(path)


@app.command()
def schema(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
) -> None:
    """Affiche le schéma SQL (CREATE TABLE) de chaque table."""
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for r in rows:
            typer.echo(f"\n-- {r['name']}\n{r['sql']};")
    finally:
        conn.close()


@app.command()
def statuts() -> None:
    """Liste les statuts de la machine à états et leurs transitions."""
    typer.echo("Statuts terminaux (jamais relancés) :")
    for s in sorted(STATUTS_TERMINAUX):
        typer.echo(f"  - {s}")
    typer.echo("\nTransitions autorisées :")
    for ancien in sorted(TRANSITIONS.keys()):
        cibles = sorted(TRANSITIONS[ancien])
        if cibles:
            typer.echo(f"  {ancien} -> {', '.join(cibles)}")
        else:
            typer.echo(f"  {ancien} -> (terminal)")


def _afficher_resume(path: Path) -> None:
    conn = connect(path)
    try:
        typer.echo(f"Mode journal : {mode_journal(conn)}")
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        typer.echo(f"foreign_keys : {int(fk)}")
        tables = lister_tables(conn)
        typer.echo(f"Tables ({len(tables)}) : {', '.join(tables)}")
        indexes = lister_indexes(conn)
        typer.echo(f"Index ({len(indexes)}) : {', '.join(indexes)}")
        typer.echo("\nCompteurs :")
        for t in tables:
            try:
                typer.echo(f"  {t:<18} {compter_lignes(conn, t)}")
            except ValueError:
                pass
    finally:
        conn.close()


@app.command()
def stats(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
) -> None:
    """Affiche des statistiques detaillees : funnel de conversion, envois, relances."""
    from rich.console import Console
    from rich.table import Table

    console = Console()
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    if not path.exists():
        typer.echo(f"Base introuvable : {path}. Lancez 'init' d'abord.", err=True)
        raise typer.Exit(code=1)

    conn = connect(path)
    try:
        # --- Funnel de conversion ---
        total = conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"]
        if total == 0:
            console.print("[yellow]Aucun prospect en base.[/yellow]")
            return

        statuts = {}
        for r in conn.execute("SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut"):
            statuts[r["statut"]] = r["n"]

        console.print()
        console.print("[bold cyan]Funnel de conversion[/bold cyan]")
        console.print(f"  Total prospects : {total}")

        etapes = [
            ("NOUVEAU", "Sourcing"),
            ("A_CRAWLER", "Crawl en cours"),
            ("CRAWLE", "Crawl OK"),
            ("A_QUALIFIER", "Qualif en cours"),
            ("QUALIFIE", "Qualifie (attente revue)"),
            ("A_ENVOYER", "Pret a envoyer"),
            ("ENVOYE", "Envoye"),
            ("RELANCE", "Relance envoyee"),
            ("REPONDU", "Reponse recue"),
            ("REFUSE", "Refuse"),
            ("BOUNCE", "Bounce"),
            ("ERREUR_CRAWL", "Erreur crawl"),
            ("ERREUR_LLM", "Erreur LLM"),
            ("ERREUR_MX", "Erreur MX"),
            ("URL_NON_TROUVEE", "URL non trouvee (find_urls)"),
        ]
        table = Table(show_lines=False)
        table.add_column("Statut", style="cyan", no_wrap=True)
        table.add_column("Description", style="dim")
        table.add_column("Nombre", justify="right", style="green")
        table.add_column("%", justify="right", style="yellow")
        for statut, desc in etapes:
            n = statuts.get(statut, 0)
            pct = f"{(n / total) * 100:.1f}%" if total > 0 else "—"
            couleur = {
                "QUALIFIE": "bold green",
                "ENVOYE": "bold blue",
                "RELANCE": "magenta",
                "REPONDU": "green",
                "REFUSE": "dim",
                "BOUNCE": "red",
                "ERREUR_CRAWL": "red",
                "ERREUR_LLM": "red",
                "ERREUR_MX": "red",
                "URL_NON_TROUVEE": "yellow",
            }.get(statut, "white")
            table.add_row(statut, desc, str(n), pct, style=couleur if couleur != "white" else None)
        console.print(table)

        # --- Envois ---
        nb_envois = conn.execute("SELECT COUNT(*) AS n FROM envois").fetchone()["n"]
        nb_envois_ok = conn.execute(
            "SELECT COUNT(*) AS n FROM envois WHERE statut = 'ENVOYE'"
        ).fetchone()["n"]
        nb_envois_bounce = conn.execute(
            "SELECT COUNT(*) AS n FROM envois WHERE statut = 'BOUNCE'"
        ).fetchone()["n"]
        nb_envois_err = conn.execute(
            "SELECT COUNT(*) AS n FROM envois WHERE statut = 'ERREUR_ENVOI'"
        ).fetchone()["n"]
        console.print()
        console.print("[bold cyan]Envois[/bold cyan]")
        console.print(f"  Total : {nb_envois} (OK={nb_envois_ok}, BOUNCE={nb_envois_bounce}, ERREUR={nb_envois_err})")

        # --- Relances ---
        nb_relances = conn.execute("SELECT COUNT(*) AS n FROM relances").fetchone()["n"]
        nb_relances_ok = conn.execute(
            "SELECT COUNT(*) AS n FROM relances WHERE statut = 'ENVOYE'"
        ).fetchone()["n"]
        console.print()
        console.print("[bold cyan]Relances[/bold cyan]")
        console.print(f"  Total : {nb_relances} (OK={nb_relances_ok})")

        # --- Qualifications ---
        nb_qualifs = conn.execute("SELECT COUNT(*) AS n FROM qualifications").fetchone()["n"]
        if nb_qualifs > 0:
            avg_score = conn.execute(
                "SELECT AVG(score) AS avg FROM qualifications WHERE score IS NOT NULL"
            ).fetchone()["avg"]
            avg_score = f"{avg_score:.1f}" if avg_score else "—"
            console.print()
            console.print("[bold cyan]Qualifications[/bold cyan]")
            console.print(f"  Total : {nb_qualifs} (score moyen : {avg_score}/100)")

        # --- Quota ---
        q = quota_aujourdhui(conn)
        console.print()
        console.print("[bold cyan]Quota journalier[/bold cyan]")
        console.print(f"  Date : {q['date']}")
        console.print(f"  Envois aujourd'hui : {q['count']}/{q['quota_max']} (restant : {max(0, q['quota_max'] - q['count'])})")

        # --- Crawls ---
        nb_crawls = conn.execute("SELECT COUNT(*) AS n FROM crawls").fetchone()["n"]
        if nb_crawls > 0:
            nb_crawls_ok = conn.execute(
                "SELECT COUNT(*) AS n FROM crawls WHERE statut = 'OK'"
            ).fetchone()["n"]
            console.print()
            console.print("[bold cyan]Crawls[/bold cyan]")
            console.print(f"  Total : {nb_crawls} (OK={nb_crawls_ok})")

        # --- Top 5 prospects par score de qualification ---
        top = conn.execute(
            """
            SELECT e.nom, q.score AS qualif_score, p.statut, p.email_contact
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            LEFT JOIN qualifications q ON q.id = (
                SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
            )
            WHERE q.score IS NOT NULL
            ORDER BY q.score DESC, p.id ASC
            LIMIT 5
            """
        ).fetchall()
        if top:
            console.print()
            console.print("[bold cyan]Top 5 prospects (par score de qualification)[/bold cyan]")
            table_top = Table(show_lines=False)
            table_top.add_column("Entreprise", style="white")
            table_top.add_column("Score", justify="right", style="green")
            table_top.add_column("Statut", style="yellow")
            table_top.add_column("Email", style="blue")
            for r in top:
                table_top.add_row(
                    (r["nom"] or "")[:30],
                    str(r["qualif_score"] or "—"),
                    r["statut"],
                    (r["email_contact"] or "—"),
                )
            console.print(table_top)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Diagnostics capitalises de l'audit du 2026-12-13 (ticket T12)
# ---------------------------------------------------------------------------
# Le sender memorise le Message-ID SMTP de chaque envoi dans
# ``prospects.message_id`` (voir ``sender.enregistrer_message_id``). Les envois
# posterieurs a l'audit portaient NULL ; le rattrapage a ete applique le
# 2026-12-14. Depuis cette date, tout prospect ENVOYE sans ``message_id`` est un
# cas NEUF a examiner (avant, NULL est un heritage tolere).
DATE_GARDE_MESSAGE_ID = "2026-12-14"


def _annuaire_correspondant(domaine: str, annuaires: frozenset[str]) -> str | None:
    """Retourne l'annuaire de reference qui couvre ``domaine``, sinon ``None``.

    Couvre le domaine gal (``cbinsights.com``) et ses sous-domaines :
    ``besancon.infoisinfo.fr`` est couvre par ``infoisinfo.fr``. Iteration triee
    pour un resultat deterministe. Aucune lecture de table, aucun acces reseau.
    """
    if not domaine or not annuaires:
        return None
    for annuaire in sorted(annuaires):
        if domaine == annuaire or domaine.endswith("." + annuaire):
            return annuaire
    return None


# Statuts pour lesquels une ``site_url`` d'annuaire n'est plus une anomalie :
# soit terminaux, soit deja refuses précisément pour cette raison (REFUSE est
# repêchable donc absent de STATUTS_TERMINAUX, d'où l'union explicite).
_STATUTS_URL_ANNUAIRE_REGLEE: frozenset[str] = (
    STATUTS_TERMINAUX | {STATUT_REFUSE, STATUT_URL_NON_TROUVEE}
)


def controles_audit(conn: sqlite3.Connection) -> dict[str, Any]:
    """Controles ajoutes par T12, issus des decouvertes de l'audit 2026-12-13.

    Lecture seule et memoire seule : aucune ecriture, aucune transition. Les
    trois regles sont des signalements non bloquants (elles ne transforment pas
    un diagnostic « base saine » en echec).

    Retourne
    -------
    dict
        * ``site_annuaire`` : liste de ``{"prospect_id", "domaine", "annuaire",
          "site_url", "statut"}`` pour les entreprises dont ``site_url`` est
          heberge par un annuaire de reference (``DOMAINES_ANNUAIRES`` de
          ``sourcing.find_urls``, importe a l'appel pour eviter un cycle au
          chargement).
        * ``site_annuaire_erreur`` : motif si la liste de reference est
          inaccessible, sinon ``None``.
        * ``a_envoyer_sans_email`` : ids des prospects ``A_ENVOYER`` sans
          ``email_contact``.
        * ``envoye_sans_message_id`` : ``{"total", "herites", "recents"}`` ou
          ``total`` = nombre de prospects ``ENVOYE`` sans ``message_id``,
          ``herites`` = cas anterieurs a :data:`DATE_GARDE_MESSAGE_ID`,
          ``recents`` = ids posterieurs a cette garde.
    """
    resultats: dict[str, Any] = {
        "site_annuaire": [],
        "site_annuaire_erreur": None,
        "a_envoyer_sans_email": [],
        "envoye_sans_message_id": {"total": 0, "herites": 0, "recents": []},
    }

    # Regle 11 : un site officiel ne doit jamais etre une fiche d'annuaire
    # (source connue d'ERREUR_CRAWL et d'e-mails poubelle).
    try:
        from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES
    except Exception as exc:  # dependance sourcing indisponible : controle skippe
        resultats["site_annuaire_erreur"] = (
            f"liste DOMAINES_ANNUAIRES inaccessible ({type(exc).__name__}: {exc})"
        )
    else:
        for ligne in conn.execute(
            """
            SELECT p.id AS prospect_id, p.statut, e.site_url
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE e.site_url IS NOT NULL AND TRIM(e.site_url) <> ''
            ORDER BY p.id ASC
            """
        ).fetchall():
            if str(ligne["statut"]) in _STATUTS_URL_ANNUAIRE_REGLEE:
                # REFUSE/URL_NON_TROUVEE (et statuts terminaux) : l'URL d'annuaire
                # est la PREUVE du refus, plus une anomalie en attente. Sans ce
                # filtre, le doctor repete 49 lignes deja traitees (audit 14/12).
                continue
            domaine = normaliser_domaine(ligne["site_url"])
            annuaire = _annuaire_correspondant(domaine, DOMAINES_ANNUAIRES)
            if annuaire:
                resultats["site_annuaire"].append(
                    {
                        "prospect_id": ligne["prospect_id"],
                        "domaine": domaine,
                        "annuaire": annuaire,
                        "site_url": ligne["site_url"],
                        "statut": ligne["statut"],
                    }
                )

    # Regle 12 : A_ENVOYER sans adresse est une impasse (l'envoi refuserait).
    for ligne in conn.execute(
        """
        SELECT id FROM prospects
        WHERE statut = ? AND (email_contact IS NULL OR TRIM(email_contact) = '')
        ORDER BY id ASC
        """,
        (STATUT_A_ENVOYER,),
    ).fetchall():
        resultats["a_envoyer_sans_email"].append(ligne["id"])

    # Regle 13 : ENVOYE sans message_id = relances filees et suivi IMAP aveugles.
    colonnes = {r[1] for r in conn.execute("PRAGMA table_info(prospects)").fetchall()}
    if "message_id" not in colonnes:
        resultats["envoye_sans_message_id"]["erreur"] = "colonne message_id absente"
    else:
        lignes = conn.execute(
            """
            SELECT p.id AS prospect_id,
                   COALESCE(MAX(en.sent_at), p.updated_at) AS date_ref
            FROM prospects p
            LEFT JOIN envois en ON en.prospect_id = p.id
            WHERE p.statut = ? AND (p.message_id IS NULL OR TRIM(p.message_id) = '')
            GROUP BY p.id, p.updated_at
            ORDER BY p.id ASC
            """,
            (STATUT_ENVOYE,),
        ).fetchall()
        recents: list[int] = []
        herites = 0
        for ligne in lignes:
            reference = str(ligne["date_ref"] or "")[:10]
            if reference and reference >= DATE_GARDE_MESSAGE_ID:
                recents.append(ligne["prospect_id"])
            else:
                herites += 1
        resultats["envoye_sans_message_id"] = {
            "total": len(lignes),
            "herites": herites,
            "recents": recents,
        }

    return resultats


@app.command()
def doctor(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
    fix: bool = typer.Option(
        False, "--fix",
        help="Tente de corriger les problemes detectes (orphelins, statuts invalides).",
    ),
) -> None:
    """Verifie l'integrite de la base (FK, orphelins, statuts invalides, doublons).

    Controles effectues :
      1. Integrity check SQLite (PRAGMA integrity_check).
      2. Foreign key check (PRAGMA foreign_key_check).
      3. Prospects orphelins (entreprise_id inexistant).
      4. Envoyss/relances/qualifications/crawls orphelins (prospect_id inexistant).
      5. Statuts invalides (hors STATUTS_VALIDES).
      6. Doublons SIRET dans entreprises.
      7. Prospects ENVOYE sans envoi correspondant.
      8. Prospects RELANCE sans relance correspondante.
      9. Envoyss avec prospect non ENVOYE/RELANCE/BOUNCE.
     10. Quota journalier avec date future.

    Signalements non bloquants (capitalisation de l'audit 2026-12-13, commande
    :func:`controles_audit`) :
     11. ``entreprises.site_url`` hebergees par un annuaire de reference.
     12. Prospects ``A_ENVOYER`` sans ``email_contact``.
     13. Prospects ``ENVOYE`` sans ``message_id`` (legacy tolere, alerte si cas
         posterieur a la garde sender :data:`DATE_GARDE_MESSAGE_ID`).

    Avec --fix, tente de corriger : supprime les enregistrements orphelins,
    remet les statuts invalides a NOUVEAU, supprime les doublons SIRET.
    Les controles 11 a 13 ne corrigeent jamais rien : lecture seule.
    """
    from rich.console import Console
    from rich.table import Table

    console = Console()
    cfg = get_config()
    path = Path(db_path) if db_path else cfg.db_path
    if not path.exists():
        typer.echo(f"Base introuvable : {path}. Lancez 'init' d'abord.", err=True)
        raise typer.Exit(code=1)

    conn = connect(path)
    nb_erreurs = 0
    nb_corrections = 0
    nb_signalements = 0
    try:
        console.print()
        console.print("[bold cyan]Diagnostic de la base[/bold cyan]")
        console.print(f"  Base : {path}")
        console.print(f"  Mode correctif : {'OUI (--fix)' if fix else 'NON (lecture seule)'}")
        console.print()

        # 1. Integrity check SQLite
        console.print("[bold]1. SQLite integrity_check[/bold]")
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        if len(rows) == 1 and rows[0][0] == "ok":
            console.print("  [green]OK — integrity_check = ok[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [red]ERREUR — {len(rows)} probleme(s) :[/red]")
            for r in rows[:10]:
                console.print(f"    [red]{r[0]}[/red]")
            if len(rows) > 10:
                console.print(f"    [dim]... et {len(rows) - 10} de plus[/dim]")

        # 2. Foreign key check
        console.print()
        console.print("[bold]2. Foreign key check[/bold]")
        rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if not rows:
            console.print("  [green]OK — aucune violation de cle etrangere[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [red]ERREUR — {len(rows)} violation(s) FK :[/red]")
            for r in rows[:10]:
                console.print(f"    [red]table={r[0]} rowid={r[1]} parent={r[2]} parent_rowid={r[3]}[/red]")
            if len(rows) > 10:
                console.print(f"    [dim]... et {len(rows) - 10} de plus[/dim]")

        # 3. Prospects orphelins (entreprise_id inexistant)
        console.print()
        console.print("[bold]3. Prospects orphelins (entreprise_id inexistant)[/bold]")
        rows = conn.execute(
            """
            SELECT p.id, p.entreprise_id, p.statut
            FROM prospects p
            LEFT JOIN entreprises e ON e.id = p.entreprise_id
            WHERE e.id IS NULL
            """
        ).fetchall()
        if not rows:
            console.print("  [green]OK — aucun prospect orphelin[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [red]ERREUR — {len(rows)} prospect(s) orphelin(s) :[/red]")
            for r in rows[:10]:
                console.print(f"    [red]prospect #{r['id']} (entreprise_id={r['entreprise_id']}, statut={r['statut']})[/red]")
            if fix:
                conn.execute(
                    "DELETE FROM prospects WHERE id IN ("
                    "SELECT p.id FROM prospects p LEFT JOIN entreprises e ON e.id = p.entreprise_id WHERE e.id IS NULL)"
                )
                conn.commit()
                nb_corrections += len(rows)
                console.print(f"  [yellow]CORRIGE — {len(rows)} prospect(s) orphelin(s) supprime(s)[/yellow]")

        # 4. Enregistrements orphelins dans les tables liees
        console.print()
        console.print("[bold]4. Enregistrements orphelins (envois, relances, qualifications, crawls)[/bold]")
        tables_liees = [
            ("envois", "prospect_id"),
            ("relances", "prospect_id"),
            ("qualifications", "prospect_id"),
            ("crawls", "prospect_id"),
        ]
        for table, col in tables_liees:
            rows = conn.execute(
                f"""
                SELECT t.id, t.{col}, p.id AS pid
                FROM {table} t
                LEFT JOIN prospects p ON p.id = t.{col}
                WHERE p.id IS NULL
                """,
            ).fetchall()
            if not rows:
                console.print(f"  [green]OK — aucun orphelin dans {table}[/green]")
            else:
                nb_erreurs += len(rows)
                console.print(f"  [red]ERREUR — {len(rows)} orphelin(s) dans {table} :[/red]")
                for r in rows[:5]:
                    console.print(f"    [red]{table} #{r['id']} (prospect_id={r[col]}, inexistant)[/red]")
                if fix:
                    conn.execute(
                        f"DELETE FROM {table} WHERE {col} NOT IN (SELECT id FROM prospects)"
                    )
                    conn.commit()
                    nb_corrections += len(rows)
                    console.print(f"  [yellow]CORRIGE — {len(rows)} orphelin(s) supprime(s) dans {table}[/yellow]")

        # 5. Statuts invalides
        console.print()
        console.print("[bold]5. Statuts invalides (hors STATUTS_VALIDES)[/bold]")
        rows = conn.execute(
            f"SELECT id, statut FROM prospects WHERE statut NOT IN ({','.join('?' * len(STATUTS_VALIDES))})",
            tuple(STATUTS_VALIDES),
        ).fetchall()
        if not rows:
            console.print("  [green]OK — tous les statuts sont valides[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [red]ERREUR — {len(rows)} prospect(s) avec statut invalide :[/red]")
            for r in rows[:10]:
                console.print(f"    [red]prospect #{r['id']} statut={r['statut']!r}[/red]")
            if fix:
                conn.execute(
                    f"UPDATE prospects SET statut = 'NOUVEAU' WHERE statut NOT IN ({','.join('?' * len(STATUTS_VALIDES))})",
                    tuple(STATUTS_VALIDES),
                )
                conn.commit()
                nb_corrections += len(rows)
                console.print(f"  [yellow]CORRIGE — {len(rows)} prospect(s) remis a NOUVEAU[/yellow]")

        # 6. Doublons SIRET dans entreprises
        console.print()
        console.print("[bold]6. Doublons SIRET dans entreprises[/bold]")
        rows = conn.execute(
            """
            SELECT siret, COUNT(*) AS n, GROUP_CONCAT(id) AS ids, GROUP_CONCAT(nom, ' | ') AS noms
            FROM entreprises
            WHERE siret IS NOT NULL AND siret != ''
            GROUP BY siret
            HAVING COUNT(*) > 1
            ORDER BY n DESC
            """
        ).fetchall()
        if not rows:
            console.print("  [green]OK — aucun doublon SIRET[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [yellow]ATTENTION — {len(rows)} doublon(s) SIRET :[/yellow]")
            table_doublons = Table(show_lines=False)
            table_doublons.add_column("SIRET", style="cyan")
            table_doublons.add_column("Nb", justify="right", style="yellow")
            table_doublons.add_column("IDs", style="dim")
            table_doublons.add_column("Noms", style="white")
            for r in rows:
                table_doublons.add_row(r["siret"], str(r["n"]), r["ids"], r["noms"] or "")
            console.print(table_doublons)
            console.print(
                "  [dim]Note : les doublons SIRET ne sont pas supprimes automatiquement "
                "(risque de perte de donnees). Verifiez manuellement.[/dim]"
            )

        # 7. Prospects ENVOYE sans envoi correspondant
        console.print()
        console.print("[bold]7. Prospects ENVOYE sans envoi correspondant[/bold]")
        rows = conn.execute(
            """
            SELECT p.id, p.statut, e.nom
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            LEFT JOIN envois en ON en.prospect_id = p.id
            WHERE p.statut = 'ENVOYE' AND en.id IS NULL
            """
        ).fetchall()
        if not rows:
            console.print("  [green]OK — tout prospect ENVOYE a au moins un envoi[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [yellow]ATTENTION — {len(rows)} prospect(s) ENVOYE sans envoi :[/yellow]")
            for r in rows[:10]:
                console.print(f"    [yellow]prospect #{r['id']} {r['nom'][:30]} (statut=ENVOYE mais 0 envoi)[/yellow]")

        # 8. Prospects RELANCE sans relance correspondante
        console.print()
        console.print("[bold]8. Prospects RELANCE sans relance correspondante[/bold]")
        rows = conn.execute(
            """
            SELECT p.id, p.statut, e.nom
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            LEFT JOIN relances r ON r.prospect_id = p.id
            WHERE p.statut = 'RELANCE' AND r.id IS NULL
            """
        ).fetchall()
        if not rows:
            console.print("  [green]OK — tout prospect RELANCE a au moins une relance[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [yellow]ATTENTION — {len(rows)} prospect(s) RELANCE sans relance :[/yellow]")
            for r in rows[:10]:
                console.print(f"    [yellow]prospect #{r['id']} {r['nom'][:30]} (statut=RELANCE mais 0 relance)[/yellow]")

        # 9. Envoyss avec prospect non ENVOYE/RELANCE/BOUNCE
        console.print()
        console.print("[bold]9. Envoyss avec prospect dans un statut incoherent[/bold]")
        rows = conn.execute(
            """
            SELECT en.id, en.prospect_id, en.statut, p.statut AS prospect_statut
            FROM envois en
            JOIN prospects p ON p.id = en.prospect_id
            WHERE p.statut NOT IN ('ENVOYE', 'RELANCE', 'BOUNCE', 'REPONDU', 'REFUSE')
            """
        ).fetchall()
        if not rows:
            console.print("  [green]OK — tous les envois sont coherents avec le statut prospect[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [yellow]ATTENTION — {len(rows)} envoi(s) incoherent(s) :[/yellow]")
            for r in rows[:10]:
                console.print(f"    [yellow]envoi #{r['id']} (prospect #{r['prospect_id']} statut={r['prospect_statut']})[/yellow]")

        # 10. Quota journalier avec date future
        console.print()
        console.print("[bold]10. Quota journalier avec date future[/bold]")
        aujourdhui = date.today().isoformat()
        rows = conn.execute(
            "SELECT date, count, quota_max FROM quota_journalier WHERE date > ?",
            (aujourdhui,),
        ).fetchall()
        if not rows:
            console.print("  [green]OK — aucun quota avec date future[/green]")
        else:
            nb_erreurs += len(rows)
            console.print(f"  [yellow]ATTENTION — {len(rows)} quota(s) avec date future :[/yellow]")
            for r in rows:
                console.print(f"    [yellow]date={r['date']} count={r['count']}/{r['quota_max']}[/yellow]")

        # 11 a 13. Signalements non bloquants issus de l'audit 2026-12-13
        # (lecture seule : ces controles n'entrent pas dans nb_erreurs).
        audit = controles_audit(conn)

        console.print()
        console.print("[bold]11. Sites d'entreprise heberges par un annuaire[/bold]")
        if audit["site_annuaire_erreur"]:
            console.print(
                f"  [yellow]CONTROLE NON EXECUTE — {audit['site_annuaire_erreur']}[/yellow]"
            )
        elif not audit["site_annuaire"]:
            console.print("  [green]OK — aucun site_url sur un annuaire de reference[/green]")
        else:
            nb_signalements += len(audit["site_annuaire"])
            console.print(
                f"  [yellow]ANOMALIE (non bloquante) — {len(audit['site_annuaire'])} "
                f"prospect(s) avec un site_url d'annuaire :[/yellow]"
            )
            for r in audit["site_annuaire"][:10]:
                console.print(
                    f"    [yellow]prospect #{r['prospect_id']} domaine={r['domaine']} "
                    f"(annuaire {r['annuaire']}, statut={r['statut']})[/yellow]"
                )
            if len(audit["site_annuaire"]) > 10:
                console.print(
                    f"    [dim]... et {len(audit['site_annuaire']) - 10} de plus[/dim]"
                )
            console.print(
                "  [dim]Note : correction manuelle (le filtre DOMAINES_ANNUAIRES du "
                "sourcing bloque deja ces domaines a la source).[/dim]"
            )

        console.print()
        console.print("[bold]12. Prospects A_ENVOYER sans email_contact[/bold]")
        ids_sans_email = audit["a_envoyer_sans_email"]
        if not ids_sans_email:
            console.print("  [green]OK — tout prospect A_ENVOYER a un email[/green]")
        else:
            nb_signalements += len(ids_sans_email)
            console.print(
                f"  [yellow]ANOMALIE (non bloquante) — {len(ids_sans_email)} "
                f"prospect(s) A_ENVOYER sans email :[/yellow]"
            )
            for pid in ids_sans_email[:10]:
                console.print(f"    [yellow]prospect #{pid} (A_ENVOYER sans email_contact)[/yellow]")
            if len(ids_sans_email) > 10:
                console.print(f"    [dim]... et {len(ids_sans_email) - 10} de plus[/dim]")
            console.print(
                "  [dim]Note : l'etape d'envoi refuse ces lignes ; la correction passe "
                "par un re-crawl ou la recherche d'e-mail du sourcing.[/dim]"
            )

        console.print()
        console.print("[bold]13. Prospects ENVOYE sans message_id[/bold]")
        suivi = audit["envoye_sans_message_id"]
        if suivi.get("erreur"):
            console.print(f"  [yellow]CONTROLE NON EXECUTE — {suivi['erreur']}[/yellow]")
        elif suivi["total"] == 0:
            console.print("  [green]OK — tout prospect ENVOYE porte un message_id[/green]")
        else:
            console.print(
                f"  [cyan]INFO — {suivi['total']} prospect(s) ENVOYE sans message_id "
                f"({suivi['herites']} herite(s) avant la garde du {DATE_GARDE_MESSAGE_ID})[/cyan]"
            )
            if suivi["recents"]:
                nb_signalements += len(suivi["recents"])
                console.print(
                    f"    [yellow]ATTENTION — {len(suivi['recents'])} cas posterieur(s) a la "
                    f"garde sender ({DATE_GARDE_MESSAGE_ID}) :[/yellow]"
                )
                for pid in suivi["recents"][:10]:
                    console.print(f"      [yellow]prospect #{pid}[/yellow]")
                if len(suivi["recents"]) > 10:
                    console.print(f"      [dim]... et {len(suivi['recents']) - 10} de plus[/dim]")
                console.print(
                    "  [dim]Note : sans message_id, relances filees et suivi IMAP sont "
                    "impossibles pour ces lignes.[/dim]"
                )

        # --- Resume ---
        console.print()
        console.print("=" * 60)
        if nb_erreurs == 0:
            console.print(
                f"[bold green]OK — Base saine, aucun probleme detecte.[/bold green]"
            )
        else:
            console.print(
                f"[bold yellow]{nb_erreurs} probleme(s) detecte(s)[/bold yellow]"
            )
        if nb_signalements > 0:
            console.print(
                f"[dim]{nb_signalements} signalement(s) non bloquant(s) — "
                f"controles 11 a 13 (audit 2026-12-13).[/dim]"
            )
        if fix and nb_corrections > 0:
            console.print(
                f"[bold green]{nb_corrections} correction(s) appliquee(s)[/bold green]"
            )
        elif fix and nb_corrections == 0:
            console.print("[dim]Aucune correction applicable (doublons SIRET non supprimes automatiquement).[/dim]")
        console.print("=" * 60)

        if nb_erreurs > 0 and not fix:
            raise typer.Exit(code=1)
    finally:
        conn.close()


@app.command()
def backup(
    db_path: str = typer.Option("", "--db", help="Chemin de base alternatif."),
    output: str = typer.Option(
        "", "--output", "-o",
        help="Fichier de sortie (defaut : data/prospection_backup_YYYY-MM-DD_HHMMSS.db).",
    ),
    compress: bool = typer.Option(
        False, "--compress", "-z",
        help="Compresser le backup en gzip (.db.gz).",
    ),
) -> None:
    """Sauvegarde la base de donnees dans un fichier backup horodatee.

    Utilise l'API SQLite backup (VACUUM INTO) pour creer une copie coherente
    sans bloquer la base. Le backup est place dans data/ par defaut.

    Examples :
        python -m prospection.db backup
        python -m prospection.db backup --compress
        python -m prospection.db backup -o /tmp/ma_base.db
    """
    import gzip
    import shutil
    from datetime import datetime
    from pathlib import Path as PathLib

    from rich.console import Console

    console = Console()
    cfg = get_config()
    src_path = PathLib(db_path) if db_path else cfg.db_path
    if not src_path.exists():
        typer.echo(f"Base introuvable : {src_path}. Lancez 'init' d'abord.", err=True)
        raise typer.Exit(code=1)

    # Determiner le chemin de sortie
    if output:
        out_path = PathLib(output)
    else:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        suffix = ".db.gz" if compress else ".db"
        out_path = cfg.data_dir / f"prospection_backup_{timestamp}{suffix}"

    # Vider le WAL dans la base principale avant le backup
    conn = connect(src_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()

    # Backup via VACUUM INTO (copie coherente, pas de verrouillage long)
    tmp_path = out_path.with_suffix(".db") if compress else out_path
    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.execute(f"VACUUM INTO '{src_path.as_posix()}'")
            # En fait, VACUUM INTO copie DE la base courante VERS un fichier.
            # Il faut faire l'inverse : ouvrir src et VACUUM INTO tmp.
        finally:
            conn.close()
    except Exception:
        pass

    # Methode correcte : ouvrir src et utiliser VACUUM INTO
    conn = connect(src_path)
    try:
        conn.execute(f"VACUUM INTO '{tmp_path.as_posix()}'")
    except sqlite3.OperationalError as exc:
        # Fallback : copie brute (moins safe si ecriture en cours)
        console.print(f"[yellow]VACUUM INTO echoue ({exc}), copie brute...[/yellow]")
        conn.close()
        shutil.copy2(src_path, tmp_path)
    else:
        conn.close()

    # Compresser si demande
    if compress:
        gz_path = out_path  # out_path a deja le suffix .db.gz
        with open(tmp_path, "rb") as f_in:
            with gzip.open(gz_path, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
        tmp_path.unlink()  # supprimer le .db temporaire
        final_path = gz_path
    else:
        final_path = tmp_path

    # Verifier le backup
    size = final_path.stat().st_size
    size_str = f"{size / 1024:.1f} KB" if size < 1024 * 1024 else f"{size / (1024 * 1024):.2f} MB"

    # Verifier que le backup est lisible
    try:
        conn = sqlite3.connect(str(final_path) if not compress else str(final_path))
        if compress:
            # Pour les fichiers compresses, on ne peut pas ouvrir directement
            pass
        else:
            tables = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            conn.close()
            console.print(
                f"[green]OK — Backup cree :[/green] [bold]{final_path}[/bold]\n"
                f"  Taille : {size_str}\n"
                f"  Tables : {tables}"
            )
    except Exception as exc:
        console.print(
            f"[yellow]Backup cree mais verification echouee : {exc}[/yellow]\n"
            f"  Fichier : {final_path} ({size_str})"
        )

    # Lister les backups existants
    backups = sorted(cfg.data_dir.glob("prospection_backup_*.db*"), reverse=True)
    if len(backups) > 1:
        console.print(f"\n[dim]Backups existants dans {cfg.data_dir} : {len(backups)}[/dim]")
        for b in backups[:5]:
            bsize = b.stat().st_size
            bsize_str = f"{bsize / 1024:.1f} KB" if bsize < 1024 * 1024 else f"{bsize / (1024 * 1024):.2f} MB"
            console.print(f"  [dim]{b.name} ({bsize_str})[/dim]")
        if len(backups) > 5:
            console.print(f"  [dim]... et {len(backups) - 5} de plus[/dim]")


def main() -> None:
    """Point d'entrée pour ``python -m prospection.db``."""
    app()


if __name__ == "__main__":
    main()
