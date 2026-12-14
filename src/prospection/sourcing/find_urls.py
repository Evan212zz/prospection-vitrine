"""Enrichissement de ``entreprises.site_url`` via Tavily (prioritaire) puis DuckDuckGo (repli).

L'API api.gouv.fr ne fournit pas les URLs des entreprises. Ce module découvre
le site officiel de chaque entreprise dont ``site_url`` est vide (``NULL`` ou
chaîne vide) en ignorant les annuaires et réseaux sociaux.

Stratégie (Module 1.5) :
  * **Tavily** (prioritaire) : si ``TAVILY_API_KEY`` est définie dans ``.env``,
    le module interroge ``POST https://api.tavily.com/search``
    (``search_depth="basic"``, ``max_results=5``, exclusion des annuaires et
    réseaux sociaux) pour récupérer le site officiel.
  * **DuckDuckGo** (repli) : si ``TAVILY_API_KEY`` est absente, ou si Tavily ne
    renvoie aucun résultat utilisable, le module interroge DuckDuckGo (paquet
    ``ddgs``, sans clé API) avec ``region='fr-fr'`` et ``max_results=10``.

Fonctionnement :
  1. Sélectionne les entreprises où ``site_url`` est vide (``NULL`` ou chaîne
     vide) dont le prospect est en statut ``NOUVEAU`` ou ``A_CRAWLER`` (par
     défaut) ou ``URL_NON_TROUVEE`` (avec ``--retry``). Le statut ``A_CRAWLER``
     sans URL est éligible : le repêchage ``REFUSE -> A_CRAWLER``
     (``scripts/reppeche_refuse.py``) remet en file des prospects sans site,
     et le crawl (``fetcher.crawler_prospect``) les ignorerait
     (``IGNORE_SITE_VIDE``) tant qu'aucune URL n'a été trouvée ici.
     Les entreprises dont le prospect est dans un autre statut (``REFUSE``,
     ``ENVOYE``, etc.) sont ignorées pour éviter de retraiter des prospects
     déjà traités.
  2. Pour chaque entreprise, construit la requête ``"{nom}" "{ville}" France``
     (ancrage géographique Tavily **et** repli DuckDuckGo) ; interroge Tavily,
      puis DuckDuckGo en repli, requête
     sur ``"{nom}" France`` si aucun résultat non bloqué. Les résultats hors
     France (domaine en ``.ca``, motifs « montreal »/« canada »/« quebec »)
     sont écartés par :data:`EXCLUSIONS_GEOGRAPHIQUES`,
      ainsi que :data:`MOTIFS_GEOGRAPHIQUES_EXCLUS`.
  3. En cas de ``DDGSException`` (rate-limiting, timeout), un backoff
     exponentiel est appliqué : pause de 15s puis 30s avant de réessayer.
  4. Filtre les annuaires et réseaux sociaux (liste configurable dans
     :data:`DOMAINES_INTERDITS`, qui fusionne les annuaires de reference
     :data:`DOMAINES_ANNUAIRES` — liste UNIQUE importee par ``dork_radar.py``
     et ``github_orgs.py``) et préfère les résultats dont le domaine
     contient le nom de l'entreprise (heuristique de pertinence, voir aussi
      :data:`DOMAINES_JAMAIS_OFFICIELS`).
   4bis. Garde dynamique « signature agregateur SEO » (audit 14/12) : si la
      racine de domaine de la candidate est deja portee par
      :data:`SEUIL_ENTREPRISES_PAR_DOMAINE` entreprises de la base
      (:func:`compter_entreprises_meme_domaine`, lecture seule), elle est
      rejetee avec un motif trace dans les stats — meme mecanisme de rejet que
      les annuaires.
  5. Enregistre la racine du site officiel (``https://domaine.tld``) dans
     ``entreprises.site_url``.
  6. Pause aléatoire de 3.5 à 6.0 secondes entre chaque recherche DuckDuckGo
     (politesse). Tavily ne nécessite pas de pause (API payante avec quota).
  7. Si aucune URL n'est trouvée, le prospect ``NOUVEAU`` passe en
     ``URL_NON_TROUVEE`` (transition ``NOUVEAU -> URL_NON_TROUVEE``). Avec
     ``--retry``, les prospects ``URL_NON_TROUVEE`` dont l'URL est retrouvée
     repassent en ``NOUVEAU`` (transition ``URL_NON_TROUVEE -> NOUVEAU``).
     Un prospect ``A_CRAWLER`` dont l'URL n'est pas trouvée reste en
     ``A_CRAWLER`` : la machine à états n'autorise pas
     ``A_CRAWLER -> URL_NON_TROUVEE`` et le crawl le recale sans transition
     (``IGNORE_SITE_VIDE``) ; il sera donc re-sélectionné au prochain run.

CLI Typer :
    python -m prospection.sourcing.find_urls --limit 10
    python -m prospection.sourcing.find_urls --limit 20 --retry
"""

from __future__ import annotations

import logging
import os
import random
import re
import time
import unicodedata
from typing import Any
from urllib.parse import urlsplit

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
from prospection.db import (
    STATUT_A_CRAWLER,
    STATUT_NOUVEAU,
    STATUT_URL_NON_TROUVEE,
    connect,
    init_db,
    normaliser_domaine,
    transition,
)

# ---------------------------------------------------------------------------
# Import DDGS : ddgs (nouveau) ou duckduckgo_search (ancien)
# ---------------------------------------------------------------------------
try:
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

    _DDGS_AVAILABLE = True
    _DDGS_PACKAGE = "ddgs"
except ImportError:  # pragma: no cover
    try:
        from duckduckgo_search import DDGS  # type: ignore
        from duckduckgo_search.exceptions import (  # type: ignore
            DDGSException,
            RatelimitException,
            TimeoutException,
        )

        _DDGS_AVAILABLE = True
        _DDGS_PACKAGE = "duckduckgo_search"
    except ImportError:
        DDGS = None  # type: ignore
        DDGSException = Exception  # type: ignore
        RatelimitException = Exception  # type: ignore
        TimeoutException = Exception  # type: ignore
        _DDGS_AVAILABLE = False
        _DDGS_PACKAGE = None

logger = logging.getLogger("prospection.sourcing.find_urls")
console = Console()

# ---------------------------------------------------------------------------
# Annuaires rejetes a la source (liste de reference du sourcing)
# ---------------------------------------------------------------------------
# Liste de reference UNIQUE : elle est fusionnee dans :data:`DOMAINES_INTERDITS`
# et importee telle quelle par ``dork_radar.py`` et ``github_orgs.py`` (aucune
# duplication dans les autres modules de sourcing). Ces annuaires sont la source
# majeure des ``ERREUR_CRAWL`` et des e-mails poubelle constates en base en
# 2026-12 : le crawl retombe sur une fiche d'annuaire au lieu du site officiel.
# Un domaine de cette liste (ou l'un de ses sous-domaines) ne doit jamais
# devenir un ``entreprises.site_url``.
DOMAINES_ANNUAIRES: frozenset[str] = frozenset(
    {
        "infoisinfo.fr",
        "annuaire-mairie.fr",
        "map-france.com",
        "entreprises.lefigaro.fr",
        "tripadvisor.com",
        "lesechos.fr",
        "tracxn.com",
        "fr-hotels.com",
        "hoodspot.fr",
        "118712.fr",
        "annuaire.lafrenchtechbfc.fr",
        "lafrenchtechbfc.fr",
        "offres-travail.com",
        "cbinsights.com",
        "trackerproducts.com",
        # Agrégateurs / sites SEO constatés le 14/12 : un même domaine collé à
        # plusieurs entreprises différentes (scan anti-doublons) = fausse
        # attribution, jamais un site officiel de PME informatique.
        "britannica.com",
        "dictionary.com",
        "citypopulation.de",
        "crwflags.com",
        "contract-factory.com",
        "doctrine.fr",
        "clustor.app",
        "northdata.com",
        "france-voyage.com",
        "annuairefrancais.fr",
        "comersis.com",
        "dataprospects.fr",
        "estrepublicain.fr",
        "montagnes-du-jura.fr",
        "leguichetdesformalites.fr",
    }
)

