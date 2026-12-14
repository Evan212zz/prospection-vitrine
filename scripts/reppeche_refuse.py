"""One-shot de repêchage : deux régimes de cibles, explicites et documentés.

REGIME « SOURCING » (refusés sans URL connue)
    Prospects ``REFUSE`` dont ``entreprises.site_url`` est vide/NULL, non
    personnes physiques, non doublons de SIREN. Cible : ``db.STATUT_NOUVEAU``.
    Remettre ces sociétés en ``A_CRAWLER`` etait une impasse : sans URL connue
    le crawler les ignore (site vide) ; le retour en ``NOUVEAU`` les redonne
    au sourcing d'URL (``find_urls.entreprises_sans_url``).

REGIME « REPRISE CRAWL » (IDs manuels ``IDS_MANUELS``)
    Transition DIRECTE vers ``db.STATUT_A_CRAWLER`` depuis ``REFUSE``,
    ``ERREUR_CRAWL`` ou ``QUALIFIE`` : les trois arêtes existent dans la machine
    à états, aucune chaîne en deux étapes (``QUALIFIE -> REFUSE -> A_CRAWLER``)
    n'est nécessaire. Un ID manuel déjà en ``A_CRAWLER`` est ignoré ; un ID
    manuel dans un statut terminal (``REPONDU``/``BOUNCE``/``ERREUR_MX``) est
    IGNORE et journalisé (garde-fou AGENTS.md : jamais de relance d'un terminal) ;
    un ID manuel protégé (KORALIX, NIMBUS.FR) est ignoré.

Exclusions du régime sourcing
    - personnes physiques : ``type_entreprise``/note évoquant « entrepreneur
      individuel », « personne physique », « travailleur indépendant », ou
      nature juridique INSEE ``1000`` ;
    - doublons de SIREN (multi-établissements) : pour un même ``siren``, seul le
      prospect d'``id`` le plus petit est repêché ; les autres restent ``REFUSE``
      et sont journalisés en ``doublon_siren``. Un ``siren`` vide désactive ce
      filtre.

Aucun ``UPDATE prospects SET statut`` direct : toutes les écritures passent par
:func:`prospection.db.transition`, qui valide l'arête et journalise la note. Une
transition refusée est capturée dans ``erreurs`` et n'interrompt jamais la boucle.

Securite : le script est en ``--dry-run`` implicite. En dry-run, la base est
ouverte en LECTURE SEULE (URI ``mode=ro``) et ``init_db`` n'est JAMAIS appelée ;
avec ``--apply`` seulement, la base est initialisée (idempotent) puis ouverte en
écriture.

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\reppeche_refuse.py --apply
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import typer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from prospection import db  # noqa: E402

# Note du régime sourcing (REFUSE sans URL -> NOUVEAU).
NOTE_REPECHE = "Repêchage sourcing : société refusée sans URL connue"
# Note du régime reprise crawl (ID manuel -> A_CRAWLER).
NOTE_REPRISE = "Repêchage manuel : reprise crawl (ID forcé vers A_CRAWLER)"

# IDs explicitement demandés par l'orchestrateur : régime « reprise crawl ».
IDS_MANUELS: tuple[int, ...] = (59, 60, 63, 64, 67)

# Statuts d'origine depuis lesquels l'arête directe vers A_CRAWLER existe.
SOURCES_REPRISE_CRAWL: tuple[str, ...] = (
    db.STATUT_REFUSE,
    db.STATUT_ERREUR_CRAWL,
    db.STATUT_QUALIFIE,
)

# Garde-fou absolu : ces comptes ne sont jamais touchés par ce script.
NOMS_PROTEGES: tuple[str, ...] = ("KORALIX", "NIMBUS.FR")

# Motifs d'exclusion « personne physique » recherchés dans type_entreprise/note.
MOTIFS_INDIVIDUEL: tuple[str, ...] = (
    "entrepreneur individuel",
    "personne physique",
    "travailleur indépendant",
)

# Code de nature juridique INSEE d'une personne physique (cf. api_gouv.py).
NATURE_INDIVIDUELLE: str = "1000"

# Ordre de priorité pour la colonne contenant l'URL du site.
CANDIDATS_URL: tuple[tuple[str, str], ...] = (
    ("prospects", "site_url"),
    ("prospects", "url"),
    ("entreprises", "site_url"),
    ("entreprises", "url"),
)

REGIME_SOURCING = "sourcing"
REGIME_MANUEL = "manuel"

HELP = (
    "Repêche les REFUSE sans site web en NOUVEAU (sourcing) et force les IDs "
    "manuels en A_CRAWLER (dry-run par défaut)."
)


# ---------------------------------------------------------------------------
# Introspection du schéma (le script doit rester tolérant)
# ---------------------------------------------------------------------------
def _colonnes(conn: sqlite3.Connection, table: str) -> set[str]:
    """Retourne les noms de colonnes d'une table via ``PRAGMA table_info``."""
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.OperationalError:
        return set()


