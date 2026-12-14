"""Web radar d'offres de stage via l'API Tavily, normalise vers le domaine officiel.

Le module interroge l'API de recherche Tavily (``POST https://api.tavily.com/search``)
avec des requetes « dork » litterales ciblees sur des ATS heberges (Taleez,
Recruitee, Teamtailor, Welcome to the Jungle), pour les villes cibles du profil.

Respect des CGU : on n'explore **aucune page** des sites cibles. Seuls les champs
renvoyes par l'API de recherche (titre, URL, extrait) sont utilises, sur de la
recherche publique indexee. Les agregateurs d'emplois sont exclus par
``exclude_domains`` puis filtres a nouveau localement (defense en profondeur).
Ancrage geographique : chaque requete se termine par ``France`` et les resultats
hors France (domaine en ``.ca``, motifs « montreal »/« canada »/« quebec ») sont
ecartes avant toute selection (nom d'hote, domaine officiel derive) ou insertion.
Annuaires : tout resultat dont le domaine normalise figure dans
``DOMAINES_ANNUAIRES`` (liste unique de ``find_urls``, importee sans duplication)
est rejete avant insertion et compte dans ``annuaire_rejete``.

Normalisation : l'URL d'ATS n'est jamais enregistree comme ``site_url``. On en
extrait le slug entreprise (sous-domaine Recruitee/Teamtailor, chemin
Taleez/WTTJ) puis on construit le candidat officiel ``https://{slug}.com``,
verifie par resolution DNS (stdlib ``socket``, aucun paquet tiers). Un candidat
non resolvable laisse la ligne en ``insere_sans_url`` (jamais un domaine d'ATS).

Sobriete LLM : pre-filtre lexical Python sur l'extrait (0 token, aucun appel
LLM dans ce module).

CLI Typer :
    python -m prospection.sourcing.dork_radar --limit 10
    python -m prospection.sourcing.dork_radar --limit 20 --no-dry-run
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import socket
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import requests
import typer
from rich.console import Console
from rich.table import Table

from prospection.config import get_config
from prospection.db import connect, init_db, inserer_prospect_radar, normaliser_domaine
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES

logger = logging.getLogger("prospection.sourcing.dork_radar")
console = Console()

# ---------------------------------------------------------------------------
# Constantes du module
# ---------------------------------------------------------------------------
_TAVILY_API_URL = "https://api.tavily.com/search"
_TAVILY_TIMEOUT = 20
_MAX_RESULTS = 20
_SEARCH_DEPTH = "advanced"

# Agregateurs / jobboards a exclure (payload Tavily + filtre local).
_EXCLUDE_DOMAINS: frozenset[str] = frozenset(
    {
        "indeed.com",
        "fr.indeed.com",
        "linkedin.com",
        "fr.linkedin.com",
        "glassdoor.com",
        "fr.glassdoor.com",
        "hellowork.com",
        "jooble.org",
        "jooble.fr",
        "meteojob.com",
        "france-travail.fr",
        "pole-emploi.fr",
        "monster.fr",
        "monster.com",
        "cadremploi.fr",
    }
)

# ---------------------------------------------------------------------------
# Exclusions geographiques (resultats indexes hors France)
# ---------------------------------------------------------------------------
# Domaines etrangers (Canada / Quebec) regulierement remontes sur les requetes
# dork ville seule (ex. « Dole » ramene BIXI Montreal ou Huawei Technologies
# Canada). Duplication assumee avec ``find_urls.py`` pour cette seule liste ;
# les annuaires, eux, partagent la liste unique de find_urls (voir plus bas).
EXCLUSIONS_GEOGRAPHIQUES: frozenset[str] = frozenset(
    {
        "huaweicanada.com",
        "biximontreal.com",
        "quebec.ca",
        "montreal.ca",
        "canada.ca",
        "gcc.ca",
        "cyberpresse.ca",
    }
)

# Motifs (comparés en minuscules, accents retires via _sans_accents) qui
# signalent un resultat hors France dans le titre, l'extrait, l'URL, le nom
# d'hote ou le domaine officiel derive (exclusion avant toute selection).
MOTIFS_GEOGRAPHIQUES_EXCLUS: tuple[str, ...] = ("montreal", "canada", "quebec")

# ---------------------------------------------------------------------------
# Annuaires rejetes a la source
# ---------------------------------------------------------------------------
# Contrairement aux exclusions geographiques, cette liste n'est PAS dupliquee :
# il s'agit de :data:`prospection.sourcing.find_urls.DOMAINES_ANNUAIRES`, la
# source unique du sourcing, importee ici. Les fiches d'annuaire sont la source
# majeure des ``ERREUR_CRAWL`` et des e-mails poubelle constates en base
# (audit 2026-12) : aucun domaine de cette liste ne doit etre insere.

# Ancrage geographique ajoute en fin de chaque requete dork. Indispensable :
# une ville seule (ex. « Dole ») ramene des resultats canadiens.
_ANCRAGE_GEOGRAPHIQUE = "France"

# Villes cibles (formes non accentuees = cles des tables de rattachement).
_VILLES: tuple[str, ...] = ("Dole", "Dijon", "Besancon", "Belfort", "Montbeliard")

# Formes accentuees utilisees dans la requete envoyee a l'API (UTF-8 accepte).
_VILLES_REQUETE: dict[str, str] = {
    "Dole": "Dole",
    "Dijon": "Dijon",
    "Besancon": "Besançon",
    "Belfort": "Belfort",
    "Montbeliard": "Montbéliard",
}

# ATS heberges interroges (site:<ats>).
_ATS: tuple[str, ...] = (
    "taleez.com",
    "recruitee.com",
    "teamtailor.com",
    "welcometothejungle.com",
)

_SOURCE = "dork_radar"

_CODE_POSTAUX: dict[str, str] = {
    "Dole": "39100",
    "Dijon": "21000",
    "Besancon": "25000",
    "Belfort": "90000",
    "Montbeliard": "25200",
}

_DEPARTEMENTS: dict[str, str] = {
    "Dole": "39",
    "Dijon": "21",
    "Besancon": "25",
    "Belfort": "90",
    "Montbeliard": "25",
}

# Termes de la requete dork (structure litterale ``"stage" (...) site:<ats> <ville> France``).
_TERMES_RECHERCHE: tuple[str, ...] = ("développeur", "informatique", "BTS SIO", "web")

# Prefiltre lexical : aucun mot-cle informatique => resultat jete (0 token LLM).
_MOTS_CLES_TECHNIQUES: tuple[str, ...] = (
    "developpeur",
    "dev",
    "informatique",
    "bts sio",
    "web",
    "logiciel",
    "numerique",
    "it",
    "fullstack",
    "full stack",
    "data",
)

# Delai de politesse entre deux requetes Tavily (secondes).
_PAUSE_MIN = 1.5
_PAUSE_MAX = 3.0

_EXTRAIT_MAX = 700
_DETAIL_MAX = 20
_SLUG_MAX = 60

# Sous-domaines d'ATS generiques : jamais utilises comme nom d'entreprise.
_SOUS_DOMAINES_GENERIQUES: frozenset[str] = frozenset(
    {"www", "app", "jobs", "job", "careers", "career", "recruit", "recruiting",
     "recruitment", "portal", "hq", "my", "help", "support", "status"}
)

# Segments de chemin a ignorer (espaces candidats / comptes).
_SEGMENTS_IGNORES: frozenset[str] = frozenset(
    {"candidat", "candidats", "compte", "account", "login", "signup", "admin", "search"}
)

# Segments de chemin porteurs du slug entreprise.
_SEGMENTS_ENTREPRISE: frozenset[str] = frozenset({"company", "companies", "entreprises"})

# Segments de chemin porteurs d'une offre (le slug est le segment non numerique).
_SEGMENTS_OFFRE: frozenset[str] = frozenset({"offre", "offres", "job", "o"})

# Mots de marque d'ATS a retirer des titres.
_MOTS_MARQUE: tuple[str, ...] = (
    "welcome to the jungle",
    "teamtailor",
    "recruitee",
    "taleez",
    "wttj",
)

# Mots vides (sans valeur de raison sociale) a retirer des titres.
_MOTS_VIDES: tuple[str, ...] = (
    "offre",
    "offres",
    "stage",
    "postuler",
    "detail",
    "details",
    "emploi",
    "h/f",
)

# Indices qu'un segment de titre est un intitule de poste, pas une raison sociale.
_INDICES_INTITULE: tuple[str, ...] = (
    "stage",
    "offre",
    "developpeur",
    "informatique",
    "web",
    "alternance",
    "emploi",
    "h/f",
    "junior",
    "senior",
    "fullstack",
    "data",
)

# Slugs trop generiques pour servir de raison sociale.
_SLUGS_BRIDES: frozenset[str] = frozenset(
    {"offre", "offres", "stage", "company", "companies", "job", "jobs", "candidat",
     "fr", "en", "postuler", "search", "list", "home"}
)

_RE_SLUG = re.compile(r"[^a-z0-9]+")
_RE_ESPACES = re.compile(r"\s+")
_RE_PARENTH = re.compile(r"\([^)]*\)")
_RE_SEP_MARQUE = re.compile(r"\||—|–|::|\s+-\s+")


def _sans_accents(texte: str) -> str:
    """Retire les accents d'une chaine (NFKD + suppression des diacritiques)."""
    base = unicodedata.normalize("NFKD", texte)
    return "".join(c for c in base if not unicodedata.combining(c))


