"""One-shot de triage : ERREUR_CRAWL -> reprise ciblée (audit 2026-12-13).

Contexte : apres le ticket T6 (rejet des annuaires a la source) et le run
nocturne G0.3, 17 prospects restent en ``ERREUR_CRAWL``. Deux familles :

1. ``site_url`` = fiche d'annuaire (infoisinfo, tripadvisor, lesechos, tracxn,
   lafrenchtechbfc, offres-travail, hoodspot...) : le crawl ne peut rien
   extraire d'une fiche annuaire. L'entreprise est souvent valide (ex.
   INTIREALITY, Besancon) — c'est l'URL qui est fausse. Action : effacer
   ``entreprises.site_url`` (donnée d'entrée hors machine a états) puis
   transition ``ERREUR_CRAWL -> NOUVEAU`` pour redonner la main a ``find_urls``
   (qui connait desormais ``DOMAINES_ANNUAIRES`` et ne retombera plus dessus).

2. Erreur reseau transitoire (SSLError, timeout, ConnectionReset) sur un vrai
   site d'entreprise : transition ``ERREUR_CRAWL -> A_CRAWLER`` (une seule
   retentative — si le crawl echoue encore, le prospect reste ERREUR_CRAWL).

Non repris (volontairement) : robots.txt integralement bloque, « aucune page
OK », site sans URL — des impasses connues, sans interet a retenter ici.

Garde-fous :
- Comptes proteges ignores : ids 3/8, noms ``KORALIX`` / ``NIMBUS.FR``.
- Toute transition passe par :func:`prospection.db.transition` (note a l'appui).
- SIMULATION par defaut ; la base n'est ouverte en ecriture qu'avec
  ``--appliquer`` (en simulation, lecture seule stricte, ``init_db`` jamais appele).

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\requeue_annuaire_crawls.py           # simulation
    .\\.venv\\Scripts\\python.exe scripts\\requeue_annuaire_crawls.py --appliquer
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import typer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from prospection import db  # noqa: E402
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES  # noqa: E402

# Notes normalisees ecrites dans prospects.note par la transition.
NOTE_ANNUAIRE = "triage crawl 14/12 : site annuaire, relance find_urls"
NOTE_REQUEUE = "triage crawl 14/12 : erreur transitoire, retentative unique"

IDS_PROTEGES: frozenset[int] = frozenset({3, 8})
NOMS_PROTEGES: tuple[str, ...] = ("KORALIX", "NIMBUS.FR")

# Erreurs jugees transitoires (retry unique justifie) — meme vocabulaire que
# les notes posees par crawler_prospect (fetcher.py).
_TRANSITOIRE = re.compile(
    r"SSLError|handshake|ReadTimeout|ConnectTimeout|Connection reset|"
    r"RemoteDisconnected|timed out",
    re.I,
)

HELP = (
    "Trie les ERREUR_CRAWL : annuaires -> NOUVEAU (site_url effacee, find_urls "
    "reprend), erreurs transitoires -> A_CRAWLER (simulation par defaut)."
)


# ---------------------------------------------------------------------------
# Predicats metier (sans base, testables isolement)
# ---------------------------------------------------------------------------
def _domaine_site(site_url: Any) -> str:
    """Domaine (lowercase, sans ``www.``) d'une URL de site, vide si absente."""
    brut = str(site_url or "").strip()
    if not brut:
        return ""
    if "://" not in brut:
        brut = "//" + brut
    hote = urlsplit(brut).hostname or ""
    if not hote:
        hote = brut.lstrip("/").split("/", 1)[0]
    hote = hote.lower().strip(".")
    if hote.startswith("www."):
        hote = hote[4:]
    return hote


def _est_annuaire(domaine: str) -> str | None:
    """Nom de l'annuaire de reference qui coiffe ``domaine``, sinon None."""
    if not domaine:
        return None
    for annuaire in DOMAINES_ANNUAIRES:
        if domaine == annuaire or domaine.endswith("." + annuaire):
            return annuaire
    return None


