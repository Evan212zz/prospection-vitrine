"""Interface web FastAPI pour la revue et le suivi des prospects (Module 7).

Routes :
  GET  /                          — tableau de bord (compteurs, quota, derniers envois, relances J+7).
  GET  /review                    — liste des prospects QUALIFIE avec champs editables.
  POST /review/{prospect_id}      — valider / enregistrer & valider / refuser (via db.transition).
  POST /review/batch-validate     — validation en masse des QUALIFIE (score >= seuil, via db.transition).
  GET  /prospects                 — liste filtrable par statut.
  POST /prospects/{prospect_id}/reply — marquer REPONDU ou REFUSE (ENVOYE/RELANCE).
  GET  /prospects/{prospect_id}   — fiche detail (checklist formalites + fiche convention).
  POST /prospects/{prospect_id}/formalites — enregistrer la checklist (db.sauvegarder_formalites).
  GET  /health                    — statut de l'application et de la base SQLite.

Alerte CV : / et /review affichent un bandeau quand le CV PDF obligatoire est
absent ou trop volumineux. Le chemin est resolu localement de la meme facon que
``mail.sender._valider_cv`` (CV_PDF_PATH, sinon ``data/cv.pdf``) — sender.py
n'est ni importe ni modifie.

Toutes les transitions de statut passent par ``prospection.db.transition()``.
Aucun envoi SMTP n'est déclenché depuis cette interface.

Import croise (T11) : la liste /review reutilise :func:`prospection.mail.sender.
_domaine_coherent` pour signaler a l'humain, sans clic, si l'e-mail d'un prospect
est aligne sur le domaine du site de l'entreprise. sender.py n'est pas modifie
pour autant et aucun envoi n'est declenche depuis la couche web.

Acces : si la variable d'environnement ``WEB_TOKEN`` est definie, toute requete
doit presenter le jeton (header ``X-Web-Token`` ou cookie ``web_token``), sinon
401. Si ``WEB_TOKEN`` est vide, le serveur reste ouvert en local uniquement.

Lancement :
    uvicorn prospection.web.app:app --reload
    uvicorn prospection.web.app:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from prospection.config import get_config
from prospection.db import (
    STATUT_A_ENVOYER,
    STATUT_A_QUALIFIER,
    STATUT_BOUNCE,
    STATUT_CRAWLE,
    STATUT_ENVOYE,
    STATUT_ERREUR_CRAWL,
    STATUT_ERREUR_LLM,
    STATUT_ERREUR_MX,
    STATUT_NOUVEAU,
    STATUT_QUALIFIE,
    STATUT_REFUSE,
    STATUT_RELANCE,
    STATUT_REPONDU,
    STATUTS_VALIDES,
    TRANSITIONS,
    connect,
    quota_aujourdhui,
    sauvegarder_formalites,
    transition,
)
from prospection.mail.sender import _domaine_coherent

logger = logging.getLogger("prospection.web.app")

# ---------------------------------------------------------------------------
# Chemin des templates Jinja2
# ---------------------------------------------------------------------------
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# ---------------------------------------------------------------------------
# Override du chemin de base pour les tests (None = config par défaut)
# ---------------------------------------------------------------------------
_DB_PATH_OVERRIDE: Path | None = None

# ---------------------------------------------------------------------------
# Comptes protégés : hors automatisation (règle AGENTS.md), jamais validés
# en masse depuis /review. Comparaison en minuscules, sans espaces.
# ---------------------------------------------------------------------------
_PROTEGES_BATCH: tuple[str, ...] = ("koralix", "nimbus.fr")

# Comptes protégés côté fiche détail : aucune écriture (checklist des formalités
# refusée sur 403). La machine à états ne les protege pas : garde explicite.
_PROTEGES_DETAIL: tuple[str, ...] = ("koralix", "nimbus.fr")

# Plafond de taille du CV PDF, identique à ``mail.sender.TAILLE_MAX_CV_OCTETS``
# (valeur recopiée ici pour ne pas importer sender.py dans la couche web).
TAILLE_MAX_CV_OCTETS: int = 2_097_152


def _est_protegee_detail(nom: str | None) -> bool:
    """Vrai si le nom d'entreprise est un compte protégé KORALIX / NIMBUS.FR (fiche détail)."""
    normalise = (nom or "").casefold().replace(" ", "")
    return any(protection.replace(" ", "") in normalise for protection in _PROTEGES_DETAIL)


