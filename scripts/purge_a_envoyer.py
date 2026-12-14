"""One-shot de purge : A_ENVOYER aux adresses e-mail poubelle -> REFUSE.

Objectif (audit 2026-12-13, « 8 A_ENVOYER poubelle ») : de-polluer les
``A_ENVOYER`` avant tout envoi reel. Un prospect dont l'``email_contact`` est
invalide ne doit pas rester en file d'envoi.

Regles de designation (cumulatives, la premiere matchante donne le motif)
-------------------------------------------------------------------------
1. :func:`prospection.crawl.extractors.est_poubelle` — meme filtre que le
   crawl (example.com, wixpress, sentry, noreply, extensions d'image...).
2. Domaine different de celui du site de l'entreprise (``entreprises.site_url``)
   quand ce site est connu : l'adresse n'appartient pas a la societe.
   Exception : si le domaine de l'e-mail est aligne sur celui du site, le
   prospect est juge CONFORME quel que soit son TLD (une societe peut exister
   en .com/.io — ce n'est pas une poubelle).
3. Adresse d'exemple type ``prenom.nom`` sur un domaine generique grand
   public (gmail, orange, free, wanadoo, laposte, yahoo, hotmail, outlook...)
   quand aucun site n'est connu.
4. TLD hors France figure dans :data:`TLD_HORS_FRANCE` (liste explicite du
   script), la aussi seulement si le domaine n'est pas aligne sur le site.

Exclusions et garde-fous
------------------------
- Comptes proteges ignores : ids de prospects (3, 8) et noms ``KORALIX`` /
  ``NIMBUS.FR`` (les deux garde-fous s'appliquent, l'un ou l'autre suffit).
- ``email_contact`` vide/NULL : hors perimetre de la purge (un A_ENVOYER sans
  adresse est deja bloque a l'envoi depuis le hotfix 2) ; la ligne est ignoree
  et journalisee.
- Arête ``A_ENVOYER -> REFUSE`` purement manuelle : aucun module (pipeline,
  sender, dashboard) ne l'emprunte automatiquement. Seule la transition
  centralisee de ``prospection.db.transition`` ecrit, note a l'appui.

Securite : le script est en SIMULATION par defaut. En simulation, la base est
ouverte en LECTURE SEULE (URI ``mode=ro``) et ``init_db`` n'est JAMAIS appelee ;
avec ``--appliquer`` seulement, la base est initialisee (idempotent) puis
ouverte en ecriture.

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\purge_a_envoyer.py             # simulation
    .\\.venv\\Scripts\\python.exe scripts\\purge_a_envoyer.py --appliquer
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
from prospection.crawl.extractors import est_poubelle  # noqa: E402
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES  # noqa: E402

# Note exigee par le contrat T5 (le motif est ajoute apres le deux-points).
NOTE_PURGE = "purge email invalide (audit)"

# Garde-fou absolu : ces prospects ne sont jamais touches (comptes proteges).
IDS_PROTEGES: frozenset[int] = frozenset({3, 8})
NOMS_PROTEGES: tuple[str, ...] = ("KORALIX", "NIMBUS.FR")

# Domaines grand public considers generiques (regle 3).
DOMAINES_GENERIQUES: frozenset[str] = frozenset({
    "gmail.com",
    "googlemail.com",
    "orange.fr",
    "wanadoo.fr",
    "neuf.fr",
    "free.fr",
    "sfr.fr",
    "bbox.fr",
    "laposte.net",
    "yahoo.fr",
    "yahoo.com",
    "ymail.com",
    "hotmail.fr",
    "hotmail.com",
    "outlook.fr",
    "outlook.com",
    "live.fr",
    "msn.com",
    "aol.com",
    "gmx.fr",
    "gmx.com",
    "mail.ru",
    "proton.me",
    "protonmail.com",
    "tutanota.com",
    "yandex.com",
})

# TLD hors France (regle 4) : liste explicite et fermee, pour ne pas refuser
# une entreprise dont le TLD serait simplement inhabituel.
TLD_HORS_FRANCE: frozenset[str] = frozenset({
    "com",
    "net",
    "org",
    "info",
    "biz",
    "name",
    "edu",
    "gov",
    "io",
    "co",
    "xyz",
    "top",
    "club",
    "online",
    "site",
    "space",
    "website",
    "store",
    "shop",
    "link",
    "click",
    "fun",
    "buzz",
    "best",
    "ru",
    "cn",
    "uk",
    "de",
    "es",
    "it",
    "nl",
    "be",
    "ch",
    "lu",
    "pt",
    "pl",
    "ro",
    "tr",
    "ua",
    "kz",
    "ca",
    "us",
    "in",
    "br",
    "jp",
    "mx",
    "za",
})

# Forme « prenom.nom » (regle 3) : deux mots de lettres (apostrophes tolerees)
# separes par un point ou un tiret, 2 caracteres minimum par mot.
_PRENOM_NOM_REGEX = re.compile(r"^[a-z][a-z']{1,29}[.\-][a-z][a-z']{1,29}$")

HELP = (
    "Liste les A_ENVOYER dont l'e-mail est poubelle et (avec --appliquer) les "
    "fait passer en REFUSE via la transition centralisee (simulation par defaut)."
)


# ---------------------------------------------------------------------------
# Predicats metier (sans base de donnees, testables isolement)
# ---------------------------------------------------------------------------
def _domaine_email(email: str) -> str:
    """Domaine (lowercase) d'une adresse e-mail, vide si aucune arobase."""
    _, _, domain = email.partition("@")
    return domain.strip().lower().rstrip(".")


