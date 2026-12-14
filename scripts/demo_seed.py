"""Jeu de donnees de demonstration 100 % fictif pour la vitrine /review.

Insere 6 entreprises inventees (SIRET fictifs en 14 chiffres, domaines en
``*.example.fr``) et les amene a trois niveaux du funnel, en empruntant
**uniquement** des aretes legales de la machine a etats :

  * 2 ``NOUVEAU``      : sourcages, ni crawl ni qualification (Acme Logiciels,
    Cobalt Studio) ;
  * 2 ``QUALIFIE``     : parcours complet + ligne ``qualifications`` (Jura Web
    Studio, Bourgogne Cloud) ;
  * 2 ``A_ENVOYER``    : qualifie puis valide pour l'envoi (Vesule Data,
    Atelier Numerique 21).

Regles respectees :
  * les statuts ne bougent que via :func:`prospection.db.transition` (aucun
    ``UPDATE prospects SET statut`` direct) ;
  * le score est propage via :func:`prospection.db.repercuter_score` ;
  * les e-mails de contact sont alignes sur le domaine de ``site_url`` pour que
    le badge d'alignement de ``/review`` (``mail.sender._domaine_coherent``)
    soit vert ;
  * ``objet`` reprend le gabarit reel de ``llm.prompts`` (45 a 65 caracteres),
    ``corps_mail`` est court et **sans signature** : la signature « Alex
    Martin » est ajoutee par le systeme a l'envoi (cf. ``sender._signer``) ;
  * aucun acces reseau, aucun SMTP, aucun IMAP, aucun appel LLM, aucun secret.

Exemple (PowerShell) :

    .\\.venv\\Scripts\\python.exe scripts\\demo_seed.py
    .\\.venv\\Scripts\\python.exe scripts\\demo_seed.py --reset
    .\\.venv\\Scripts\\python.exe scripts\\demo_seed.py --db data\\demo.db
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
from prospection.config import DEFAULT_DB_PATH  # noqa: E402
from prospection.llm import prompts  # noqa: E402

HELP = (
    "Peuple la base avec 6 entreprises fictives (NOUVEAU / QUALIFIE / "
    "A_ENVOYER) pour la demonstration de la vitrine web."
)

# Corps de mail type, volontairement court et sans signature (le systeme
# ajoute « Alex Martin » a l'envoi, cf. sender._signer). Toutes les
# informations sont inventees.
CORPS_DEMO = """Bonjour,

Je m'appelle Alex Martin, je suis en premiere annee de BTS SIO (option SLAM) a
Dole et je cherche un stage de 6 semaines en mai-juin 2027.

Votre activite ({besoin}) m'interesserait beaucoup. J'ai pratique Python, C# et
SQL sur des petits projets scolaires, et j'apprends vite.

Seriez-vous disponible pour en discuter quelques minutes ?