# ---------------------------------------------------------------------------
# Domaines à exclure (annuaires + réseaux sociaux + agrégateurs)
# ---------------------------------------------------------------------------
# Liste du cahier des charges + compléments évidents (moteurs, encyclopédies,
# administrations). On compare le domaine (sans www. ni port) contre cette liste.
# Les annuaires de reference (:data:`DOMAINES_ANNUAIRES`) sont fusionnes ici :
# ``est_domaine_interdit`` et le champ ``exclude_domains`` du payload Tavily les
# couvrent donc automatiquement.
DOMAINES_INTERDITS: frozenset[str] = frozenset(
    {
        # --- Annuaires d'entreprises (cahier des charges) ---
        "societe.com",
        "pappers.fr",
        "pagesjaunes.fr",
        "verif.com",
        "infogreffe.fr",
        "kompass.com",
        "manageo.fr",
        # --- Réseaux sociaux (cahier des charges) ---
        "linkedin.com",
        "facebook.com",
        # --- Moteurs de recherche & agrégateurs ---
        "google.com",
        "google.fr",
        "bing.com",
        "yandex.com",
        "duckduckgo.com",
        # --- Réseaux sociaux supplémentaires ---
        "youtube.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "tiktok.com",
        # --- Encyclopédies ---
        "wikipedia.org",
        "wikimedia.org",
        # --- Administrations / données publiques ---
        "annuaire-entreprises.data.gouv.fr",
        "recherche-entreprises.api.gouv.fr",
        "data.gouv.fr",
        "sirene.fr",
        "insee.fr",
        "bodacc.fr",
        # --- Annuaires / agrégateurs supplémentaires ---
        "dnb.com",
        "le-site-de.com",
        "yelp.com",
        "unike.fr",
        "intramuros.org",
        "mappy.com",
        "pagesblanches.fr",
        # NB : « 118712.fr » figure dans DOMAINES_ANNUAIRES (fusion ci-dessous).
        "annuaire.com",
        # --- Annuaires / agrégateurs supplémentaires (blocage 2026-12) ---
        "companyfrance.fr",
        "infonet.fr",
        "lagazettefrance.fr",
        "cataloxy.org",
        "pagespro.com",
        # NB : annuaire-entreprises.data.gouv.fr déjà présent ci-dessus.
        # --- Moteurs & outils IA (pollution constatee en base, 2026-12) ---
        # Tavily renvoie regulierement ses propres pages (ou celles d'outils
        # voisins) quand la requete ne retourne rien d'exploitable : ces domaines
        # ne sont jamais le site officiel d'une entreprise francaise.
        "tavily.com",
        "grokipedia.com",
        # --- Annuaires & agregateurs d'entreprises supplementaires ---
        "lesentreprises.com",
        "cfnews.net",
        "e-pro.fr",
        "francethisway.com",
        # --- Sites de reference generiques (encyclopedies, fiches) ---
        "de-academic.com",
    }
    # Fusion : les annuaires de reference sont interdits par la meme porte
    # (est_domaine_interdit + exclude_domains Tavily).
    | DOMAINES_ANNUAIRES
)

# ---------------------------------------------------------------------------
# Domaines jamais retenus comme site officiel (garde de selection)
# ---------------------------------------------------------------------------
# Filtre de derniere chance, applique dans les boucles de selection de
# ``chercher_url_tavily`` et de ``chercher_url_officielle`` : ces domaines
# (medias, meteo, parcs naturels, salons/standards, sites d'evenementiel) sont
# des poubelles constatees en base en 2026-12 (PREDIMED -> meteo.franceinfo.fr,
# C.R.I.E.B. -> randonature.parc-haut-jura.fr, INES -> emvco.com,
# DPS -> monitor-industrial-ecologie.fr). Ils ne sont pas annuaires au sens de
# :data:`DOMAINES_INTERDITS` et peuvent passer la passe 2 (« premier resultat
# non bloque ») : on les ecarte systematiquement, independamment du score de
# correspondance nom <-> domaine (:func:`domaine_correspond`).
# Les sous-domaines sont couverts (comparaison « host == domaine ou se termine
# par .domaine ») : ``meteo.franceinfo.fr`` est rejete par ``franceinfo.fr``.
DOMAINES_JAMAIS_OFFICIELS: frozenset[str] = frozenset(
    {
        # Media / meteo (cas reel PREDIMED)
        "franceinfo.fr",
        # Parc naturel regional (cas reel C.R.I.E.B.)
        "parc-haut-jura.fr",
        # Salon / standard de paiement (cas reel INES APPLIED INFORMATICS)
        "emvco.com",
        # Site d'evenementiel economique (cas reel DPS)
        "monitor-industrial-ecologie.fr",
    }
)

# ---------------------------------------------------------------------------
# Exclusions geographiques (resultats indexes hors France)
# ---------------------------------------------------------------------------
# Domaines etrangers (Canada / Quebec) regulierement remontes par Tavily sur les
# requetes « "{nom}" "{ville}" France » : domaines valides, en minuscules.
# Duplication assumee avec ``dork_radar.py`` : aucun module partage, aucun import
# croise entre les deux modules (chacun reste autonome).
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

# Motifs (comparés en minuscules, accents retires) qui designent un resultat
# hors France dans le titre, le contenu ou l'URL d'un resultat de recherche.
MOTIFS_GEOGRAPHIQUES_EXCLUS: tuple[str, ...] = ("montreal", "canada", "quebec")


# Nombre de résultats DDG à récupérer par recherche (marge pour le filtrage).
_MAX_RESULTS = 10

# Pause aléatoire entre deux recherches (secondes).
# Augmentée à 3.5-6.0s pour éviter le rate-limiting DuckDuckGo (DDGSException
# après 4 requêtes avec 1-2s). Une pause plus longue réduit le risque de blocage.
_PAUSE_MIN = 3.5
_PAUSE_MAX = 6.0

# Délais de backoff exponentiel en cas de DDGSException (rate-limiting, timeout).
# Le premier essai est immédiat (délai 0), puis on attend 15s, puis 30s.
_BACKOFF_DELAYS: tuple[float, ...] = (0.0, 15.0, 30.0)


# ---------------------------------------------------------------------------
# Nettoyage & normalisation
# ---------------------------------------------------------------------------
def nettoyer_nom(nom: str | None) -> str:
    """Nettoie le nom d'entreprise pour la recherche DDG.

    Retire les informations entre parenthèses (ex. ``TRUSTTEAM (TRUSTTEAM)``
    -> ``TRUSTTEAM``) et les espaces/guillemets superflus.

    Examples
    --------
    >>> nettoyer_nom("TRUSTTEAM (TRUSTTEAM)")
    'TRUSTTEAM'
    >>> nettoyer_nom("DATA PROCESSING SYSTEM (DPS)")
    'DATA PROCESSING SYSTEM'
    >>> nettoyer_nom("C.R.I.E.B.")
    'C.R.I.E.B.'
    >>> nettoyer_nom(None)
    ''
    """
    if not nom:
        return ""
    # Partie avant la première parenthèse ouvrante
    nom = nom.split("(")[0].strip()
    # Retirer guillemets et espaces extrêmes
    nom = nom.strip('"').strip("'").strip()
    return nom


def normaliser_url_racine(url: str | None) -> str | None:
    """Normalise une URL en racine : ``https://domaine.tld`` (sans path/query).

    Retourne ``None`` si l'URL est vide ou invalide. Force le scheme HTTPS.
    """
    if not url:
        return None
    s = url.strip()
    if not s:
        return None
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    parts = urlsplit(s)
    if not parts.netloc:
        return None
    return f"https://{parts.netloc}"


def _extraire_domaine(url: str) -> str:
    """Extrait le domaine d'une URL (sans www. ni port), en minuscules."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    host = host.split(":")[0]  # retirer le port éventuel
    return host


def _sans_accents(texte: str) -> str:
    """Retire les accents d'une chaine (NFKD + suppression des diacritiques)."""
    base = unicodedata.normalize("NFKD", texte)
    return "".join(c for c in base if not unicodedata.combining(c))


def _normaliser_motif(texte: str) -> str:
    """Normalise un texte pour la recherche de motif (minuscules, sans accents)."""
    return _sans_accents((texte or "").lower())


