"""Source La Bonne Alternance (LBA) — offres d'apprentissage par code ROME.

L'API LBA nécessite un jeton d'accès (``LBA_API_KEY`` dans ``.env``). Si la
clé est absente, ce module affiche un message d'information et **passe
proprement sans bloquer le pipeline** : aucune requête réseau n'est effectuée.

Avec la clé, le module interroge l'API historique
``https://api.apprentissage.beta.gouv.fr`` (endpoint
``GET /catalogue/v1/offers/search``, paramètres ``rome_codes``,
``department_ids``, ``page``, ``per_page``), sauvegarde chaque page JSON brute
dans ``data/sources/bonne_alternance/``, applique un retry ``tenacity`` et
insère les entreprises sans doublon via le point d'entrée unique
:func:`prospection.db.inserer_prospect_radar` (clé de dédoublonnage
``lba:<id_offre>``).

⚠ MIGRATION EN COURS VERS INSERJEUNE : le domaine historique renvoie
actuellement du **HTML** (portail Next.js) sur ces chemins et l'API cible
``api.inserjeune.beta.gouv.fr`` n'est pas résoluble depuis ce poste. Le
connecteur est donc défensif :

* la base est surchargeable par la variable d'environnement ``LBA_BASE_URL``
  (défaut : :data:`API_BASE_DEFAUT`) et le chemin d'endpoint reste la constante
  :data:`ENDPOINT` ;
* une réponse non-JSON (HTML) ou un statut HTTP >= 400 produit un simple
  ``logger.warning`` et un statut ``erreur_api`` : **aucune exception** ne
  remonte jamais jusqu'au pipeline.

CLI Typer :
    python -m prospection.sourcing.bonne_alternance --limit 10
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import requests
import typer
from rich.console import Console
from rich.table import Table
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from prospection.config import get_config, load_env
from prospection.db import connect, init_db, inserer_prospect_radar, normaliser_domaine

console = Console()
logger = logging.getLogger("prospection.sourcing.bonne_alternance")

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
SOURCE_NAME = "bonne_alternance"

# ROME visés (études / informatique / maintenance informatique) : format
# exigé par l'API, ``^[A-Z]\d{4}$``.
ROME_CODES: tuple[str, ...] = ("M1805", "M1802", "M1806")

# Départements de la zone (surchargeables par ``config.geographie.departements``,
# qui contient exactement ces cinq codes dans config.toml).
DEPARTEMENTS: tuple[str, ...] = ("21", "25", "39", "70", "90")

API_BASE_DEFAUT = "https://api.apprentissage.beta.gouv.fr"
# Base résolue à l'import (``LBA_BASE_URL`` permet de basculer sur InserJeune
# sans toucher au code) ; relue à chaque run via :func:`get_api_base`.
API_BASE = (os.environ.get("LBA_BASE_URL") or "").strip() or API_BASE_DEFAUT
ENDPOINT = "/catalogue/v1/offers/search"

PER_PAGE = 25
TIMEOUT_SEC = 30

# Garde anti-boucle infinie : nombre maximum de pages téléchargées par run.
MAX_PAGES = 40

_USER_AGENT = "prospection-stage/0.1 (la-bonne-alternance.beta.gouv.fr)"

# Clés de normalisation défensive : le schéma exact des offres varie entre les
# versions de l'API (anglais / français, champs imbriqués).
_CLES_NOM_ENTREPRISE: tuple[str, ...] = ("name", "nom", "raison_sociale", "denomination")
_CLES_TITRE_OFFRE: tuple[str, ...] = ("title", "titre", "intitule", "job_title", "name")
_CLES_VILLE: tuple[str, ...] = ("city", "ville", "commune")
_CLES_CODE_POSTAL: tuple[str, ...] = ("postal_code", "code_postal", "zip")
_CLES_DEPARTEMENT: tuple[str, ...] = ("department", "department_code", "departement")
_CLES_SITE: tuple[str, ...] = ("url", "website", "site_url", "site")
_CLES_SIRET: tuple[str, ...] = ("siret", "siren")
# Dictionnaires imbriqués où l'API peut loger les coordonnées de l'entreprise.
_CLES_IMBRIQUEES: tuple[str, ...] = ("location", "localisation", "address", "adresse")


# ---------------------------------------------------------------------------
# Vérification de la clé API
# ---------------------------------------------------------------------------
def has_lba_key() -> bool:
    """Retourne ``True`` si ``LBA_API_KEY`` est présente et non vide dans l'env."""
    # S'assurer que .env est chargé dans os.environ.
    load_env()
    key = os.environ.get("LBA_API_KEY", "").strip()
    return bool(key)