Alex Martin"""

# Les 6 fiches fictives. ``cible`` = statut final voulu, atteint par la
# plus courte chaine legale de transitions depuis NOUVEAU.
ENTREPRISES_DEMO: tuple[dict[str, Any], ...] = (
    {
        "nom": "Acme Logiciels",
        "siren": "900000001",
        "ville": "Dole",
        "code_postal": "39100",
        "departement": "39",
        "site_url": "https://acme-logiciels.example.fr",
        "cible": db.STATUT_NOUVEAU,
        "email": None,
        "contact": None,
        "fonction": None,
        "score": None,
        "domaine": "dev",
        "besoin": None,
        "note": "Demo : prospect fraichement source, ni crawl ni qualification.",
        "argument": None,
        "rationale": None,
    },
    {
        "nom": "Cobalt Studio",
        "siren": "900000002",
        "ville": "Besancon",
        "code_postal": "25000",
        "departement": "25",
        "site_url": "https://cobalt-studio.example.fr",
        "cible": db.STATUT_NOUVEAU,
        "email": None,
        "contact": None,
        "fonction": None,
        "score": None,
        "domaine": "web",
        "besoin": None,
        "note": "Demo : prospect fraichement source, ni crawl ni qualification.",
        "argument": None,
        "rationale": None,
    },
    {
        "nom": "Jura Web Studio",
        "siren": "900000003",
        "ville": "Lons-le-Saunier",
        "code_postal": "39000",
        "departement": "39",
        "site_url": "https://jura-web-studio.example.fr",
        "cible": db.STATUT_QUALIFIE,
        "email": "contact@jura-web-studio.example.fr",
        "contact": "Mme Martin (fictif)",
        "fonction": "Dirigeante",
        "score": 78,
        "domaine": "web",
        "besoin": "refonte de sites vitrines et maintenance de sites clients",
        "note": "Demo : qualifie, en attente de validation humaine dans /review.",
        "argument": (
            "Agence web de 6 personnes qui cite explicitement l'integration de "
            "plugins et le suivi de sites clients : un stage dev web y a sa place."
        ),
        "rationale": (
            "Site presentant une equipe technique et des prestations de "
            "developpement web ; pas d'offre publiee mais un besoin credible "
            "d'assistance sur les integurations."
        ),
    },
    {
        "nom": "Bourgogne Cloud",
        "siren": "900000004",
        "ville": "Dijon",
        "code_postal": "21000",
        "departement": "21",
        "site_url": "https://bourgogne-cloud.example.fr",
        "cible": db.STATUT_QUALIFIE,
        "email": "contact@bourgogne-cloud.example.fr",
        "contact": "M. Durand (fictif)",
        "fonction": "Responsable technique",
        "score": 84,
        "domaine": "IT",
        "besoin": "outils internes d'exploitation et automatisation de scripts",
        "note": "Demo : qualifie, en attente de validation humaine dans /review.",
        "argument": (
            "ESN locale avec un pole integration : la page recrutement mentionne "
            "des profils juniors et du support applicatif, compatible BTS SIO."
        ),
        "rationale": (
            "Activite declaree d'infogerance et de developpement d'outils "
            "internes, equipe informatique identifiee, contact direct disponible."
        ),
    },
    {
        "nom": "Vesule Data",
        "siren": "900000005",
        "ville": "Dijon",
        "code_postal": "21000",
        "departement": "21",
        "site_url": "https://vesule-data.example.fr",
        "cible": db.STATUT_A_ENVOYER,
        "email": "contact@vesule-data.example.fr",
        "contact": "Mme Petit (fictif)",
        "fonction": "Cheffe de projet",
        "score": 88,
        "domaine": "data",
        "besoin": "developpement de tableaux de bord et de pipelines de donnees",
        "note": "Demo : valide pour l'envoi (jamais envoye reellement).",
        "argument": (
            "Petite structure data qui documente ses projets Python/SQL sur son "
            "site : correspond exactement aux competences d'un SLAM 1re annee."
        ),
        "rationale": (
            "Prestations de datavisualisation et scripts d'extraction listees, "
            "adresse e-mail alignee sur le domaine du site, equipe de 8 personnes."
        ),
    },
    {
        "nom": "Atelier Numerique 21",
        "siren": "900000006",
        "ville": "Chenove",
        "code_postal": "21300",
        "departement": "21",
        "site_url": "https://atelier-numerique-21.example.fr",
        "cible": db.STATUT_A_ENVOYER,
        "email": "contact@atelier-numerique-21.example.fr",
        "contact": "M. Moreau (fictif)",
        "fonction": "Gerant",
        "score": 72,
        "domaine": ".NET",
        "besoin": "maintenance d'applications metier desktop en C#",
        "note": "Demo : valide pour l'envoi (jamais envoye reellement).",
        "argument": (
            "Le site mentionne des applications internes en C# : le WPF vu en "
            "BTS SIO est directement transferable a ce contexte."
        ),
        "rationale": (
            "Activite de maintenance applicative, mentions legales d'une SARL "
            "unipersonnelle, e-mail de contact sur le domaine officiel."
        ),
    },
)


def _reinitialiser(chemin: Path) -> None:
    """Supprime la base (fichier + WAL/SHM) avant une nouvelle initialisation.

    ``prospection.db`` n'expose **pas** de fonction ``reset()`` : seule la
    commande CLI ``python -m prospection.db reset`` existe. On reproduit donc
    sa mecanique ici (suppression des trois fichiers puis ``init_db`` par
    l'appelant) sans toucher a db.py.
    """
    for suffixe in ("", "-wal", "-shm"):
        fichier = Path(str(chemin) + suffixe)
        if fichier.exists():
            fichier.unlink()


def _inserer_entreprise(conn: sqlite3.Connection, fiche: dict[str, Any]) -> int:
    """INSERT direct dans ``entreprises`` + prospect ``NOUVEAU`` (demo).

    Retourne le ``prospect_id`` cree. Les donnees sont inventees : SIRET
    fictif (14 chiffres), domaine en ``.example.fr``, ``source='demo'``.
    """
    siret = f"{fiche['siren']}00001"  # SIRET fictif : SIREN + cle de 5 chiffres
    payload_source = json.dumps(
        {"demo": True, "nom": fiche["nom"], "ville": fiche["ville"]},
        ensure_ascii=False,
    )
    cur = conn.execute(
        """
        INSERT INTO entreprises
            (siret, siren, nom, code_naf, type_entreprise, adresse, code_postal,
             ville, departement, site_url, source, json_raw, source_key)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            siret,
            fiche["siren"],
            fiche["nom"],
            "6201Z",
            "PME",
            "1 rue Factice",
            fiche["code_postal"],
            fiche["ville"],
            fiche["departement"],
            fiche["site_url"],
            "demo",
            payload_source,
            f"demo:{db.normaliser_domaine(fiche['site_url'])}",
        ),
    )
    entreprise_id = int(cur.lastrowid)
    cur = conn.execute(
        """
        INSERT INTO prospects
            (entreprise_id, statut, email_contact, nom_contact,
             fonction_contact, note, priorite)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entreprise_id,
            db.STATUT_NOUVEAU,
            fiche["email"],
            fiche["contact"],
            fiche["fonction"],
            fiche["note"],
            1 if fiche["cible"] != db.STATUT_NOUVEAU else 0,
        ),
    )
    return int(cur.lastrowid)


def _inserer_qualification(
    conn: sqlite3.Connection, prospect_id: int, fiche: dict[str, Any]
) -> None:
    """Insere la ligne ``qualifications`` (model='demo') et propage le score.

    ``json_raw`` porte les memes cles que la qualification LLM reelle
    (``pertinent``, ``score_pertinence``, ``besoin_detecte``, ``objet``,
    ``corps_mail``, ``rationale``) pour que ``/review`` affiche le mail edite.
    L'objet est construit avec le gabarit officiel : 45 a 65 caracteres.
    """
    objet = prompts.construire_objet(fiche["domaine"])
    corps = CORPS_DEMO.format(besoin=fiche["besoin"])
    payload = {
        "pertinent": 1,
        "score_pertinence": int(fiche["score"]),
        "besoin_detecte": fiche["besoin"],
        "objet": objet,
        "corps_mail": corps,
        "rationale": fiche["rationale"],
    }
    conn.execute(
        """
        INSERT INTO qualifications
            (prospect_id, model, score, recommande, argument, json_raw,
             tokens_in, tokens_out)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            prospect_id,
            "demo",
            int(fiche["score"]),
            1,
            fiche["argument"],
            json.dumps(payload, ensure_ascii=False),
            0,
            0,
        ),
    )
    # Propagation du score vers prospects.score : helper db.py, qui n'ecrit
    # jamais la colonne statut (transition centralisee).
    db.repercuter_score(prospect_id, int(fiche["score"]), conn, commit=False)