def _domaine_site(site_url: Any) -> str:
    """Domaine (lowercase, sans ``www.``) d'une URL de site, vide si absente.

    Tolere les URL sans schema (``acme.fr/contact``) via urlsplit, avec un
    repli sur le premier segment si l'analyse echoue.
    """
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


def _site_est_annuaire(site: str) -> str | None:
    """Annuaire de reference qui coiffe ``site`` (gal ou sous-domaine), sinon None."""
    if not site:
        return None
    for annuaire in DOMAINES_ANNUAIRES:
        if site == annuaire or site.endswith("." + annuaire):
            return annuaire
    return None


def _meme_racine(domaine: str, site: str) -> bool:
    """Vrai si les domaines sont identiques ou en relation sous-domaine
    (``contact@acme.fr`` vs ``www.acme.fr`` = alignes)."""
    if not domaine or not site:
        return False
    return domaine == site or domaine.endswith("." + site) or site.endswith("." + domaine)


def _est_prenom_nom(local: str) -> bool:
    """Vrai si la partie locale a une forme d'exemple ``prenom.nom``."""
    return bool(_PRENOM_NOM_REGEX.match(local.strip().lower()))


def _juger_email(email: Any, site_url: Any) -> str | None:
    """Motif de poubelle pour un e-mail d'A_ENVOYER, None si conforme.

    Regles dans l'ordre : filtre extracteur, domaine different du site,
    ``prenom.nom`` sur domaine generique (sans site connu), TLD hors France
    (sans alignement sur le site). Un e-mail aligne sur le domaine de
    l'entreprise n'est jamais purgue.
    """
    brut = str(email or "").strip()
    if not brut:
        # Sans adresse : hors perimetre (dejà bloque a l'envoi), gere par l'appelant.
        return None
    if est_poubelle(brut):
        return "adresse rejete par le filtre extracteur (est_poubelle)"
    domaine = _domaine_email(brut)
    site = _domaine_site(site_url)
    annuaire = _site_est_annuaire(site)
    if annuaire:
        # Regle 0 (audit 14/12) : l'« e-mail d'entreprise » provient en realite
        # d'une fiche d'annuaire/agregateur (cbinsights, trackerproducts...).
        # L'e-mail est aligne sur le site seulement parce que le site EST
        # l'annuaire. Repescable ensuite via scripts/reppeche_refuse.py.
        return f"site annuaire/agregateur ({site})"
    if site and _meme_racine(domaine, site):
        return None  # aligne sur le site de l'entreprise : conforme
    if site:
        return f"domaine different du site de l'entreprise ({site})"
    local = brut.partition("@")[0]
    if domaine in DOMAINES_GENERIQUES and _est_prenom_nom(local):
        return f"exemple prenom.nom sur domaine generique ({domaine})"
    tld = domaine.rsplit(".", 1)[-1] if "." in domaine else domaine
    if tld in TLD_HORS_FRANCE:
        return f"TLD hors France (.{tld}) sans site aligne"
    return None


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
    """Selectionne les A_ENVOYER (prospect + entreprise) en lecture seule."""
    return conn.execute(
        """
        SELECT p.id, p.statut, p.email_contact, p.note AS note_prospect,
               e.nom AS nom, e.site_url
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut = ?
        ORDER BY p.id
        """,
        (db.STATUT_A_ENVOYER,),
    ).fetchall()