def _table_existe(conn: sqlite3.Connection, table: str) -> bool:
    """Vrai si la table existe dans la base courante."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _colonne_url(conn: sqlite3.Connection) -> str | None:
    """Qualifie la colonne aliasée ``url`` de la requête de sélection.

    Le schéma de référence ne porte l'URL que dans ``entreprises.site_url`` ;
    l'introspection garde le script tolérant si une colonne a été ajoutée.
    """
    alias = {
        ("prospects", "site_url"): "p.site_url",
        ("prospects", "url"): "p.url",
        ("entreprises", "site_url"): "e.site_url",
        ("entreprises", "url"): "e.url",
    }
    for table, colonne in CANDIDATS_URL:
        if colonne in _colonnes(conn, table):
            return alias[(table, colonne)]
    return None


# ---------------------------------------------------------------------------
# Predicats metier
# ---------------------------------------------------------------------------
def _est_url_vide(valeur: Any) -> bool:
    """Vrai si l'URL est absente, vide ou réduite à du blanc."""
    return not str(valeur or "").strip()


def _est_protege(nom: Any) -> bool:
    """Vrai si l'entreprise fait partie des comptes protégés (KORALIX, NIMBUS.FR)."""
    brut = str(nom or "")
    if not brut:
        return False
    normalise = brut.upper()
    return any(garde.upper() in normalise for garde in NOMS_PROTEGES)


def _est_individuel(row: sqlite3.Row, colonnes_entreprise: set[str]) -> bool:
    """Vrai si l'entité paraît être une personne physique.

    Trois signaux, dans l'ordre : colonne ``nature_juridique`` égale à ``1000``
    (si la colonne existe), ``type_entreprise`` évocateur, puis la note du
    prospect (le sourcing y consigne les refus « Entrepreneur individuel »).
    """
    if "nature_juridique" in colonnes_entreprise:
        if str(row["nature_juridique"] or "").strip() == NATURE_INDIVIDUELLE:
            return True
    for champ in ("type_entreprise", "note_prospect"):
        texte = str(row[champ] or "").lower()
        if any(motif in texte for motif in MOTIFS_INDIVIDUEL):
            return True
    return False


# ---------------------------------------------------------------------------
# Ouverture de la base (dry-run = lecture seule, jamais d'init_db)
# ---------------------------------------------------------------------------
def _chemin_base() -> Path:
    """Résout le chemin de la base depuis la config (aucun chemin codé)."""
    return Path(db.get_config().db_path)


def _connecter_lecture(chemin: Path) -> sqlite3.Connection:
    """Ouvre la base en lecture seule, sans jamais la créer ni l'initialiser.

    L'URI ``mode=ro`` est tentée en premier. Si elle est refusée (WAL sans
    fichier ``-shm``, chemin exotique), on se rabat sur une connexion classique
    verrouillee par ``PRAGMA query_only`` : seules les SELECT de la selection
    y sont jouees, aucune ecriture n'est possible.
    """
    uri = f"file:{chemin.resolve().as_posix()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        # Force une lecture reelle : une base WAL indisponible en mode ro leve
        # ici, pas au milieu de la selection.
        conn.execute("SELECT 1 FROM sqlite_master").fetchall()
    except sqlite3.Error:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover - connexion deja hs
                pass
        conn = sqlite3.connect(str(chemin))
        conn.row_factory = sqlite3.Row
    try:
        if int(conn.execute("PRAGMA query_only").fetchone()[0]) != 1:
            conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error:  # pragma: no cover - garde-fou best effort
        pass
    return conn