def _statut_cv() -> dict[str, Any]:
    """Résout et valide le CV PDF obligatoire, comme ``mail.sender._valider_cv``.

    Logique recopiée en local (sender.py n'est ni importe ni modifie) :
    ``cfg.env.cv_pdf_path`` (variable ``CV_PDF_PATH``) s'il est defini, sinon
    ``cfg.data_dir / "cv.pdf"``. Le chemin affiche n'est pas un secret.

    Returns
    -------
    dict
        ``{"ok": bool, "chemin": str, "taille": int|None, "message": str}`` —
        ``message`` vide quand le CV est utilisable.
    """
    cfg = get_config()
    brut = str(getattr(cfg.env, "cv_pdf_path", "") or "").strip()
    chemin = Path(brut) if brut else Path(str(cfg.data_dir)) / "cv.pdf"
    if not chemin.is_file():
        return {
            "ok": False,
            "chemin": str(chemin),
            "taille": None,
            "message": f"CV PDF absent : {chemin} (définir CV_PDF_PATH ou déposer data/cv.pdf)",
        }
    try:
        taille = int(chemin.stat().st_size)
    except OSError as exc:
        return {
            "ok": False,
            "chemin": str(chemin),
            "taille": None,
            "message": f"CV PDF illisible : {chemin} ({type(exc).__name__})",
        }
    if taille > TAILLE_MAX_CV_OCTETS:
        return {
            "ok": False,
            "chemin": str(chemin),
            "taille": taille,
            "message": (
                f"CV trop volumineux : {taille} octets "
                f"(max {TAILLE_MAX_CV_OCTETS} octets)"
            ),
        }
    return {"ok": True, "chemin": str(chemin), "taille": taille, "message": ""}


def _get_db_path() -> Path:
    """Retourne le chemin de la base SQLite (override pour les tests)."""
    if _DB_PATH_OVERRIDE is not None:
        return _DB_PATH_OVERRIDE
    return get_config().db_path


def get_db():
    """Dépendance FastAPI : ouvre une connexion SQLite et la ferme en fin de requête."""
    conn = connect(_get_db_path())
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Création de l'application FastAPI
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Prospection Stage — Interface Web",
    description="Revue et suivi des prospects de prospection de stage.",
    version="0.1.0",
)

# ---------------------------------------------------------------------------
# Authentification : jeton lu a chaque requete (jamais fige a l'import)
# WEB_TOKEN vide  -> aucun controle (comportement local historique).
# WEB_TOKEN defini -> header ``X-Web-Token`` OU cookie ``web_token`` attendu.
# ---------------------------------------------------------------------------
_HOSTS_LOCAUX: tuple[str, ...] = ("127.0.0.1", "localhost")
_COOKIE_TOKEN = "web_token"
_HEADER_TOKEN = "X-Web-Token"


def _token_attendu() -> str:
    """Jeton attendu (variable d'environnement WEB_TOKEN, relu a chaque requete)."""
    return os.environ.get("WEB_TOKEN", "")


def _token_fourni(request: Request) -> str:
    """Jeton fourni par le client : header ``X-Web-Token``, sinon cookie ``web_token``."""
    return request.headers.get(_HEADER_TOKEN) or request.cookies.get(_COOKIE_TOKEN) or ""


@app.middleware("http")
async def authentification_web(request: Request, call_next):
    """Middleware d'acces : 401 JSON si WEB_TOKEN est defini et le jeton manque."""
    attendu = _token_attendu()
    if attendu:
        fourni = _token_fourni(request)
        # Comparaison a temps constant (evite toute fuite par timing).
        if not hmac.compare_digest(fourni.encode("utf-8"), attendu.encode("utf-8")):
            logger.warning("acces refuse sans jeton valide : %s", request.url.path)
            return JSONResponse(
                status_code=401,
                content={"erreur": "authentification requise"},
            )
    return await call_next(request)


# ---------------------------------------------------------------------------
# Helpers : lecture des prospects QUALIFIE (réutilise la logique de review.py)
# ---------------------------------------------------------------------------
def _parser_json_raw(json_raw: str | None) -> dict[str, Any]:
    """Parse ``qualifications.json_raw`` en dict. Retourne ``{}`` si invalide."""
    if not json_raw:
        return {}
    try:
        data = json.loads(json_raw)
        if not isinstance(data, dict):
            return {}
        return data
    except (json.JSONDecodeError, TypeError):
        return {}


def _lire_prospects_qualifies(conn, limit: int = 100) -> list[dict[str, Any]]:
    """Récupère les prospects ``QUALIFIE`` avec entreprise + dernière qualification."""
    rows = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.score, p.note,
               e.id AS entreprise_id, e.nom, e.ville, e.code_postal, e.site_url,
               q.id AS qualif_id, q.json_raw, q.score AS qualif_score,
               q.qualified_at, q.model
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
        WHERE p.statut = ?
        ORDER BY p.priorite DESC, p.id ASC
        LIMIT ?
        """,
        (STATUT_QUALIFIE, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _est_protegee_batch(nom: str | None) -> bool:
    """Vrai si le nom d'entreprise correspond à un compte protégé (casse/espaces ignorés)."""
    normalise = (nom or "").casefold().replace(" ", "")
    return any(protection.replace(" ", "") in normalise for protection in _PROTEGES_BATCH)


