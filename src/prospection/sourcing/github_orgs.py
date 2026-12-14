"""Source ``github_orgs`` : organisations GitHub localisees dans la zone.

Le module interroge l'API publique GitHub (donnees publiques, aucune donnee
personnelle collectee) pour :

  1. rechercher les organisations dont le champ ``location`` est une ville de
     la zone (Dijon, Besancon, Dole, Belfort, Montbeliard, Jura) ;
  2. recuperer le site web de l'organisation via le champ ``blog`` du detail
     de l'organisation (le champ ``html_url`` n'est jamais utilise : un lien
     ``github.com`` n'est pas un site d'entreprise) ;
  3. agreger les octets des langages de ses depot publics pour en tirer les
     5 langages les plus utilises.

Sobriete : aucun appel LLM ici. Le filtre de pertinence est purement
operatoire (organisation ignoree si elle est publique/universitaire —
IUT, Universite, Institut Agro, CNRS, INRAE, Mairie, Conseil, Academie —,
si elle n'a aucun depot public ou si aucun langage de code n'est detecte).
Site web : un champ ``blog`` qui pointe vers un annuaire (liste unique
``find_urls.DOMAINES_ANNUAIRES``, importee sans duplication) n'est jamais
retenu comme ``site_url``.
Respect du quota : delai aleatoire de 1,0 a
2,5 s entre chaque requete (<= 10 requetes/min cote client) et arret propre
dès la première réponse 403/429 (``rate_limited`` dans les statistiques).

Jeton : ``GITHUB_TOKEN`` (repli ``GH_TOKEN``) est lu directement dans
l'environnement, jamais en dur et jamais affiche. Son absence n'est pas
bloquante : le module continue avec le quota non authentifie (60 req/h).

Insertion : point d'entree unique :func:`prospection.db.inserer_prospect_radar`
(cle de dedoublonnage ``github_orgs:<login>``). Aucun ``siret`` n'est invente.
``dry_run`` est vrai par defaut : aucune ecriture en base.

CLI Typer :
    python -m prospection.sourcing.github_orgs --limit 10
    python -m prospection.sourcing.github_orgs --limit 10 --no-dry-run
"""

from __future__ import annotations

import json
import logging
import os
import random
import sys
import time
import unicodedata
from datetime import datetime
from typing import Any

import requests
import typer
from rich.console import Console
from rich.table import Table

from prospection.config import get_config
from prospection.db import connect, init_db, inserer_prospect_radar, normaliser_domaine
from prospection.sourcing.find_urls import DOMAINES_ANNUAIRES

logger = logging.getLogger("prospection.sourcing.github_orgs")
console = Console()

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
_API_USERS = "https://api.github.com/search/users"
_API_ORG = "https://api.github.com/orgs/{login}"
_API_REPOS = "https://api.github.com/users/{login}/repos"
_API_LANGS = "https://api.github.com/repos/{login}/{repo}/languages"

# Zones recherchees (cles stables, sans accent) et forme accentuee reellement
# envoyee dans la requete GitHub.
_LOCATIONS: tuple[str, ...] = ("Dijon", "Besancon", "Dole", "Belfort", "Montbeliard", "Jura")

_LOCATIONS_REQUETE: dict[str, str] = {
    "Dijon": "Dijon",
    "Besancon": "Besançon",
    "Dole": "Dole",
    "Belfort": "Belfort",
    "Montbeliard": "Montbéliard",
    "Jura": "Jura",
}

# Rattachement administratif par zone. « Jura » designe un departement : ni
# ville ni code postal inventes.
_VILLES: dict[str, str | None] = {
    "Dijon": "Dijon",
    "Besancon": "Besançon",
    "Dole": "Dole",
    "Belfort": "Belfort",
    "Montbeliard": "Montbéliard",
    "Jura": None,
}

_DEPARTEMENTS: dict[str, str] = {
    "Dijon": "21",
    "Besancon": "25",
    "Dole": "39",
    "Belfort": "90",
    "Montbeliard": "25",
    "Jura": "39",
}

_CODES_POSTAUX: dict[str, str | None] = {
    "Dijon": "21000",
    "Besancon": "25000",
    "Dole": "39100",
    "Belfort": "90000",
    "Montbeliard": "25200",
    "Jura": None,
}