def _decider(row: sqlite3.Row) -> tuple[str, str]:
    """Classe une ligne en ``(action, motif)`` sans ecrire.

    ``action`` vaut ``cible`` (purgée), ``protege``, ``sans_email`` ou
    ``conforme``.
    """
    prospect_id = int(row["id"])
    if _est_protege(prospect_id, row["nom"]):
        return "protege", "compte protege (jamais touche)"
    email = str(row["email_contact"] or "").strip()
    if not email:
        return "sans_email", "email_contact vide/NULL (hors perimetre de la purge)"
    motif = _juger_email(email, row["site_url"])
    if motif is None:
        return "conforme", "e-mail aligne sur l'entreprise ou plausible"
    return "cible", motif


# ---------------------------------------------------------------------------
# Application (transition centralisee uniquement)
# ---------------------------------------------------------------------------
def _appliquer(conn: sqlite3.Connection, prospect_id: int, motif: str) -> str:
    """Joue l'unique transition A_ENVOYER -> REFUSE via :func:`prospection.db.transition`."""
    ancien, nouveau = db.transition(
        conn,
        prospect_id,
        db.STATUT_REFUSE,
        note=f"{NOTE_PURGE} : {motif}",
        commit=True,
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
    """Prépare puis (avec ``--appliquer``) purge les A_ENVOYER aux e-mails poubelle."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = _chemin_base()
    if not chemin.exists():
        # Simulation : jamais de creation ni d'init_db sur une base absente.
        print(f"Base introuvable : {chemin}")
        raise typer.Exit(code=1)

    mode = "appliquer" if appliquer else "simulation"
    conn: sqlite3.Connection | None = None
    try:
        if appliquer:
            # Seule branche autorisée à initialiser (idempotent) et à écrire.
            chemin = db.init_db(chemin)
            conn = db.connect(chemin)
        else:
            conn = _connecter_lecture(chemin)
    except sqlite3.Error as exc:
        print(f"Ouverture de la base impossible ({mode}) : {exc}")
        raise typer.Exit(code=1)

    try:
        lignes = _charger_lignes(conn)

        cibles: list[dict[str, Any]] = []
        conformes: list[dict[str, Any]] = []
        ignores: list[dict[str, Any]] = []
        erreurs: list[dict[str, Any]] = []

        for row in lignes:
            action, motif = _decider(row)
            entree = {
                "id": int(row["id"]),
                "nom": str(row["nom"] or ""),
                "email": str(row["email_contact"] or "").strip(),
                "site_url": str(row["site_url"] or "").strip(),
                "motif": motif,
                "note_avant": str(row["note_prospect"] or ""),
            }
            if action == "cible":
                cibles.append(entree)
            elif action == "conforme":
                conformes.append(entree)
            else:
                ignores.append(entree)

        print(f"Base : {chemin} | mode : {mode}")
        print(
            f"A_ENVOYER analyses : {len(lignes)} | cibles REFUSE : {len(cibles)} | "
            f"conformes : {len(conformes)} | ignores : {len(ignores)}"
        )

        for entree in cibles:
            prevue = f"{db.STATUT_A_ENVOYER} -> {db.STATUT_REFUSE}"
            if not appliquer:
                print(
                    f"  [simulation] #{entree['id']} {entree['nom']} "
                    f"({entree['email']}) : {prevue} ({entree['motif']})"
                )
                continue
            try:
                appliquee = _appliquer(conn, int(entree["id"]), str(entree["motif"]))
            except (ValueError, sqlite3.Error) as exc:
                entree["erreur"] = str(exc)
                erreurs.append({"id": entree["id"], "erreur": str(exc)})
                print(f"  [erreur] #{entree['id']} {entree['nom']} : {exc}")
                continue
            entree["transition"] = appliquee
            print(f"  [ok] #{entree['id']} {entree['nom']} : {appliquee} ({entree['motif']})")

        for entree in ignores:
            print(f"  [ignore] #{entree['id']} {entree['nom']} : {entree['motif']}")

        resume = {
            "mode": mode,
            "base": str(chemin),
            "note_purge": NOTE_PURGE,
            "a_envoyer_analyses": len(lignes),
            "cibles": cibles,
            "conformes": conformes,
            "ignores": ignores,
            "erreurs": erreurs,
            "transitions_appliquees": len([e for e in cibles if "transition" in e]),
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
# typer.main.get_command). Une seule commande : les options --appliquer /
# --json restent au niveau racine.
main = app


if __name__ == "__main__":
    app()