def _score_numerique(r: dict[str, Any]) -> int | None:
    """Score numérique du prospect : ``score_pertinence`` (json_raw), sinon
    ``qualifications.score``, sinon ``prospects.score``. ``None`` si absent/non numérique."""
    data = _parser_json_raw(r.get("json_raw"))
    for valeur in (data.get("score_pertinence"), r.get("qualif_score"), r.get("score")):
        if valeur is None or isinstance(valeur, bool):
            continue
        try:
            return int(float(valeur))
        except (TypeError, ValueError):
            continue
    return None


def _alignement_domaine(email_contact: str | None, site_url: str | None) -> dict[str, Any]:
    """Alignement e-mail / domaine du site (T11) — logique de ``mail.sender._domaine_coherent``.

    Import croise : la comparaison des domaines n'est PAS redupliquee ici, elle
    vient de la garde T1 du sender (sous-domaines acceptes dans les deux sens).
    Le resultat est purement indicatif cote revue : il n'empeche ni ne declenche
    rien, l'affichage seul doit alerter l'humain sans clic.

    Returns
    -------
    dict
        ``{"aligne": bool, "motif": str, "applicable": bool}`` — ``applicable``
        est faux quand le site ou l'e-mail est absent (la garde ne s'applique
        pas ; le badge « E-mail manquant » existe deja sur la carte).
    """
    aligne, motif = _domaine_coherent(email_contact, site_url)
    return {
        "aligne": aligne,
        "motif": motif,
        "applicable": "non applicable" not in motif,
    }


def _mettre_a_jour_json_raw(conn, qualif_id: int, data: dict[str, Any]) -> None:
    """Met à jour ``qualifications.json_raw`` avec un nouveau dict sérialisé."""
    json_raw = json.dumps(data, ensure_ascii=False)
    conn.execute(
        "UPDATE qualifications SET json_raw = ? WHERE id = ?",
        (json_raw, qualif_id),
    )
    conn.commit()


def _compteurs_par_statut(conn) -> dict[str, int]:
    """Retourne un dict {statut: count} pour tous les statuts (y compris 0)."""
    rows = conn.execute(
        "SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut"
    ).fetchall()
    counts = {s: 0 for s in STATUTS_VALIDES}
    for r in rows:
        counts[r["statut"]] = r["n"]
    return counts


def _taux_qualification(counts: dict[str, int]) -> float:
    """Calcule le taux de qualification : (QUALIFIE + A_ENVOYER + ENVOYE + RELANCE + REPONDU) / total."""
    total = sum(counts.values())
    if total == 0:
        return 0.0
    qualifies = (
        counts.get(STATUT_QUALIFIE, 0)
        + counts.get(STATUT_A_ENVOYER, 0)
        + counts.get(STATUT_ENVOYE, 0)
        + counts.get(STATUT_RELANCE, 0)
        + counts.get(STATUT_REPONDU, 0)
    )
    return round((qualifies / total) * 100, 1)