_SOURCE = "github_orgs"
_PER_PAGE = 30
_TIMEOUT = 15
_USER_AGENT = "prospection-stage (contact: prospection@localhost)"

# Delai de politesse entre deux requetes (GitHub : 10 req/min max cote client).
_PAUSE_MIN = 1.0
_PAUSE_MAX = 2.5

# Budget d'appels par organisation : 1 appel « repos » + 3 appels « languages ».
_MAX_APPELS_LANGUAGES = 3
_MAX_LANGAGES = 5
_MAX_DETAIL = 20

_ERREUR_RATE_LIMIT = "rate limit GitHub atteint"

# Domaines tiers a rejeter du champ ``blog`` (plateformes, pas un site d'entreprise).
_DOMAINES_TIERS: frozenset[str] = frozenset(
    {
        "github.com",
        "githubusercontent.com",
        "linkedin.com",
        "twitter.com",
        "x.com",
        "facebook.com",
        "instagram.com",
        "youtube.com",
        "welcometothejungle.com",
        "recruitee.com",
        "taleez.com",
        "teamtailor.com",
        "hellowork.com",
        "indeed.com",
    }
)

# Les annuaires ne sont pas re-definis ici : la liste unique est celle de
# ``find_urls.DOMAINES_ANNUAIRES`` (importee plus haut). Un champ ``blog`` qui
# pointe vers un annuaire ne doit jamais devenir un ``entreprises.site_url`` :
# ces fiches sont la source majeure des ``ERREUR_CRAWL`` et des e-mails poubelle.

# Motifs internes (detail des statistiques / arret sur rate limit).
_MOTIF_RATE_LIMIT = "rate_limit"
_MOTIF_ERREUR = "erreur"

# Noms « texte-alt » à rejeter (voir usage dans le parcours detail) : jamais des
# noms d'entreprise plausibles.
_NOMS_ALTIMET: frozenset[str] = frozenset(
    {"logo", "icon", "icone", "image", "photo", "avatar", "banner", "banniere",
     "untitled", "sans titre", "sans-titre", "n/a", "na", "?", "-"}
)


def _nom_organisation(detail: dict[str, Any], login: str) -> str:
    """Nom affiche d'une organisation GitHub, avec repli anti-texte-alt.

    Anti-texte-alt (audit 14/12) : des organisations ont litteralement
    « logo »/« icon » comme nom affiche — le radar creerait des entreprises
    nommees « logo » (cas reels : ids 332, 335, 344, 346, 561, 574). On
    retombe alors sur le login, toujours plus informatif.
    """
    nom = str(detail.get("name") or "").strip() or login
    if nom.strip().lower() in _NOMS_ALTIMET:
        return login
    return nom
_MOTIF_FILTRE_DEPOTS = "filtre_aucun_depot"
_MOTIF_FILTRE_LANGAGE = "filtre_sans_langage"
_MOTIF_FILTRE_ORG = "filtre_org_publique"
_MOTIF_DRY_RUN = "dry_run"

# Organisations publiques/universitaires a ignorer : ce ne sont pas des
# entreprises cibles pour un stage BTS SIO (recherche d'emploi dans la
# fonction publique, pas de stack logicielle d'entreprise). La comparaison se
# fait en minuscules, sans accents, sur le nom ET le login (sous-chaîne).
_ORGANISATIONS_IGNOREES: tuple[str, ...] = (
    "iut",
    "universite",
    "institut agro",
    "cnrs",
    "inrae",
    "mairie",
    "conseil",
    "academie",
)


def _organisation_a_ignorer(nom: str | None, login: str | None) -> bool:
    """Vrai si l'organisation est publique/universitaire (hors cible stage).

    Motifs ignores (cf. :data:`_ORGANISATIONS_IGNOREES`) : IUT, Universite,
    Institut Agro, CNRS, INRAE, Mairie, Conseil, Academie. Comparaison
    insensible a la casse et aux accents, sur le nom affiche et le login.
    """
    for valeur in (nom, login):
        propre = unicodedata.normalize("NFKD", (valeur or "").casefold())
        propre = "".join(c for c in propre if not unicodedata.combining(c))
        if not propre:
            continue
        for motif in _ORGANISATIONS_IGNOREES:
            if motif in propre:
                return True
    return False