def _slug(texte: str | None) -> str:
    """Normalise en slug : minuscules, sans accents, ``[^a-z0-9]+`` -> ``-``, 60 car.

    Examples
    --------
    >>> _slug("  Welcome to the Jungle — ACME Group! ")
    'welcome-to-the-jungle-acme-group'
    >>> _slug(None)
    ''
    """
    if not texte:
        return ""
    base = _sans_accents(str(texte)).lower()
    out = _RE_SLUG.sub("-", base).strip("-")
    return out[:_SLUG_MAX].strip("-")


# Motif regex du pre-filtre lexical (mots courts ancrés sur les boundaries).
def _compile_technique() -> re.Pattern[str]:
    """Construit le motif du pre-filtre lexical sur les extraits."""
    motifs: list[str] = []
    for mot in _MOTS_CLES_TECHNIQUES:
        base = re.escape(_sans_accents(mot.lower()))
        motifs.append(rf"\b{base}\b" if len(base) <= 3 else base)
    return re.compile("|".join(motifs))


_REGEX_TECHNIQUE = _compile_technique()

_SLUGS_MARQUE: frozenset[str] = frozenset(_slug(m) for m in _MOTS_MARQUE if _slug(m))
_SLUGS_VIDES: frozenset[str] = frozenset(_slug(m) for m in _MOTS_VIDES if _slug(m))