def est_domaine_interdit(url: str) -> bool:
    """Vérifie si l'URL pointe vers un domaine interdit.

    Sont interdits : les annuaires et réseaux sociaux (:data:`DOMAINES_INTERDITS`,
    qui inclut les annuaires de reference :data:`DOMAINES_ANNUAIRES`) ainsi que
    les domaines hors France (:data:`EXCLUSIONS_GEOGRAPHIQUES` et toute fin de
    domaine en ``.ca``).
    """
    host = _extraire_domaine(url)
    if not host:
        return True
    for domaine in DOMAINES_INTERDITS | EXCLUSIONS_GEOGRAPHIQUES:
        if host == domaine or host.endswith("." + domaine):
            return True
    # Domaine canadien (TLD national) : jamais un site cible pour la prospection.
    if host == "ca" or host.endswith(".ca"):
        return True
    return False


def _est_domaine_annuaire(domaine: str) -> bool:
    """Vrai si le domaine appartient aux annuaires de reference.

    Garde explicite applique dans les boucles de selection, en plus de la
    fusion de :data:`DOMAINES_ANNUAIRES` dans :data:`DOMAINES_INTERDITS` :
    un resultat de recherche heberge par un annuaire ne doit jamais etre
    retenu comme site officiel, meme par la passe 2 (« premier resultat non
    bloque »). La comparaison est insensible a la casse et couvre les
    sous-domaines (``www.infoisinfo.fr`` rejete via ``infoisinfo.fr``).
    """
    host = (domaine or "").strip().lower()
    if not host:
        return False
    return any(
        host == annuaire or host.endswith("." + annuaire)
        for annuaire in DOMAINES_ANNUAIRES
    )