# ---------------------------------------------------------------------------
# Jeton GitHub (optionnel, jamais affiche)
# ---------------------------------------------------------------------------
def _github_token() -> str:
    """Retourne le jeton GitHub depuis l'environnement (vide si absent).

    ``GITHUB_TOKEN`` est prioritaire, ``GH_TOKEN`` en repli. Le jeton n'est
    jamais ecrit dans un log ni dans une sortie console.
    """
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


def _headers(token: str) -> dict[str, str]:
    """En-tetes API GitHub ; ``Authorization`` ajoute seulement si jeton present."""
    entetes = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": _USER_AGENT,
    }
    if token:
        entetes["Authorization"] = f"Bearer {token}"
    return entetes


# ---------------------------------------------------------------------------
# Politesse : delai entre requetes (jamais avant la premiere, jamais apres la derniere)
# ---------------------------------------------------------------------------
_requetes_emises = 0


def _reinit_politesse() -> None:
    """Remet a zero le compteur de requetes (debut de run)."""
    global _requetes_emises
    _requetes_emises = 0


def _politesse() -> None:
    """Incrémente le compteur et dort avant toute requete sauf la premiere."""
    global _requetes_emises
    if _requetes_emises:
        time.sleep(random.uniform(_PAUSE_MIN, _PAUSE_MAX))
    _requetes_emises += 1


def _requetes_total() -> int:
    """Nombre de requetes emises depuis le debut du run."""
    return _requetes_emises


# ---------------------------------------------------------------------------
# Helpers HTTP : ne levent jamais, retournent (valeur, erreur)
# ---------------------------------------------------------------------------
def _est_rate_limit(erreur: str | None) -> bool:
    """Vrai si une erreur signale le quota GitHub (403/429)."""
    return bool(erreur) and "rate limit" in erreur.lower()