def _chaine_statuts(cible: str) -> list[str]:
    """Plus courte chaine legale ``NOUVEAU -> ... -> cible`` (sans NOUVEAU)."""
    return {
        db.STATUT_NOUVEAU: [],
        db.STATUT_QUALIFIE: [
            db.STATUT_A_CRAWLER,
            db.STATUT_CRAWLE,
            db.STATUT_A_QUALIFIER,
            db.STATUT_QUALIFIE,
        ],
        db.STATUT_A_ENVOYER: [
            db.STATUT_A_CRAWLER,
            db.STATUT_CRAWLE,
            db.STATUT_A_QUALIFIER,
            db.STATUT_QUALIFIE,
            db.STATUT_A_ENVOYER,
        ],
    }[cible]


def _atteindre_statut(
    conn: sqlite3.Connection, prospect_id: int, cible: str
) -> list[str]:
    """Emprunte chaque arete de :func:`_chaine_statuts` via ``db.transition``."""
    chemin = _chaine_statuts(cible)
    for statut in chemin:
        db.transition(conn, prospect_id, statut)
    return chemin


def _afficher_detail(conn: sqlite3.Connection) -> None:
    """SELECT final : nom, statut, score (tri par statut puis nom)."""
    lignes = conn.execute(
        """
        SELECT e.nom AS nom, p.statut AS statut, p.score AS score
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE e.source = 'demo'
        ORDER BY p.statut, e.nom
        """
    ).fetchall()
    print("\nDetail du jeu de demonstration :")
    for ligne in lignes:
        score = ligne["score"] if ligne["score"] is not None else "-"
        print(f"  {ligne['nom']:<24} {ligne['statut']:<10} score {score}")


app = typer.Typer(add_completion=False, help=HELP)


@app.command(help=HELP)
def main(
    db_path: str = typer.Option(
        "", "--db", help="Chemin de base (defaut : prospection.db a la racine)."
    ),
    reset: bool = typer.Option(
        False, "--reset", help="Supprimer et recréer la base avant de la peupler."
    ),
) -> None:
    """Peuple la base avec 6 fiches fictives et affiche le resultat."""
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - console exotique
            pass

    chemin = Path(db_path) if db_path else Path(DEFAULT_DB_PATH)

    if reset:
        _reinitialiser(chemin)
        print(f"[reset] Base supprimee puis reinitialisee : {chemin}")

    db.init_db(chemin)

    conn = db.connect(chemin)
    try:
        deja_presents = conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()["n"]
        if deja_presents:
            print(
                f"[skip] {deja_presents} prospect(s) deja en base : rien n'est insere. "
                "Relancez avec --reset pour repartir d'une base vide."
            )
            raise typer.Exit(code=0)

        for fiche in ENTREPRISES_DEMO:
            prospect_id = _inserer_entreprise(conn, fiche)
            if fiche["cible"] != db.STATUT_NOUVEAU:
                # La qualification est inseree avant la transition finale :
                # le score est donc visible des que le prospect est QUALIFIE.
                _inserer_qualification(conn, prospect_id, fiche)
            etapes = _atteindre_statut(conn, prospect_id, fiche["cible"])
            conn.commit()
            print(
                f"[ok] {fiche['nom']:<24} "
                + " -> ".join([db.STATUT_NOUVEAU] + etapes)
            )

        _afficher_detail(conn)
        print(
            "\nDonnees 100 % fictives (SIRET inventes, domaines example.fr) : "
            "aucun envoi, aucun crawl, aucun appel LLM."
        )
    finally:
        conn.close()


if __name__ == "__main__":
    app()
