"""Crawling ciblé des sites d'entreprises (Module 2).

Pour chaque prospect en statut ``NOUVEAU`` (ou ``A_CRAWLER`` en reprise) :

  1. Transition ``NOUVEAU -> A_CRAWLER`` (marquage "pris en charge"). Le
     statut faisant foi est RE-LU en base sous le verrou ``_VERROU_DB`` : si
     le prospect a déjà quitté ``NOUVEAU``/``A_CRAWLER`` (crawl concurrent
     pipeline/UI), il est ignoré (``IGNORE_DEJA_PRIS_EN_MAIN``, aucune
     écriture) — jamais de transition inventée hors machine à états.
  2. Si ``site_url`` est vide -> **le prospect est ignoré** (aucune transition,
     aucun crawl) : il reste en attente d'enrichissement d'URL (``find_urls``).
     Les prospects ``NOUVEAU`` dont ``site_url`` est vide sont filtrés en amont
     par ``_prospects_a_crawler`` et ne sont jamais sélectionnés.
  3. Sinon :
       a. Vérifie ``robots.txt`` (``urllib.robotparser``) pour le domaine.
       b. Pré-fetch de la page d'accueil ``/`` pour découvrir les liens internes
          de recrutement (``recrutement``, ``carriere``, ``career``, ``jobs``,
          ``stage``, ``nous-rejoindre``) via ``_prioriser_pages_cibles``.
       c. Visite **au maximum 4 pages** prioritaires : liens de recrutement
          découverts d'abord, puis pages cibles de ``config.toml``
          (``/``, ``/contact``, ``/mentions-legales``, ``/recrutement``).
       d. Fetch primaire : Scrapling (``curl_cffi``). Si indisponible ou
          échec -> fetch statique ``requests``. Si statique retourne un code
          non-200 ou un contenu vide -> fallback Playwright headless.
       e. Sauvegarde le Markdown léger (< 3500 tokens) dans ``data/crawls/``.
       f. Remplit la table ``crawls`` (une ligne par page).
       g. Extrait les emails (``extractors.extraire_emails``) de toutes les
          pages OK et les agrège ; l'URL de la page d'origine de chaque adresse est
          mémorisée pour le score du candidat (``extractors.score_email``).
  4. Décision finale (machine à états) :
       * Au moins un email -> ``A_CRAWLER -> CRAWLE`` (``prospects.email_contact`` mis à jour ; candidat choisi au meilleur
          ``extractors.score_email``).
       * Aucun email + au moins une page OK -> dernier recours : recherche
          Tavily ``"@" site:<domaine>`` (voir ``_chercher_email_secours``) si une
          clé API est configurée. Un e-mail découvert -> ``CRAWLE``, sinon la branche
          suivante s'applique. Cet appel ne charge AUCUNE page du site cible :
          robots.txt, plafond des 4 pages cibles et quota ne sont pas impactés.
          Au plus un appel Tavily par prospect, et aucune panne (clé absente,
          réseau, HTTP, JSON, extraction) ne remonte : un secours en échec ne
          fait jamais basculer un prospect de REFUSE vers ERREUR_CRAWL. La recherche
          de secours est tentée AVANT de conclure à l'absence d'e-mail, y
          compris pour un prospect radar dès qu'au moins une page est OK.
       * Aucun email + au moins une page OK, secours non concluant -> ``A_CRAWLER -> REFUSE`` (note "aucun email trouvé").
       * Aucune page OK (erreur technique) -> ``A_CRAWLER -> ERREUR_CRAWL``.
       * Toutes pages bloquées par ``robots.txt`` -> ``A_CRAWLER -> ERREUR_CRAWL``.
        * **Exception radar** : un prospect ``github_orgs``/``dork_radar`` dont
          ``entreprises.json_raw`` est non vide passe en ``CRAWLE`` au lieu de
          ``REFUSE``/``ERREUR_CRAWL`` (la qualification s'appuiera sur la fiche
          radar). Ce repli n'est tenté qu'après le secours Tavily dès qu'une page
          est OK ; si le secours ne donne rien, la note reste « fallback radar
          json_raw » sans e-mail. Erreurs SSL (hostname mismatch, certificat auto-signé)
          sont tolérées par le fetch ``requests`` (retry ``verify=False``) et
          Playwright (``ignore_https_errors``).

Contraintes respectées (AGENTS.md) :
  * ``CREATE INDEX`` séparé des ``CREATE TABLE`` (déjà en place dans db.py).
  * ``PRAGMA journal_mode=WAL`` + ``foreign_keys=ON`` (géré par db.connect).
  * Aucune transaction d'écriture SQLite ouverte pendant une attente HTTP :
    le crawl écrit en deux courtes phases critiques verrouillées
    (``_VERROU_DB``) commitées immédiatement — marquage ``A_CRAWLER`` avant
    le réseau, lignes ``crawls`` + transition finale après le réseau
    (correctif « database is locked » de ``run_crawl`` ; db.connect ajoute
    ``timeout=30 s`` + ``PRAGMA busy_timeout=30000`` en repli inter-processus).
  * Marquage ``A_CRAWLER`` **idempotent** (Hotfix 3 bis) : le statut courant
    est relu en base avant le pre-marquage ; déjà ``A_CRAWLER`` -> crawl sans
    transition, statut non crawlable -> prospect ignoré sans finalisation
    (plus de « Transition interdite : A_CRAWLER -> A_CRAWLER » ni, en
    cascade, « ERREUR_CRAWL -> CRAWLE »).
  * Plafond ``quota_journalier`` non concerné ici (crawl, pas envoi).
  * ``robots.txt`` respecté (``config.crawl.respect_robots``).
  * Crawl limité aux 4 pages cibles de ``config.toml`` (recrutement priorisé).

CLI Typer :
    python -m prospection.crawl.fetcher --limit 10
"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from prospection.config import get_config
from prospection.crawl.extractors import (
    classer_emails,
    empreinte_contenu,
    extraire_emails,
    html_vers_markdown,
    score_email,
)
from prospection.db import (
    STATUT_A_CRAWLER,
    STATUT_CRAWLE,
    STATUT_ERREUR_CRAWL,
    STATUT_NOUVEAU,
    STATUT_REFUSE,
    STATUT_URL_NON_TROUVEE,
    connect,
    statut_actuel,
    transition,
    transition_autorisee,
)

logger = logging.getLogger("prospection.crawl.fetcher")
console = Console()

# ---------------------------------------------------------------------------
# Verrou d'écriture SQLite (Hotfix 3 — « database is locked ») : si plusieurs
# threads appellent le crawl (ex. déclenchement depuis l'interface web FastAPI,
# qui exécute les endpoints sync dans un threadpool), toutes les phases
# d'écriture SQLite sont sérialisées dans le processus. Les transactions
# restent courtes et sont toujours commitées AVANT tout appel réseau : aucune
# attente HTTP (robots.txt, pages, secours Tavily) ne se déroule un verrou
# d'écrivain SQLite en main. En complément, db.connect applique
# timeout=30 s + PRAGMA busy_timeout=30000 pour les concurrents inter-processus.
# ---------------------------------------------------------------------------
_VERROU_DB = threading.Lock()

# ---------------------------------------------------------------------------
# Pre-marquage idempotent (Hotfix 3 bis) : seuls ces statuts déclenchent la
# transition vers A_CRAWLER. Un prospect DEJA en A_CRAWLER (reprise d'un run
# interrompu, double sélection, relance REFUSE -> A_CRAWLER survenue après la
# sélection) est crawlé sans transition : c'est la machine à états de db.py qui
# refuse A_CRAWLER -> A_CRAWLER et, en cascade, ERREUR_CRAWL -> CRAWLE.
# La transition n'est tentée que si ``db.transition_autorisee`` la permet
# (URL_NON_TROUVEE -> A_CRAWLER n'est pas autorisée par db.py : le prospect est
# alors ignoré, jamais forcé hors machine à états).
# ---------------------------------------------------------------------------
_STATUTS_PRE_MARQUAGE: frozenset[str] = frozenset({STATUT_NOUVEAU, STATUT_URL_NON_TROUVEE})

# Résultat de la phase d'écriture n°1 : ``ok=False`` signifie « prospect à
# skipper » (statut inattendu en base, prospect disparu ou transition refusée)
# — dans ce cas AUCUNE finalisation (CRAWLE / REFUSE / ERREUR_CRAWL) n'est
# tentée, pour ne pas provoquer de transition interdite.
_PRE_MARQUAGE_ECHEC = "IGNORE_DEJA_PRIS_EN_MAIN"


def _pre_marquer_a_crawler(conn, prospect_id: int) -> dict[str, Any]:
    """Phase d'écriture SQLite n°1, idempotente (avant tout appel réseau).

    Relit le statut **courant** en base (jamais le statut porté par le dictionnaire
    du prospect, qui peut être périmé depuis la sélection), puis :

      * statut déjà ``A_CRAWLER`` -> aucune transition (reprise normale du crawl) ;
      * statut ``NOUVEAU`` (ou ``URL_NON_TROUVEE`` si la machine à états de db.py
        autorise ``-> A_CRAWLER``) -> transition de marquage ;
      * tout autre statut, transition refusée par ``transition_autorisee`` ou
        prospect absent -> échec : le prospect doit être skippé sans tentative
        de finalisation.

    La purge des anciennes lignes ``crawls`` (re-crawl propre) accompagne la
    phase. Section critique COURTE sous :data:`_VERROU_DB`, commitée
    immédiatement : aucune transaction d'écriture ne reste ouverte pendant une
    attente HTTP (correctif « database is locked » de ``run_crawl``).

    Returns
    -------
    dict
        ``{"ok": bool, "statut": str | None, "motif": str}`` — ``ok=False``
        lorsque le pre-marquage est impossible (statut inattendu, prospect
        disparu, transition refusée).
    """
    with _VERROU_DB:
        # Relecture du statut courant (SELECT statut FROM prospects WHERE id = ?)
        # sous le verrou : `statut_actuel` lève si le prospect a été supprimé
        # entre la sélection et cette phase.
        try:
            statut_db = statut_actuel(conn, prospect_id)
        except ValueError:
            conn.rollback()
            return {
                "ok": False,
                "statut": None,
                "motif": f"prospect {prospect_id} absent de la base",
            }
        if statut_db == STATUT_A_CRAWLER:
            # Reprise : le marquage a déjà été fait (par ce run ou un précédent).
            # Aucune transition — c'est précisément ce qui évitait le traceback
            # « Transition interdite : A_CRAWLER -> A_CRAWLER ».
            pass
        elif statut_db in _STATUTS_PRE_MARQUAGE and transition_autorisee(
            statut_db, STATUT_A_CRAWLER
        ):
            transition(conn, prospect_id, STATUT_A_CRAWLER, commit=False)
        else:
            # Statut inattendu (déjà CRAWLE / REFUSE / ERREUR_CRAWL / QUALIFIE…)
            # ou transition refusée par la machine à états : on ne crawl PAS et on
            # ne finalise PAS (sinon « Transition interdite : ERREUR_CRAWL ->
            # CRAWLE » à la fin du crawl).
            conn.rollback()
            return {
                "ok": False,
                "statut": statut_db,
                "motif": f"statut {statut_db} non crawlable",
            }
        conn.execute("DELETE FROM crawls WHERE prospect_id = ?", (prospect_id,))
        conn.commit()
        return {"ok": True, "statut": statut_db, "motif": ""}


# ---------------------------------------------------------------------------
# Scrapling (curl_cffi) — optionnel. Si curl_cffi est absent (cas ici), on
# retombe sur requests + Playwright. L'import est volontairement protégé.
# ---------------------------------------------------------------------------
try:  # pragma: no cover - dépend de l'environnement
    from scrapling.fetchers import Fetcher as _ScraplingFetcher  # type: ignore

    _SCRAPLING_AVAILABLE = True
except Exception:  # ImportError / ModuleNotFoundError / toute autre erreur
    _ScraplingFetcher = None  # type: ignore
    _SCRAPLING_AVAILABLE = False


# ---------------------------------------------------------------------------
# Helpers URL
# ---------------------------------------------------------------------------
def _normaliser_site_url(site_url: str | None) -> str | None:
    """Normalise un ``site_url`` : ajoute ``https://`` si manquant, ne garde
    que scheme + host (+ port). Retourne ``None`` si l'URL est vide/invalide.
    """
    if not site_url:
        return None
    s = site_url.strip()
    if not s:
        return None
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    parts = urlsplit(s)
    if not parts.netloc:
        return None
    # On ne garde QUE scheme + host (+ port) : les pages cibles sont crawlées
    # séparément (/, /contact, /mentions-legales, /recrutement).
    return f"{parts.scheme}://{parts.netloc}"


def _construire_url(base_url: str, page_path: str) -> str:
    """Construit l'URL complète d'une page cible.

    ``page_path`` doit commencer par ``/`` (ex. ``/contact``). ``urljoin``
    gère correctement la jointure (base sans slash final + chemin absolu).
    """
    if not page_path.startswith("/"):
        page_path = "/" + page_path
    return urljoin(base_url, page_path)


def _slug_page(page_path: str) -> str:
    """Convertit un chemin de page en slug pour le nom de fichier Markdown.

    Ex. ``/`` -> ``home``, ``/contact`` -> ``contact``,
    ``/mentions-legales`` -> ``mentions-legales``.
    """
    p = page_path.strip("/")
    if not p:
        return "home"
    slug = re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-")
    return slug or "page"


# ---------------------------------------------------------------------------
# Priorisation des liens internes de recrutement
# ---------------------------------------------------------------------------
# Mots-clés indiquant une page de recrutement / carrière / stage.
_MOTS_CLES_RECRUTEMENT: tuple[str, ...] = (
    "recrutement", "carriere", "career", "jobs", "stage", "nous-rejoindre",
)


def _normaliser_chemin_interne(href: str, base_url: str) -> str | None:
    """Normalise un ``href`` en chemin absolu interne (``/path``) ou ``None``.

    Retourne ``None`` si le lien est externe (domaine différent), vide, ou
    pointe vers une ressource non-HTML (mailto:, tel:, javascript:, #...).

    Le chemin retourné est toujours absolu (commence par ``/``), sans query
    ni fragment, et sans slash final (sauf ``/`` racine).
    """
    if not href:
        return None
    href = href.strip()
    if not href:
        return None
    # Ignorer les liens non-HTTP (mailto:, tel:, javascript:, data:, #...)
    low = href.lower()
    if low.startswith(("mailto:", "tel:", "javascript:", "data:", "#")):
        return None
    # Construire l'URL absolue par rapport à base_url
    try:
        absolute = urljoin(base_url, href)
    except Exception:
        return None
    parts = urlsplit(absolute)
    # Vérifier que le domaine correspond à base_url (lien interne)
    base_parts = urlsplit(base_url)
    if parts.netloc and base_parts.netloc and parts.netloc.lower() != base_parts.netloc.lower():
        return None  # lien externe
    path = parts.path or "/"
    # Normaliser : pas de slash final (sauf racine), pas de query/fragment
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return path


def _extraire_liens_internes(html: str, base_url: str) -> list[str]:
    """Extrait les chemins internes uniques d'un HTML (même domaine que base_url).

    Utilise BeautifulSoup (``lxml``) si disponible, avec un fallback regex.
    Retourne une liste de chemins absolus (``/path``) dans l'ordre de découverte,
    dédupliqués.
    """
    if not html:
        return []
    base_url_norm = _normaliser_site_url(base_url) or base_url
    chemins: list[str] = []
    seen: set[str] = set()

    def _ajouter(href: str) -> None:
        chemin = _normaliser_chemin_interne(href, base_url_norm)
        if chemin and chemin not in seen and chemin != "/":
            seen.add(chemin)
            chemins.append(chemin)

    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            _ajouter(a["href"])
    except Exception:
        # Fallback regex : href="..." et href='...'
        for m in re.finditer(r'href=["\']([^"\']+)["\']', html, re.IGNORECASE):
            _ajouter(m.group(1))

    return chemins


def _est_lien_recrutement(path: str) -> bool:
    """Indique si un chemin contient un mot-clé de recrutement.

    Vérifie si l'un des mots-clés (:data:`_MOTS_CLES_RECRUTEMENT`) apparaît
    dans le chemin (insensible à la casse).

    Examples
    --------
    >>> _est_lien_recrutement("/recrutement")
    True
    >>> _est_lien_recrutement("/nous-rejoindre")
    True
    >>> _est_lien_recrutement("/contact")
    False
    >>> _est_lien_recrutement("/jobs/software-engineer")
    True
    """
    if not path:
        return False
    low = path.lower()
    return any(kw in low for kw in _MOTS_CLES_RECRUTEMENT)


def _prioriser_pages_cibles(
    html: str | None,
    base_url: str,
    pages_cibles: list[str],
    max_pages: int = 4,
) -> list[str]:
    """Retourne la liste ordonnée des pages à crawler (max ``max_pages``).

    Priorise les liens internes contenant un mot-clé de recrutement
    (``recrutement``, ``carriere``, ``career``, ``jobs``, ``stage``,
    ``nous-rejoindre``) découverts dans le HTML de la page d'accueil, puis
    complète avec les pages cibles configurées.

    Ordre de priorité :
      1. ``/`` (page d'accueil) si elle est dans ``pages_cibles``.
      2. Liens internes de recrutement découverts dans le HTML (non déjà
         présents dans ``pages_cibles``), dans l'ordre de découverte.
      3. Pages cibles configurées contenant un mot-clé recrutement
         (ex. ``/recrutement``).
      4. Autres pages cibles configurées (ex. ``/contact``,
         ``/mentions-legales``).

    La liste est dédupliquée par chemin et plafonnée à ``max_pages`` (défaut 4).

    Parameters
    ----------
    html : str | None
        HTML de la page d'accueil (pour découvrir les liens). Si ``None`` ou
        vide, seules les pages cibles configurées sont retournées (recrutement
        d'abord).
    base_url : str
        URL racine du site (ex. ``https://exemple.fr``) pour filtrer les liens
        internes.
    pages_cibles : list[str]
        Liste des pages cibles configurées (ex. ``["/", "/contact",
        "/mentions-legales", "/recrutement"]``).
    max_pages : int
        Nombre maximum de pages à retourner (défaut 4).

    Returns
    -------
    list[str]
        Liste ordonnée et dédupliquée des chemins à crawler.
    """
    result: list[str] = []
    seen: set[str] = set()

    def _add(path: str) -> None:
        p = path.strip()
        if not p:
            return
        if not p.startswith("/"):
            p = "/" + p
        if len(p) > 1:
            p = p.rstrip("/") or "/"
        if p in seen:
            return
        if len(result) >= max_pages:
            return
        seen.add(p)
        result.append(p)

    # 1. Homepage '/' toujours en premier si présente dans les configurées.
    if "/" in pages_cibles:
        _add("/")

    # 2. Liens internes de recrutement découverts dans le HTML.
    decouverts = _extraire_liens_internes(html or "", base_url)
    config_set = {p.strip() for p in pages_cibles}
    for lien in decouverts:
        if _est_lien_recrutement(lien) and lien not in config_set:
            _add(lien)

    # 3. Pages cibles configurées contenant un mot-clé recrutement.
    for p in pages_cibles:
        if p == "/":
            continue
        if _est_lien_recrutement(p):
            _add(p)

    # 4. Autres pages cibles configurées.
    for p in pages_cibles:
        if p == "/":
            continue
        if not _est_lien_recrutement(p):
            _add(p)

    return result


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------
def _charger_robots(base_url: str, user_agent: str, timeout: int) -> RobotFileParser:
    """Récupère et parse ``robots.txt`` pour ``base_url``.

    Retourne un ``RobotFileParser``. Si ``robots.txt`` est injoignable ou
    renvoie une erreur 4xx/5xx, on autorise tout (``allow_all = True``).
    En cas d'exception réseau, on autorise aussi tout (pragmatique).
    """
    robots_url = urljoin(base_url, "/robots.txt")
    rp = RobotFileParser()
    try:
        resp = requests.get(
            robots_url,
            timeout=timeout,
            headers={"User-Agent": user_agent},
            allow_redirects=True,
        )
        if resp.status_code >= 400 or not resp.text:
            # robots.txt absent -> convention : tout est autorisé.
            rp.allow_all = True
            return rp
        rp.parse(resp.text.splitlines())
        return rp
    except Exception:
        # Erreur réseau : on autorise tout (ne pas bloquer le crawl).
        rp2 = RobotFileParser()
        rp2.allow_all = True
        return rp2


def _peut_crawler(rp: RobotFileParser | None, url: str, user_agent: str) -> bool:
    """Indique si ``user_agent`` peut crawler ``url`` selon ``robots.txt``."""
    if rp is None:
        return True
    try:
        return rp.can_fetch(user_agent, url)
    except Exception:
        return True


# ---------------------------------------------------------------------------
# Fetchers : Scrapling (primaire) -> requests (statique) -> Playwright (JS)
# ---------------------------------------------------------------------------
def _fetch_scrapling(url: str, timeout: int, user_agent: str) -> tuple[str, int, str]:
    """Tente Scrapling (curl_cffi). Retourne (html, status_code, final_url).

    Lève une exception si Scrapling est indisponible ou si la requête échoue.
    """
    if not _SCRAPLING_AVAILABLE:
        raise RuntimeError("Scrapling (curl_cffi) indisponible")
    resp = _ScraplingFetcher.get(  # type: ignore[union-attr]
        url,
        timeout=timeout,
        stealthy_headers=True,
    )
    if resp is None:
        raise RuntimeError("Scrapling: réponse None")
    html = getattr(resp, "html_content", "")
    if isinstance(html, bytes):
        html = html.decode("utf-8", "ignore")
    status = int(getattr(resp, "status", 0) or 0)
    final_url = getattr(resp, "url", url) or url
    return html or "", status, final_url


def _fetch_requests(url: str, timeout: int, user_agent: str) -> tuple[str, int, str]:
    """Fetch statique via ``requests`` (fallback Scrapling).

    Retourne (html, status_code, final_url). Lève ``requests.RequestException``
    en cas d'erreur réseau / HTTP.

    Tolérance SSL : si la vérification du certificat échoue (certificat
    auto-signé, ``Hostname mismatch`` — ex. certificat valable pour
    ``www.exemple.fr`` mais pas ``exemple.fr``), la requête est retentée une
    fois avec ``verify=False``. Seules les erreurs SSL sont tolérées ; les
    erreurs de connexion (refusées/DNS) restent des échecs.
    """
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5",
    }
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers=headers,
            allow_redirects=True,
        )
    except requests.exceptions.SSLError:
        # Erreur SSL courante (hostname mismatch, certificat auto-signé) :
        # on retente sans vérification du certificat (contenu public, lecture
        # seule — aucun secret transite).
        _desactiver_warnings_ssl()
        resp = requests.get(
            url,
            timeout=timeout,
            headers=headers,
            allow_redirects=True,
            verify=False,
        )
    resp.raise_for_status()
    return resp.text, resp.status_code, resp.url


def _desactiver_warnings_ssl() -> None:
    """Silence les warnings urllib3 ``InsecureRequestWarning`` (retry verify=False)."""
    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:  # pragma: no cover - urllib3 toujours présent via requests
        pass


def _fetch_playwright(url: str, timeout: int, user_agent: str) -> tuple[str, int, str]:
    """Fetch via Playwright headless (fallback pour pages JS).

    Retourne (html, status_code, final_url). Lève une exception si Playwright
    ou Chromium est indisponible.
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=user_agent,
                locale="fr-FR",
                viewport={"width": 1280, "height": 800},
                # Tolère les certificats invalides (hostname mismatch,
                # auto-signés) : le contenu visité est public.
                ignore_https_errors=True,
            )
            page = context.new_page()
            resp = page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            status = int(resp.status) if resp else 0
            # Petite attente pour le rendu JS courant (contact/mentions).
            try:
                page.wait_for_load_state("networkidle", timeout=timeout * 500)
            except Exception:
                pass
            html = page.content()
            final_url = page.url
            context.close()
            return html or "", status, final_url
        finally:
            browser.close()


def _crawler_page(
    url: str,
    rp: RobotFileParser | None,
    user_agent: str,
    timeout: int,
) -> dict[str, Any]:
    """Crawle une URL via Scrapling -> requests -> Playwright.

    Retourne un dict :
      ``{"statut", "http_code", "html", "final_url", "erreur", "methode"}``

    ``statut`` ∈ {"OK", "ROBOTS_BLOQUE", "HTTP_<code>", "ERREUR", "VIDE"}.
    """
    # 1. robots.txt
    if not _peut_crawler(rp, url, user_agent):
        return {
            "statut": "ROBOTS_BLOQUE",
            "http_code": None,
            "html": "",
            "final_url": url,
            "erreur": "robots.txt disallow",
            "methode": "robots",
        }

    # 2. Scrapling (primaire) -> requests (statique)
    last_err: str | None = None
    try:
        html, status, final_url = _fetch_scrapling(url, timeout, user_agent)
        if status == 200 and html and html.strip():
            return {
                "statut": "OK",
                "http_code": status,
                "html": html,
                "final_url": final_url,
                "erreur": None,
                "methode": "scrapling",
            }
        # Statique retourne un code non-200 ou contenu vide -> on tente Playwright
        if status and status != 200:
            last_err = f"statique HTTP {status}"
    except Exception as e:
        last_err = f"statique: {type(e).__name__}: {e}"

    # 3. Fallback requests (si Scrapling a échoué mais requests peut réussir)
    try:
        html, status, final_url = _fetch_requests(url, timeout, user_agent)
        if status == 200 and html and html.strip():
            return {
                "statut": "OK",
                "http_code": status,
                "html": html,
                "final_url": final_url,
                "erreur": None,
                "methode": "requests",
            }
        if status:
            last_err = f"requests HTTP {status}"
    except Exception as e:
        last_err = f"requests: {type(e).__name__}: {e}"

    # 4. Fallback Playwright headless (pages JS ou statique échoué)
    try:
        html, status, final_url = _fetch_playwright(url, timeout, user_agent)
        if html and html.strip():
            return {
                "statut": "OK" if 200 <= status < 400 else f"HTTP_{status}",
                "http_code": status,
                "html": html,
                "final_url": final_url,
                "erreur": None,
                "methode": "playwright",
            }
        return {
            "statut": "VIDE",
            "http_code": status,
            "html": "",
            "final_url": final_url,
            "erreur": "contenu vide",
            "methode": "playwright",
        }
    except Exception as e:
        return {
            "statut": "ERREUR",
            "http_code": None,
            "html": "",
            "final_url": url,
            "erreur": f"playwright: {type(e).__name__}: {e}" if not last_err else f"{last_err} | playwright: {e}",
            "methode": "playwright",
        }


# ---------------------------------------------------------------------------
# Accès base de données : prospects à crawler
# ---------------------------------------------------------------------------
def _prospects_a_crawler(conn, limit: int) -> list[dict[str, Any]]:
    """Récupère les prospects ``NOUVEAU`` ou ``A_CRAWLER`` avec leur entreprise.

    Ordonne par ``priorite DESC, id ASC`` puis applique ``LIMIT``.

    Les prospects ``NOUVEAU`` dont ``site_url`` est vide ou nul sont **ignorés** :
    ils restent en attente d'enrichissement d'URL (``find_urls``) plutôt que de
    passer en ``REFUSE`` lors du crawl. Les prospects ``A_CRAWLER`` (reprise)
    sont toujours sélectionnés, même avec un ``site_url`` vide (cas marginal).

    La source de l'entreprise et la présence d'un ``json_raw`` (contenu radar
    déjà collecté : fiche GitHub ou résultat dork) sont exposées via
    ``source`` / ``a_json_raw`` pour la tolérance du crawl (voir
    :func:`crawler_prospect`).
    """
    rows = conn.execute(
        """
        SELECT p.id           AS prospect_id,
               p.statut       AS statut,
               p.email_contact AS email_contact,
               e.id           AS entreprise_id,
               e.nom          AS nom,
               e.site_url     AS site_url,
               e.ville        AS ville,
               e.code_postal  AS code_postal,
               e.source       AS source,
               (e.json_raw IS NOT NULL AND TRIM(e.json_raw) != '') AS a_json_raw
        FROM prospects p
        JOIN entreprises e ON e.id = p.entreprise_id
        WHERE p.statut IN (?, ?)
          AND NOT (p.statut = ? AND (e.site_url IS NULL OR TRIM(e.site_url) = ''))
        ORDER BY p.priorite DESC, p.id ASC
        LIMIT ?
        """,
        (STATUT_NOUVEAU, STATUT_A_CRAWLER, STATUT_NOUVEAU, limit),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Tolérance radar : contenu json_raw déjà collecté par le sourcing web
# ---------------------------------------------------------------------------
# Sources web dont le payload ``entreprises.json_raw`` contient déjà une fiche
# exploitable (organisation GitHub : nom, langages, blog ; dork_radar : ATS,
# requête, extrait ; ddg_dijon : fiche meetup Dijon Developers Group, rôle +
# mention « Piste chaude »). Un prospect issu de ces sources n'est jamais
# bloqué en
# ERREUR_CRAWL / REFUSE « aucun email » quand cette fiche existe : il passe à
# l'étape suivante (CRAWLE) et la qualification s'appuie sur ce contenu.
_SOURCES_RADAR: frozenset[str] = frozenset({"github_orgs", "dork_radar", "ddg_dijon"})


def _radar_avec_contenu(entreprise: dict[str, Any]) -> bool:
    """Vrai si l'entreprise vient d'un radar web avec un ``json_raw`` non vide."""
    source = (entreprise.get("source") or "").strip().lower()
    if source not in _SOURCES_RADAR:
        return False
    return bool(entreprise.get("a_json_raw"))


# ---------------------------------------------------------------------------
# Crawl d'un prospect (4 pages cibles)
# ---------------------------------------------------------------------------
def _inserer_crawl(
    conn,
    prospect_id: int,
    page_path: str,
    url: str,
    statut: str,
    http_code: int | None,
    contenu_hash: str | None,
    markdown_path: str | None,
    erreur: str | None,
) -> None:
    """Insère une ligne dans la table ``crawls``."""
    conn.execute(
        """
        INSERT INTO crawls
            (prospect_id, page_path, url, statut, http_code, contenu_hash, markdown_path, erreur)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (prospect_id, page_path, url, statut, http_code, contenu_hash, markdown_path, erreur),
    )


def _sauver_markdown(
    crawls_dir: Path,
    prospect_id: int,
    page_path: str,
    markdown: str,
    root: Path,
) -> str | None:
    """Sauvegarde le Markdown dans ``data/crawls/`` et retourne le chemin relatif.

    Retourne ``None`` si le Markdown est vide.
    """
    if not markdown:
        return None
    crawls_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug_page(page_path)
    fname = f"prospect_{prospect_id}_{slug}.md"
    fpath = crawls_dir / fname
    fpath.write_text(markdown, encoding="utf-8")
    try:
        return str(fpath.relative_to(root))
    except ValueError:
        return str(fpath)


def _domaine_from_url(site_url: str) -> str:
    """Extrait le nom de domaine d'une URL (retire scheme, port et ``www.``).

    Ex. ``https://www.exemple.fr/contact`` -> ``exemple.fr``.
    Retourne une chaîne vide si l'URL est vide ou sans domaine.
    """
    if not site_url:
        return ""
    s = site_url.strip()
    if not s:
        return ""
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    parts = urlsplit(s)
    host = (parts.netloc or "").lower().strip()
    if not host:
        return ""
    # Retirer un éventuel port (ex. exemple.fr:8443 -> exemple.fr).
    if ":" in host:
        host = host.split(":", 1)[0]
    # Retirer le préfixe www.
    if host.startswith("www."):
        host = host[4:]
    return host


# Plafond de texte agrégé depuis Tavily (caractères). Le texte ne sert qu'à
# l'extraction d'e-mails par regex : on évite ici un payload pathologique.
_MAX_CARACTERES_SECOURS = 20000


def _chercher_email_secours(domaine: str, api_key: str) -> str:
    """Recherche d'e-mail de secours via l'API Tavily (dernier recours).

    Interroge ``https://api.tavily.com/search`` en POST avec une requête de la
    forme ``"@" site:<domaine>`` pour trouver des pages du domaine contenant
    potentiellement une adresse e-mail. Retourne le texte agrégé des résultats
    (à passer à :func:`extraire_emails`), ou une chaîne vide en cas d'échec.

    Toute panne (réseau, HTTP, JSON invalide, clé absente) renvoie ``""`` sans
    lever d'exception. La clé API n'est **jamais** journalisée. Un seul appel
    par prospect, uniquement en l'absence d'e-mail trouvé par le crawl. Cet
    appel ne charge aucune page du site cible (``robots.txt`` et plafond des 4
    pages cibles inchangés) et le texte agrégé est plafonné à
    ``_MAX_CARACTERES_SECOURS`` caractères.

    Parameters
    ----------
    domaine : str
        Nom de domaine (ex. ``exemple.fr``), sans scheme ni ``www.``.
    api_key : str
        Clé API Tavily.

    Returns
    -------
    str
        Texte agrégé des résultats Tavily, ou ``""`` si échec / aucun résultat.
    """
    if not domaine or not api_key:
        return ""
    try:
        query = f'"@" site:{domaine}'
        resp = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": 5,
            },
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results") or []
        # Agréger le contenu de chaque résultat pour extraction d'e-mails.
        # Le total est plafonné : ce texte ne sert qu'à la regex d'extraction,
        # jamais au contexte transmis au LLM.
        morceaux: list[str] = []
        total = 0
        for r in results:
            if not isinstance(r, dict):
                continue
            contenu = r.get("content") or r.get("raw_content") or ""
            if not isinstance(contenu, str) or not contenu:
                continue
            morceaux.append(contenu[: _MAX_CARACTERES_SECOURS - total])
            total += len(contenu)
            if total >= _MAX_CARACTERES_SECOURS:
                break
        return "\n".join(morceaux)
    except Exception:
        logger.debug(
            "Échec recherche secours Tavily pour %s (panne réseau/HTTP/JSON)",
            domaine,
        )
        return ""


def _emails_via_secours(site_url: str, tavily_api_key: str | None) -> list[str]:
    """E-mails de secours obtenus via la recherche Tavily du domaine du site.

    Enveloppe :func:`_chercher_email_secours` : clé API absente, domaine vide,
    panne réseau/HTTP/JSON **et** panne d'extraction du texte renvoient ``[]``.
    Cette fonction ne lève donc jamais d'exception : un secours en échec ne peut
    pas faire basculer un prospect de ``REFUSE`` vers ``ERREUR_CRAWL``.

    Coûts maîtrisés : un seul appel API par prospect, déclenché uniquement quand
    aucune page crawlée n'a donné d'e-mail (fiche radar présente ou non, jamais
    quand aucune page n'est OK) ; aucun fetch du site cible (le quota de pages
    crawlées et ``robots.txt`` ne sont pas impactés).

    Returns
    -------
    list[str]
        E-mails classés (priorité ``classer_emails``), ou ``[]`` si aucun.
    """
    if not tavily_api_key:
        return []
    try:
        domaine = _domaine_from_url(site_url)
        if not domaine:
            return []
        texte = _chercher_email_secours(domaine, tavily_api_key)
        if not texte:
            return []
        return classer_emails(list(dict.fromkeys(extraire_emails(texte)))) or []
    except Exception:
        logger.debug(
            "Recherche secours Tavily ignorée pour %s (extraction du texte en échec)",
            site_url,
        )
        return []


def _meilleur_email(emails: list[str], url_source: dict[str, str]) -> str:
    """Retourne l'email candidat au meilleur score (:func:`score_email`).

    L'URL de la page ou chaque email a ete trouve est transmise au score (bonus
    des pages ``/recrutement``, ``/stage``, ``/carriere``). A score egal, le
    premier email de la liste est conserve (ordre de decouverte deja preserve
    par :func:`classer_emails`).

    Le choix du candidat ne doit jamais faire echouer un crawl : si le score
    leve une exception, le premier email de la liste est retourne.

    Parameters
    ----------
    emails : list[str]
        Emails candidats, deja classes par :func:`classer_emails`.
    url_source : dict[str, str]
        Pour chaque email, l'URL de la page ou il a ete trouve (dictionnaire
        vide pour les emails de secours, qui n'ont pas de page d'origine).

    Returns
    -------
    str
        Adresse retenue, ou ``""`` si la liste est vide.
    """
    if not emails:
        return ""
    try:
        return max(
            enumerate(emails),
            key=lambda item: (score_email(item[1], url_source.get(item[1])), -item[0]),
        )[1]
    except Exception:
        logger.debug("Score d'email en echec — premier email conserve")
        return emails[0]


def _finaliser_crawl(
    conn,
    prospect_id: int,
    lignes_crawl: list[tuple],
    statut_final: str,
    note_db: str,
    email_contact: str | None,
) -> None:
    """Écrit la phase finale d'un crawl dans SQLite en une transaction courte.

    Insère les lignes ``crawls`` collectées pendant le crawl réseau, met
    ``prospects.email_contact`` (si un e-mail a été trouvé, par un UPDATE
    direct autorisé car le statut n'y participe pas), applique la transition
    de statut via :func:`prospection.db.transition` (jamais d'UPDATE direct du
    statut) puis **COMMIT immédiatement** — le tout sous :data:`_VERROU_DB` et
    uniquement APRÈS la fin de tout appel réseau. C'est le correctif du
    ``sqlite3.OperationalError: database is locked`` de ``run_crawl`` : plus
    aucune transaction d'écriture ne reste ouverte pendant une attente HTTP.

    Parameters
    ----------
    lignes_crawl :
        Tuples ``(page_path, url, statut, http_code, contenu_hash,
        markdown_path, erreur)`` collectés par la boucle de crawl.
    note_db :
        Note écrite dans ``prospects.note`` par la transition.
    email_contact :
        Adresse e-mail retenue, ou ``None`` (aucune écriture de la colonne).
    """
    with _VERROU_DB:
        for ligne in lignes_crawl:
            _inserer_crawl(conn, prospect_id, *ligne)
        if email_contact:
            conn.execute(
                "UPDATE prospects SET email_contact = ?, updated_at = datetime('now') WHERE id = ?",
                (email_contact, prospect_id),
            )
        transition(
            conn,
            prospect_id,
            statut_final,
            note=note_db,
            commit=False,
        )
        conn.commit()


def crawler_prospect(
    conn,
    prospect: dict[str, Any],
    entreprise: dict[str, Any],
    crawls_dir: Path,
    root: Path,
    pages_cibles: list[str],
    user_agent: str,
    timeout_sec: int,
    respect_robots: bool,
    max_tokens: int,
    sleep_entre_pages: float = 0.2,
    tavily_api_key: str | None = None,
) -> dict[str, Any]:
    """Crawle les pages cibles d'un prospect et met à jour la base.

    Si ``site_url`` est vide ou nul, le prospect est **ignoré** (statut
    ``IGNORE_SITE_VIDE``) : aucune transition, aucun crawl — il reste en
    attente d'enrichissement d'URL (``find_urls``). Les prospects ``NOUVEAU``
    sans ``site_url`` sont déjà filtrés par ``_prospects_a_crawler``.

    Sinon, effectue les transitions de statut et insère les lignes ``crawls``.
    Les liens internes de recrutement (``recrutement``, ``carriere``,
    ``career``, ``jobs``, ``stage``, ``nous-rejoindre``) découverts sur la page
    d'accueil sont priorisés via ``_prioriser_pages_cibles`` (max 4 pages).

    Écritures SQLite (Hotfix 3 « database is locked ») : deux courtes phases
    critiques verrouillées par ``_VERROU_DB``, chacune commitée immédiatement.
    Phase 1 avant tout appel réseau (marquage ``A_CRAWLER`` **idempotent** +
    purge des anciennes lignes ``crawls``) ; phase 2 après la fin des appels
    réseau (lignes ``crawls`` collectées en mémoire puis écrites par
    :func:`_finaliser_crawl`). Aucune transaction d'écriture ne reste ouverte
    pendant une attente HTTP (pages, robots.txt, secours Tavily) — c'était la
    cause du verrouillage de la base pendant ``run_crawl``.

    Pre-marquage (Hotfix 3 bis) : le statut faisant foi est relu en base par
    :func:`_pre_marquer_a_crawler`. Un prospect déjà en ``A_CRAWLER`` est crawlé
    SANS transition ; un prospect dans un statut non crawlable (déjà CRAWLE,
    REFUSE, ERREUR_CRAWL…) est ignoré sous le marqueur
    ``IGNORE_DEJA_PRIS_EN_MAIN``, sans crawl ni finalisation — d'où plus aucun
    ``Transition interdite : A_CRAWLER -> A_CRAWLER`` ni ``ERREUR_CRAWL ->
    CRAWLE`` en production.

    Si aucun e-mail n'a été trouvé sur les pages crawlées (au moins une page
    OK), un dernier recours tente une recherche d'e-mail via l'API Tavily
    (``tavily_api_key``) sur le domaine, **y compris pour un prospect radar**
    (voir :func:`_emails_via_secours`). Un seul appel par prospect, uniquement
    en dernier recours, optionnel si la clé est absente, et sans exception
    possible : un secours en échec conduit à ``REFUSE``, ou au repli radar
    ``CRAWLE`` sans e-mail quand une fiche ``json_raw`` existe (jamais
    ``ERREUR_CRAWL``).

    Returns
    -------
    dict
        ``{statut_final, email_contact, emails, pages_ok, pages_bloquees,
        pages_erreur, note, site_url}``
    """
    prospect_id = prospect["id"]
    # NOTE : l'instantané ``prospect["statut"]`` (issu de _prospects_a_crawler)
    # peut être périmé si un crawl concurrent a traité le prospect entre la
    # sélection et l'exécution ; le statut faisant foi est RE-LU en base dans
    # la phase d'écriture n°1 (section critique sous _VERROU_DB).

    site_url = _normaliser_site_url(entreprise.get("site_url") or "")

    # 1. site_url vide -> ne pas REFUSE : le prospect reste en attente
    #    d'enrichissement d'URL (find_urls). Aucune transition, aucun crawl.
    #    (Les prospects NOUVEAU sans site_url sont déjà filtrés par
    #    _prospects_a_crawler ; cette branche ne concerne que les rares cas
    #    A_CRAWLER sans site_url — reprise d'un run interrompu.)
    #    IMPORTANT : cette vérification est faite AVANT la transition
    #    NOUVEAU -> A_CRAWLER pour ne laisser aucune transaction d'écriture
    #    ouverte sur la connexion pendant le crawl du prospect suivant.
    if not site_url:
        return {
            "statut_final": "IGNORE_SITE_VIDE",
            "email_contact": None,
            "emails": [],
            "pages_ok": 0,
            "pages_bloquees": 0,
            "pages_erreur": 0,
            "note": "site_url vide — en attente d'enrichissement (find_urls)",
            "site_url": None,
        }

    # 2. Phase d'écriture SQLite n°1 — pre-marquage A_CRAWLER **idempotent**
    #    (_pre_marquer_a_crawler relit le statut courant en base, ne transite
    #    que depuis NOUVEAU/URL_NON_TROUVEE, ne transite PAS si déjà A_CRAWLER)
    #    + purge des anciennes lignes crawls (re-crawl propre). Section critique
    #    COURTE, verrouillée et commitée AVANT le moindre appel réseau : le verrou
    #    d'écrivain SQLite n'est jamais conservé pendant les attentes HTTP (cause
    #    du « database is locked » historique de run_crawl).
    #    En cas d'échec (statut inattendu, prospect disparu), le prospect est
    #    ignoré SANS finalisation : plus de « Transition interdite :
    #    A_CRAWLER -> A_CRAWLER » ni, en cascade, « ERREUR_CRAWL -> CRAWLE ».
    marquage = _pre_marquer_a_crawler(conn, prospect_id)
    if not marquage["ok"]:
        return {
            "statut_final": _PRE_MARQUAGE_ECHEC,
            "email_contact": None,
            "emails": [],
            "pages_ok": 0,
            "pages_bloquees": 0,
            "pages_erreur": 0,
            "note": f"crawl ignoré — {marquage['motif']}",
            "site_url": site_url,
        }

    # 3. robots.txt (une seule fois par domaine) — AUCUNE écriture SQLite
    #    en cours : la transaction n°1 est déjà commitée.
    if respect_robots:
        rp = _charger_robots(site_url, user_agent, timeout_sec)
    else:
        rp = None

    # 4. Pré-fetch de la homepage pour découvrir les liens internes de
    #    recrutement (recrutement, carriere, career, jobs, stage,
    #    nous-rejoindre). Le résultat est réutilisé dans la boucle pour éviter
    #    un double-fetch de '/'.
    homepage_html: str | None = None
    homepage_result: dict[str, Any] | None = None
    pages_a_crawler: list[str] = list(pages_cibles)

    if "/" in pages_cibles:
        home_url = _construire_url(site_url, "/")
        homepage_result = _crawler_page(home_url, rp, user_agent, timeout_sec)
        if homepage_result["statut"] == "OK" and homepage_result["html"]:
            homepage_html = homepage_result["html"]
        # Construire la liste priorisée des pages (liens recrutement d'abord).
        pages_a_crawler = _prioriser_pages_cibles(
            homepage_html, site_url, pages_cibles, max_pages=4
        )

    tous_emails: list[str] = []
    # URL courante de la page ou chaque email a ete trouve (transmise au score
    # du candidat : bonus des pages /recrutement, /stage, /carriere).
    url_source: dict[str, str] = {}
    # Lignes crawls collectées pendant le crawl réseau (écriture SQLite
    # reportée à la phase finale _finaliser_crawl, hors attente HTTP).
    lignes_crawl: list[tuple] = []
    pages_ok = 0
    pages_bloquees = 0
    pages_erreur = 0
    derniere_erreur: str = ""

    for page_path in pages_a_crawler:
        url = _construire_url(site_url, page_path)
        # Réutiliser le résultat de la homepage si déjà fetchée (évite un
        # double-fetch de '/').
        if page_path == "/" and homepage_result is not None:
            result = homepage_result
        else:
            result = _crawler_page(url, rp, user_agent, timeout_sec)
        statut = result["statut"]
        http_code = result["http_code"]
        html = result["html"]
        erreur = result["erreur"]

        # Extraction emails + Markdown + hash
        if html:
            emails = extraire_emails(html)
            tous_emails.extend(emails)
            for e in emails:
                # Mémorise la page d'origine (première découverte) pour le score.
                url_source.setdefault(e, url)
            markdown = html_vers_markdown(html, max_tokens=max_tokens)
            chash = empreinte_contenu(html)
            md_path = _sauver_markdown(crawls_dir, prospect_id, page_path, markdown, root)
        else:
            markdown = ""
            chash = None
            md_path = None

        # Collecte de la ligne crawls (l'insertion SQLite elle-même attend
        # la phase finale commitée hors attente HTTP).
        lignes_crawl.append((page_path, url, statut, http_code, chash, md_path, erreur))

        if statut == "OK":
            pages_ok += 1
        elif statut == "ROBOTS_BLOQUE":
            pages_bloquees += 1
        else:
            pages_erreur += 1
            if erreur:
                derniere_erreur = erreur

        # Pause courte entre pages (politesse)
        if sleep_entre_pages > 0:
            time.sleep(sleep_entre_pages)

    # 5. Décision finale (machine à états). Les appels réseau restants
    #    (secours Tavily) sont faits HORS verrou et HORS transaction ; toutes
    #    les écritures SQLite sont regroupées dans _finaliser_crawl, une courte
    #    section critique verrouillée qui commit immédiatement.
    emails_uniques = classer_emails(list(dict.fromkeys(tous_emails)))
    radar = _radar_avec_contenu(entreprise)

    if emails_uniques:
        # Candidat retenu : meilleur score (recrutement > jobs > rh > stage >
        # carriere > contact > nominatif > autre, bonus de la page d'origine).
        email_contact = _meilleur_email(emails_uniques, url_source)
        _finaliser_crawl(
            conn,
            prospect_id,
            lignes_crawl,
            STATUT_CRAWLE,
            f"{len(emails_uniques)} email(s) trouvé(s) ; {pages_ok} page(s) OK",
            email_contact,
        )
        return {
            "statut_final": STATUT_CRAWLE,
            "email_contact": email_contact,
            "emails": emails_uniques,
            "pages_ok": pages_ok,
            "pages_bloquees": pages_bloquees,
            "pages_erreur": pages_erreur,
            "note": f"{len(emails_uniques)} email(s)",
            "site_url": site_url,
        }

    # Aucun email trouvé
    if pages_ok > 0:
        # --- Fallback Tavily : recherche d'e-mail de secours (dernier recours).
        # Aucune page n'a donné d'e-mail, on tente une recherche Tavily
        # '"@" site:<domaine>' pour trouver une adresse de contact sur le
        # domaine. Le secours est optionnel (aucun appel si la clé API est
        # absente), limité à un appel par prospect, sans fetch du site cible,
        # et _emails_via_secours ne lève jamais d'exception : en cas de panne
        # on reste sur REFUSE (ou repli radar), jamais ERREUR_CRAWL. Il est
        # tenté y compris pour un prospect radar dès qu'au moins une page est
        # OK : un e-mail de secours vaut mieux qu'un CRAWLE sans adresse.
        emails_secours = _emails_via_secours(site_url, tavily_api_key)
        if emails_secours:
            note = "email trouvé via recherche secours (Tavily)"
            if radar:
                note += f" ; contenu radar {entreprise.get('source')} également disponible"
            # Email de secours : aucune page d'origine connue, score sans bonus.
            email_contact = _meilleur_email(emails_secours, {})
            _finaliser_crawl(
                conn,
                prospect_id,
                lignes_crawl,
                STATUT_CRAWLE,
                f"{note} ; {pages_ok} page(s) OK",
                email_contact,
            )
            return {
                "statut_final": STATUT_CRAWLE,
                "email_contact": email_contact,
                "emails": emails_secours,
                "pages_ok": pages_ok,
                "pages_bloquees": pages_bloquees,
                "pages_erreur": pages_erreur,
                "note": note,
                "site_url": site_url,
            }
        if radar:
            # Prospect issu d'un radar (github_orgs/dork_radar) avec une fiche
            # json_raw exploitable : on ne REFUSE pas pour un simple email
            # manquant — il passe à la qualification, qui s'appuiera aussi sur
            # la fiche radar (cf. llm/qualify.py).
            _finaliser_crawl(
                conn,
                prospect_id,
                lignes_crawl,
                STATUT_CRAWLE,
                (
                    f"aucun email trouvé ({pages_ok} page(s) OK) mais contenu "
                    f"radar {entreprise.get('source')} disponible — qualification quand même"
                ),
                None,
            )
            return {
                "statut_final": STATUT_CRAWLE,
                "email_contact": None,
                "emails": [],
                "pages_ok": pages_ok,
                "pages_bloquees": pages_bloquees,
                "pages_erreur": pages_erreur,
                "note": "aucun email — fallback radar json_raw",
                "site_url": site_url,
            }
        _finaliser_crawl(
            conn,
            prospect_id,
            lignes_crawl,
            STATUT_REFUSE,
            f"aucun email trouvé ({pages_ok} page(s) OK, {pages_bloquees} robots, {pages_erreur} erreur)",
            None,
        )
        return {
            "statut_final": STATUT_REFUSE,
            "email_contact": None,
            "emails": [],
            "pages_ok": pages_ok,
            "pages_bloquees": pages_bloquees,
            "pages_erreur": pages_erreur,
            "note": "aucun email trouvé",
            "site_url": site_url,
        }

    # Aucune page OK : soit tout robots-bloqué, soit erreurs techniques.
    # Le secours Tavily n'est PAS tenté ici : sans aucune page crawlée ni fiche
    # radar, la qualification n'aurait aucun contexte (un e-mail seul ne suffit
    # pas) et l'échec technique doit rester visible pour une relance manuelle.
    # Fallback radar : un prospect github_orgs/dork_radar dont la fiche
    # json_raw est déjà renseignée n'est PAS bloqué en ERREUR_CRAWL — il
    # passe à l'étape suivante (le LLM qualifiera sur la fiche radar).
    if radar:
        _finaliser_crawl(
            conn,
            prospect_id,
            lignes_crawl,
            STATUT_CRAWLE,
            (
                f"crawl en échec ({pages_erreur} erreur(s), {pages_bloquees} robots) "
                f"mais contenu radar {entreprise.get('source')} disponible — "
                f"qualification sur la fiche radar"
            ),
            None,
        )
        return {
            "statut_final": STATUT_CRAWLE,
            "email_contact": None,
            "emails": [],
            "pages_ok": 0,
            "pages_bloquees": pages_bloquees,
            "pages_erreur": pages_erreur,
            "note": "crawl en échec — fallback radar json_raw",
            "site_url": site_url,
        }

    if pages_bloquees > 0 and pages_erreur == 0:
        _finaliser_crawl(
            conn,
            prospect_id,
            lignes_crawl,
            STATUT_ERREUR_CRAWL,
            f"toutes les pages bloquées par robots.txt ({pages_bloquees}/{len(pages_cibles)})",
            None,
        )
        return {
            "statut_final": STATUT_ERREUR_CRAWL,
            "email_contact": None,
            "emails": [],
            "pages_ok": 0,
            "pages_bloquees": pages_bloquees,
            "pages_erreur": 0,
            "note": "robots.txt bloque toutes les pages",
            "site_url": site_url,
        }

    _finaliser_crawl(
        conn,
        prospect_id,
        lignes_crawl,
        STATUT_ERREUR_CRAWL,
        derniere_erreur or "échec crawl (aucune page OK)",
        None,
    )
    return {
        "statut_final": STATUT_ERREUR_CRAWL,
        "email_contact": None,
        "emails": [],
        "pages_ok": pages_ok,
        "pages_bloquees": pages_bloquees,
        "pages_erreur": pages_erreur,
        "note": derniere_erreur or "échec crawl",
        "site_url": site_url,
    }


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_crawl(limit: int = 10) -> dict[str, Any]:
    """Crawle jusqu'à ``limit`` prospects NOUVEAU/A_CRAWLER.

    Returns
    -------
    dict
        Statistiques : ``traitees``, ``crawles_ok``, ``refuses``,
        ``erreurs``, ``emails_trouves``, ``pages_ok``, ``pages_bloquees``,
        ``pages_erreur``.
    """
    cfg = get_config()
    crawls_dir = cfg.data_dir / "crawls"
    crawls_dir.mkdir(parents=True, exist_ok=True)

    conn = connect(cfg.db_path)
    stats = {
        "traitees": 0,
        "crawles_ok": 0,
        "refuses": 0,
        "erreurs": 0,
        "emails_trouves": 0,
        "pages_ok": 0,
        "pages_bloquees": 0,
        "pages_erreur": 0,
        "detail": [],
    }

    try:
        rows = _prospects_a_crawler(conn, limit)
        if not rows:
            console.print(
                "[yellow]Aucun prospect à crawler (statut NOUVEAU ou A_CRAWLER).[/yellow]"
            )
            return stats

        scrapling_statut = "OK (curl_cffi)" if _SCRAPLING_AVAILABLE else "indisponible -> requests+playwright"
        console.print(
            f"\n[bold cyan]Crawling ciblé[/bold cyan] — {len(rows)} prospect(s) — "
            f"Scrapling: {scrapling_statut}\n"
            f"  Pages cibles : {', '.join(cfg.crawl.pages_cibles)}\n"
            f"  robots.txt : {'respecté' if cfg.crawl.respect_robots else 'ignoré'} — "
            f"timeout : {cfg.crawl.timeout_sec}s\n"
            f"  Markdown : data/crawls/ (max {cfg.llm.max_input_tokens} tokens/page)"
        )

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=False,
        ) as progress:
            task = progress.add_task(
                "[green]Prospects crawlés", total=len(rows)
            )

            for row in rows:
                prospect = {
                    "id": row["prospect_id"],
                    "statut": row["statut"],
                }
                entreprise = {
                    "site_url": row["site_url"],
                    "nom": row["nom"],
                    "ville": row["ville"],
                    "code_postal": row["code_postal"],
                    "source": row["source"],
                    "a_json_raw": bool(row["a_json_raw"]),
                }
                nom = row["nom"] or f"#{row['entreprise_id']}"
                site = row["site_url"] or "(aucun)"
                progress.console.print(
                    f"  [cyan]#{row['prospect_id']}[/cyan] {nom[:40]:<40} {site[:40]}"
                )

                try:
                    result = crawler_prospect(
                        conn,
                        prospect,
                        entreprise,
                        crawls_dir,
                        cfg.root,
                        cfg.crawl.pages_cibles,
                        cfg.crawl.user_agent,
                        cfg.crawl.timeout_sec,
                        cfg.crawl.respect_robots,
                        cfg.llm.max_input_tokens,
                        sleep_entre_pages=cfg.sourcing.page_sleep_sec,
                        tavily_api_key=getattr(getattr(cfg, "env", None), "tavily_api_key", None),
                    )

                    # site_url vide : prospect ignoré (en attente d'enrichissement
                    # find_urls). Aucune transition, pas de crawl, pas compté comme
                    # traité. (Les prospects NOUVEAU sans site_url sont déjà filtrés
                    # par _prospects_a_crawler.)
                    # IGNORE_DEJA_PRIS_EN_MAIN (Hotfix 3) : prospect déjà sorti de
                    # NOUVEAU/A_CRAWLER en base au moment de la phase de marquage
                    # (crawl concurrent UI/pipeline) — ignoré sans aucune écriture.
                    if result["statut_final"] in (
                        "IGNORE_SITE_VIDE",
                        "IGNORE_DEJA_PRIS_EN_MAIN",
                    ):
                        progress.console.print(
                            f"  [yellow]--  [/yellow] #{row['prospect_id']} "
                            f"{nom[:40]:<40} {result['note'][:60]}"
                        )
                        stats["detail"].append(
                            {
                                "prospect_id": row["prospect_id"],
                                "nom": nom,
                                "statut": result["statut_final"],
                                "email": None,
                                "emails": [],
                                "pages_ok": 0,
                                "note": result["note"],
                            }
                        )
                        progress.advance(task, 1)
                        continue

                    conn.commit()
                    stats["traitees"] += 1
                    stats["pages_ok"] += result["pages_ok"]
                    stats["pages_bloquees"] += result["pages_bloquees"]
                    stats["pages_erreur"] += result["pages_erreur"]
                    if result["statut_final"] == STATUT_CRAWLE:
                        stats["crawles_ok"] += 1
                        stats["emails_trouves"] += len(result["emails"])
                    elif result["statut_final"] == STATUT_REFUSE:
                        stats["refuses"] += 1
                    elif result["statut_final"] == STATUT_ERREUR_CRAWL:
                        stats["erreurs"] += 1
                    stats["detail"].append(
                        {
                            "prospect_id": row["prospect_id"],
                            "nom": nom,
                            "statut": result["statut_final"],
                            "email": result.get("email_contact"),
                            "emails": result.get("emails", []),
                            "pages_ok": result["pages_ok"],
                            "note": result["note"],
                        }
                    )
                    couleur = {
                        STATUT_CRAWLE: "green",
                        STATUT_REFUSE: "yellow",
                        STATUT_ERREUR_CRAWL: "red",
                    }.get(result["statut_final"], "white")
                    email_str = result.get("email_contact") or "—"
                    progress.console.print(
                        f"    -> [{couleur}]{result['statut_final']:13}[/{couleur}] "
                        f"email={email_str} | pages OK={result['pages_ok']} "
                        f"robots={result['pages_bloquees']} err={result['pages_erreur']}"
                    )
                except Exception as e:
                    conn.rollback()
                    stats["traitees"] += 1
                    stats["erreurs"] += 1
                    logger.exception("Erreur crawl prospect %s", row["prospect_id"])
                    progress.console.print(
                        f"    -> [red]ERREUR[/red] {type(e).__name__}: {e}"
                    )
                    # Tenter de marquer ERREUR_CRAWL si le prospect est encore
                    # A_CRAWLER (transition courte sous verrou, commitée aussitôt).
                    # Garde d'idempotence : on ne tente la transition que si la
                    # machine à états l'autorise depuis le statut COURANT en base
                    # (sinon un prospect déjà ERREUR_CRAWL produirait une
                    # transition interdite de plus dans les logs).
                    try:
                        with _VERROU_DB:
                            statut_avant = statut_actuel(conn, row["prospect_id"])
                            if transition_autorisee(statut_avant, STATUT_ERREUR_CRAWL):
                                transition(
                                    conn,
                                    row["prospect_id"],
                                    STATUT_ERREUR_CRAWL,
                                    note=f"exception: {type(e).__name__}: {e}",
                                    commit=True,
                                )
                    except Exception:
                        pass
                    stats["detail"].append(
                        {
                            "prospect_id": row["prospect_id"],
                            "nom": nom,
                            "statut": STATUT_ERREUR_CRAWL,
                            "email": None,
                            "emails": [],
                            "pages_ok": 0,
                            "note": f"exception: {type(e).__name__}: {e}",
                        }
                    )

                progress.advance(task, 1)

        _afficher_resume(stats, crawls_dir)
        return stats
    finally:
        conn.close()


def _afficher_resume(stats: dict[str, Any], crawls_dir: Path) -> None:
    """Affiche un tableau récapitulatif rich en fin de crawl."""
    table = Table(title="Crawling ciblé — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Prospects traités", str(stats["traitees"]))
    table.add_row("CRAWLE (email trouvé)", str(stats["crawles_ok"]))
    table.add_row("REFUSE (aucun email / site vide)", str(stats["refuses"]))
    table.add_row("ERREUR_CRAWL", str(stats["erreurs"]))
    table.add_row("Emails trouvés (total)", str(stats["emails_trouves"]))
    table.add_row("Pages OK", str(stats["pages_ok"]))
    table.add_row("Pages bloquées (robots)", str(stats["pages_bloquees"]))
    table.add_row("Pages en erreur", str(stats["pages_erreur"]))

    console.print()
    console.print(table)

    # Détail par prospect
    detail = stats.get("detail", [])
    if detail:
        t2 = Table(title="Détail par prospect", show_lines=False)
        t2.add_column("ID", style="cyan", justify="right")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Statut", style="yellow")
        t2.add_column("Email", style="green")
        t2.add_column("Pages OK", justify="right")
        t2.add_column("Note", style="dim")
        for d in detail:
            couleur = {
                STATUT_CRAWLE: "green",
                STATUT_REFUSE: "yellow",
                STATUT_ERREUR_CRAWL: "red",
            }.get(d["statut"], "white")
            t2.add_row(
                str(d["prospect_id"]),
                (d["nom"] or "")[:35],
                f"[{couleur}]{d['statut']}[/{couleur}]",
                d.get("email") or "—",
                str(d["pages_ok"]),
                (d.get("note") or "")[:50],
            )
        console.print(t2)

    console.print(f"\n[dim]Markdown sauvegardés dans : {crawls_dir}[/dim]\n")


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Crawling ciblé des sites d'entreprises (Module 2).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre maximum de prospects NOUVEAU/A_CRAWLER à crawler.",
    ),
) -> None:
    """Crawle les 4 pages cibles des prospects NOUVEAU/A_CRAWLER."""
    stats = run_crawl(limit=limit)
    if stats["traitees"] == 0:
        raise typer.Exit(code=0)
    if stats["crawles_ok"] == 0 and stats["refuses"] == 0 and stats["erreurs"] == 0:
        raise typer.Exit(code=1)
    resume_final = (
        f"{stats['crawles_ok']} prospect(s) CRAWLE "
        f"({stats['refuses']} refuse(s), {stats['erreurs']} erreur(s), "
        f"{stats['emails_trouves']} email(s) trouve(s))"
    )
    console.print(f"\n[bold green]{resume_final}[/bold green]")


def main() -> None:
    """Point d'entrée pour ``python -m prospection.crawl.fetcher``."""
    app()


if __name__ == "__main__":
    main()