def _get(
    url: str,
    token: str,
    params: dict[str, Any] | None = None,
) -> tuple[Any, str | None]:
    """GET JSON vers l'API GitHub. Ne leve jamais : retourne ``(payload, erreur)``."""
    _politesse()
    try:
        resp = requests.get(url, headers=_headers(token), params=params, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        erreur = f"requete GitHub: {type(exc).__name__}: {exc}"
        logger.warning("Echec de la requete GitHub (%s) : %s", url, erreur)
        return None, erreur

    if resp.status_code in (403, 429):
        # 403/429 : quota atteint ou blocage secondaire — l'appelant doit s'arreter.
        logger.warning("Reponse %s de GitHub pour %s : %s", resp.status_code, url, _ERREUR_RATE_LIMIT)
        return None, _ERREUR_RATE_LIMIT

    if resp.status_code >= 400:
        return None, f"HTTP {resp.status_code}"

    try:
        return resp.json(), None
    except ValueError as exc:
        return None, f"reponse JSON invalide: {type(exc).__name__}"


def _get_json(
    url: str,
    token: str,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """GET JSON attend un objet ; retourne ``(None, erreur)`` sinon."""
    payload, erreur = _get(url, token, params)
    if payload is None:
        return None, erreur or "reponse vide"
    if not isinstance(payload, dict):
        return None, "reponse GitHub non objet"
    return payload, None


def _get_json_list(
    url: str,
    token: str,
    params: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """GET JSON attend une liste d'objets ; retourne ``([], erreur)`` sinon."""
    payload, erreur = _get(url, token, params)
    if payload is None:
        return [], erreur or "reponse vide"
    if not isinstance(payload, list):
        return [], "reponse GitHub non liste"
    return [element for element in payload if isinstance(element, dict)], None


def _search_orgs(location: str, token: str) -> tuple[list[dict[str, Any]], str | None]:
    """Recherche les organisations GitHub d'une ``location`` (``type:org``)."""
    payload, erreur = _get(
        _API_USERS,
        token,
        {"q": f"type:org location:{location}", "per_page": _PER_PAGE},
    )
    if payload is None:
        return [], erreur or "reponse vide"
    if not isinstance(payload, dict):
        return [], "reponse search non objet"
    items = payload.get("items")
    if not isinstance(items, list):
        return [], "reponse search sans items"
    return [item for item in items if isinstance(item, dict)], None


# ---------------------------------------------------------------------------
# Site web + langages
# ---------------------------------------------------------------------------
def _est_domaine_annuaire(domaine: str) -> bool:
    """Vrai si le domaine normalise est un annuaire de la liste de reference.

    Liste partagee sans duplication :
    :data:`prospection.sourcing.find_urls.DOMAINES_ANNUAIRES`. Les sous-domaines
    sont couverts (``www.infoisinfo.fr`` est rejete par ``infoisinfo.fr``).
    """
    base = (domaine or "").strip().lower()
    if not base:
        return False
    return any(
        base == annuaire or base.endswith("." + annuaire)
        for annuaire in DOMAINES_ANNUAIRES
    )


def _site_url_from_blog(blog: str | None) -> str | None:
    """Construit ``site_url`` depuis le champ ``blog`` d'une organisation.

    ``html_url`` n'est jamais utilise. Le domaine normalise doit etre non vide,
    contenir un point et ne pas appartenir a un plateau tiers (:data:`_DOMAINES_TIERS`)
    ni a un annuaire (:data:`~prospection.sourcing.find_urls.DOMAINES_ANNUAIRES`).
    """
    domaine = normaliser_domaine(blog)
    if not domaine or "." not in domaine:
        return None
    if domaine in _DOMAINES_TIERS or any(
        domaine.endswith("." + tiers) for tiers in _DOMAINES_TIERS
    ):
        return None
    # Rejet des annuaires a la source : le blog d'une organisation peut pointer
    # sur une fiche d'annuaire (fiche Google, annuaire mairie, infoisinfo...).
    if _est_domaine_annuaire(domaine):
        return None
    return f"https://{domaine}"


def _top_langages(
    login: str,
    token: str,
    max_repos: int = 5,
) -> tuple[list[str], str | None]:
    """Retourne les 5 langages les plus utilises par les depot publics de ``login``.

    Les forks et les depot archives sont ignores. Budget : 1 appel « repos » +
    3 appels « languages » au plus. En cas d'erreur technique partielle, la
    liste partielle est retournee avec l'erreur.
    """
    repos, erreur = _get_json_list(
        _API_REPOS.format(login=login),
        token,
        {"type": "public", "sort": "updated", "per_page": max_repos},
    )
    if erreur:
        return [], erreur
    if not repos:
        return [], None

    candidats = [
        repo
        for repo in repos
        if isinstance(repo, dict) and not repo.get("fork") and not repo.get("archived")
    ][: _MAX_APPELS_LANGUAGES]

    poids: dict[str, int] = {}
    erreur_partielle: str | None = None
    for repo in candidats:
        nom_depot = str(repo.get("name") or "").strip()
        if not nom_depot:
            continue
        langages, erreur = _get_json(_API_LANGS.format(login=login, repo=nom_depot), token)
        if erreur:
            erreur_partielle = erreur
            continue
        if not langages:
            continue
        for langage, octets in langages.items():
            try:
                poids[str(langage)] = poids.get(str(langage), 0) + int(octets)
            except (TypeError, ValueError):
                continue

    classes = sorted(poids.items(), key=lambda item: (-item[1], item[0]))
    return [langage for langage, _ in classes[:_MAX_LANGAGES]], erreur_partielle


def _entier(valeur: Any) -> int:
    """Convertis une valeur API en entier (0 si absente ou invalide)."""
    try:
        return int(valeur)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Detail des statistiques
# ---------------------------------------------------------------------------
def _ajout_detail(
    stats: dict[str, Any],
    *,
    nom: str,
    login: str,
    site_url: str | None,
    langages: list[str],
    motif: str,
) -> None:
    """Ajoute une entree au detail (plafonnee a :data:`_MAX_DETAIL` entrees)."""
    if len(stats["detail"]) >= _MAX_DETAIL:
        return
    stats["detail"].append(
        {
            "nom": nom,
            "login": login,
            "site_url": site_url,
            "langages": list(langages),
            "motif": motif,
        }
    )


# ---------------------------------------------------------------------------
# Traitement d'une organisation
# ---------------------------------------------------------------------------
def _traiter_organisation(
    conn,
    login: str,
    zone: str,
    requete: str,
    token: str,
    stats: dict[str, Any],
    *,
    dry_run: bool,
) -> str:
    """Extrait, filtre et (sauf simulation) insere une organisation GitHub.

    Retourne le motif final : ``insere``, ``insere_sans_url``, ``doublon_*``,
    ``dry_run``, un motif ``filtre_*``, ``erreur`` ou ``rate_limit``.
    """
    login_cle = login.lower()
    source_key = f"{_SOURCE}:{login_cle}"

    # Filtre anti-bruit (0 token, 0 appel detail) : organisations publiques /
    # universitaires repérables dès le login (ex. « iut-lons », « univ-fcomte »).
    if _organisation_a_ignorer(None, login):
        stats["filtres"] += 1
        _ajout_detail(
            stats,
            nom=login,
            login=login,
            site_url=None,
            langages=[],
            motif=_MOTIF_FILTRE_ORG,
        )
        console.print(f"  [dim]-- {login} : ignore (organisation publique/universitaire)[/dim]")
        return _MOTIF_FILTRE_ORG

    detail, erreur = _get_json(_API_ORG.format(login=login), token)
    if erreur or not detail:
        stats["erreurs"] += 1
        motif = _MOTIF_RATE_LIMIT if _est_rate_limit(erreur) else _MOTIF_ERREUR
        logger.warning("Detail organisation « %s » indisponible : %s", login, erreur)
        _ajout_detail(
            stats,
            nom=login,
            login=login,
            site_url=None,
            langages=[],
            motif=motif,
        )
        return motif

    nom = _nom_organisation(detail, login)
    blog = str(detail.get("blog") or "").strip() or None
    site_url = _site_url_from_blog(blog)
    public_repos = _entier(detail.get("public_repos"))
    followers = _entier(detail.get("followers"))
    html_url = str(detail.get("html_url") or "").strip() or None

    # Filtre anti-bruit : organisation publique/universitaire (le nom complet
    # n'est connu qu'ici ; le login a deja ete filtre avant l'appel detail).
    if _organisation_a_ignorer(nom, login):
        stats["filtres"] += 1
        _ajout_detail(
            stats,
            nom=nom,
            login=login,
            site_url=site_url,
            langages=[],
            motif=_MOTIF_FILTRE_ORG,
        )
        console.print(f"  [dim]-- {nom} : ignore (organisation publique/universitaire)[/dim]")
        return _MOTIF_FILTRE_ORG

    # Filtre de pertinence (0 token LLM) : aucune activite visible.
    if public_repos == 0:
        stats["filtres"] += 1
        _ajout_detail(
            stats,
            nom=nom,
            login=login,
            site_url=site_url,
            langages=[],
            motif=_MOTIF_FILTRE_DEPOTS,
        )
        console.print(f"  [dim]-- {nom} : ignore (aucun depot public)[/dim]")
        return _MOTIF_FILTRE_DEPOTS

    langages, erreur_langues = _top_langages(login, token)
    if _est_rate_limit(erreur_langues):
        stats["erreurs"] += 1
        _ajout_detail(
            stats,
            nom=nom,
            login=login,
            site_url=site_url,
            langages=[],
            motif=_MOTIF_RATE_LIMIT,
        )
        return _MOTIF_RATE_LIMIT
    if erreur_langues:
        logger.warning("Langages partiels pour « %s » : %s", login, erreur_langues)

    if not langages:
        stats["filtres"] += 1
        _ajout_detail(
            stats,
            nom=nom,
            login=login,
            site_url=site_url,
            langages=[],
            motif=_MOTIF_FILTRE_LANGAGE,
        )
        console.print(f"  [dim]-- {nom} : ignore (aucun langage de code detecte)[/dim]")
        return _MOTIF_FILTRE_LANGAGE

    if site_url is None:
        stats["sans_url"] += 1

    payload = {
        "source": _SOURCE,
        "login": login,
        "html_url": html_url,
        "nom": nom,
        "blog": blog,
        "site_url": site_url,
        "ville": _VILLES.get(zone),
        "location_requete": requete,
        "public_repos": public_repos,
        "followers": followers,
        "langages": langages,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
    }
    json_raw = json.dumps(payload, ensure_ascii=False)
    note = f"Organisation GitHub ({requete}) — langages : {', '.join(langages[:3])}"

    if dry_run:
        motif = _MOTIF_DRY_RUN
        console.print(
            f"  [cyan]SIM[/cyan] {nom[:35]:<35} {site_url or '(sans site)'} "
            f"— {', '.join(langages[:3])}"
        )
    else:
        _, motif = inserer_prospect_radar(
            conn,
            nom=nom,
            source=_SOURCE,
            source_key=source_key,
            site_url=site_url,
            siret=None,
            ville=_VILLES.get(zone),
            code_postal=_CODES_POSTAUX.get(zone),
            departement=_DEPARTEMENTS.get(zone),
            json_raw=json_raw,
            note=note,
        )
        if motif.startswith("insere"):
            stats["inserees"] += 1
            console.print(
                f"  [green]OK [/green] {nom[:35]:<35} {site_url or '(sans site)'} "
                f"— {', '.join(langages[:3])}"
            )
        elif motif.startswith("doublon"):
            stats["doublons"] += 1
            console.print(f"  [yellow]DBL[/yellow] {nom[:35]:<35} ({motif})")
        else:
            stats["erreurs"] += 1
            console.print(f"  [red]ERR[/red] {nom[:35]:<35} ({motif})")

    stats["traitees"] += 1
    _ajout_detail(
        stats,
        nom=nom,
        login=login,
        site_url=site_url,
        langages=langages,
        motif=motif,
    )
    return motif


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_github_orgs(
    limit: int = 10,
    *,
    dry_run: bool = True,
    locations: tuple[str, ...] = _LOCATIONS,
) -> dict[str, Any]:
    """Decouvre les organisations GitHub tech de la zone et alimente la base.

    Deroule : recherche des organisations par zone, lecture du champ ``blog``
    (site web) et agregation des langages des depot publics, puis insertion via
    :func:`prospection.db.inserer_prospect_radar`.

    * ``limit`` borne le nombre d'organisations **retenues** (apres filtres) ;
      des que ``traitees >= limit`` plus aucune requete n'est emise.
    * Dedoublonnage en memoire sur le ``login`` : une organisation vue via
      « Dijon » n'est pas re-interrogee via « Jura ».
    * ``dry_run=True`` (defaut) : extraction complete mais **aucune ecriture**
      en base (aucun commit).
    * Sur 403/429 : ``rate_limited`` passe a ``True`` et la collecte s'arrete
      proprement.

    Parameters
    ----------
    limit :
        Nombre maximum d'organisations retenues.
    dry_run :
        Simulation par defaut (aucune insertion, aucun commit).
    locations :
        Zones recherchees (par defaut :data:`_LOCATIONS`).

    Returns
    -------
    dict
        Statistiques : ``source``, ``traitees``, ``inserees``, ``doublons``,
        ``sans_url``, ``filtres``, ``erreurs``, ``requetes``, ``rate_limited``,
        ``dry_run``, ``detail`` (20 entrees au plus).
    """
    cfg = get_config()
    init_db(cfg.db_path)  # idempotent : garantit tables + index
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "source": _SOURCE,
        "traitees": 0,
        "inserees": 0,
        "doublons": 0,
        "sans_url": 0,
        "filtres": 0,
        "erreurs": 0,
        "requetes": 0,
        "rate_limited": False,
        "dry_run": dry_run,
        "detail": [],
    }

    try:
        token = _github_token()
        if not token:
            console.print(
                "[yellow]GITHUB_TOKEN absent : quota GitHub non authentifie (60 req/h)[/yellow]"
            )

        console.print(
            f"\n[bold cyan]Radar GitHub[/bold cyan] — organisations tech de la zone\n"
            f"  Zones : {', '.join(_LOCATIONS_REQUETE.get(z, z) for z in locations)}\n"
            f"  Mode : {'simulation (aucune ecriture)' if dry_run else 'insertion'} — "
            f"limite : {limit} organisation(s) retenue(s)\n"
        )

        _reinit_politesse()
        vus: set[str] = set()
        arrete = False

        for zone in locations:
            if stats["traitees"] >= limit:
                break
            requete = _LOCATIONS_REQUETE.get(zone, zone)
            orgs, erreur = _search_orgs(requete, token)
            if erreur:
                stats["erreurs"] += 1
                logger.warning("Recherche « %s » : %s", requete, erreur)
                console.print(f"  [red]ERR[/red] recherche « {requete} » : {erreur}")
                if _est_rate_limit(erreur):
                    stats["rate_limited"] = True
                    arrete = True
                    break
                continue
            if not orgs:
                console.print(f"  [dim]Aucune organisation trouvee pour « {requete} ».[/dim]")
                continue

            console.print(f"  [cyan]{requete}[/cyan] : {len(orgs)} organisation(s) candidate(s)")
            for item in orgs:
                if stats["traitees"] >= limit:
                    break
                login = str(item.get("login") or "").strip()
                if not login:
                    continue
                login_cle = login.lower()
                if login_cle in vus:
                    continue
                vus.add(login_cle)

                motif = _traiter_organisation(
                    conn,
                    login,
                    zone,
                    requete,
                    token,
                    stats,
                    dry_run=dry_run,
                )
                if motif == _MOTIF_RATE_LIMIT:
                    stats["rate_limited"] = True
                    arrete = True
                    break
            if arrete:
                break

        if stats["rate_limited"]:
            console.print(
                "\n[red bold]Rate limit GitHub atteint — arret propre de la collecte.[/red bold] "
                "[dim]Relancez plus tard ou renseignez GITHUB_TOKEN (5 000 req/h).[/dim]"
            )

        stats["requetes"] = _requetes_total()
    except Exception:
        conn.rollback()
        raise
    else:
        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    _afficher_resume(stats)
    return stats


def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche le tableau recapitulatif rich de la collecte GitHub."""
    table = Table(title="Radar GitHub — Resume", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Organisations retenues", str(stats["traitees"]))
    table.add_row("Inserees", str(stats["inserees"]))
    table.add_row("Doublons", str(stats["doublons"]))
    table.add_row("Sans site web", str(stats["sans_url"]))
    table.add_row("Filtrees (sans code)", str(stats["filtres"]))
    table.add_row("Erreurs", str(stats["erreurs"]))
    table.add_row("Requetes API", str(stats["requetes"]))
    table.add_row("Rate limit", "oui" if stats["rate_limited"] else "non")
    table.add_row("Mode", "dry_run" if stats["dry_run"] else "ecriture")

    console.print()
    console.print(table)

    detail = stats.get("detail", [])
    if detail:
        t2 = Table(title="Detail par organisation", show_lines=False)
        t2.add_column("Organisation", style="white")
        t2.add_column("Login", style="dim")
        t2.add_column("Site", style="green")
        t2.add_column("Langages", style="cyan")
        t2.add_column("Motif", style="yellow")
        for entree in detail:
            t2.add_row(
                (entree["nom"] or "")[:30],
                entree["login"][:20],
                entree["site_url"] or "—",
                ", ".join(entree["langages"][:3]) or "—",
                entree["motif"],
            )
        console.print(t2)

    console.print()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Radar GitHub : organisations tech de la zone (site web + langages).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre max d'organisations retenues.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Simulation par defaut : aucune ecriture en base.",
    ),
) -> None:
    """Decouvre les organisations GitHub tech de la zone (site web + top langages).

    Par defaut en simulation : la collecte est extraite et affichee, mais rien
    n'est ecrit dans ``prospection.db``. Utiliser ``--no-dry-run`` pour inserer
    les organisations (prospects ``NOUVEAU`` seulement si un site web est connu).
    """
    stats = run_github_orgs(limit=limit, dry_run=dry_run)

    if stats["traitees"] == 0:
        console.print("[yellow]Aucune organisation retenue (filtres ou erreur API).[/yellow]")
        raise typer.Exit(code=0)

    console.print(
        f"\n[bold green]{stats['traitees']} organisation(s) retenue(s)[/bold green] "
        f"({stats['inserees']} inserees, {stats['doublons']} doublons, "
        f"{stats['sans_url']} sans site, {stats['filtres']} filtrees, "
        f"{stats['erreurs']} erreur(s), {stats['requetes']} requete(s))."
    )
    if stats["dry_run"]:
        console.print("[dim]Mode simulation : aucune ecriture en base (--no-dry-run).[/dim]")
    if stats["rate_limited"]:
        console.print(
            "[yellow]Collecte interrompue : rate limit GitHub. Relancez plus tard "
            "ou renseignez GITHUB_TOKEN.[/yellow]"
        )

    succes = stats["inserees"] if not stats["dry_run"] else stats["traitees"]
    if stats["erreurs"] > 0 and succes == 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entrée pour ``python -m prospection.sourcing.github_orgs``."""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    app()


if __name__ == "__main__":
    main()