def _derniers_envois(conn, limit: int = 10) -> list[dict[str, Any]]:
    """Retourne les ``limit`` derniers envois avec info prospect/entreprise."""
    rows = conn.execute(
        """
        SELECT en.id, en.prospect_id, en.sujet, en.statut, en.sent_at,
               en.erreur, en.smtp_message_id,
               p.statut AS prospect_statut, p.email_contact,
               e.nom AS entreprise_nom
        FROM envois en
        JOIN prospects p ON p.id = en.prospect_id
        JOIN entreprises e ON e.id = p.entreprise_id
        ORDER BY en.sent_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def _relances_a_venir(conn, delai_jours: int = 7, limit: int = 20) -> list[dict[str, Any]]:
    """Prospects ENVOYE éligibles à une relance J+7 (dernier envoi > delai_jours, sans relance)."""
    rows = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact,
               e.nom AS entreprise_nom, e.ville,
               ev.id AS envoi_id, ev.sujet AS envoi_sujet, ev.sent_at AS envoi_sent_at
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        JOIN envois ev ON ev.id = (
            SELECT MAX(e2.id) FROM envois e2
            WHERE e2.prospect_id = p.id AND e2.statut = 'ENVOYE'
        )
        WHERE p.statut = ?
          AND NOT EXISTS (SELECT 1 FROM relances r WHERE r.prospect_id = p.id)
          AND ev.sent_at <= datetime('now', ?)
        ORDER BY ev.sent_at ASC
        LIMIT ?
        """,
        (STATUT_ENVOYE, f"-{delai_jours} days", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _lister_prospects(conn, statut: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """Liste les prospects avec info entreprise, filtrable par statut."""
    base_query = """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.score, p.note,
               p.priorite, p.created_at, p.updated_at,
               e.id AS entreprise_id, e.nom, e.ville, e.code_postal, e.site_url,
               q.score AS qualif_score, q.json_raw
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
    """
    params: list[Any] = []
    if statut and statut in STATUTS_VALIDES:
        base_query += " WHERE p.statut = ?"
        params.append(statut)
    base_query += " ORDER BY p.priorite DESC, p.id ASC LIMIT ?"
    params.append(limit)
    rows = conn.execute(base_query, tuple(params)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Formalités de stage (fiche détail)
# ---------------------------------------------------------------------------
# La machine à états de db.py ne connaît qu'un seul statut de retour positif
# (REPONDU = « réponse reçue ») : il n'existe ni statut ENTRETIEN ni statut
# STAGE_ACCEPTE. La checklist des formalités n'est donc proposée que sur REPONDU.
STATUTS_FORMALITES: frozenset[str] = frozenset({STATUT_REPONDU})

# Volume horaire du stage repris dans la fiche convention copiée depuis la
# fiche détail (plafond légal 308 h, voir la formalité cadre_legal_210h).
VOLUME_HORAIRE_STAGE: str = "210 h"

# Les 5 formalités encadrant le stage (BTS SIO option SLAM, 210 h sur 7 semaines).
FORMALITES_PAR_DEFAUT: tuple[dict[str, Any], ...] = (
    {
        "id": "missions_referent_slam",
        "libelle": "Missions validées avec le référent SLAM (tuteur entreprise + professeur référent)",
    },
    {
        "id": "cadre_legal_210h",
        "libelle": "Cadre légal : 210 h ≤ 308 h, gratification facultative, plafonds stagiaires respectés",
    },
    {
        "id": "convention_tripartite",
        "libelle": "Convention tripartite signée AVANT le jour 1 (entreprise / établissement / stagiaire)",
    },
    {
        "id": "droits_at_mp_transport",
        "libelle": "Droits AT/MP + 50 % titre de transport + restauration (titres-restaurant / self)",
    },
    {
        "id": "attestation_fin_de_stage",
        "libelle": "Attestation de fin de stage remise par l'entreprise (heures + missions)",
    },
)


def _formalites_enregistrees(formalites_json: str | None) -> dict[str, bool]:
    """États ``{id: coche}`` lus dans ``prospects.formalites_json`` (``{}`` si absent)."""
    data = _parser_json_raw(formalites_json)
    items = data.get("items")
    if not isinstance(items, list):
        return {}
    etats: dict[str, bool] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        identifiant = str(item.get("id") or "").strip()
        if identifiant:
            etats[identifiant] = bool(item.get("coche"))
    return etats


def _normaliser_payload_formalites(payload: Any) -> dict[str, Any]:
    """Valide et normalise le payload JSON de la checklist des formalités.

    Format attendu : ``{"items": [{"id": str, "libelle": str, "coche": bool}, ...]}``.
    Les identifiants hors référentiel (``FORMALITES_PAR_DEFAUT``) sont ignorés ;
    un libellé manquant ou vide reprend le libellé de référence.

    Returns
    -------
    dict
        ``{"items": [...]}`` prêt pour ``db.sauvegarder_formalites``.
    """
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400, detail="Payload formalités invalide : objet JSON attendu."
        )
    items = payload.get("items")
    if not isinstance(items, list):
        raise HTTPException(
            status_code=400,
            detail='Payload formalités invalide : la clé "items" (liste) est attendue.',
        )
    referentiel = {item["id"]: item["libelle"] for item in FORMALITES_PAR_DEFAUT}
    nettoyes: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        identifiant = str(item.get("id") or "").strip()
        if identifiant not in referentiel:
            # Identifiant inconnu : jamais écrit, le référentiel fait foi.
            continue
        libelle = str(item.get("libelle") or "").strip() or referentiel[identifiant]
        nettoyes.append({"id": identifiant, "libelle": libelle, "coche": bool(item.get("coche"))})
    return {"items": nettoyes}


def _charger_prospect_detail(conn, prospect_id: int) -> dict[str, Any] | None:
    """Charge un prospect + son entreprise + sa dernière qualification (``None`` si absent)."""
    row = conn.execute(
        """
        SELECT p.id AS prospect_id, p.statut, p.email_contact, p.score, p.note,
               p.priorite, p.nom_contact, p.fonction_contact, p.opt_out,
               p.formalites_json, p.created_at, p.updated_at,
               e.id AS entreprise_id, e.nom, e.siret, e.siren, e.adresse,
               e.code_postal, e.ville, e.telephone, e.site_url, e.source,
               q.score AS qualif_score, q.json_raw, q.model, q.qualified_at
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        LEFT JOIN qualifications q ON q.id = (
            SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = p.id
        )
        WHERE p.id = ?
        """,
        (prospect_id,),
    ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request, conn=Depends(get_db)):
    """Tableau de bord : compteurs par statut, taux de qualification, quota, derniers envois, relances J+7."""
    cfg = get_config()
    counts = _compteurs_par_statut(conn)
    total = sum(counts.values())
    taux = _taux_qualification(counts)
    quota = quota_aujourdhui(conn)
    derniers_envois = _derniers_envois(conn, limit=10)
    relances = _relances_a_venir(conn, delai_jours=cfg.relance.delai_jours, limit=20)

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "counts": counts,
            "total": total,
            "taux": taux,
            "quota": quota,
            "quota_restant": max(0, quota["quota_max"] - quota["count"]),
            "derniers_envois": derniers_envois,
            "relances": relances,
            "delai_jours": cfg.relance.delai_jours,
            "statuts_valides": sorted(STATUTS_VALIDES),
            "review_count": counts.get(STATUT_QUALIFIE, 0),
            "cv": _statut_cv(),
        },
    )


@app.get("/review", response_class=HTMLResponse)
def review(request: Request, conn=Depends(get_db)):
    """Affiche les prospects QUALIFIE avec champs éditables (objet, corps_mail).

    Chaque ligne porte aussi le score et le champ ``aligne_domaine`` (T11) :
    indicateur visuel, calcule via ``mail.sender._domaine_coherent``, sur
    l'alignement e-mail / domaine du site.
    """
    rows = _lire_prospects_qualifies(conn, limit=100)
    # Compteur exact (la liste est plafonnée à 100 ; la nav doit afficher le
    # total QUALIFIE, y compris 0 — jamais un « Revue () » vide).
    nb_total_qualifie = int(conn.execute(
        "SELECT COUNT(*) AS n FROM prospects WHERE statut = ?",
        (STATUT_QUALIFIE,),
    ).fetchone()["n"])
    prospects = []
    for r in rows:
        data = _parser_json_raw(r.get("json_raw"))
        prospects.append({
            "prospect_id": r["prospect_id"],
            "nom": r["nom"] or f"#{r['entreprise_id']}",
            "ville": r["ville"] or "—",
            "code_postal": r["code_postal"] or "",
            "email_contact": r["email_contact"] or "(aucun)",
            "email_manquant": not (r["email_contact"] or "").strip(),
            "site_url": r["site_url"] or "",
            "score": data.get("score_pertinence") or r.get("qualif_score") or r.get("score") or "—",
            "besoin_detecte": data.get("besoin_detecte", "—"),
            "rationale": data.get("rationale", ""),
            "objet": data.get("objet", ""),
            "corps_mail": data.get("corps_mail", ""),
            "qualif_id": r.get("qualif_id"),
            "model": r.get("model") or "—",
            "qualified_at": r.get("qualified_at"),
            "aligne_domaine": _alignement_domaine(
                r.get("email_contact"), r.get("site_url")
            ),
        })
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "prospects": prospects,
            "nb_qualifie": len(prospects),
            "review_count": nb_total_qualifie,
            "cv": _statut_cv(),
        },
    )