def _normaliser_pour_match(s: str) -> str:
    """Normalise une chaîne pour la comparaison domaine/nom (lowercase, alnum uniquement)."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def domaine_correspond(nom: str, domaine: str) -> bool:
    """Vérifie si le domaine contient le nom d'entreprise (heuristique de pertinence).

    Compare le nom normalisé (sans espaces/ponctuation) au domaine normalisé.
    Vérifie aussi chaque mot significatif (>= 5 caractères) du nom.

    Examples
    --------
    >>> domaine_correspond("KORALIX", "koralix.fr")
    True
    >>> domaine_correspond("TRUSTTEAM", "trustteam.com")
    True
    >>> domaine_correspond("PREDIMED", "unike.fr")
    False
    >>> domaine_correspond("DATA PROCESSING SYSTEM", "dps.fr")
    False

    NB : ce test est une heuristique de pertinence, pas une liste noire. Un
    domaine sans rapport avec le nom est bien rejete ici (``domaine_correspond``
    retourne ``False``), mais la passe 2 de selection (« premier resultat non
    bloque ») accepte de toute facon n'importe quel resultat non filtre : les
    domaines poubelles sont donc aussi ecartes en amont par
    :data:`DOMAINES_INTERDITS` et par :func:`_est_domaine_jamais_officiel`.
    """
    nom_propre = nettoyer_nom(nom)
    if not nom_propre:
        return False
    nom_norm = _normaliser_pour_match(nom_propre)
    domaine_norm = _normaliser_pour_match(domaine)
    if not nom_norm or not domaine_norm:
        return False
    if len(nom_norm) < 4:
        return False
    # Match sur le nom complet (sans espaces/ponctuation)
    if nom_norm in domaine_norm:
        return True
    # Match sur chaque mot significatif (>= 5 chars) du nom
    mots = re.split(r"[^a-z0-9]+", nom_propre.lower())
    for mot in mots:
        if len(mot) >= 5 and mot in domaine_norm:
            return True
    return False


def _est_domaine_jamais_officiel(domaine: str) -> bool:
    """Vrai si le domaine ne peut jamais etre le site officiel d'une entreprise.

    Garde de selection independante du score de correspondance : les domaines
    de :data:`DOMAINES_JAMAIS_OFFICIELS` (et leurs sous-domaines) sont toujours
    ecartes, meme si la passe 2 (« premier resultat non bloque ») aurait pu les
    retenir. La comparaison est insensible a la casse et couvre les
    sous-domaines (``meteo.franceinfo.fr`` rejete via ``franceinfo.fr``).
    """
    host = (domaine or "").strip().lower()
    if not host:
        return False
    return any(
        host == domaine_interdit or host.endswith("." + domaine_interdit)
        for domaine_interdit in DOMAINES_JAMAIS_OFFICIELS
    )


# ---------------------------------------------------------------------------
# Signature « agregateur SEO » : un domaine deja porte par plusieurs entreprises
# ---------------------------------------------------------------------------
# Audit du 14/12 : des dizaines de prospects portaient le MEME ``site_url``
# (britannica.com, dictionary.com, contract-factory.com...). Une partie est
# deja couverte par :data:`DOMAINES_ANNUAIRES` (liste statique), mais les
# nouveaux agregateurs ne peuvent pas etre listes a la main. Regle dynamique :
# si la racine de domaine d'une URL candidate est DEJA portee par
# :data:`SEUIL_ENTREPRISES_PAR_DOMAINE` entreprises de la base, il ne peut pas
# s'agir du site officiel d'une PME informatique — c'est une attribution SEO
# erronee. La garde est en LECTURE SEULE (aucune ecriture, aucune transition
# directe) : la candidate est rejetee comme l'est un annuaire, et le motif est
# trace dans les stats et la note du prospect.
SEUIL_ENTREPRISES_PAR_DOMAINE: int = 2

# Prefixe stable du motif de rejet : il traverse les chaines d'erreur jusqu'a
# ``run_find_urls`` (stats + note du prospect) et permet de distinguer un rejet
# « agregateur SEO » d'une erreur technique de recherche.
MOTIF_REJET_AGGREGAT = "rejet agregat SEO"


def _partage_la_meme_racine(domaine: str, autre: str) -> bool:
    """Vrai si deux hotes normalises ont la meme racine de domaine.

    :func:`prospection.db.normaliser_domaine` (reutilisee ici, jamais
    re-implementee) a deja retire le schema, ``www.``, le port, le chemin et la
    casse : il reste l'hote nu. La comparaison accepte l'egalite (``x.fr`` et
    ``x.fr``) et l'inclusion par borne de sous-domaine dans les deux sens
    (``api.x.fr`` porte par ``x.fr``, ``x.fr`` porte par ``api.x.fr``). La
    borne « point » evite les faux positifs de prefixe : ``up-solutions.fr``
    ne partage pas la racine de ``solutions.fr``.
    """
    if not domaine or not autre:
        return False
    return (
        domaine == autre
        or domaine.endswith("." + autre)
        or autre.endswith("." + domaine)
    )


def compter_entreprises_meme_domaine(
    conn,
    url: str | None,
    *,
    entreprise_id: int | None = None,
) -> int:
    """Compte les entreprises deja en base dont ``site_url`` a la meme racine.

    Lecture seule : aucune ecriture en base, aucune mise a jour de statut.
    Les lignes ``site_url`` vides (``NULL`` ou chaine vide) sont ignorees, ainsi
    que l'entreprise courante (``entreprise_id``) pour qu'elle ne se compte pas
    elle-meme.

    Parameters
    ----------
    conn :
        Connexion SQLite active (celle deja utilisee par la collecte).
    url : str | None
        URL candidate a tester.
    entreprise_id : int | None
        Identifiant de l'entreprise courante, exclu du comptage.

    Returns
    -------
    int
        Nombre d'autres entreprises partageant la racine de domaine (0 si
        l'URL est vide ou invalide).
    """
    domaine = normaliser_domaine(url)
    if not domaine:
        return 0
    total = 0
    for row in conn.execute(
        "SELECT id, site_url FROM entreprises "
        "WHERE site_url IS NOT NULL AND site_url <> ''"
    ):
        if entreprise_id is not None and row["id"] == entreprise_id:
            continue
        if _partage_la_meme_racine(domaine, normaliser_domaine(row["site_url"])):
            total += 1
    return total


def _motif_rejet_agregat(domaine: str, nombre: int) -> str:
    """Construit le motif de rejet traceable (stats ``detail`` + note prospect).

    Le message commence par :data:`MOTIF_REJET_AGGREGAT` : la collecte
    (``run_find_urls``) reconnait ainsi un rejet « agregateur SEO » d'une
    erreur technique, et le compte dans les rejets (comme les annuaires).
    """
    return (
        f"{MOTIF_REJET_AGGREGAT} : domaine {domaine} deja porte par {nombre} "
        "entreprises en base (signature agregateur SEO)"
    )


def _est_rejet_agregat(erreur: str | None) -> bool:
    """Vrai si une erreur de recherche provient de la garde agregateur SEO.

    Recherche par inclusion (et pas par debut de chaine) : le motif peut etre
    combine a une erreur de repli, par exemple
    ``"tavily: rejet agregat SEO ... | ddg: aucun resultat non bloque"``.
    """
    return bool(erreur) and MOTIF_REJET_AGGREGAT in erreur


def _garde_agregat(
    conn,
    url: str | None,
    entreprise_id: int | None = None,
) -> str | None:
    """Motif de rejet si ``url`` porte une racine de domaine deja trop partagee.

    Retourne ``None`` quand la candidate est acceptable (y compris si ``conn``
    est ``None`` : la garde est alors desactivee, ce qui laisse les appels
    unitaires sans base fonctionner). Lecture seule : aucune ecriture.
    """
    if conn is None:
        return None
    nombre = compter_entreprises_meme_domaine(conn, url, entreprise_id=entreprise_id)
    if nombre < SEUIL_ENTREPRISES_PAR_DOMAINE:
        return None
    return _motif_rejet_agregat(normaliser_domaine(url), nombre)


def _est_resultat_hors_france(resultat: dict[str, Any]) -> bool:
    """Vrai si un resultat de recherche provient evidemment d'un site hors France.

    Criteres (au premier declenche) :
      * domaine dans :data:`EXCLUSIONS_GEOGRAPHIQUES` ou finissant par ``.ca`` ;
      * motif de :data:`MOTIFS_GEOGRAPHIQUES_EXCLUS` dans le titre, le contenu
        ou l'URL normalises (minuscules, accents retires).
    """
    url = str(resultat.get("url") or resultat.get("href") or "")
    domaine = _extraire_domaine(url)
    if domaine and (domaine.endswith(".ca") or domaine == "ca"):
        return True
    if domaine and any(
        domaine == exclu or domaine.endswith("." + exclu)
        for exclu in EXCLUSIONS_GEOGRAPHIQUES
    ):
        return True
    for champ in (resultat.get("title"), resultat.get("content"),
                  resultat.get("body"), url):
        texte = _normaliser_motif(str(champ or ""))
        if texte and any(motif in texte for motif in MOTIFS_GEOGRAPHIQUES_EXCLUS):
            return True
    return False


# ---------------------------------------------------------------------------
# Tavily (prioritaire si TAVILY_API_KEY présente)
# ---------------------------------------------------------------------------
_TAVILY_API_URL = "https://api.tavily.com/search"
_TAVILY_TIMEOUT = 15


def _tavily_api_key() -> str:
    """Retourne la clé API Tavily depuis l'environnement (vide si absente).

    La clé est lue dans ``TAVILY_API_KEY`` (chargée par ``config.load_env``
    depuis ``.env``). Retourne une chaîne vide si absente ou non configurée.
    """
    return (os.environ.get("TAVILY_API_KEY") or "").strip()


def chercher_url_tavily(
    nom: str,
    ville: str | None,
    api_key: str,
    *,
    max_results: int = 5,
    timeout: int = _TAVILY_TIMEOUT,
    conn=None,
    entreprise_id: int | None = None,
) -> tuple[str | None, str | None]:
    """Recherche le site officiel d'une entreprise via l'API Tavily.

    Interroge ``POST https://api.tavily.com/search`` avec
    ``search_depth="basic"`` et ``max_results=5`` en excluant les annuaires
    et réseaux sociaux (:data:`DOMAINES_INTERDITS`) et les domaines hors France
    (:data:`EXCLUSIONS_GEOGRAPHIQUES`).

    Stratégie :
      1. Requête ``"{nom}" "{ville}" France`` (ou ``"{nom}" France`` si pas de
         ville) — l'ancrage « France » évite les homonymes canadiens.
      2. Passe 1 : premier résultat dont le domaine contient le nom
         (heuristique :func:`domaine_correspond`), hors annuaires/réseaux,
         hors France et hors :data:`DOMAINES_JAMAIS_OFFICIELS`.
      3. Passe 2 : premier résultat non bloqué (fallback), toujours hors
         :data:`DOMAINES_JAMAIS_OFFICIELS`.
      4. Garde « signature agregateur SEO » (si ``conn`` est fourni) : une
         candidate dont la racine de domaine est deja portee par
         :data:`SEUIL_ENTREPRISES_PAR_DOMAINE` entreprises de la base est
         rejetee (lecture seule, voir :func:`compter_entreprises_meme_domaine`).

    Parameters
    ----------
    nom : str
        Nom de l'entreprise (nettoyé via :func:`nettoyer_nom`).
    ville : str | None
        Ville (optionnelle, ajoutée à la requête si présente).
    api_key : str
        Clé API Tavily (``tvly-...``).
    max_results : int
        Nombre maximum de résultats (défaut 5).
    timeout : int
        Timeout HTTP en secondes (défaut 15).
    conn :
        Connexion SQLite (optionnelle) utilisee uniquement pour LIRE le nombre
        d'entreprises deja portees par la meme racine de domaine. ``None``
        desactive la garde agregateur SEO (appels unitaires sans base).
    entreprise_id : int | None
        Identifiant de l'entreprise courante, exclu du comptage precedent.

    Returns
    -------
    tuple[str | None, str | None]
        ``(url_racine, erreur)`` — ``url_racine`` est ``None`` si non trouvé.
        ``erreur`` contient un message si une exception s'est produite ; si la
        seule candidate utilisable a ete rejetee par la garde agregateur SEO,
        ``erreur`` commence par :data:`MOTIF_REJET_AGGREGAT` (motif traceable).
    """
    nom_propre = nettoyer_nom(nom)
    if not nom_propre:
        return None, "nom vide après nettoyage"
    if not api_key:
        return None, "clé API Tavily absente"

    ville_propre = (ville or "").strip()
    if ville_propre:
        query = f'"{nom_propre}" "{ville_propre}" France'
    else:
        query = f'"{nom_propre}" France'

    payload = {
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "exclude_domains": sorted(DOMAINES_INTERDITS | EXCLUSIONS_GEOGRAPHIQUES),
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(
            _TAVILY_API_URL, json=payload, headers=headers, timeout=timeout
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return None, f"tavily: {type(e).__name__}: {e}"

    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None, "tavily: réponse results non liste"

    # Motif du dernier rejet « agregateur SEO » : sert de trace quand aucune
    # candidate n'est finalement retenue (reprise dans les stats et la note).
    rejet_agregat: str | None = None

    # Passe 1 : domaine contient le nom (heuristique de pertinence).
    for r in results:
        href = r.get("url") or r.get("href") or ""
        if not href or not href.startswith(("http://", "https://")):
            continue
        if est_domaine_interdit(href):
            continue
        if _est_resultat_hors_france(r):
            continue
        racine = normaliser_url_racine(href)
        if not racine:
            continue
        domaine = _extraire_domaine(racine)
        # Garde « jamais officiel » : poubelles constatees en base, independamment
        # du score de correspondance (voir DOMAINES_JAMAIS_OFFICIELS).
        if _est_domaine_jamais_officiel(domaine):
            continue
        # Garde annuaire : une fiche d'annuaire n'est jamais le site officiel.
        if _est_domaine_annuaire(domaine):
            continue
        # Garde « signature agregateur SEO » : racine deja portee par trop
        # d'entreprises en base (lecture seule, jamais d'ecriture).
        motif = _garde_agregat(conn, racine, entreprise_id)
        if motif:
            rejet_agregat = motif
            continue
        if domaine_correspond(nom_propre, domaine):
            return racine, None

    # Passe 2 : premier résultat non bloqué (fallback).
    for r in results:
        href = r.get("url") or r.get("href") or ""
        if not href or not href.startswith(("http://", "https://")):
            continue
        if est_domaine_interdit(href):
            continue
        if _est_resultat_hors_france(r):
            continue
        racine = normaliser_url_racine(href)
        if not racine:
            continue
        domaine = _extraire_domaine(racine)
        # La passe 2 n'a aucun score de pertinence : les gardes « jamais officiel »
        # et « annuaire » sont indispensables pour ne pas rattacher tavily.com,
        # franceinfo.fr ou infoisinfo.fr a une entreprise.
        if _est_domaine_jamais_officiel(domaine) or _est_domaine_annuaire(domaine):
            continue
        motif = _garde_agregat(conn, racine, entreprise_id)
        if motif:
            rejet_agregat = motif
            continue
        return racine, None

    if rejet_agregat:
        # Seule candidate utilisable ecartee par la garde agregateur SEO : le
        # motif est remonte pour etre compte dans les rejets (pas en erreur).
        return None, rejet_agregat
    return None, "aucun résultat Tavily non bloqué"


# ---------------------------------------------------------------------------
# Recherche DuckDuckGo (repli si Tavily absent ou sans résultat)
# ---------------------------------------------------------------------------
def _rechercher_ddg_avec_backoff(
    client: Any,
    query: str,
    max_results: int = _MAX_RESULTS,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Recherche DuckDuckGo avec backoff exponentiel en cas de rate limiting.

    En cas de ``DDGSException`` (rate-limiting, timeout), réessaie après les
    délais définis dans :data:`_BACKOFF_DELAYS` (0s, 15s, 30s).

    Parameters
    ----------
    client : Any
        Instance ``DDGS`` à utiliser.
    query : str
        Requête de recherche.
    max_results : int
        Nombre de résultats à récupérer (défaut 10).

    Returns
    -------
    tuple[list[dict] | None, str | None]
        ``(results, erreur)``. Si ``results`` est ``None``, ``erreur`` contient
        le message d'erreur (après épuisement des retries). Si ``results`` est
        une liste vide, ``erreur`` est ``None`` (aucun résultat mais pas d'erreur).
    """
    derniere_erreur: str | None = None
    for delai in _BACKOFF_DELAYS:
        if delai > 0:
            logger.warning(
                "DDGSException — backoff %.0fs avant retry (requête: %s)", delai, query
            )
            time.sleep(delai)
        try:
            results = client.text(query, region="fr-fr", max_results=max_results)
            # ddgs 9.x retourne une list ; anciennes versions peuvent retourner un générateur
            if not isinstance(results, list):
                results = list(results)
            return results, None
        except RatelimitException as e:
            derniere_erreur = f"rate limit DDG: {e}"
        except TimeoutException as e:
            derniere_erreur = f"timeout DDG: {e}"
        except DDGSException as e:
            derniere_erreur = f"DDGSException: {e}"
        except Exception as e:
            derniere_erreur = f"{type(e).__name__}: {e}"
    return None, derniere_erreur