# ---------------------------------------------------------------------------
# Selection et decision (aucune ecriture)
# ---------------------------------------------------------------------------
def _charger_lignes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Sélectionne REFUSE (sourcing) + IDs manuels (reprise crawl), en lecture seule."""
    col_url = _colonne_url(conn)
    select_url = f"{col_url} AS url" if col_url else "NULL AS url"
    col_siren = "e.siren" if "siren" in _colonnes(conn, "entreprises") else "NULL"
    col_nature = (
        "e.nature_juridique" if "nature_juridique" in _colonnes(conn, "entreprises") else "NULL"
    )
    ids = ", ".join(str(int(i)) for i in IDS_MANUELS)
    sql = f"""
        SELECT p.id,
               p.statut,
               p.note AS note_prospect,
               e.nom AS nom,
               e.siret,
               {col_siren} AS siren,
               e.type_entreprise,
               {col_nature} AS nature_juridique,
               {select_url}
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut = ? OR p.id IN ({ids})
        ORDER BY p.id
    """
    return conn.execute(sql, (db.STATUT_REFUSE,)).fetchall()


def _decider(
    row: sqlite3.Row,
    colonnes_entreprise: set[str],
    url_disponible: bool,
) -> tuple[str, str, str]:
    """Classe une ligne en ``(action, regime, motif)`` sans écrire quoi que ce soit.

    ``action`` vaut ``cible`` (transition prévue) ou ``ignore``. Le régime
    manuel est prioritaire sur le régime sourcing quand un ID manuel est aussi
    un REFUSE sans URL : la reprise crawl est la demande explicite de
    l'orchestrateur.
    """
    nom = str(row["nom"] or "")
    statut = str(row["statut"] or "")
    manuel = int(row["id"]) in IDS_MANUELS

    if _est_protege(nom):
        return "ignore", REGIME_MANUEL if manuel else REGIME_SOURCING, f"compte protégé ({nom})"

    if manuel:
        if statut == db.STATUT_A_CRAWLER:
            return "ignore", REGIME_MANUEL, f"déjà en {db.STATUT_A_CRAWLER}"
        if db.est_terminal(statut):
            return "ignore", REGIME_MANUEL, f"statut terminal {statut} (jamais relancé)"
        if statut not in SOURCES_REPRISE_CRAWL:
            return (
                "ignore",
                REGIME_MANUEL,
                f"statut {statut} hors périmètre reprise crawl "
                f"({', '.join(SOURCES_REPRISE_CRAWL)})",
            )
        return "cible", REGIME_MANUEL, f"ID manuel : {statut} -> {db.STATUT_A_CRAWLER}"

    if statut != db.STATUT_REFUSE:
        return "ignore", REGIME_SOURCING, f"statut {statut}"
    if _est_individuel(row, colonnes_entreprise):
        return "ignore", REGIME_SOURCING, "personne physique / entrepreneur individuel"
    if not url_disponible:
        return "ignore", REGIME_SOURCING, "aucune colonne URL dans le schéma"
    if not _est_url_vide(row["url"]):
        return "ignore", REGIME_SOURCING, f"site déjà connu ({str(row['url']).strip()})"
    return "cible", REGIME_SOURCING, "REFUSE sans site web connu"


def _marquer_doublons_siren(
    cibles: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Écarte les doublons de SIREN : seul le plus petit ``id`` reste repêchable.

    Retourne ``(doublons, retenus)``. Un ``siren`` vide ou absent du schéma
    désactive le filtre pour la ligne concernée (multi-établissements sans
    siren renseigné).
    """
    meilleurs: dict[str, int] = {}
    for entree in cibles:
        siren = str(entree.get("siren") or "").strip()
        if not siren:
            continue
        if siren not in meilleurs or int(entree["id"]) < meilleurs[siren]:
            meilleurs[siren] = int(entree["id"])

    doublons: list[dict[str, Any]] = []
    retenus: list[dict[str, Any]] = []
    for entree in cibles:
        siren = str(entree.get("siren") or "").strip()
        garde = meilleurs.get(siren)
        if siren and garde is not None and int(entree["id"]) != garde:
            entree["doublon_siren"] = siren
            entree["motif"] = f"doublon SIREN {siren} (seul #{garde} est repêché)"
            doublons.append(entree)
        else:
            retenus.append(entree)
    return doublons, retenus