@app.post("/review/batch-validate")
def review_batch_validate(
    request: Request,
    min_score: int = Form(75),
    limit: int = Form(50),
    conn=Depends(get_db),
) -> JSONResponse:
    """Valide en masse les prospects QUALIFIE dont le score atteint ``min_score``.

    - Seuls les prospects ``QUALIFIE`` sont sélectionnés (ENVOYE, REFUSE, BOUNCE,
      ERREUR_MX, REPONDU structurellement exclus) ; toute transition passe par
      ``db.transition()`` QUALIFIE -> A_ENVOYER.
    - Les comptes protégés (``_PROTEGES_BATCH``, règle AGENTS.md) sont ignorés.
    - Aucun envoi SMTP, aucune interaction avec le quota d'envoi.

    Route déclarée avant ``/review/{prospect_id}`` pour que le chemin statique
    l'emporte sur le chemin dynamique (ordre de résolution Starlette).
    """
    if min_score < 0 or min_score > 100:
        raise HTTPException(status_code=400, detail="min_score doit etre entre 0 et 100")
    limite = min(max(limit, 1), 50)

    total_qualifie = int(conn.execute(
        "SELECT COUNT(*) AS n FROM prospects WHERE statut = ?",
        (STATUT_QUALIFIE,),
    ).fetchone()["n"])

    rows = _lire_prospects_qualifies(conn, limit=limite)

    valides: list[int] = []
    ignores = {
        "sans_score": 0,
        "score_insuffisant": 0,
        "proteges": 0,
        "sans_email": 0,
        "transition_refusee": 0,
    }

    for r in rows:
        pid = int(r["prospect_id"])
        nom = r.get("nom") or ""
        # Garde-fou AGENTS.md : les comptes protégés ne sont jamais automatisés.
        if _est_protegee_batch(nom):
            ignores["proteges"] += 1
            logger.warning(
                "Prospect %s (%s) protégé : exclu de la validation en masse", pid, nom
            )
            continue
        # Garde-fou : ne jamais valider en masse un prospect sans e-mail
        # (A_ENVOYER sans adresse = envoi impossible).
        email_contact_batch = (r.get("email_contact") or "").strip()
        if not email_contact_batch:
            ignores["sans_email"] += 1
            continue
        score = _score_numerique(r)
        if score is None:
            ignores["sans_score"] += 1
            continue
        if score < min_score:
            ignores["score_insuffisant"] += 1
            continue
        try:
            transition(
                conn,
                pid,
                STATUT_A_ENVOYER,
                note=f"Validation en masse via /review (score >= {min_score})",
                commit=True,
            )
            valides.append(pid)
        except ValueError as exc:
            ignores["transition_refusee"] += 1
            logger.warning("Transition refusée pour le prospect %s : %s", pid, exc)

    logger.info(
        "Validation en masse /review : %s validé(s), %s ignoré(s) (min_score=%s)",
        len(valides),
        sum(ignores.values()),
        min_score,
    )
    return JSONResponse(
        {
            "valides": valides,
            "ignores": ignores,
            "min_score": min_score,
            "total_qualifie": total_qualifie,
        }
    )