def chercher_url_officielle(
    nom: str,
    ville: str | None,
    ddgs_client: Any | None = None,
    max_results: int = _MAX_RESULTS,
    *,
    tavily_api_key: str | None = None,
    conn=None,
    entreprise_id: int | None = None,
) -> tuple[str | None, str | None]:
    """Recherche le site officiel d'une entreprise (Tavily prioritaire, DDG en repli).

    Stratégie :
      1. **Tavily** (si ``tavily_api_key`` est fourni) : interroge l'API Tavily
         (``search_depth="basic"``, ``max_results=5``, exclusion des annuaires
         et réseaux sociaux). Si Tavily trouve une URL, elle est retournée
         immédiatement.
      2. **DuckDuckGo** (repli) : si Tavily est absent, renvoie une erreur, ou
         ne trouve aucun résultat utilisable, on interroge DuckDuckGo avec
         backoff exponentiel (15s puis 30s en cas de ``DDGSException``).
         Requête principale ``"{nom}" "{ville}" France`` puis repli
          ``"{nom}" France`` (ancrage géographique systématique, comme Tavily).

    Pour chaque source (Tavily et DDG) :
      * Passe 1 : premier résultat dont le domaine contient le nom
        (heuristique :func:`domaine_correspond`), hors annuaires/réseaux,
        hors France (:func:`_est_resultat_hors_france`) et hors
        :data:`DOMAINES_JAMAIS_OFFICIELS` (:func:`_est_domaine_jamais_officiel`).
      * Passe 2 : premier résultat non bloqué (fallback), les domaines
        « jamais officiels » restant écartés.

    Parameters
    ----------
    nom : str
        Nom de l'entreprise (sera nettoyé via :func:`nettoyer_nom`).
    ville : str | None
        Ville (optionnelle, ajoutée à la requête si présente).
    ddgs_client : Any | None
        Instance ``DDGS`` à réutiliser (crée une instance si ``None``).
    max_results : int
        Nombre de résultats DDG à récupérer (défaut 10).
    tavily_api_key : str | None
        Clé API Tavily. Si fournie (non ``None`` et non vide), Tavily est
        interrogé en priorité avant DuckDuckGo.
    conn :
        Connexion SQLite transmise a la garde « signature agregateur SEO »
        (lecture seule). ``None`` desactive cette garde.
    entreprise_id : int | None
        Identifiant de l'entreprise courante, exclu du comptage de domaine.

    Returns
    -------
    tuple[str | None, str | None]
        ``(url_racine, erreur)`` — ``url_racine`` est ``None`` si non trouvé.
        ``erreur`` contient un message si une exception s'est produite ; si la
        seule candidate utilisable a ete rejetee par la garde agregateur SEO,
        ``erreur`` commence par :data:`MOTIF_REJET_AGGREGAT` (motif traceable).
    """
    # 1. Tavily prioritaire si clé présente.
    if tavily_api_key:
        url, err = chercher_url_tavily(
            nom, ville, tavily_api_key, conn=conn, entreprise_id=entreprise_id
        )
        if url:
            return url, None
        # Tavily n'a rien trouvé (ou a échoué) : on mémorise l'erreur et on
        # repli sur DuckDuckGo.
        tavily_erreur = err
    else:
        tavily_erreur = None

    # 2. DuckDuckGo (repli ou source unique si pas de clé Tavily).
    if not _DDGS_AVAILABLE:
        if tavily_erreur:
            return None, f"tavily: {tavily_erreur} | ddgs/duckduckgo_search non installé"
        return None, "ddgs/duckduckgo_search non installé"

    nom_propre = nettoyer_nom(nom)
    if not nom_propre:
        return None, "nom vide après nettoyage"

    ville_propre = (ville or "").strip()

    # Construire la liste des requêtes à essayer (principale puis simplifiée).
    # L'ancrage « France » est appliqué aux deux requêtes, comme pour Tavily :
    # indispensable sur les noms ambigus (ex. « Dole » renvoie Dole plc / Dole
    # Food, Canada, sans lui). Le nombre de requêtes DDG reste de 2 pour ne pas
    # aggraver le rate-limiting ; les filtres géographiques
    # (:func:`_est_resultat_hors_france`) restent le filet de sécurité.
    queries: list[str] = []
    if ville_propre:
        queries.append(f'"{nom_propre}" "{ville_propre}" France')
    queries.append(f'"{nom_propre}" France')  # repli simplifié (sans ville)

    client = ddgs_client if ddgs_client is not None else DDGS()
    derniere_erreur: str | None = None
    # Motif du dernier rejet « agregateur SEO » : trace remontee dans les stats
    # quand aucune autre candidate n'a pu etre retenue.
    rejet_agregat: str | None = None

    for query in queries:
        results, erreur = _rechercher_ddg_avec_backoff(client, query, max_results)
        if erreur:
            # Erreur technique (rate limit, timeout, etc.) même après backoff.
            # On mémorise l'erreur et on essaie la requête simplifiée.
            derniere_erreur = erreur
            continue
        if not results:
            # Aucun résultat : on essaie la requête simplifiée.
            continue

        # Passe 1 : préférer les résultats dont le domaine contient le nom
        for result in results:
            href = result.get("href", "")
            if not href or not href.startswith(("http://", "https://")):
                continue
            if est_domaine_interdit(href):
                continue
            if _est_resultat_hors_france(result):
                continue
            racine = normaliser_url_racine(href)
            if not racine:
                continue
            domaine = _extraire_domaine(racine)
            # Garde « jamais officiel » (voir DOMAINES_JAMAIS_OFFICIELS).
            if _est_domaine_jamais_officiel(domaine):
                continue
            # Garde annuaire (voir DOMAINES_ANNUAIRES).
            if _est_domaine_annuaire(domaine):
                continue
            # Garde « signature agregateur SEO » : racine deja portee par trop
            # d'entreprises en base (lecture seule, jamais d'ecriture).
            motif = _garde_agregat(conn, racine, entreprise_id)
            if motif:
                rejet_agregat = motif
                continue
            if domaine_correspond(nom_propre, domaine):
                return racine, None

        # Passe 2 : fallback — premier résultat non bloqué
        for result in results:
            href = result.get("href", "")
            if not href or not href.startswith(("http://", "https://")):
                continue
            if est_domaine_interdit(href):
                continue
            if _est_resultat_hors_france(result):
                continue
            racine = normaliser_url_racine(href)
            if not racine:
                continue
            domaine = _extraire_domaine(racine)
            # Sans score de pertinence ici : les gardes « jamais officiel » et
            # « annuaire » filtrent les poubelles que le nom de l'entreprise ne
            # permet pas d'écarter.
            if _est_domaine_jamais_officiel(domaine) or _est_domaine_annuaire(domaine):
                continue
            motif = _garde_agregat(conn, racine, entreprise_id)
            if motif:
                rejet_agregat = motif
                continue
            return racine, None

    # Candidate ecartee par la garde agregateur SEO : le motif est remonte tel
    # quel quand aucune erreur technique ne vient le masquer.
    if rejet_agregat and not derniere_erreur and not tavily_erreur:
        return None, rejet_agregat

    # DDG n'a rien trouvé : on combine l'erreur DDG avec l'erreur Tavily (s'il y en a).
    if derniere_erreur and tavily_erreur:
        return None, f"tavily: {tavily_erreur} | ddg: {derniere_erreur}"
    if derniere_erreur:
        return None, derniere_erreur
    if tavily_erreur:
        return None, f"tavily: {tavily_erreur} | ddg: aucun résultat non bloqué"
    return None, "aucun résultat non bloqué"