def _statut_cible(entree: dict[str, Any]) -> str:
    """Statut visé selon le régime : A_CRAWLER (manuel) ou NOUVEAU (sourcing)."""
    if entree.get("regime") == REGIME_MANUEL:
        return db.STATUT_A_CRAWLER
    return db.STATUT_NOUVEAU


def _note_cible(entree: dict[str, Any]) -> str:
    """Note journalisée par ``db.transition`` selon le régime."""
    if entree.get("regime") == REGIME_MANUEL:
        return NOTE_REPRISE
    return NOTE_REPECHE


def _appliquer(conn: sqlite3.Connection, entree: dict[str, Any]) -> str:
    """Joue l'unique transition de l'entrée via :func:`prospection.db.transition`."""
    ancien, nouveau = db.transition(
        conn,
        int(entree["id"]),
        _statut_cible(entree),
        note=_note_cible(entree),
        commit=True,
    )
    return f"{ancien} -> {nouveau}"


app = typer.Typer(help=HELP)


@app.command(help=HELP)
def main_command(
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Écrire réellement (sinon dry-run : aucune modification de statut).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Afficher aussi le résumé en JSON."),
) -> None:
    """Prépare puis (avec ``--apply``) exécute les deux régimes de repêchage."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = _chemin_base()
    if not chemin.exists():
        # Dry-run : jamais de création ni d'init_db sur une base absente.
        print(f"Base introuvable : {chemin}")
        raise typer.Exit(code=1)

    mode = "apply" if apply else "dry-run"
    conn: sqlite3.Connection | None = None
    try:
        if apply:
            # Seule branche autorisée à initialiser (idempotent) et à écrire.
            chemin = db.init_db(chemin)
            conn = db.connect(chemin)
        else:
            conn = _connecter_lecture(chemin)
    except sqlite3.Error as exc:
        print(f"Ouverture de la base impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)

    try:
        colonnes_entreprise = _colonnes(conn, "entreprises")
        url_disponible = _colonne_url(conn) is not None
        lignes = _charger_lignes(conn) if _table_existe(conn, "prospects") else []

        cibles: list[dict[str, Any]] = []
        ignores: list[dict[str, Any]] = []
        erreurs: list[dict[str, Any]] = []
        doublons: list[dict[str, Any]] = []
        forcees: list[dict[str, Any]] = []

        for row in lignes:
            action, regime, motif = _decider(row, colonnes_entreprise, url_disponible)
            entree = {
                "id": int(row["id"]),
                "nom": str(row["nom"] or ""),
                "statut": str(row["statut"] or ""),
                "url": str(row["url"] or "").strip(),
                "siren": str(row["siren"] or "").strip(),
                "motif": motif,
                "regime": regime,
                "note_avant": str(row["note_prospect"] or ""),
                "manuel": regime == REGIME_MANUEL,
            }
            if action == "cible":
                cibles.append(entree)
            else:
                ignores.append(entree)

        # Filtre doublons de SIREN : régime sourcing uniquement (les IDs
        # manuels sont une demande explicite, ils ne sont jamais écartés).
        manuels = [e for e in cibles if e["regime"] == REGIME_MANUEL]
        sourcing = [e for e in cibles if e["regime"] == REGIME_SOURCING]
        doublons, sourcing = _marquer_doublons_siren(sourcing)
        cibles = sorted(manuels + sourcing, key=lambda e: e["id"])

        print(f"Base : {chemin} | mode : {mode}")
        print(
            f"Cibles NOUVEAU (sourcing) : {len(sourcing)} | "
            f"Cibles A_CRAWLER (manuel) : {len(manuels)} | "
            f"ignorés : {len(ignores)} | doublons SIREN : {len(doublons)}"
        )

        for entree in cibles:
            prevue = f"{entree['statut']} -> {_statut_cible(entree)}"
            if not apply:
                print(
                    f"  [dry-run] #{entree['id']} {entree['nom']} : {prevue} "
                    f"({entree['regime']} : {entree['motif']})"
                )
                if entree["manuel"]:
                    forcees.append(
                        {
                            "id": entree["id"],
                            "nom": entree["nom"],
                            "statut_initial": entree["statut"],
                            "transitions": [prevue],
                            "applique": False,
                        }
                    )
                continue
            try:
                appliquee = _appliquer(conn, entree)
            except (ValueError, sqlite3.Error) as exc:
                entree["erreur"] = str(exc)
                erreurs.append(
                    {"id": entree["id"], "statut": entree["statut"], "erreur": str(exc)}
                )
                print(f"  [erreur] #{entree['id']} {entree['nom']} : {exc}")
                continue
            entree["transition"] = appliquee
            entree["transitions"] = [appliquee]
            print(f"  [ok] #{entree['id']} {entree['nom']} : {appliquee} ({entree['regime']})")
            if entree["manuel"]:
                forcees.append(
                    {
                        "id": entree["id"],
                        "nom": entree["nom"],
                        "statut_initial": entree["statut"],
                        "transitions": [appliquee],
                        "applique": True,
                    }
                )

        for entree in doublons:
            print(f"  [doublon] #{entree['id']} {entree['nom']} : {entree['motif']}")

        for entree in ignores:
            print(f"  [ignore] #{entree['id']} {entree['nom']} : {entree['motif']}")

        for entree in forcees:
            etat = "force" if entree["applique"] else "a forcer"
            chaine = " | ".join(entree["transitions"]) or "aucune transition"
            print(f"  [{etat}] #{entree['id']} {entree['nom']} : {chaine}")

        couverts = (
            {entree["id"] for entree in cibles}
            | {entree["id"] for entree in ignores}
            | {entree["id"] for entree in doublons}
        )
        manquants = [i for i in IDS_MANUELS if i not in couverts]
        for ident in manquants:
            print(f"  [absent] #{ident} : prospect introuvable")

        resume = {
            "mode": mode,
            "base": str(chemin),
            "note_sourcing": NOTE_REPECHE,
            "note_reprise": NOTE_REPRISE,
            "ids_manuels": list(IDS_MANUELS),
            "cibles": cibles,
            "ignores": ignores,
            "doublons_siren": doublons,
            "nb_doublons_siren": len(doublons),
            "erreurs": erreurs,
            "ids_manuels_absents": manquants,
            "transitions_forcees": forcees,
            "transition_appliquees": len([e for e in cibles if "transition" in e]),
            "etapes_appliquees": len([e for e in cibles if "transition" in e]),
        }
        if as_json:
            print(json.dumps(resume, ensure_ascii=False, indent=2))
        if erreurs:
            raise typer.Exit(code=1)
    except sqlite3.Error as exc:
        # Selection en lecture seule impossible : on ne casse pas le shell.
        print(f"Sélection impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)
    finally:
        conn.close()


# Objet CLI invocable par typer.testing.CliRunner : CliRunner attend une
# instance typer.Typer (il convertit lui-même en click.Command via
# typer.main.get_command). Une seule commande : les options --apply / --json
# restent au niveau racine, comme avec typer.run.
main = app


if __name__ == "__main__":
    app()