def _juger(site_url: Any, note: Any) -> tuple[str, str]:
    """Classe une ligne ERREUR_CRAWL en ``(action, motif)`` sans ecrire.

    ``action`` vaut ``annuaire`` (reset find_urls), ``requeue`` (retry crawl),
    ou ``conserve`` (robots/echec definitif/sans URL).
    """
    domaine = _domaine_site(site_url)
    if not domaine:
        return "conserve", "pas de site_url connu"
    annuaire = _est_annuaire(domaine)
    if annuaire:
        return "annuaire", f"site annuaire/annexe ({domaine} ~ {annuaire})"
    texte = str(note or "")
    if _TRANSITOIRE.search(texte):
        return "requeue", "erreur reseau transitoire"
    return "conserve", "echec non transitoire (robots.txt / aucune page OK)"


def _est_protege(prospect_id: int, nom: Any) -> bool:
    """Vrai si le prospect est un compte protege (id 3/8 ou nom KORALIX/NIMBUS.FR)."""
    if int(prospect_id) in IDS_PROTEGES:
        return True
    brut = str(nom or "").upper()
    return any(garde.upper() in brut for garde in NOMS_PROTEGES)


# ---------------------------------------------------------------------------
# Ouverture de la base (simulation = lecture seule, jamais d'init_db)
# ---------------------------------------------------------------------------
def _chemin_base() -> Path:
    """Résout le chemin de la base depuis la config (aucun chemin codé)."""
    return Path(db.get_config().db_path)


def _connecter_lecture(chemin: Path) -> sqlite3.Connection:
    """Ouvre la base en lecture seule (URI ``mode=ro``, repli PRAGMA query_only)."""
    uri = f"file:{chemin.resolve().as_posix()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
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
# Selection et application
# ---------------------------------------------------------------------------
def _charger_lignes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Selectionne les ERREUR_CRAWL + NOUVEAU (prospect + entreprise), lecture seule.

    NOUVEAU (T12 doctor, 14/12) : les prospects déjà en NOUVEAU avec une
    ``site_url`` d'annuaire héritée d'un ancien sourcing seraient crawlés sur
    leur fiche annuaire ; un simple effacement d'URL leur suffit (find_urls
    reprendra sans changement de statut).
    """
    return conn.execute(
        """
        SELECT p.id, p.statut, p.note AS note_prospect,
               e.nom AS nom, e.site_url, e.id AS entreprise_id
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut IN (?, ?)
        ORDER BY p.id
        """,
        (db.STATUT_ERREUR_CRAWL, db.STATUT_NOUVEAU),
    ).fetchall()


def _appliquer_annuaire(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Efface l'URL d'annuaire (donnée entreprise) puis rend la main a find_urls.

    - ERREUR_CRAWL : transition ``ERREUR_CRAWL -> NOUVEAU`` (nouvelle arete).
    - deja NOUVEAU : pas de transition (statut identique interdit par le
      graphe) ; seul l'URL parasite est effacee, note appended en dur car la
      machine a etats ne couvre que les statuts.
    """
    # UPDATE entreprises (pas prospects.statut) : la machine a etats ne couvre
    # que les statuts ; l'URL parasite est une donnee d'entree a corriger ici.
    conn.execute(
        "UPDATE entreprises SET site_url = NULL, updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ?",
        (int(row["entreprise_id"]),),
    )
    if str(row["statut"]) == db.STATUT_NOUVEAU:
        conn.execute(
            "UPDATE prospects SET note = COALESCE(note || ' | ', '') || ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (NOTE_ANNUAIRE, int(row["id"])),
        )
        conn.commit()
        return f"{db.STATUT_NOUVEAU} -> {db.STATUT_NOUVEAU} (URL annuaire effacee)"
    ancien, nouveau = db.transition(
        conn, int(row["id"]), db.STATUT_NOUVEAU, note=NOTE_ANNUAIRE, commit=True
    )
    return f"{ancien} -> {nouveau}"