def get_lba_key() -> str | None:
    """Retourne la clé LBA ou ``None`` si absente."""
    load_env()
    key = os.environ.get("LBA_API_KEY", "").strip()
    return key or None


# ---------------------------------------------------------------------------
# Base API et paramètres de collecte
# ---------------------------------------------------------------------------
def get_api_base() -> str:
    """Retourne la base API : ``LBA_BASE_URL`` sinon :data:`API_BASE_DEFAUT`.

    Relu à chaque run : ``LBA_BASE_URL`` peut être injectée après l'import
    (``.env`` rechargé, bascule vers InserJeune).
    """
    load_env()
    return (os.environ.get("LBA_BASE_URL") or "").strip() or API_BASE


def url_recherche() -> str:
    """URL complète de recherche : base + :data:`ENDPOINT`."""
    return f"{get_api_base().rstrip('/')}{ENDPOINT}"


def departements_actifs(cfg: Any | None = None) -> tuple[str, ...]:
    """Départements ciblés : ``config.geographie.departements`` sinon le défaut."""
    cfg = cfg if cfg is not None else get_config()
    bruts = getattr(getattr(cfg, "geographie", None), "departements", ()) or ()
    propres = tuple(str(dep).strip() for dep in bruts if str(dep).strip())
    return propres or DEPARTEMENTS


def _entetes(key: str) -> dict[str, str]:
    """En-têtes de requête LBA : ``Authorization: Bearer`` seulement si clé."""
    entetes = {"Accept": "application/json", "User-Agent": _USER_AGENT}
    if key:
        entetes["Authorization"] = f"Bearer {key}"
    return entetes


# ---------------------------------------------------------------------------
# Fetch HTTP avec retry tenacity (le statut HTTP n'est JAMAIS levé ici)
# ---------------------------------------------------------------------------
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=retry_if_exception_type((requests.RequestException,)),
    reraise=True,
    before_sleep=before_sleep_log(logger, logging.WARNING),
)
def fetch_page(
    session: requests.Session,
    url: str,
    key: str,
    page: int,
    rome_codes: tuple[str, ...] = ROME_CODES,
    departements: tuple[str, ...] = DEPARTEMENTS,
    per_page: int = PER_PAGE,
) -> requests.Response:
    """Interroge l'API LBA pour une page donnée. Retourne la réponse brute.

    Le retry ne couvre que les erreurs réseau (:class:`requests.RequestException`).
    Un statut HTTP >= 400 n'est **pas** transformé en exception : c'est l'appelant
    qui le classe en ``erreur_api`` (inutile de retenter trois fois un 401).

    Parameters
    ----------
    url :
        URL complète de recherche (base + :data:`ENDPOINT`).
    key :
        Jeton ``LBA_API_KEY`` (en-tête ``Authorization: Bearer``).
    page :
        Numéro de page (commence à 1).
    rome_codes :
        Codes ROME demandés (paramètre ``rome_codes``, séparés par virgules).
    departements :
        Codes département (paramètre ``department_ids``, séparés par virgules).
    per_page :
        Résultats par page (défaut :data:`PER_PAGE`).
    """
    params = {
        "rome_codes": ",".join(rome_codes),
        "department_ids": ",".join(departements),
        "page": page,
        "per_page": per_page,
    }
    return session.get(url, params=params, headers=_entetes(key), timeout=TIMEOUT_SEC)


# ---------------------------------------------------------------------------
# Lecture défensive de la réponse (HTML / JSON / erreur HTTP)
# ---------------------------------------------------------------------------
def _content_type(resp: Any) -> str:
    """Content-Type de la réponse, en minuscules (vide si en-tête absent)."""
    entetes = getattr(resp, "headers", None) or {}
    try:
        return str(entetes.get("Content-Type") or "").lower()
    except AttributeError:
        return ""