def _est_technique(texte: str) -> bool:
    """Vrai si l'extrait contient au moins un mot-cle informatique (0 token LLM)."""
    if not texte:
        return False
    return _REGEX_TECHNIQUE.search(_sans_accents(texte.lower())) is not None


# ---------------------------------------------------------------------------
# Hotes, ATS et domaines
# ---------------------------------------------------------------------------
def _hote(url: str) -> str:
    """Retourne le host complet (minuscules, sans port ni userinfo) d'une URL."""
    brute = (url or "").strip().lower()
    if not brute:
        return ""
    if "://" not in brute:
        brute = "//" + brute.lstrip("/")
    try:
        hote = urlsplit(brute).netloc
    except ValueError:
        return ""
    hote = hote.rsplit("@", 1)[-1].split(":", 1)[0].strip().strip(".")
    return hote


def _sous_domaine(hote: str, domaine: str) -> str:
    """Partie sous-domaine de ``hote`` vis-a-vis de ``domaine`` (``''`` sinon)."""
    if not hote or not domaine:
        return ""
    if hote.endswith("." + domaine):
        return hote[: -(len(domaine) + 1)]
    return ""


def _est_sous(hote: str, domaine: str) -> bool:
    """Vrai si ``hote`` egale ``domaine`` ou en est un sous-domaine."""
    return bool(hote) and (hote == domaine or hote.endswith("." + domaine))


def _est_ats(hote: str) -> bool:
    """Vrai si le host appartient a un des ATS cibles."""
    return any(_est_sous(hote, ats) for ats in _ATS)


def _est_exclu(hote: str) -> bool:
    """Vrai si le host appartient a un domaine exclu (agregateur ou hors France).

    Sont exclus : les agregateurs/jobboards (:data:`_EXCLUDE_DOMAINS`), les
    domaines hors France (:data:`EXCLUSIONS_GEOGRAPHIQUES`) et tout domaine en
    ``.ca``.
    """
    if not hote:
        return False
    if hote == "ca" or hote.endswith(".ca"):
        return True
    domaines_exclus = _EXCLUDE_DOMAINS | EXCLUSIONS_GEOGRAPHIQUES
    return any(_est_sous(hote, domaine) for domaine in domaines_exclus)


def _est_domaine_annuaire(domaine: str) -> bool:
    """Vrai si le domaine normalise est un annuaire de la liste de reference.

    La liste est partagee, sans duplication : c'est
    :data:`prospection.sourcing.find_urls.DOMAINES_ANNUAIRES`. Les sous-domaines
    sont couverts (``www.infoisinfo.fr`` est rejete par ``infoisinfo.fr``).
    """
    base = (domaine or "").strip().lower()
    if not base:
        return False
    return any(_est_sous(base, annuaire) for annuaire in DOMAINES_ANNUAIRES)


def _annuaire_detecte(hote: str, slug: str | None, site_url: str | None) -> bool:
    """Vrai si un annuaire se cache dans l'hote, le slug ou le domaine derive.

    Les trois origines sont verifiees : le host du resultat Tavily (cas hors
    ATS), le slug entreprise (``tripadvisor`` -> ``tripadvisor.com``) et le
    domaine officiel finalement retenu en ``site_url``.
    """
    candidats = [hote, normaliser_domaine(site_url) if site_url else ""]
    if slug:
        candidats.extend([slug, f"{slug}.com"])
    return any(_est_domaine_annuaire(candidat) for candidat in candidats)


def _contient_motif_hors_france(texte: str) -> bool:
    """Vrai si ``texte`` evoque un site hors France (Montreal, Canada, Quebec).

    S'applique au texte du resultat (titre + extrait + URL) et au domaine ou
    slug entreprise derive, pour qu'aucun candidat canadien ne soit retenu ni
    insere (:data:`MOTIFS_GEOGRAPHIQUES_EXCLUS`).
    """
    if not texte:
        return False
    base = _sans_accents(texte.lower())
    return any(motif in base for motif in MOTIFS_GEOGRAPHIQUES_EXCLUS)