# ---------------------------------------------------------------------------
# Accès base de données
# ---------------------------------------------------------------------------
def entreprises_sans_url(
    conn,
    limit: int,
    *,
    retry: bool = False,
) -> list[dict[str, Any]]:
    """Récupère les entreprises sans ``site_url`` avec un prospect actif.

    Sont sélectionnées les entreprises dont ``site_url`` est vide (``NULL`` ou
    chaîne vide/blancs) et dont le prospect est en statut :

      * ``NOUVEAU`` (par défaut) ;
      * ``A_CRAWLER`` (par défaut) — prospects repêchés ``REFUSE -> A_CRAWLER``
        sans site connu : le crawl les ignorerait (``IGNORE_SITE_VIDE``), il
        faut donc d'abord leur trouver une URL ;
      * ``URL_NON_TROUVEE`` uniquement si ``retry=True``.

    Les autres statuts (``REFUSE``, ``ENVOYE``, ``CRAWLE``, etc.) sont ignorés
    pour ne pas retraiter des prospects déjà traités.

    Les entreprises sont ordonnées par ``id`` croissant.

    Parameters
    ----------
    conn :
        Connexion SQLite active.
    limit : int
        Nombre maximum d'entreprises à retourner.
    retry : bool
        Si ``True``, inclut aussi les prospects ``URL_NON_TROUVEE``.

    Returns
    -------
    list[dict]
        Liste de dicts avec les clés ``id``, ``nom``, ``ville``,
        ``code_postal``, ``departement``, ``prospect_id``, ``statut``.
    """
    if retry:
        statuts = (STATUT_NOUVEAU, STATUT_A_CRAWLER, STATUT_URL_NON_TROUVEE)
    else:
        statuts = (STATUT_NOUVEAU, STATUT_A_CRAWLER)
    placeholders = ",".join("?" * len(statuts))
    rows = conn.execute(
        f"""
        SELECT e.id           AS id,
               e.nom          AS nom,
               e.ville        AS ville,
               e.code_postal  AS code_postal,
               e.departement  AS departement,
               p.id           AS prospect_id,
               p.statut       AS statut
        FROM entreprises e
        JOIN prospects p ON p.entreprise_id = e.id
        WHERE COALESCE(TRIM(e.site_url), '') = ''
          AND p.statut IN ({placeholders})
        ORDER BY e.id
        LIMIT ?
        """,
        (*statuts, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def mettre_a_jour_url(conn, entreprise_id: int, url: str, commit: bool = True) -> None:
    """Met à jour ``entreprises.site_url`` pour une entreprise donnée."""
    conn.execute(
        "UPDATE entreprises SET site_url = ?, updated_at = datetime('now') WHERE id = ?",
        (url, entreprise_id),
    )
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------
def run_find_urls(limit: int = 10, *, retry: bool = False) -> dict[str, Any]:
    """Enrichit les ``entreprises.site_url`` vides via Tavily (prioritaire) puis DuckDuckGo.

    Sélectionne les entreprises sans ``site_url`` (``NULL`` ou chaîne vide) dont
    le prospect est en statut ``NOUVEAU`` ou ``A_CRAWLER`` (par défaut) ou
    ``URL_NON_TROUVEE`` (avec ``retry=True``), recherche leur site officiel via
    Tavily puis DuckDuckGo (repli), et met à jour la base.

    * Si l'URL est trouvée : ``entreprises.site_url`` est mis à jour. Si le
      prospect était en ``URL_NON_TROUVEE`` (``--retry``), il repasse en
      ``NOUVEAU`` (transition ``URL_NON_TROUVEE -> NOUVEAU``). Un prospect
      ``A_CRAWLER`` n'a aucune transition : il est déjà prêt à être crawlé,
      il ne lui manquait que le site.
    * Si l'URL n'est pas trouvée : le prospect ``NOUVEAU`` passe en
      ``URL_NON_TROUVEE`` (transition ``NOUVEAU -> URL_NON_TROUVEE``) pour ne
      pas être retraité inutilement par le crawl ni par un prochain
      ``find_urls`` sans ``--retry``. Un prospect ``A_CRAWLER`` reste en
      ``A_CRAWLER`` (transition non autorisée par la machine à états et le
      crawl le recale sans transition, ``IGNORE_SITE_VIDE``) : il sera
      re-sélectionné au prochain ``find_urls``.
    * Pause aléatoire de 3.5 à 6.0 secondes entre chaque recherche.
    * Backoff exponentiel (15s puis 30s) en cas de ``DDGSException``.
    * Repli sur la requête simplifiée ``"nom" France`` (sans la ville) si la
      requête ``"nom" "ville" France`` ne renvoie aucun résultat.
    * Garde « signature agregateur SEO » : une candidate dont la racine de
      domaine est déjà portée par :data:`SEUIL_ENTREPRISES_PAR_DOMAINE`
      entreprises de la base est rejetée (compteur ``rejets_agregat``, motif
      consigné dans la note du prospect). Contrôle en lecture seule : aucune
      écriture en base, la candidate n'est simplement pas retenue.

    Parameters
    ----------
    limit : int
        Nombre maximum d'entreprises à traiter.
    retry : bool
        Si ``True``, inclut aussi les prospects ``URL_NON_TROUVEE`` (pour
        réessayer la recherche d'URL). Par défaut, les prospects ``NOUVEAU``
        et ``A_CRAWLER`` sans site sont traités.

    Returns
    -------
    dict
        Statistiques : ``traitees``, ``trouvees``, ``non_trouvees``,
        ``erreurs``, ``url_non_trouvee``, ``url_retrouvee``,
        ``site_renseigne``, ``rejets_agregat``, ``detail``.
    """
    cfg = get_config()
    init_db(cfg.db_path)  # idempotent : garantit tables + index
    conn = connect(cfg.db_path)

    stats: dict[str, Any] = {
        "traitees": 0,
        "trouvees": 0,
        "non_trouvees": 0,
        "erreurs": 0,
        "url_non_trouvee": 0,
        "url_retrouvee": 0,
        "site_renseigne": 0,
        "rejets_agregat": 0,
        "detail": [],
    }

    rows = entreprises_sans_url(conn, limit, retry=retry)
    if not rows:
        if retry:
            console.print(
                "[yellow]Aucune entreprise à enrichir : aucune entreprise sans "
                "site_url avec prospect NOUVEAU, A_CRAWLER ou URL_NON_TROUVEE.[/yellow]"
            )
        else:
            console.print(
                "[yellow]Aucune entreprise à enrichir : aucune entreprise sans "
                "site_url avec prospect NOUVEAU ou A_CRAWLER.[/yellow]\n"
                "[dim]Astuce : utilisez --retry pour inclure les prospects "
                "URL_NON_TROUVEE.[/dim]"
            )
        conn.close()
        return stats

    # Clé API Tavily (prioritaire si présente dans l'environnement/.env).
    # On privilégie cfg.env.tavily_api_key (chargé par config.load_env via
    # load_dotenv), avec repli sur os.environ direct (robustesse pour les tests).
    tavily_key = cfg.env.tavily_api_key or _tavily_api_key()
    tavily_actif = bool(tavily_key)

    # DuckDuckGo est requis en repli : si ni Tavily ni DDG ne sont disponibles,
    # on ne peut rien faire.
    if not tavily_actif and not _DDGS_AVAILABLE:
        console.print(
            "[red]Aucune source de recherche disponible : TAVILY_API_KEY absente "
            "et le paquet 'ddgs' (ou 'duckduckgo_search') n'est pas installé.\n"
            "Installez ddgs (pip install ddgs) ou configurez TAVILY_API_KEY dans .env.[/red]"
        )
        conn.close()
        raise typer.Exit(code=1)

    mode_str = (
        "NOUVEAU + A_CRAWLER + URL_NON_TROUVEE (--retry)"
        if retry
        else "NOUVEAU + A_CRAWLER (sans site)"
    )
    moteur_str = "Tavily (prioritaire) + DuckDuckGo (repli)" if tavily_actif else "DuckDuckGo"
    console.print(
        f"\n[bold cyan]Enrichissement site_url[/bold cyan] — "
        f"{len(rows)} entreprise(s) — {moteur_str}\n"
        f"  Statuts sélectionnés : {mode_str}\n"
        f"  Requête : \"nom\" \"ville\" France (repli : \"nom\" France)\n"
        f"  Backoff DDG : {', '.join(str(int(d)) + 's' for d in _BACKOFF_DELAYS[1:])} "
        f"en cas de DDGSException\n"
        f"  Domaines exclus : {len(DOMAINES_INTERDITS)} annuaires/réseaux\n"
    )
    if tavily_actif:
        console.print(
            f"  [dim]Tavily : POST {_TAVILY_API_URL} (search_depth=basic, "
            f"max_results=5, exclude_domains={len(DOMAINES_INTERDITS)})[/dim]"
        )
    if not _DDGS_AVAILABLE:
        console.print(
            "  [yellow]ddgs/duckduckgo_search non installé — repli DuckDuckGo "
            "indisponible (Tavily utilisé seul).[/yellow]"
        )

    # Une seule instance DDGS réutilisée pour toutes les recherches (repli).
    # Créée uniquement si DDG est disponible (Tavily peut être utilisé seul).
    ddgs_client: Any | None = None
    if _DDGS_AVAILABLE:
        try:
            ddgs_client = DDGS()
        except Exception as e:
            if not tavily_actif:
                console.print(f"[red]Impossible d'initialiser DDGS : {e}[/red]")
                conn.close()
                raise typer.Exit(code=1)
            # Tavily actif : DDG indisponible n'est pas bloquant, on logge.
            console.print(
                f"  [yellow]DDGS indisponible ({e}) — Tavily utilisé seul.[/yellow]"
            )

    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=False,
        ) as progress:
            task = progress.add_task("[green]URLs trouvées", total=len(rows))

            for i, row in enumerate(rows):
                entreprise_id = row["id"]
                prospect_id = row["prospect_id"]
                statut_initial = row["statut"]
                nom = row["nom"] or ""
                ville = row["ville"] or ""
                nom_court = nettoyer_nom(nom)

                label = nom_court[:40] if nom_court else f"#{entreprise_id}"
                ville_court = ville[:20] if ville else "(sans ville)"
                # Reflète la requête réellement envoyée (ancrage « France »).
                query_display = f'"{nom_court}" "{ville_court}" France' if ville_court else f'"{nom_court}" France'

                url, erreur = chercher_url_officielle(
                    nom,
                    ville,
                    ddgs_client=ddgs_client,
                    tavily_api_key=tavily_key,
                    conn=conn,
                    entreprise_id=entreprise_id,
                )

                if url:
                    mettre_a_jour_url(conn, entreprise_id, url, commit=False)
                    # Si le prospect était en URL_NON_TROUVEE (--retry), le
                    # remettre en NOUVEAU pour que le crawl le prenne en charge.
                    if statut_initial == STATUT_URL_NON_TROUVEE:
                        try:
                            transition(
                                conn,
                                prospect_id,
                                STATUT_NOUVEAU,
                                note="URL retrouvée via find_urls (--retry)",
                                commit=False,
                            )
                            stats["url_retrouvee"] += 1
                        except ValueError as e:
                            logger.warning(
                                "Transition URL_NON_TROUVEE -> NOUVEAU échouée "
                                "pour le prospect #%s : %s",
                                prospect_id,
                                e,
                            )
                    elif statut_initial == STATUT_A_CRAWLER:
                        # Prospect repêché REFUSE -> A_CRAWLER sans site : il ne
                        # lui manquait que l'URL. Le statut est déjà prêt pour le
                        # crawl, donc aucune transition n'est émise (le statut ne
                        # change jamais en dehors de prospection.db.transition()).
                        stats["site_renseigne"] += 1
                        logger.info(
                            "Site renseigné pour le prospect #%s (%s) : %s",
                            prospect_id,
                            STATUT_A_CRAWLER,
                            url,
                        )
                    conn.commit()
                    stats["trouvees"] += 1
                    marque = (
                        f" [{STATUT_A_CRAWLER}]"
                        if statut_initial == STATUT_A_CRAWLER
                        else ""
                    )
                    progress.console.print(
                        f"  [green]OK  [/green] #{entreprise_id} {label:<40} "
                        f"{ville_court:<20} -> {url}{marque}"
                    )
                    stats["detail"].append(
                        {
                            "entreprise_id": entreprise_id,
                            "nom": nom,
                            "ville": ville,
                            "url": url,
                            "statut": "TROUVE",
                            "erreur": None,
                            "query": query_display,
                        }
                    )
                elif _est_rejet_agregat(erreur):
                    # Candidate ecartee par la garde « signature agregateur SEO » :
                    # meme categorie de rejet que les annuaires (``non_trouvees``),
                    # avec un compteur propre pour rester traçable. Ce n'est JAMAIS
                    # une erreur technique et aucune URL n'est ecrite (lecture seule) :
                    # le motif est consigne dans la note du prospect.
                    stats["rejets_agregat"] += 1
                    statut_apres = statut_initial
                    if statut_initial == STATUT_NOUVEAU:
                        try:
                            transition(
                                conn,
                                prospect_id,
                                STATUT_URL_NON_TROUVEE,
                                note=erreur,
                                commit=False,
                            )
                            stats["url_non_trouvee"] += 1
                            statut_apres = STATUT_URL_NON_TROUVEE
                        except ValueError as e:
                            logger.warning(
                                "Transition NOUVEAU -> URL_NON_TROUVEE échouée "
                                "pour le prospect #%s : %s",
                                prospect_id,
                                e,
                            )
                    conn.commit()
                    stats["non_trouvees"] += 1
                    progress.console.print(
                        f"  [magenta]FILTRE[/magenta] #{entreprise_id} {label:<40} "
                        f"{ville_court:<20} : {erreur} [{statut_apres}]"
                    )
                    stats["detail"].append(
                        {
                            "entreprise_id": entreprise_id,
                            "nom": nom,
                            "ville": ville,
                            "url": None,
                            "statut": "REJET_AGGREGAT",
                            "erreur": erreur,
                            "query": query_display,
                        }
                    )
                elif erreur and "aucun résultat" not in erreur and "non bloqué" not in erreur:
                    # Erreur technique (rate limit, timeout, etc.) même après backoff
                    stats["erreurs"] += 1
                    progress.console.print(
                        f"  [red]ERR [/red] #{entreprise_id} {label:<40} "
                        f"{ville_court:<20} : {erreur}"
                    )
                    stats["detail"].append(
                        {
                            "entreprise_id": entreprise_id,
                            "nom": nom,
                            "ville": ville,
                            "url": None,
                            "statut": "ERREUR",
                            "erreur": erreur,
                            "query": query_display,
                        }
                    )
                else:
                    # Aucun résultat ou tous bloqués : passer en URL_NON_TROUVEE
                    # si le prospect est en NOUVEAU (pour ne pas retraiter).
                    # Un prospect A_CRAWLER reste en A_CRAWLER (transition
                    # A_CRAWLER -> URL_NON_TROUVEE non autorisée) : le crawl le
                    # recale sans transition (IGNORE_SITE_VIDE), il sera donc
                    # re-sélectionné au prochain run de find_urls.
                    statut_apres = statut_initial
                    if statut_initial == STATUT_NOUVEAU:
                        try:
                            transition(
                                conn,
                                prospect_id,
                                STATUT_URL_NON_TROUVEE,
                                note=erreur or "aucune URL officielle trouvée",
                                commit=False,
                            )
                            stats["url_non_trouvee"] += 1
                            statut_apres = STATUT_URL_NON_TROUVEE
                        except ValueError as e:
                            logger.warning(
                                "Transition NOUVEAU -> URL_NON_TROUVEE échouée "
                                "pour le prospect #%s : %s",
                                prospect_id,
                                e,
                            )
                    conn.commit()
                    stats["non_trouvees"] += 1
                    progress.console.print(
                        f"  [yellow]--  [/yellow] #{entreprise_id} {label:<40} "
                        f"{ville_court:<20} (aucune URL officielle trouvée) "
                        f"[{statut_apres}]"
                    )
                    stats["detail"].append(
                        {
                            "entreprise_id": entreprise_id,
                            "nom": nom,
                            "ville": ville,
                            "url": None,
                            "statut": "NON_TROUVE",
                            "erreur": erreur,
                            "query": query_display,
                        }
                    )

                stats["traitees"] += 1
                progress.advance(task, 1)

                # Pause aléatoire 3.5-6.0s entre chaque recherche (sauf après la dernière).
                # Skip si Tavily a trouvé l'URL (DDG non appelé) — Tavily est une API
                # payante avec quota, pas besoin de politesse DDG.
                if i < len(rows) - 1 and not (tavily_actif and url):
                    time.sleep(random.uniform(_PAUSE_MIN, _PAUSE_MAX))
    finally:
        conn.close()

    _afficher_resume(stats)
    return stats


def _afficher_resume(stats: dict[str, Any]) -> None:
    """Affiche un tableau récapitulatif rich en fin d'enrichissement."""
    table = Table(title="Enrichissement site_url — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Entreprises traitées", str(stats["traitees"]))
    table.add_row("URLs trouvées", str(stats["trouvees"]))
    table.add_row("Non trouvées", str(stats["non_trouvees"]))
    table.add_row("URL non trouvée (→ URL_NON_TROUVEE)", str(stats["url_non_trouvee"]))
    table.add_row("URL retrouvée (→ NOUVEAU)", str(stats["url_retrouvee"]))
    table.add_row("Site renseigné (prospect A_CRAWLER)", str(stats.get("site_renseigne", 0)))
    table.add_row(
        "Rejets « agregateur SEO » (domaine deja partage)",
        str(stats.get("rejets_agregat", 0)),
    )
    table.add_row("Erreurs", str(stats["erreurs"]))

    console.print()
    console.print(table)

    # Détail par entreprise
    detail = stats.get("detail", [])
    if detail:
        t2 = Table(title="Détail par entreprise", show_lines=False)
        t2.add_column("ID", style="cyan", justify="right")
        t2.add_column("Entreprise", style="white")
        t2.add_column("Ville", style="dim")
        t2.add_column("Statut", style="yellow")
        t2.add_column("URL", style="green")
        for d in detail:
            couleur = {
                "TROUVE": "green",
                "NON_TROUVE": "yellow",
                "ERREUR": "red",
                "REJET_AGGREGAT": "magenta",
            }.get(d["statut"], "white")
            t2.add_row(
                str(d["entreprise_id"]),
                (d["nom"] or "")[:35],
                (d["ville"] or "")[:20],
                f"[{couleur}]{d['statut']}[/{couleur}]",
                d.get("url") or "—",
            )
        console.print(t2)

    console.print()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Enrichissement des URLs d'entreprises via Tavily (prioritaire) puis DuckDuckGo (repli).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre maximum d'entreprises sans site_url à traiter.",
    ),
    retry: bool = typer.Option(
        False,
        "--retry",
        help="Inclut les prospects URL_NON_TROUVEE (en plus des NOUVEAU et des "
        "A_CRAWLER sans site). Utile pour réessayer la recherche d'URL après un échec.",
    ),
) -> None:
    """Recherche les sites officiels via Tavily (prioritaire) puis DuckDuckGo (repli).

    Si ``TAVILY_API_KEY`` est définie dans ``.env``, Tavily est interrogé en
    priorité (``POST https://api.tavily.com/search``, ``search_depth="basic"``,
    ``max_results=5``). DuckDuckGo n'est utilisé qu'en repli (clé absente ou
    Tavily sans résultat).

    Par défaut, traite les prospects en statut NOUVEAU ainsi que les prospects
    A_CRAWLER sans site (repêchés REFUSE -> A_CRAWLER), dont site_url est vide.
    Les prospects REFUSE, ENVOYE, etc. sont ignorés pour éviter de retraiter
    des entreprises déjà traitées.

    Avec --retry, inclut aussi les prospects URL_NON_TROUVEE (ceux pour
    lesquels find_urls n'avait pas trouvé d'URL lors d'un précédent run).
    """
    stats = run_find_urls(limit=limit, retry=retry)

    if stats["traitees"] == 0:
        raise typer.Exit(code=0)

    console.print(
        f"\n[bold green]{stats['trouvees']} URL(s) trouvée(s)[/bold green] "
        f"({stats['traitees']} traitée(s), "
        f"{stats['non_trouvees']} non trouvée(s), "
        f"{stats['erreurs']} erreur(s))."
    )
    if stats["url_non_trouvee"] > 0:
        console.print(
            f"[yellow]{stats['url_non_trouvee']} prospect(s) passé(s) en "
            f"URL_NON_TROUVEE (relancez avec --retry pour réessayer).[/yellow]"
        )
    if stats["url_retrouvee"] > 0:
        console.print(
            f"[cyan]{stats['url_retrouvee']} prospect(s) URL_NON_TROUVEE remis en "
            f"NOUVEAU (URL retrouvée).[/cyan]"
        )
    if stats.get("site_renseigne", 0) > 0:
        console.print(
            f"[cyan]{stats['site_renseigne']} prospect(s) {STATUT_A_CRAWLER} ont reçu "
            f"un site (prêts à crawler, statut inchangé).[/cyan]"
        )
    if stats.get("rejets_agregat", 0) > 0:
        console.print(
            f"[magenta]{stats['rejets_agregat']} candidate(s) filtrée(s) : domaine "
            f"déjà porté par {SEUIL_ENTREPRISES_PAR_DOMAINE} entreprises ou plus "
            "(signature agregateur SEO).[/magenta]"
        )

    if stats["erreurs"] > 0 and stats["trouvees"] == 0:
        raise typer.Exit(code=1)


def main() -> None:
    """Point d'entrée pour ``python -m prospection.sourcing.find_urls``."""
    app()


if __name__ == "__main__":
    main()