def lire_payload(resp: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Extrait le payload JSON d'une réponse. Ne lève jamais : ``(payload, erreur)``.

    Trois cas d'erreur, tous convertis en message lisible :
      * statut HTTP >= 400 (jeton refusé, endpoint supprimé...) ;
      * Content-Type non JSON (le portail Next.js renvoie du ``text/html``) ;
      * ``json.JSONDecodeError`` quand le corps n'est pas du JSON malgré un
        Content-Type plausible.
    """
    statut = int(getattr(resp, "status_code", 0) or 0)
    if statut >= 400:
        return None, f"HTTP {statut} de l'API LBA (jeton refusé ou endpoint absent)"

    ctype = _content_type(resp)
    if ctype and "json" not in ctype:
        return None, (
            f"reponse non JSON (Content-Type: {ctype.split(';')[0].strip()}) — "
            f"le portail LBA a probablement migre vers InserJeune "
            f"(api.inserjeune.beta.gouv.fr) : renseignez LBA_BASE_URL"
        )

    try:
        payload = resp.json()
    except ValueError as exc:  # requests.exceptions.JSONDecodeError = ValueError
        return None, (
            f"reponse non JSON ({type(exc).__name__}) sur {get_api_base()} — "
            f"API LBA indisponible, migration vers InserJeune en cours"
        )

    if not isinstance(payload, dict):
        return None, f"payload JSON inattendu ({type(payload).__name__} attendu objet)"
    return payload, None


# ---------------------------------------------------------------------------
# Sauvegarde JSON brute (modèle api_gouv)
# ---------------------------------------------------------------------------
def sauvegarder_page(
    payload: dict[str, Any],
    sources_dir: Path,
    rome_slug: str,
    page: int,
) -> Path:
    """Sauvegarde le payload JSON brut dans ``data/sources/bonne_alternance/``.

    Nom de fichier : ``page_{rome}_{page}.json`` (``rome_slug`` = codes ROME
    joins par ``-``, ex. ``M1805-M1802-M1806``). Retourne le chemin écrit.
    """
    sources_dir.mkdir(parents=True, exist_ok=True)
    chemin = sources_dir / f"page_{rome_slug}_{page}.json"
    with chemin.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return chemin


# ---------------------------------------------------------------------------
# Normalisation défensive d'une offre
# ---------------------------------------------------------------------------
def _lire_champ(cles: tuple[str, ...], *dictionnaires: Any) -> str | None:
    """Retourne la première valeur non vide trouvée pour ``cles`` (None sinon)."""
    for dictionnaire in dictionnaires:
        if not isinstance(dictionnaire, dict):
            continue
        for cle in cles:
            valeur = dictionnaire.get(cle)
            if valeur is None or isinstance(valeur, (dict, list)):
                continue
            texte = str(valeur).strip()
            if texte:
                return texte
    return None


def _dictionnaires_imbriques(*dictionnaires: Any) -> list[dict[str, Any]]:
    """Récupère les sous-dicts de localisation (``location`` / ``adresse`` ...)."""
    supplement: list[dict[str, Any]] = []
    for dictionnaire in dictionnaires:
        if not isinstance(dictionnaire, dict):
            continue
        for cle in _CLES_IMBRIQUEES:
            valeur = dictionnaire.get(cle)
            if isinstance(valeur, dict):
                supplement.append(valeur)
    return supplement


def _nettoyer_siret(valeur: Any) -> str | None:
    """Ne garde que les chiffres d'un SIRET (None si trop court pour être crédible)."""
    chiffres = re.sub(r"\D", "", str(valeur or ""))
    return chiffres if len(chiffres) >= 9 else None


def _site_url_propre(valeur: Any) -> str | None:
    """Site web de l'entreprise : ``https://<domaine normalise>`` ou ``None``.

    Un lien sans domaine exploitable (plateforme d'offres, valeur ``#``, champ
    vide) est rejeté : sans domaine, ni crawl ni recherche d'e-mail ne sont
    possibles.
    """
    brute = str(valeur or "").strip()
    if not brute:
        return None
    domaine = normaliser_domaine(brute)
    if not domaine or "." not in domaine:
        return None
    return f"https://{domaine}"


def _normaliser_offre(offre: Any) -> dict[str, Any] | None:
    """Normalise une offre LBA vers les champs attendus par ``entreprises``.

    Le schéma exact de l'API varie (anglais / français, champs imbriqués) :
    chaque lecture est défensive. Retourne ``None`` si l'offre n'est pas
    exploitable (pas d'identifiant stable **et** pas de SIRET, ou pas de nom).

    Returns
    -------
    dict | None
        ``nom``, ``source_key``, ``siret``, ``site_url``, ``ville``,
        ``code_postal``, ``departement``, ``json_raw``.
    """
    if not isinstance(offre, dict):
        return None

    entreprise = offre.get("entreprise")
    if not isinstance(entreprise, dict):
        entreprise = offre.get("company") if isinstance(offre.get("company"), dict) else {}
    sources = (entreprise, offre, *_dictionnaires_imbriques(entreprise, offre))

    # Clé de dédoublonnage stable : identifiant de l'offre, sinon le SIRET.
    identifiant = offre.get("id") or offre.get("_id") or offre.get("id_offre")
    cle = str(identifiant).strip() if identifiant not in (None, "") else ""
    siret = _nettoyer_siret(_lire_champ(_CLES_SIRET, entreprise, offre))
    if cle:
        source_key = f"lba:{cle}"
    elif siret:
        source_key = f"lba:siret:{siret}"
    else:
        logger.debug("Offre LBA sans identifiant ni SIRET : ignoree")
        return None

    nom = _lire_champ(_CLES_NOM_ENTREPRISE, entreprise) or _lire_champ(_CLES_TITRE_OFFRE, offre)
    if not nom:
        logger.debug("Offre LBA %s sans nom d'entreprise : ignoree", source_key)
        return None

    return {
        "nom": nom,
        "source_key": source_key,
        "siret": siret,
        "site_url": _site_url_propre(_lire_champ(_CLES_SITE, entreprise)),
        "ville": _lire_champ(_CLES_VILLE, *sources),
        "code_postal": _lire_champ(_CLES_CODE_POSTAL, *sources),
        "departement": _lire_champ(_CLES_DEPARTEMENT, *sources),
        "json_raw": json.dumps(offre, ensure_ascii=False),
    }


# ---------------------------------------------------------------------------
# Boucle de collecte principale
# ---------------------------------------------------------------------------
def run_sourcing(
    limit: int = 10,
    *,
    rome_codes: tuple[str, ...] = ROME_CODES,
    departements: tuple[str, ...] | None = None,
    page_sleep_sec: float | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Tente la collecte La Bonne Alternance et insère les entreprises en base.

    Sans ``LBA_API_KEY``, affiche un message d'info et retourne un statut
    ``skipped`` **sans lever d'exception** (garde-fou conservé).

    Avec la clé, parcours les pages de ``/catalogue/v1/offers/search``
    (retry ``tenacity`` sur erreur réseau, pause ``config.sourcing.page_sleep_sec``
    entre les pages, plafond :data:`MAX_PAGES`), sauvegarde chaque page JSON
    brute dans ``data/sources/bonne_alternance/`` et insère via
    :func:`prospection.db.inserer_prospect_radar` (prospect ``NOUVEAU`` seulement
    si un ``site_url`` est connu).

    Une réponse HTML/non-JSON ou un statut HTTP >= 400 est signalé en warning et
    retourne le statut ``erreur_api`` : **aucune exception** ne remonte au
    pipeline.

    Parameters
    ----------
    limit :
        Nombre maximum d'offres/entreprises **insérées** (motifs ``insere`` et
        ``insere_sans_url``). Les doublons sont comptés mais ne consomment pas
        la limite.
    rome_codes :
        Codes ROME demandés (défaut :data:`ROME_CODES`).
    departements :
        Surcharge des départements (défaut : ``config.geographie.departements``,
        sinon :data:`DEPARTEMENTS`).
    page_sleep_sec :
        Pause entre les pages (défaut : ``config.sourcing.page_sleep_sec``).

    Returns
    -------
    dict
        Statistiques : ``source``, ``status`` (``skipped`` / ``ok`` /
        ``erreur_api``), ``inserees``, ``doublons``, ``pages`` et, en mode
        collecte, ``traitees``, ``sans_url``, ``ignorees``, ``erreurs``.
    """
    if not has_lba_key():
        console.print(
            "[yellow][i] LBA_API_KEY absente du fichier .env -- "
            "source La Bonne Alternance ignoree.[/yellow]"
        )
        console.print(
            "[dim]   Pour activer cette source, ajoutez une ligne "
            "'LBA_API_KEY=votre_jeton' dans .env[/dim]"
        )
        return {
            "source": SOURCE_NAME,
            "status": "skipped",
            "reason": "LBA_API_KEY manquante",
            "inserees": 0,
            "doublons": 0,
            "pages": 0,
        }

    key = get_lba_key() or ""
    cfg = get_config()
    init_db(cfg.db_path)  # idempotent : garantit tables + index
    conn = connect(cfg.db_path)

    deps = departements if departements else departements_actifs(cfg)
    rome = tuple(rome_codes) if rome_codes else ROME_CODES
    sleep_sec = (
        page_sleep_sec if page_sleep_sec is not None else cfg.sourcing.page_sleep_sec
    )
    sources_dir = cfg.data_dir / "sources" / SOURCE_NAME
    rome_slug = "-".join(rome)
    url = url_recherche()

    stats: dict[str, Any] = {
        "source": SOURCE_NAME,
        "status": "ok",
        "inserees": 0,
        "doublons": 0,
        "pages": 0,
        "traitees": 0,
        "sans_url": 0,
        "ignorees": 0,
        "erreurs": 0,
    }

    console.print(
        f"\n[bold cyan]Collecte La Bonne Alternance[/bold cyan] — "
        f"ROME {', '.join(rome)} — départements {', '.join(deps)}\n"
        f"  Base API : {get_api_base()}\n"
        f"  Limite : {limit} insertion(s) — {len(key)} caractère(s) de jeton\n"
    )

    session = requests.Session()
    try:
        page = 1
        while page <= MAX_PAGES:
            try:
                resp = fetch_page(session, url, key, page, rome, deps)
            except requests.RequestException as exc:
                logger.warning("Appel LBA interrompu (page %s) : %s", page, exc)
                console.print(
                    f"  [red]ERREUR reseau page {page} : {exc} — collecte LBA "
                    f"interrompue[/red]"
                )
                stats["status"] = "erreur_api"
                stats["reason"] = f"erreur reseau apres retries : {exc}"
                return stats

            stats["pages"] += 1
            payload, erreur = lire_payload(resp)
            if erreur:
                logger.warning("La Bonne Alternance : %s", erreur)
                console.print(f"  [yellow][!] LBA : {erreur}[/yellow]")
                stats["status"] = "erreur_api"
                stats["reason"] = erreur
                return stats

            # Trace de la page brute (comme api_gouv), même si elle est vide.
            sauvegarder_page(payload or {}, sources_dir, rome_slug, page)

            offres = payload.get("data")
            if not isinstance(offres, list):
                offres = payload.get("results") if isinstance(payload.get("results"), list) else []

            nb_page = 0
            for offre in offres:
                normalisee = _normaliser_offre(offre)
                if normalisee is None:
                    stats["ignorees"] += 1
                    continue
                _, motif = inserer_prospect_radar(
                    conn,
                    nom=normalisee["nom"],
                    source=SOURCE_NAME,
                    source_key=normalisee["source_key"],
                    site_url=normalisee["site_url"],
                    siret=normalisee["siret"],
                    ville=normalisee["ville"],
                    code_postal=normalisee["code_postal"],
                    departement=normalisee["departement"],
                    json_raw=normalisee["json_raw"],
                )
                stats["traitees"] += 1
                nb_page += 1
                if motif == "insere":
                    stats["inserees"] += 1
                    console.print(
                        f"  [green]OK [/green] {normalisee['nom'][:35]:<35} "
                        f"{normalisee['site_url'] or '(sans site)'}"
                    )
                elif motif == "insere_sans_url":
                    stats["inserees"] += 1
                    stats["sans_url"] += 1
                    console.print(
                        f"  [green]OK [/green] {normalisee['nom'][:35]:<35} "
                        f"[dim](sans site — find_urls)[/dim]"
                    )
                elif motif.startswith("doublon"):
                    stats["doublons"] += 1
                    console.print(
                        f"  [yellow]DBL[/yellow] {normalisee['nom'][:35]:<35} ({motif})"
                    )
                else:
                    stats["erreurs"] += 1
                    console.print(
                        f"  [red]ERR[/red] {normalisee['nom'][:35]:<35} ({motif})"
                    )
                if stats["inserees"] >= limit:
                    break

            conn.commit()
            console.print(
                f"  [cyan]p{page}[/cyan] — {len(offres)} offre(s), {nb_page} traitee(s) "
                f"(total : {stats['inserees']} inseree(s), {stats['doublons']} doublon(s))"
            )

            if stats["inserees"] >= limit:
                break

            pagination = payload.get("pagination")
            total_pages = _total_pages(pagination)
            if total_pages and page >= total_pages:
                break
            if not offres or len(offres) < PER_PAGE:
                break  # plus de résultats : page partielle = dernière page

            page += 1
            time.sleep(sleep_sec)
        else:
            logger.warning(
                "Collecte LBA stoppee apres %s pages (garde anti-boucle infinie)",
                MAX_PAGES,
            )
    except Exception as exc:  # garde-fou : le pipeline ne doit jamais casser
        conn.rollback()
        logger.warning("Collecte LBA interrompue : %s", exc)
        console.print(f"  [red]ERREUR inattendue LBA : {exc}[/red]")
        stats["status"] = "erreur_api"
        stats["reason"] = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()

    _afficher_resume(stats, sources_dir)
    return stats


def _total_pages(pagination: Any) -> int:
    """Nombre total de pages depuis le bloc ``pagination`` (0 si absent/inconnu)."""
    if not isinstance(pagination, dict):
        return 0
    for cle in ("pages", "total_pages", "page_count", "last_page"):
        valeur = pagination.get(cle)
        try:
            if valeur is not None and int(valeur) > 0:
                return int(valeur)
        except (TypeError, ValueError):
            continue
    return 0


def _afficher_resume(stats: dict[str, Any], sources_dir: Path) -> None:
    """Affiche le tableau récapitulatif rich de la collecte LBA."""
    table = Table(title="Sourcing La Bonne Alternance — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Statut", stats["status"])
    table.add_row("Offres/entreprises insérées", str(stats["inserees"]))
    table.add_row("Doublons ignorés", str(stats["doublons"]))
    table.add_row("Offres traitées", str(stats["traitees"]))
    table.add_row("Insérées sans site_url", str(stats["sans_url"]))
    table.add_row("Offres ignorées (schéma)", str(stats["ignorees"]))
    table.add_row("Pages téléchargées", str(stats["pages"]))
    console.print()
    console.print(table)
    console.print(f"\n[dim]Pages JSON brutes sauvegardées dans : {sources_dir}[/dim]\n")


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Sourcing La Bonne Alternance (nécessite LBA_API_KEY).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre maximum d'entreprises nouvelles à insérer.",
    ),
) -> None:
    """Tente la collecte La Bonne Alternance (passe proprement si pas de clé)."""
    stats = run_sourcing(limit=limit)

    if stats["status"] == "skipped":
        console.print(
            f"\n[bold yellow]Source LBA ignorée : {stats['reason']}[/bold yellow]"
        )
        raise typer.Exit(code=0)

    if stats["status"] == "erreur_api":
        console.print(
            f"\n[bold yellow]Source LBA indisponible : {stats.get('reason', 'erreur API')}[/bold yellow]\n"
            f"[dim]La clé est présente mais l'API ne repond pas en JSON : la migration "
            f"vers InserJeune est en cours. Renseignez LBA_BASE_URL quand "
            f"api.inserjeune.beta.gouv.fr est joignable.[/dim]"
        )
        raise typer.Exit(code=0)

    console.print(
        f"\n[bold green]{stats['inserees']} entreprise(s) insérée(s)[/bold green] "
        f"({stats['doublons']} doublon(s), {stats['pages']} page(s), "
        f"{stats['sans_url']} sans site_url)."
    )


def main() -> None:
    """Point d'entrée pour ``python -m prospection.sourcing.bonne_alternance``."""
    app()


if __name__ == "__main__":
    main()