def _existe_domaine(domaine: str) -> bool:
    """Resout ``domaine`` (stdlib ``socket``) : False si injoignable ou invalide."""
    if not domaine or "." not in domaine:
        return False
    try:
        socket.getaddrinfo(domaine, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    return True


def _slug_valide(slug: str) -> bool:
    """Vrai si le slug est exploitable comme identifiant d'entreprise."""
    if not slug or len(slug) < 2 or slug in _SLUGS_BRIDES or slug in _SLUGS_MARQUE:
        return False
    if slug.isdigit():
        return False
    return bool(re.search(r"[a-z]", slug))


def _slug_entreprise(url: str, hote: str) -> str | None:
    """Extrait le slug entreprise d'une URL d'ATS (``None`` si non determinable).

    Regles :
      * ``{slug}.recruitee.com`` / ``{slug}.teamtailor.com`` -> sous-domaine ;
      * ``taleez.com`` -> chemin ``/offre/<id>/<slug>`` ou ``/company/<slug>``
        (``/candidat/...`` ignore) ;
      * ``welcometothejungle.com`` -> segment apres ``/companies/`` ;
      * Recruitee/Teamtailor sans sous-domaine -> ``/companies/<slug>``.
    """
    try:
        chemin = urlsplit(url).path or ""
    except ValueError:
        return None

    # 1. Recruitee / Teamtailor heberges sur un sous-domaine de marque.
    for ats in ("recruitee.com", "teamtailor.com"):
        sous = _sous_domaine(hote, ats)
        if sous:
            label = sous.split(".")[-1]
            cand = _slug(label)
            if cand and cand not in _SOUS_DOMAINES_GENERIQUES and _slug_valide(cand):
                return cand

    segments = [s for s in chemin.split("/") if s]

    # 2. Taleez : slug dans le chemin.
    if _est_sous(hote, "taleez.com"):
        if not segments or _slug(segments[0]) in _SEGMENTS_IGNORES:
            return None
        if _slug(segments[0]) in _SEGMENTS_OFFRE:
            for seg in segments[1:]:
                cand = _slug(seg)
                if _slug_valide(cand) and not cand.isdigit():
                    return cand
            return None
        if _slug(segments[0]) in _SEGMENTS_ENTREPRISE:
            for seg in segments[1:]:
                cand = _slug(seg)
                if _slug_valide(cand):
                    return cand
        return None

    # 3. Welcome to the Jungle : /fr/companies/<slug>/jobs/...
    if _est_sous(hote, "welcometothejungle.com"):
        for i, seg in enumerate(segments):
            if _slug(seg) == "companies" and i + 1 < len(segments):
                cand = _slug(segments[i + 1])
                return cand if _slug_valide(cand) else None
        return None

    # 4. Recruitee / Teamtailor sans sous-domaine de marque.
    for i, seg in enumerate(segments):
        if _slug(seg) in _SEGMENTS_ENTREPRISE and i + 1 < len(segments):
            cand = _slug(segments[i + 1])
            if _slug_valide(cand):
                return cand
    return None


def _domaine_officiel(result: dict[str, Any]) -> tuple[str | None, str | None]:
    """Retourne ``(site_url_officiel | None, slug)`` pour un resultat Tavily.

    * Hote hors ATS (redirection ou resultat heberge ailleurs) : le domaine de
      l'URL est le candidat, note egalement comme slug.
    * Hote dans les ATS : le slug entreprise donne le candidat
      ``https://{slug}.com``.

    Dans les deux cas le candidat n'est retenu en ``site_url`` que s'il passe
    :func:`prospection.db.normaliser_domaine`, la verification DNS et le filtre
    geographique France (:func:`_contient_motif_hors_france`) ; sinon ``site_url``
    vaut ``None`` (la ligne reste exploitable sans URL).
    """
    url = str(result.get("url") or result.get("href") or "").strip()
    if not url:
        return None, None
    hote = _hote(url)
    # Host exclu (.ca, agregateur, liste hors France) ou host signalant lui-meme
    # une implantation hors France (« montreal », « canada », « quebec »).
    if not hote or _est_exclu(hote) or _contient_motif_hors_france(hote):
        return None, None

    if not _est_ats(hote):
        domaine = normaliser_domaine(url)
        if (
            not domaine
            or "." not in domaine
            or _est_ats(domaine)
            or _est_exclu(domaine)
            or _est_domaine_annuaire(domaine)
            or _contient_motif_hors_france(domaine)
        ):
            return None, None
        if not _existe_domaine(domaine):
            return None, domaine
        return f"https://{domaine}", domaine

    slug = _slug_entreprise(url, hote)
    if not slug or not _slug_valide(slug):
        return None, None
    candidat = f"{slug}.com"
    # Le slug peut porter une marque canadienne (ex. « bixi-montreal ») : le
    # candidat officiel est filtre avant verification DNS et avant insertion.
    # Un slug identique a un annuaire de reference est rejete de la meme facon.
    if (
        normaliser_domaine(candidat) != candidat
        or _est_ats(candidat)
        or _est_exclu(candidat)
        or _est_domaine_annuaire(candidat)
        or _contient_motif_hors_france(candidat)
    ):
        return None, slug
    if not _existe_domaine(candidat):
        return None, slug
    return f"https://{candidat}", slug


# ---------------------------------------------------------------------------
# Nom d'entreprise
# ---------------------------------------------------------------------------
_FENETRES_MARQUE: tuple[tuple[str, ...], ...] = tuple(
    tuple(_slug(m) for m in _RE_ESPACES.split(brande))
    for brande in _MOTS_MARQUE
    if " " in brande
)


def _retirer_fenetre(mots: list[str], fenetre: tuple[str, ...]) -> list[str]:
    """Retire la premiere fenetre de tokens dont les slugs egalent ``fenetre``."""
    if not fenetre or len(mots) < len(fenetre):
        return mots
    slugs = [_slug(m) for m in mots]
    for i in range(len(slugs) - len(fenetre) + 1):
        if tuple(slugs[i : i + len(fenetre)]) == fenetre:
            return mots[:i] + mots[i + len(fenetre) :]
    return mots


def _nettoyer_segment(segment: str) -> str:
    """Nettoie un segment de titre : parenthèses, mots de marque et mots vides retirés."""
    texte = _RE_PARENTH.sub(" ", segment or "")
    mots = [m for m in _RE_ESPACES.split(texte.strip()) if m]
    for fenetre in _FENETRES_MARQUE:
        mots = _retirer_fenetre(mots, fenetre)
    gardes = [
        m
        for m in mots
        if _slug(m) and _slug(m) not in _SLUGS_MARQUE and _slug(m) not in _SLUGS_VIDES
    ]
    return " ".join(gardes).strip(" -–—:;,")


def _est_intitule(segment: str) -> bool:
    """Vrai si le segment ressemble a un intitule de poste (pas a une raison sociale)."""
    base = _sans_accents(segment.lower())
    return any(mot in base for mot in _INDICES_INTITULE)


def _nom_entreprise(result: dict[str, Any], slug: str | None) -> str:
    """Retourne la raison sociale probable : titre nettoye, sinon slug capitalise.

    Le titre Tavily est coupe sur les separateurs de marque (``|``, ``—``, ``-``
    espace) puis purge des mots d'ATS et des termes « Offre », « Stage ». Si
    aucun segment ne correspond au slug et qu'aucun ne semble etre une raison
    sociale, le slug est capitalise. ``''`` si rien n'est exploitable.
    """
    titre = str(result.get("title") or "").strip()
    if titre:
        segments = [_nettoyer_segment(s) for s in _RE_SEP_MARQUE.split(titre)]
        segments = [s for s in segments if s]
        if slug:
            for seg in segments:
                if _slug(seg) == slug:
                    return seg
        for seg in segments:
            if not _est_intitule(seg):
                return seg
    if slug:
        base = slug.split(".")[0]  # slug de domaine (cas hote hors ATS) : sans extension
        mots = [m.capitalize() for m in base.replace("-", " ").split() if m]
        return " ".join(mots)
    return ""


# ---------------------------------------------------------------------------
# Requetes et appel API
# ---------------------------------------------------------------------------
def _requete(ville: str, ats: str) -> str:
    """Construit la requete dork litterale pour un couple (ville, ATS).

    Le mot ``France`` (:data:`_ANCRAGE_GEOGRAPHIQUE`) est ajoute en fin de
    requete : la ville seule (ex. ``Dole``) ramene des resultats canadiens
    (BIXI Montreal, Huawei Canada).

    Examples
    --------
    >>> _requete("Dole", "taleez.com")
    '"stage" ("développeur" OR "informatique" OR "BTS SIO" OR "web") site:taleez.com Dole France'
    """
    termes = " OR ".join(f'"{terme}"' for terme in _TERMES_RECHERCHE)
    ville_requete = _VILLES_REQUETE.get(ville, ville)
    return f'"stage" ({termes}) site:{ats} {ville_requete} {_ANCRAGE_GEOGRAPHIQUE}'


def _tavily_api_key(cfg: Any) -> str:
    """Retourne la cle API Tavily : ``cfg.env.tavily_api_key``, sinon l'environnement.

    Aucune valeur par defaut : une chaine vide signifie que la source est
    inactive (aucun appel reseau n'est alors effectue).
    """
    cle = (getattr(getattr(cfg, "env", None), "tavily_api_key", "") or "").strip()
    if not cle:
        cle = (os.environ.get("TAVILY_API_KEY") or "").strip()
    return cle


def _tavily_search(query: str, api_key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Interroge l'API Tavily. Ne leve jamais d'exception.

    Returns
    -------
    tuple[list[dict], str | None]
        ``(resultats, erreur)`` — liste vide en cas d'echec, avec le message.
    """
    if not api_key:
        return [], "cle API Tavily absente"

    payload: dict[str, Any] = {
        "query": query,
        "search_depth": _SEARCH_DEPTH,
        "max_results": _MAX_RESULTS,
        "exclude_domains": sorted(_EXCLUDE_DOMAINS | EXCLUSIONS_GEOGRAPHIQUES),
        "include_answer": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(
            _TAVILY_API_URL,
            json=payload,
            headers=headers,
            timeout=_TAVILY_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        logger.warning("Tavily : requete echouee (%s) : %s", query, exc)
        return [], f"tavily: {type(exc).__name__}: {exc}"
    except ValueError as exc:  # resp.json() invalide
        logger.warning("Tavily : reponse non JSON (%s) : %s", query, exc)
        return [], f"tavily: JSON invalide: {exc}"

    if not isinstance(data, dict):
        return [], "tavily: reponse inattendue (dict attendu)"
    results = data.get("results", [])
    if not isinstance(results, list):
        return [], "tavily: champ results non liste"
    return [r for r in results if isinstance(r, dict)], None


# ---------------------------------------------------------------------------
# Collecte
# ---------------------------------------------------------------------------
def _stats_init(dry_run: bool) -> dict[str, Any]:
    """Stats vides avec toutes les cles obligatoires du contrat."""
    return {
        "source": _SOURCE,
        "traitees": 0,
        "inserees": 0,
        "doublons": 0,
        "sans_url": 0,
        "filtres": 0,
        "annuaire_rejete": 0,
        "erreurs": 0,
        "requetes": 0,
        "dry_run": bool(dry_run),
        "detail": [],
    }


def _stats_skipped(reason: str) -> dict[str, Any]:
    """Stats de non-execution (patron ``bonne_alternance.run_sourcing``)."""
    return {
        "source": _SOURCE,
        "status": "skipped",
        "reason": reason,
        "traitees": 0,
        "inserees": 0,
        "doublons": 0,
        "erreurs": 0,
        "detail": [],
    }


def _ajouter_detail(stats: dict[str, Any], entree: dict[str, Any]) -> None:
    """Ajoute une entree au detail, plafonnee a :data:`_DETAIL_MAX` lignes."""
    if len(stats["detail"]) < _DETAIL_MAX:
        stats["detail"].append(entree)


def _json_raw(
    *,
    query: str,
    result: dict[str, Any],
    site_url: str | None,
    slug: str,
    ville: str,
    ville_requete: str,
) -> str:
    """Extrait compact conserve dans ``entreprises.json_raw`` (toujours stocke)."""
    extrait = str(result.get("content") or result.get("content_with_weight") or "")
    payload = {
        "source": _SOURCE,
        "query": query,
        "url_ats": str(result.get("url") or result.get("href") or ""),
        "titre": str(result.get("title") or ""),
        "extrait": extrait[:_EXTRAIT_MAX],
        "domaine_officiel": normaliser_domaine(site_url) if site_url else None,
        "slug": slug,
        "ville": ville,
        "ville_requete": ville_requete,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
    }
    return json.dumps(payload, ensure_ascii=False)


def run_dork_radar(
    limit: int = 10,
    *,
    dry_run: bool = True,
    villes: tuple[str, ...] = _VILLES,
) -> dict[str, Any]:
    """Radar web : offres de stage sur ATS, normalisees vers le domaine officiel.

    Pour chaque ville et chaque ATS, une requete dork est envoyee a Tavily ;
    chaque resultat retenu est normalise (domaine officiel verifie par DNS),
    puis insere via :func:`prospection.db.inserer_prospect_radar`.

    Parameters
    ----------
    limit : int
        Nombre maximum de resultats **retenus et traites**, toutes requetes
        confondues. Des que ``traitees >= limit``, les requetes cessent.
    dry_run : bool
        Par defaut ``True`` : aucune ecriture en base (ni entreprise ni
        prospect), mais toutes les etapes d'extraction et de normalisation sont
        executees et affichees.
    villes : tuple[str, ...]
        Villes a interroger (defaut : :data:`_VILLES`).

    Returns
    -------
    dict
        Statistiques : ``source``, ``traitees``, ``inserees``, ``doublons``,
        ``sans_url``, ``filtres``, ``erreurs``, ``requetes``, ``dry_run``,
        ``detail`` (au plus 20 entrees). Sans cle API : ``status``/``reason``
        (``skipped``) et aucun appel reseau.
    """
    cfg = get_config()
    api_key = _tavily_api_key(cfg)
    if not api_key:
        console.print(
            "[yellow]TAVILY_API_KEY absente du .env -- source dork_radar ignoree."
            "[/yellow]"
        )
        console.print(
            "[dim]   Ajoutez une ligne 'TAVILY_API_KEY=votre_jeton' dans .env "
            "pour activer le radar.[/dim]"
        )
        return _stats_skipped("TAVILY_API_KEY absente")

    stats = _stats_init(dry_run)
    if limit <= 0:
        logger.info("limit=%s : aucune requete", limit)
        return stats

    init_db(cfg.db_path)
    conn = connect(cfg.db_path)

    console.print(
        f"\n[bold cyan]Radar dork (Tavily)[/bold cyan] — {len(villes)} ville(s) x "
        f"{len(_ATS)} ATS — limite = {limit} resultat(s) — "
        f"{'DRY RUN (aucune ecriture)' if dry_run else 'ecriture en base'}\n"
    )

    interrompu = False
    try:
        try:
            for ville in villes:
                if stats["traitees"] >= limit:
                    break
                ville_requete = _VILLES_REQUETE.get(ville, ville)
                for ats in _ATS:
                    if stats["traitees"] >= limit:
                        break
                    # Politesse : jamais de pause avant la premiere ni apres la derniere.
                    if stats["requetes"] > 0:
                        time.sleep(random.uniform(_PAUSE_MIN, _PAUSE_MAX))
                    query = _requete(ville, ats)
                    results, erreur = _tavily_search(query, api_key)
                    stats["requetes"] += 1
                    if erreur:
                        stats["erreurs"] += 1
                        continue
                    console.print(
                        f"[dim]{ville_requete} x {ats} : {len(results)} resultat(s)[/dim]"
                    )
                    for result in results:
                        if stats["traitees"] >= limit:
                            break
                        _traiter_resultat(
                            conn,
                            stats,
                            result,
                            query=query,
                            ville=ville,
                            ville_requete=ville_requete,
                            dry_run=dry_run,
                        )
                        if stats["traitees"] >= limit:
                            break
        except KeyboardInterrupt:
            interrompu = True
            logger.warning("Interruption clavier : arret propre du radar dork.")
            console.print("\n[yellow]Interruption clavier — arret apres le traitement.[/yellow]")

        if dry_run:
            logger.info("dry_run : aucune ecriture en base (transaction annulee).")
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if interrompu:
        stats["interrompu"] = True
    _afficher_resume(stats)
    return stats


def _traiter_resultat(
    conn: sqlite3.Connection,
    stats: dict[str, Any],
    result: dict[str, Any],
    *,
    query: str,
    ville: str,
    ville_requete: str,
    dry_run: bool,
) -> None:
    """Filtre, normalise et (si ``dry_run=False``) insere un resultat Tavily."""
    url = str(result.get("url") or result.get("href") or "").strip()
    hote = _hote(url)

    # Defense en profondeur : les agregateurs excludes sont rejets localement.
    if not hote or _est_exclu(hote):
        stats["filtres"] += 1
        return

    # Rejet des annuaires a la source (liste partagee DOMAINES_ANNUAIRES) :
    # le host du resultat est un annuaire -> aucune insertion, aucune resolution
    # DNS, et un compteur dedie pour le suivi des runs.
    if _est_domaine_annuaire(hote):
        logger.debug("Annuaire rejete a la source : %s", url)
        stats["annuaire_rejete"] += 1
        return

    # Sobriete : pre-filtre lexical Python (aucun appel LLM dans ce module).
    extrait = str(result.get("content") or "")
    titre = str(result.get("title") or "")
    if not _est_technique(f"{titre} {extrait}"):
        stats["filtres"] += 1
        return

    # Filtre geographique : resultats hors France (« BIXI Montreal »,
    # « Huawei Technologies Canada ») ecartes avant toute selection ou insertion.
    if _contient_motif_hors_france(f"{titre} {extrait} {url}"):
        logger.debug("Resultat hors France ecarte : %s", url)
        stats["filtres"] += 1
        return

    site_url, slug = _domaine_officiel(result)
    if slug is None:
        stats["filtres"] += 1
        return
    # Le slug entreprise peut designer un annuaire de reference (ex. slug
    # « tripadvisor » -> tripadvisor.com) : l'entreprise entiere est rejetee,
    # pas seulement son URL, et n'est donc pas inseree « sans URL ».
    if _annuaire_detecte(hote, slug, site_url):
        logger.debug("Annuaire rejete avant insertion (slug %s) : %s", slug, url)
        stats["annuaire_rejete"] += 1
        return
    # Hote hors ATS non resolvable : ni un ATS, ni un domaine officiel verifie.
    if site_url is None and not _est_ats(hote):
        logger.debug("Domaine hors ATS non verifie : %s", url)
        stats["filtres"] += 1
        return

    nom = _nom_entreprise(result, slug)
    if not nom:
        logger.debug("Nom non determinable pour %s", url)
        stats["erreurs"] += 1
        _ajouter_detail(
            stats, {"nom": "", "slug": slug, "site_url": site_url, "motif": "invalide"}
        )
        return

    # Garde-fou geographique final : le nom, le slug et le domaine officiel
    # retenu doivent rester en France (defense en profondeur, 0 token).
    if _contient_motif_hors_france(f"{nom} {slug} {site_url or ''}"):
        logger.debug("Candidat hors France ecarte avant insertion : %s", nom or slug)
        stats["filtres"] += 1
        return

    source_key = f"{_SOURCE}:{slug}"
    json_raw = _json_raw(
        query=query,
        result=result,
        site_url=site_url,
        slug=slug,
        ville=ville,
        ville_requete=ville_requete,
    )

    if dry_run:
        stats["traitees"] += 1
        _ajouter_detail(
            stats, {"nom": nom, "slug": slug, "site_url": site_url, "motif": "dry_run"}
        )
        console.print(
            f"  [magenta]DRY[/magenta] {nom[:38]:<38} slug={slug:<24} "
            f"site={site_url or '— (sans URL)'}"
        )
        return

    try:
        _, motif = inserer_prospect_radar(
            conn,
            nom=nom,
            source=_SOURCE,
            source_key=source_key,
            site_url=site_url,
            ville=ville,
            code_postal=_CODE_POSTAUX.get(ville),
            departement=_DEPARTEMENTS.get(ville),
            json_raw=json_raw,
            note=f"Offre de stage detectee via {_SOURCE} ({ville_requete})",
        )
    except sqlite3.Error as exc:  # la collecte continue, la transaction est conservee
        logger.warning("Insertion %s/%s en echec : %s", _SOURCE, nom, exc)
        stats["erreurs"] += 1
        return

    stats["traitees"] += 1
    if motif == "insere":
        stats["inserees"] += 1
    elif motif == "insere_sans_url":
        stats["inserees"] += 1
        stats["sans_url"] += 1
    elif motif.startswith("doublon"):
        stats["doublons"] += 1
    else:
        stats["erreurs"] += 1

    _ajouter_detail(stats, {"nom": nom, "slug": slug, "site_url": site_url, "motif": motif})
    console.print(
        f"  [{_couleur(motif)}]{motif:<19}[/] {nom[:34]:<34} site={site_url or '—'}"
    )


def _couleur(motif: str) -> str:
    """Couleur rich associee a un motif d'insertion."""
    if motif == "insere":
        return "green"
    if motif == "insere_sans_url":
        return "yellow"
    if motif.startswith("doublon"):
        return "cyan"
    return "red"


def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche le tableau recapitulatif rich de la collecte (patron find_urls)."""
    table = Table(title="Radar dork Tavily — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    dry_run = bool(stats.get("dry_run", False))
    table.add_row("Mode", "dry run (aucune écriture)" if dry_run else "écriture en base")
    table.add_row("Résultats retenus", str(stats.get("traitees", 0)))
    table.add_row("Insérés", str(stats.get("inserees", 0)))
    table.add_row("Sans URL vérifiée", str(stats.get("sans_url", 0)))
    table.add_row("Doublons", str(stats.get("doublons", 0)))
    table.add_row("Filtrés", str(stats.get("filtres", 0)))
    table.add_row("Annuaires rejetés", str(stats.get("annuaire_rejete", 0)))
    table.add_row("Erreurs", str(stats.get("erreurs", 0)))
    table.add_row("Requêtes Tavily", str(stats.get("requetes", 0)))

    console.print()
    console.print(table)

    detail = stats.get("detail", [])
    if detail:
        t2 = Table(title="Détail par entreprise", show_lines=False)
        t2.add_column("Entreprise", style="white")
        t2.add_column("Slug", style="dim")
        t2.add_column("Motif", style="yellow")
        t2.add_column("Site officiel", style="green")
        for d in detail:
            t2.add_row(
                (d["nom"] or "")[:35],
                (d["slug"] or "")[:28],
                d["motif"],
                d.get("site_url") or "—",
            )
        console.print(t2)

    console.print()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Web radar Tavily : offres de stage sur ATS (taleez, recruitee, teamtailor, WTTJ).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre max de resultats retenus.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Simulation par defaut : aucune ecriture en base.",
    ),
) -> None:
    """Collecte les offres de stage des ATS via Tavily et normalise les sites."""
    stats = run_dork_radar(limit=limit, dry_run=dry_run)

    if stats.get("status") == "skipped":
        console.print(f"\n[bold yellow]Source dork_radar ignoree : {stats['reason']}[/bold yellow]")
        raise typer.Exit(code=0)

    if stats["traitees"] == 0:
        console.print("\n[dim]Aucun resultat retenu (filtres ou absence de resultats).[/dim]")
        raise typer.Exit(code=0)

    console.print(
        f"\n[bold green]{stats['inserees']} entreprise(s) inseree(s)[/bold green] "
        f"({stats['traitees']} traitee(s), {stats['doublons']} doublon(s), "
        f"{stats['sans_url']} sans URL, {stats['filtres']} filtre(s), "
        f"{stats['erreurs']} erreur(s))."
    )
    if stats.get("annuaire_rejete", 0) > 0:
        console.print(
            f"[yellow]{stats['annuaire_rejete']} resultat(s) d'annuaire "
            "rejete(s) avant insertion.[/yellow]"
        )
    if stats["dry_run"]:
        console.print("[yellow]Mode simulation : aucune ecriture en base.[/yellow]")

    if stats["erreurs"] > 0 and stats["inserees"] == 0 and stats["doublons"] == 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entrée pour ``python -m prospection.sourcing.dork_radar``."""
    # Console Windows : forcer UTF-8 pour les caracteres accentues et symboles.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    app()


if __name__ == "__main__":
    main()