def _appliquer_requeue(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Retry crawl unique via la transition centralisee."""
    ancien, nouveau = db.transition(
        conn, int(row["id"]), db.STATUT_A_CRAWLER, note=NOTE_REQUEUE, commit=True
    )
    return f"{ancien} -> {nouveau}"


app = typer.Typer(help=HELP)


@app.command(help=HELP)
def main_command(
    appliquer: bool = typer.Option(
        False,
        "--appliquer",
        help="Ecrire reellement (sinon simulation : aucune modification de statut).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Afficher aussi le resume en JSON."),
) -> None:
    """Prépare puis (avec ``--appliquer``) trie les ERREUR_CRAWL."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = _chemin_base()
    if not chemin.exists():
        print(f"Base introuvable : {chemin}")
        raise typer.Exit(code=1)

    mode = "appliquer" if appliquer else "simulation"
    conn: sqlite3.Connection | None = None
    try:
        if appliquer:
            chemin = db.init_db(chemin)
            conn = db.connect(chemin)
        else:
            conn = _connecter_lecture(chemin)
    except sqlite3.Error as exc:
        print(f"Ouverture de la base impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)

    try:
        lignes = _charger_lignes(conn)

        annuaires: list[dict[str, Any]] = []
        requeues: list[dict[str, Any]] = []
        conserves: list[dict[str, Any]] = []
        erreurs: list[dict[str, Any]] = []

        for row in lignes:
            if _est_protege(int(row["id"]), row["nom"]):
                conserves.append({
                    "id": int(row["id"]), "nom": str(row["nom"] or ""),
                    "site_url": str(row["site_url"] or ""),
                    "motif": "compte protege (jamais touche)",
                })
                continue
            action, motif = _juger(row["site_url"], row["note_prospect"])
            entree = {
                "id": int(row["id"]),
                "nom": str(row["nom"] or ""),
                "site_url": str(row["site_url"] or ""),
                "motif": motif,
                "note_avant": str(row["note_prospect"] or ""),
            }
            if action == "annuaire":
                annuaires.append(entree)
            elif action == "requeue":
                requeues.append(entree)
            else:
                conserves.append(entree)

        print(f"Base : {chemin} | mode : {mode}")
        print(
            f"ERREUR_CRAWL analysés : {len(lignes)} | annuaires -> NOUVEAU : "
            f"{len(annuaires)} | transitoires -> A_CRAWLER : {len(requeues)} | "
            f"conservés : {len(conserves)}"
        )

        for entree in annuaires:
            prevue = f"{db.STATUT_ERREUR_CRAWL} -> {db.STATUT_NOUVEAU}"
            if not appliquer:
                print(
                    f"  [simulation] #{entree['id']} {entree['nom']} "
                    f"({entree['site_url']}) : {prevue} ({entree['motif']})"
                )
                continue
            ligne = next(r for r in lignes if int(r["id"]) == entree["id"])
            try:
                appliquee = _appliquer_annuaire(conn, ligne)
            except (ValueError, sqlite3.Error) as exc:
                erreurs.append({"id": entree["id"], "erreur": str(exc)})
                print(f"  [erreur] #{entree['id']} {entree['nom']} : {exc}")
                continue
            print(f"  [ok] #{entree['id']} {entree['nom']} : {appliquee} ({entree['motif']})")

        for entree in requeues:
            prevue = f"{db.STATUT_ERREUR_CRAWL} -> {db.STATUT_A_CRAWLER}"
            if not appliquer:
                print(
                    f"  [simulation] #{entree['id']} {entree['nom']} "
                    f"({entree['site_url']}) : {prevue} ({entree['motif']})"
                )
                continue
            try:
                appliquee = _appliquer_requeue(conn, entree)
            except (ValueError, sqlite3.Error) as exc:
                erreurs.append({"id": entree["id"], "erreur": str(exc)})
                print(f"  [erreur] #{entree['id']} {entree['nom']} : {exc}")
                continue
            print(f"  [ok] #{entree['id']} {entree['nom']} : {appliquee} ({entree['motif']})")

        for entree in conserves:
            print(f"  [conserve] #{entree['id']} {entree['nom']} : {entree['motif']}")

        resume = {
            "mode": mode,
            "base": str(chemin),
            "annuaires": annuaires,
            "requeues": requeues,
            "conserves": conserves,
            "erreurs": erreurs,
        }
        if as_json:
            print(json.dumps(resume, ensure_ascii=False, indent=2))
        if erreurs:
            raise typer.Exit(code=1)
    except sqlite3.Error as exc:
        print(f"Sélection impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)
    finally:
        conn.close()


# Objet CLI invocable par typer.testing.CliRunner (cf. purge_a_envoyer.py).
main = app


if __name__ == "__main__":
    app()