@app.post("/review/{prospect_id}")
def review_action(
    prospect_id: int,
    request: Request,
    action: str = Form(...),
    objet: str = Form(""),
    corps_mail: str = Form(""),
    raison: str = Form(""),
    conn=Depends(get_db),
):
    """Traite une action de revue : valider, editer_valider, ou refuser.

    Toutes les transitions passent par ``db.transition()`` (machine à états).
    """
    # Vérifier que le prospect existe et est QUALIFIE
    from prospection.db import statut_actuel

    try:
        statut_courant = statut_actuel(conn, prospect_id)
    except ValueError:
        raise HTTPException(status_code=404, detail=f"Prospect {prospect_id} introuvable.")

    if statut_courant != STATUT_QUALIFIE:
        raise HTTPException(
            status_code=400,
            detail=f"Le prospect {prospect_id} n'est pas en statut QUALIFIE (actuel : {statut_courant}).",
        )

    # Garde-fou : pas de validation (A_ENVOYER) sans e-mail de contact.
    # L'action « refuser » reste autorisée sans e-mail.
    row_email = conn.execute(
        "SELECT email_contact FROM prospects WHERE id = ?",
        (prospect_id,),
    ).fetchone()
    email_contact_prospect = (row_email["email_contact"] if row_email else "") or ""

    action = (action or "").strip().lower()

    if action == "valider":
        if not email_contact_prospect.strip():
            raise HTTPException(
                status_code=400,
                detail="Impossible de valider : aucun e-mail de contact renseigné. "
                       "Un e-mail est requis pour passer en A_ENVOYER.",
            )
        try:
            transition(conn, prospect_id, STATUT_A_ENVOYER, note="Validé via interface web", commit=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(url="/review?flash=validé", status_code=303)

    elif action == "editer_valider":
        if not email_contact_prospect.strip():
            raise HTTPException(
                status_code=400,
                detail="Impossible de valider : aucun e-mail de contact renseigné. "
                       "Un e-mail est requis pour passer en A_ENVOYER.",
            )
        # Récupérer le qualif_id et le json_raw actuel
        row = conn.execute(
            "SELECT id, json_raw FROM qualifications WHERE id = ("
            "SELECT MAX(q2.id) FROM qualifications q2 WHERE q2.prospect_id = ?)",
            (prospect_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=400,
                detail=f"Aucune qualification trouvée pour le prospect {prospect_id}.",
            )
        data = _parser_json_raw(row["json_raw"])
        if objet.strip():
            data["objet"] = objet.strip()
        if corps_mail.strip():
            data["corps_mail"] = corps_mail.strip()
        _mettre_a_jour_json_raw(conn, row["id"], data)
        try:
            transition(conn, prospect_id, STATUT_A_ENVOYER, note="Édité + validé via interface web", commit=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(url="/review?flash=édité+et+validé", status_code=303)

    elif action == "refuser":
        note = raison.strip()[:200] if raison.strip() else "Refusé via interface web"
        try:
            transition(conn, prospect_id, STATUT_REFUSE, note=note, commit=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(url="/review?flash=refusé", status_code=303)

    else:
        raise HTTPException(
            status_code=400,
            detail=f"Action inconnue : {action!r}. Actions valides : valider, editer_valider, refuser.",
        )


@app.get("/prospects", response_class=HTMLResponse)
def prospects(
    request: Request,
    statut: str | None = Query(None, description="Filtrer par statut"),
    conn=Depends(get_db),
):
    """Liste des prospects filtrable par statut, avec bouton pour marquer une réponse."""
    if statut and statut not in STATUTS_VALIDES:
        raise HTTPException(status_code=400, detail=f"Statut invalide : {statut!r}")
    rows = _lister_prospects(conn, statut=statut, limit=200)
    counts = _compteurs_par_statut(conn)
    # Préparer les données pour le template
    prospects_data = []
    for r in rows:
        data = _parser_json_raw(r.get("json_raw"))
        prospects_data.append({
            "prospect_id": r["prospect_id"],
            "statut": r["statut"],
            "nom": r["nom"] or f"#{r['entreprise_id']}",
            "ville": r["ville"] or "—",
            "code_postal": r["code_postal"] or "",
            "email_contact": r["email_contact"] or "(aucun)",
            "site_url": r["site_url"] or "",
            "score": data.get("score_pertinence") or r.get("qualif_score") or r.get("score") or "—",
            "besoin_detecte": data.get("besoin_detecte", ""),
            "note": r["note"] or "",
            "priorite": r["priorite"],
            "updated_at": r["updated_at"],
        })
    return templates.TemplateResponse(
        request,
        "prospects.html",
        {
            "prospects": prospects_data,
            "nb": len(prospects_data),
            "statut_filtre": statut or "",
            "statuts_valides": sorted(STATUTS_VALIDES),
            "counts": counts,
            "transitions": {k: sorted(v) for k, v in TRANSITIONS.items()},
            "review_count": counts.get(STATUT_QUALIFIE, 0),
        },
    )


@app.post("/prospects/{prospect_id}/reply")
def prospects_reply(
    prospect_id: int,
    request: Request,
    action: str = Form(...),
    note: str = Form(""),
    conn=Depends(get_db),
):
    """Marque un prospect ENVOYE/RELANCE comme REPONDU ou REFUSE (via db.transition)."""
    from prospection.db import statut_actuel

    try:
        statut_courant = statut_actuel(conn, prospect_id)
    except ValueError:
        raise HTTPException(status_code=404, detail=f"Prospect {prospect_id} introuvable.")

    action = (action or "").strip().lower()

    # Vérifier que le statut courant permet une transition vers REPONDU ou REFUSE
    statuts_autorises = {STATUT_ENVOYE, STATUT_RELANCE}
    if statut_courant not in statuts_autorises:
        raise HTTPException(
            status_code=400,
            detail=f"Le prospect {prospect_id} est en statut {statut_courant}. "
            f"Seuls les statuts {sorted(statuts_autorises)} peuvent être marqués.",
        )

    if action == "repondu":
        note_text = note.strip()[:200] if note.strip() else "Réponse reçue (interface web)"
        try:
            transition(conn, prospect_id, STATUT_REPONDU, note=note_text, commit=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(
            url=f"/prospects?flash=réponse+marquée&statut={STATUT_REPONDU}", status_code=303
        )

    elif action == "refuser":
        note_text = note.strip()[:200] if note.strip() else "Refusé (interface web)"
        try:
            transition(conn, prospect_id, STATUT_REFUSE, note=note_text, commit=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(
            url=f"/prospects?flash=refusé&statut={STATUT_REFUSE}", status_code=303
        )

    else:
        raise HTTPException(
            status_code=400,
            detail=f"Action inconnue : {action!r}. Actions valides : repondu, refuser.",
        )


@app.get("/prospects/{prospect_id}", response_class=HTMLResponse)
def prospect_detail(prospect_id: int, request: Request, conn=Depends(get_db)):
    """Fiche détail d'un prospect : identité, coordonnées, formalités, fiche convention.

    - La checklist des formalités n'est proposée que pour les statuts de retour
      positif ``STATUTS_FORMALITES`` (``REPONDU`` : seul statut réel de db.py,
      il n'existe ni ENTRETIEN ni STAGE_ACCEPTE).
    - Les comptes protégés (KORALIX, NIMBUS.FR) restent consultables en lecture seule :
      la machine à états ne les protège pas, la garde est donc explicite.
    - Aucun changement de statut : lecture seule côté écriture.
    """
    row = _charger_prospect_detail(conn, prospect_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Prospect {prospect_id} introuvable.")

    data = _parser_json_raw(row.get("json_raw"))
    nom = row.get("nom") or f"#{row['entreprise_id']}"
    protegee = _est_protegee_detail(nom)
    statut = row["statut"]

    etats = _formalites_enregistrees(row.get("formalites_json"))
    formalites = [
        {**item, "coche": bool(etats.get(item["id"], False))}
        for item in FORMALITES_PAR_DEFAUT
    ]

    nb_total_qualifie = int(conn.execute(
        "SELECT COUNT(*) AS n FROM prospects WHERE statut = ?",
        (STATUT_QUALIFIE,),
    ).fetchone()["n"])

    return templates.TemplateResponse(
        request,
        "prospect.html",
        {
            "prospect": {
                "prospect_id": row["prospect_id"],
                "statut": statut,
                "nom": nom,
                "siret": row.get("siret") or "",
                "siren": row.get("siren") or "",
                "adresse": row.get("adresse") or "",
                "code_postal": row.get("code_postal") or "",
                "ville": row.get("ville") or "",
                "telephone": row.get("telephone") or "",
                "site_url": row.get("site_url") or "",
                "source": row.get("source") or "",
                "email_contact": row.get("email_contact") or "",
                "nom_contact": row.get("nom_contact") or "",
                "fonction_contact": row.get("fonction_contact") or "",
                "score": data.get("score_pertinence")
                or row.get("qualif_score")
                or row.get("score")
                or "—",
                "besoin_detecte": data.get("besoin_detecte", ""),
                "note": row.get("note") or "",
                "opt_out": bool(row.get("opt_out")),
                "protegee": protegee,
                "updated_at": row.get("updated_at"),
                "model": row.get("model") or "—",
                "qualified_at": row.get("qualified_at"),
            },
            "formalites": formalites,
            "checklist_active": statut in STATUTS_FORMALITES and not protegee,
            "protegee": protegee,
            "statuts_formalites": sorted(STATUTS_FORMALITES),
            "volume_horaire": VOLUME_HORAIRE_STAGE,
            "review_count": nb_total_qualifie,
            "cv": _statut_cv(),
        },
    )


@app.post("/prospects/{prospect_id}/formalites")
async def prospects_formalites(
    prospect_id: int,
    request: Request,
    conn=Depends(get_db),
) -> JSONResponse:
    """Enregistre la checklist des formalités via ``db.sauvegarder_formalites``.

    Corps attendu (JSON) : ``{"items": [{"id": str, "libelle": str, "coche": bool}, ...]}``.
    - 404 si le prospect n'existe pas, 400 si le JSON est invalide.
    - 403 pour un prospect ``opt_out = 1`` ou rattaché à un compte protégé
      (KORALIX, NIMBUS.FR) : aucune écriture sur un dossier fermé.
    - Aucun changement de statut (la machine à états n'est pas sollicitée ici).
    """
    try:
        corps = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Corps JSON invalide.")

    row = _charger_prospect_detail(conn, prospect_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Prospect {prospect_id} introuvable.")
    if bool(row.get("opt_out")) or _est_protegee_detail(row.get("nom")):
        raise HTTPException(
            status_code=403,
            detail="Prospect protégé ou en opt-out : formalités non enregistrées.",
        )

    payload = _normaliser_payload_formalites(corps)
    try:
        sauvegarder_formalites(prospect_id, payload, conn, commit=True)
    except ValueError:
        raise HTTPException(status_code=404, detail=f"Prospect {prospect_id} introuvable.")
    except sqlite3.OperationalError as exc:
        logger.error("Colonne formalites_json indisponible (prospect %s) : %s", prospect_id, exc)
        raise HTTPException(
            status_code=500,
            detail="Colonne formalites_json indisponible : relancer 'python -m prospection.db init'.",
        )

    nb_coche = sum(1 for item in payload["items"] if item["coche"])
    logger.info(
        "Formalités enregistrées pour le prospect %s : %s/%s cochée(s)",
        prospect_id,
        nb_coche,
        len(payload["items"]),
    )
    return JSONResponse(
        {
            "prospect_id": prospect_id,
            "enregistres": len(payload["items"]),
            "coches": nb_coche,
        }
    )


@app.get("/health")
def health():
    """Statut de l'application et de la base SQLite."""
    try:
        db_path = _get_db_path()
        db_exists = db_path.exists()
        if not db_exists:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "error",
                    "app": "prospection.web.app",
                    "db_path": str(db_path),
                    "db_exists": False,
                    "message": "Base SQLite introuvable. Lancez 'python -m prospection.db init'.",
                },
            )
        conn = connect(db_path)
        try:
            # Test : compter les prospects
            row = conn.execute("SELECT COUNT(*) AS n FROM prospects").fetchone()
            nb_prospects = int(row["n"])
            # Test : mode WAL
            wal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            # Test : foreign_keys
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            # Test : nombre de tables
            tables = conn.execute(
                "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            nb_tables = int(tables["n"])
            return JSONResponse(
                content={
                    "status": "ok",
                    "app": "prospection.web.app",
                    "version": "0.1.0",
                    "db_path": str(db_path),
                    "db_exists": True,
                    "db_wal_mode": str(wal),
                    "db_foreign_keys": int(fk),
                    "nb_tables": nb_tables,
                    "nb_prospects": nb_prospects,
                }
            )
        finally:
            conn.close()
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "app": "prospection.web.app",
                "message": str(exc),
            },
        )


# ---------------------------------------------------------------------------
# Point d'entrée pour ``python -m prospection.web.app``
# ---------------------------------------------------------------------------
def main(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Lance le serveur uvicorn (utile pour ``python -m prospection.web.app``).

    Garde-fou : un host non local (ni 127.0.0.1 ni localhost) refuse de demarrer
    sans ``WEB_TOKEN``, pour ne jamais exposer la base sans authentification.
    """
    import uvicorn

    if host not in _HOSTS_LOCAUX and not _token_attendu():
        print(
            f"ERREUR : exposer le serveur web sur host={host!r} exige la variable "
            "d'environnement WEB_TOKEN. Relancez sur 127.0.0.1, ou definissez "
            "WEB_TOKEN avant de demarrer sur une interface externe.",
            file=sys.stderr,
        )
        sys.exit(1)

    uvicorn.run(
        "prospection.web.app:app",
        host=host,
        port=port,
        reload=False,
    )


if __name__ == "__main__":
    main()
