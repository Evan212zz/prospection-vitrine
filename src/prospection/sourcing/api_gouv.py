"""Source API Entreprises (recherche-entreprises.api.gouv.fr).

Module de sourcing gratuit sans clé qui interroge l'API publique de l'État
par département et code NAF, sauvegarde chaque page JSON brute dans
``data/sources/``, applique un retry ``tenacity`` et insère sans doublon
les établissements actifs dans ``entreprises`` + ``prospects`` (statut
``NOUVEAU``).

Deux regles de garde : les personnes physiques (nature juridique ``1000``,
entrepreneur individuel) sont exclues a la source, et le dedoublonnage se
fait a la fois par SIRET et par SIREN (les 9 premiers chiffres du SIRET).
Une troisieme ne conserve que les etablissements dont la tranche d'effectif
salarie appartient aux tranches PME (:data:`_TRANCHES_PME`, 3 a 249 salaries) :
0 et 1-2 salaries, 250 salaries et plus sont exclus a la source. Une tranche
absente, ``None`` ou inconnue (``NN``) reste conservee.

CLI Typer :
    python -m prospection.sourcing.api_gouv --limit 10

Format NAF : l'API exige le format avec point (``62.01Z``) alors que
``config.toml`` utilise le format compact (``6201Z``). La fonction
:func:`normaliser_naf` effectue la conversion automatiquement.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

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
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from prospection.config import get_config
from prospection.db import STATUT_NOUVEAU, connect, init_db

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
API_URL = "https://recherche-entreprises.api.gouv.fr/search"
PER_PAGE = 25
TIMEOUT_SEC = 30
SOURCE_NAME = "api_gouv"

# Nombre maximum de pages consécutives sans nouveauté (0 nouveau) avant de
# passer au couple (département × code NAF) suivant. Évite de couper toute la
# collecte dès le premier doublon rencontré.
PAGES_SANS_NOUVEAUTE_MAX = 3

logger = logging.getLogger("prospection.sourcing.api_gouv")
console = Console()

# Mapping des codes nature juridique INSEE -> libellé lisible.
# Les codes non listés sont stockés tels quels.
NATURE_JURIDIQUE_MAP: dict[str, str] = {
    "1000": "Entrepreneur individuel",
    "5379": "SARL",
    "5389": "SARL",
    "5498": "SARL",
    "5499": "SARL",
    "5599": "SA",
    "5710": "SAS",
    "5720": "SAS",
    "5758": "SASU",
    "5759": "SASU",
    "6533": "SNC",
    "6534": "SCS",
    "6538": "SCA",
    "6543": "SCOP",
    "6544": "SCOP",
}

# Codes de ``NATURE_JURIDIQUE_MAP`` designant une personne physique (travailleur
# non salarie / entrepreneur individuel). Aucune forme societaire n'y figure.
# Ces etablissements sont rejetes des la source : pas de structure d'accueil
# pour une alternance, et 0 token LLM depense pour eux.
# Les autres codes de la carte sont societaires et en sont donc exclus :
# 5379/5389/5498/5499 (SARL), 5599 (SA), 5710/5720 (SAS), 5758/5759 (SASU),
# 6533 (SNC), 6534 (SCS), 6538 (SCA), 6543/6544 (SCOP).
NATURES_PERSONNE_PHYSIQUE: frozenset[str] = frozenset(
    {
        "1000",  # Entrepreneur individuel (personne physique)
    }
)

# Libelles correspondants, utilises comme garde-fou a l'insertion : un dict
# d'etablissement ne porte que ``type_entreprise`` (le libelle), jamais le code.
LIBELLES_PERSONNE_PHYSIQUE: frozenset[str] = frozenset(
    NATURE_JURIDIQUE_MAP[code] for code in NATURES_PERSONNE_PHYSIQUE
)

# Tranches d'effectif salarie INSEE retenues pour la cible PME : 02 = 3-5,
# 03 = 6-9, 11 = 10-19, 12 = 20-49, 21 = 50-99, 22 = 100-199, 31 = 200-249.
# Cible du pipeline : la PME de 3 a 249 salaries. Sont donc ecartes a la source
# 00 (0 salarie) et 01 (1-2 salaries, pas de structure d'accueil) ainsi que
# 32 (250-499) et toutes les tranches au-dela (41, 42, 51, 52 : grands groupes
# et leurs sieges nationaux, pas d'alternance de proximite).
# Liste blanche : toute tranche declaree hors de cet ensemble est rejetee.
# Une tranche absente, ``None`` ou inconnue (``NN``) est en revanche conservee :
# une PME sans donnee publique d'effectif reste cible.
_TRANCHES_PME: frozenset[str] = frozenset({"02", "03", "11", "12", "21", "22", "31"})


def _effectif_hors_pme(etab: dict[str, Any]) -> bool:
    """True si l'etablissement declare une tranche d'effectif hors cible PME.

    Une tranche absente, ``None`` ou inconnue (``NN``) retourne ``False`` :
    l'etablissement est conserve. ``or ""`` et non un defaut de ``get`` : la cle
    peut exister avec la valeur ``None`` (effectif non diffuse).
    """
    tranche = str(etab.get("tranche_effectif_salarie") or "").strip()
    if not tranche or tranche.upper() == "NN":
        return False
    return tranche not in _TRANCHES_PME


# ---------------------------------------------------------------------------
# Normalisation du code NAF : 6201Z -> 62.01Z
# ---------------------------------------------------------------------------
def normaliser_naf(code: str) -> str:
    """Convertit un code NAF compact (``6201Z``) en format API (``62.01Z``).

    Si le code contient déjà un point, il est retourné tel quel.
    """
    code = code.strip().upper()
    if "." in code:
        return code
    if len(code) >= 5 and code[:2].isdigit():
        return f"{code[:2]}.{code[2:]}"
    return code


# ---------------------------------------------------------------------------
# Fetch HTTP avec retry tenacity
# ---------------------------------------------------------------------------
@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=retry_if_exception_type((requests.RequestException,)),
    reraise=True,
    before_sleep=before_sleep_log(logger, logging.WARNING),
)
def fetch_page(
    session: requests.Session,
    departement: str,
    activite_principale: str,
    page: int,
    per_page: int = PER_PAGE,
) -> dict[str, Any]:
    """Interroge l'API recherche-entreprises pour une page donnée.

    Parameters
    ----------
    departement : str
        Code département (ex. ``"39"``).
    activite_principale : str
        Code NAF au format API (ex. ``"62.01Z"``).
    page : int
        Numéro de page (commence à 1).
    per_page : int
        Résultats par page (défaut 25).

    Returns
    -------
    dict
        Payload JSON complet de la réponse.

    Raises
    ------
    requests.RequestException
        Si l'API retourne un code d'erreur HTTP après tous les retries.
    """
    params = {
        "departement": departement,
        "activite_principale": activite_principale,
        "page": page,
        "per_page": per_page,
    }
    resp = session.get(API_URL, params=params, timeout=TIMEOUT_SEC)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Sauvegarde JSON brute
# ---------------------------------------------------------------------------
def sauvegarder_page(
    data: dict[str, Any],
    sources_dir: Path,
    departement: str,
    naf_compact: str,
    page: int,
) -> Path:
    """Sauvegarde le payload JSON brut dans ``data/sources/``.

    Le nom de fichier est ``api_gouv_{dep}_{naf}_p{page}.json``.
    Retourne le chemin du fichier écrit.
    """
    sources_dir.mkdir(parents=True, exist_ok=True)
    filename = f"api_gouv_{departement}_{naf_compact}_p{page}.json"
    path = sources_dir / filename
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    return path


# ---------------------------------------------------------------------------
# Extraction des établissements actifs depuis un résultat API
# ---------------------------------------------------------------------------
def extraire_etablissements(
    result: dict[str, Any],
    departement: str,
) -> list[dict[str, Any]]:
    """Extrait les établissements **actifs** dans le département ciblé.

    L'API filtre déjà par département via le paramètre ``departement`` :
    les ``matching_etablissements`` sont les établissements correspondants.
    On ajoute aussi le siège s'il est actif et dans le département
    (au cas où il ne figure pas dans ``matching_etablissements``).

    Deux filtres complémentaires sont appliqués à la source :
    - les personnes physiques (nature juridique listée dans
      :data:`NATURES_PERSONNE_PHYSIQUE`) sont rejetées d'emblée ;
    - un seul établissement est conservé par SIREN (une même unité légale
      peut avoir plusieurs établissements actifs dans le département).

    Un troisieme filtre ne retient que les etablissements dont la tranche
    d'effectif appartient aux tranches PME (:data:`_TRANCHES_PME`, 3 a 249
    salaries) : 0 et 1-2 salaries, 250 salaries et plus sont ecartes. Une
    tranche absente, ``None`` ou inconnue (``NN``) est conservee.

    Returns
    -------
    list[dict]
        Liste de dicts normalisés prêts pour :func:`upsert_entreprise`.
    """
    etablissements: list[dict[str, Any]] = []
    sirets_vus: set[str] = set()
    sirens_vus: set[str] = set()

    nom = (
        result.get("nom_complet")
        or result.get("nom_raison_sociale")
        or "NOM_INCONNU"
    )
    siren = result.get("siren")
    # ``or ""`` et non un defaut de ``get`` : la cle peut exister avec la valeur
    # ``None``, ce qui rendrait le test ``nature in NATURES_PERSONNE_PHYSIQUE``
    # faussement negatif et laisserait passer un entrepreneur individuel.
    nature = str(result.get("nature_juridique") or "").strip()
    type_entreprise = NATURE_JURIDIQUE_MAP.get(nature, nature or None)
    naf_unite = result.get("activite_principale")

    # 0. Personne physique (EI, travailleur non salarie) : rejet a la source,
    # aucun etablissement ne sera ni insere ni qualifie par le LLM. Le test est
    # fait avant toute lecture d'etablissement : un code de
    # ``NATURES_PERSONNE_PHYSIQUE`` (1000) ne cree donc jamais de prospect.
    if nature in NATURES_PERSONNE_PHYSIQUE:
        logger.debug("Rejet nature juridique %s (personne physique) : %s", nature, nom)
        return etablissements

    # 1. matching_etablissements (déjà filtrés par département par l'API)
    for etab in result.get("matching_etablissements", []):
        if etab.get("etat_administratif") != "A":
            continue
        # Filtre effectif (avant l'enregistrement SIRET/SIREN) : un etablissement
        # hors cible PME rejete ne doit pas masquer un etablissement voisin de
        # la meme unite legale qui serait, lui, une PME.
        if _effectif_hors_pme(etab):
            logger.debug(
                "Rejet tranche effectif %s (hors cible PME) : %s siret=%s",
                str(etab.get("tranche_effectif_salarie") or "").strip(),
                nom,
                etab.get("siret"),
            )
            continue
        siret = etab.get("siret")
        if not siret or siret in sirets_vus:
            continue
        # Le SIREN peut manquer dans la reponse : on le derive du SIRET.
        siren_etab = siren or siret[:9]
        if siren_etab in sirens_vus:
            continue
        sirets_vus.add(siret)
        sirens_vus.add(siren_etab)
        etablissements.append(
            _normaliser_etab(
                siret=siret,
                siren=siren_etab,
                nom=nom,
                type_entreprise=type_entreprise,
                etab=etab,
                naf_fallback=naf_unite,
                departement=departement,
            )
        )

    # 2. Siège s'il est actif et dans le département (et pas déjà vu)
    siege = result.get("siege")
    if siege and siege.get("etat_administratif") == "A":
        if _effectif_hors_pme(siege):
            logger.debug(
                "Rejet tranche effectif %s (hors cible PME) : %s siret=%s",
                str(siege.get("tranche_effectif_salarie") or "").strip(),
                nom,
                siege.get("siret"),
            )
        else:
            siret = siege.get("siret")
            dep_siege = siege.get("departement", "")
            siren_siege = siren or (siret[:9] if siret else "")
            if (
                siret
                and siret not in sirets_vus
                and siren_siege not in sirens_vus
                and dep_siege == departement
            ):
                sirets_vus.add(siret)
                sirens_vus.add(siren_siege)
                etablissements.append(
                    _normaliser_etab(
                        siret=siret,
                        siren=siren_siege,
                        nom=nom,
                        type_entreprise=type_entreprise,
                        etab=siege,
                        naf_fallback=naf_unite,
                        departement=departement,
                    )
                )

    return etablissements


def _normaliser_etab(
    siret: str,
    siren: str | None,
    nom: str,
    type_entreprise: str | None,
    etab: dict[str, Any],
    naf_fallback: str | None,
    departement: str,
) -> dict[str, Any]:
    """Normalise un établissement vers le format attendu par la table entreprises."""
    return {
        "siret": siret,
        "siren": siren,
        "nom": nom,
        "code_naf": etab.get("activite_principale") or naf_fallback,
        "type_entreprise": type_entreprise,
        "adresse": etab.get("adresse"),
        "code_postal": etab.get("code_postal"),
        "ville": etab.get("libelle_commune"),
        "departement": departement,
        "telephone": None,
        "site_url": None,
        "source": SOURCE_NAME,
    }


# ---------------------------------------------------------------------------
# Upsert entreprise + prospect (sans doublon)
# ---------------------------------------------------------------------------
def upsert_entreprise(conn, etab: dict[str, Any]) -> tuple[int, bool]:
    """Insère une entreprise si le SIRET n'existe pas déjà.

    Un controle d'unicite de l'unite legale est fait avant l'insertion : si le
    SIREN est deja present en base sous un autre SIRET (etablissement secondaire
    de la meme entreprise), on ne cree pas de nouvelle ligne et on n'ecrase rien,
    notamment pas un ``json_raw`` deja renseigne.

    Garde-fou : un etablissement de personne physique (nature juridique listee
    dans :data:`NATURES_PERSONNE_PHYSIQUE` ou libelle associe) est refuse ici
    aussi, pour qu'aucun appelant ne puisse creer une entreprise ni, par
    consequent, un prospect d'entrepreneur individuel.

    Returns
    -------
    tuple[int, bool]
        ``(entreprise_id, is_new)`` — ``is_new`` vaut ``True`` si l'entreprise
        vient d'être insérée, ``False`` si elle existait déjà (doublon).

    Raises
    ------
    ValueError
        Si un établissement déclaré comme personne physique atteint cette étape.
    """
    siret = etab["siret"]
    # Le SIREN peut etre absent du payload : on le derive du SIRET.
    siren = etab.get("siren") or siret[:9]

    # Anti-doublon personne physique : le filtrage a deja lieu dans
    # extraire_etablissements ; on refuse ici toute insertion qui le contournerait.
    nature = str(etab.get("nature_juridique") or "").strip()
    type_ent = str(etab.get("type_entreprise") or "").strip()
    if nature in NATURES_PERSONNE_PHYSIQUE or type_ent in LIBELLES_PERSONNE_PHYSIQUE:
        raise ValueError(
            f"Entrepreneur individuel refuse (nature={nature or type_ent}, "
            f"siret={siret})"
        )

    # Anti-doublon unite legale (SIREN) : la contrainte UNIQUE ne porte que
    # sur le SIRET, deux etablissements d'une meme entreprise passeraient.
    if siren:
        row = conn.execute(
            "SELECT id FROM entreprises WHERE siren = ? AND siret <> ? LIMIT 1",
            (siren, siret),
        ).fetchone()
        if row is not None:
            return int(row["id"]), False

    cur = conn.execute(
        """
        INSERT INTO entreprises
            (siret, siren, nom, code_naf, type_entreprise, adresse,
             code_postal, ville, departement, telephone, site_url, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(siret) DO NOTHING
        """,
        (
            siret,
            siren,
            etab["nom"],
            etab["code_naf"],
            etab["type_entreprise"],
            etab["adresse"],
            etab["code_postal"],
            etab["ville"],
            etab["departement"],
            etab["telephone"],
            etab["site_url"],
            etab["source"],
        ),
    )
    if cur.rowcount == 1:
        return int(cur.lastrowid), True
    # Doublon : on récupère l'id existant.
    row = conn.execute(
        "SELECT id FROM entreprises WHERE siret = ?", (siret,)
    ).fetchone()
    if row is None:
        # Cas théoriquement impossible (UNIQUE), on protège quand même.
        raise RuntimeError(f"Impossible de récupérer l'id pour siret={siret}")
    return int(row["id"]), False


def inserer_prospect(conn, entreprise_id: int) -> bool:
    """Crée un prospect NOUVEAU pour une entreprise s'il n'en existe pas déjà un.

    Returns
    -------
    bool
        ``True`` si un prospect a été créé, ``False`` s'il existait déjà.
    """
    existing = conn.execute(
        "SELECT id FROM prospects WHERE entreprise_id = ?", (entreprise_id,)
    ).fetchone()
    if existing is not None:
        return False
    conn.execute(
        "INSERT INTO prospects (entreprise_id, statut) VALUES (?, ?)",
        (entreprise_id, STATUT_NOUVEAU),
    )
    return True


# ---------------------------------------------------------------------------
# Boucle de collecte principale
# ---------------------------------------------------------------------------
def run_sourcing(
    limit: int = 10,
    *,
    departements: list[str] | None = None,
    codes_naf: list[str] | None = None,
    page_sleep_sec: float | None = None,
) -> dict[str, Any]:
    """Collecte les entreprises depuis l'API et les insère en base.

    Parameters
    ----------
    limit : int
        Nombre maximum de **nouvelles** entreprises à insérer. La collecte
        parcourt les couples (département × code NAF) page par page et
        s'arrête dès que ``inserees >= limit``. Les doublons (entreprises déjà
        en base) sont comptabilisés mais ne font pas avancer la limite.

        Le dedoublonnage se fait par SIRET et par SIREN (les 9 premiers chiffres
        du SIRET) : un set memoire ``sirens_vus`` evite de retraiter une unite
        legale deja vue dans le run, et :func:`upsert_entreprise` refait le
        controle en base (les runs precedents).

        Quand une page d'un couple ne contient que des doublons (0 nouveau),
        la collecte passe à la page suivante du même couple. Après
        :data:`PAGES_SANS_NOUVEAUTE_MAX` pages consécutives sans nouveauté,
        elle passe au couple suivant. Cela évite de couper toute la collecte
        dès le premier doublon rencontré.

    departements : list[str] | None
        Surcharge les départements (défaut : ``config.geographie.departements``).
    codes_naf : list[str] | None
        Surcharge les codes NAF (défaut : ``config.sourcing.codes_naf``).
    page_sleep_sec : float | None
        Pause entre les pages (défaut : ``config.sourcing.page_sleep_sec``).

    Returns
    -------
    dict
        Statistiques de collecte : ``inserees``, ``doublons``, ``traitees``,
        ``pages``, ``combinaisons``, ``total_api``, ``prospects_crees``,
        ``prospects_nouveau_sans_url``.
    """
    cfg = get_config()
    init_db(cfg.db_path)  # idempotent : garantit tables + index
    conn = connect(cfg.db_path)

    deps = departements if departements is not None else cfg.geographie.departements
    nafs_cfg = codes_naf if codes_naf is not None else cfg.sourcing.codes_naf
    nafs_api = [normaliser_naf(c) for c in nafs_cfg]
    sleep_sec = page_sleep_sec if page_sleep_sec is not None else cfg.sourcing.page_sleep_sec

    sources_dir = cfg.data_dir / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)

    stats = {
        "inserees": 0,
        "doublons": 0,
        "traitees": 0,
        "pages": 0,
        "combinaisons": 0,
        "total_api": 0,
        "prospects_crees": 0,
        "prospects_nouveau_sans_url": 0,
    }

    # Dédoublon mémoire du run : SIREN déjà traité (les 9 premiers chiffres du
    # SIRET). Une même unité légale peut réapparaître sur une autre page ou via
    # une autre combinaison département × NAF (établissement secondaire).
    # L'anti-doublon SQL de :func:`upsert_entreprise` reste la source de vérité
    # (il couvre les runs précédents) ; ce set évite de le réinterroger.
    sirens_vus: set[str] = set()

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "prospection-stage/0.1 (recherche-entreprises.api.gouv.fr)",
            "Accept": "application/json",
        }
    )

    console.print(
        f"\n[bold cyan]Collecte API Entreprises[/bold cyan] — "
        f"{len(deps)} département(s) × {len(nafs_cfg)} code(s) NAF — "
        f"limite = {limit} nouvelle(s) entreprise(s)\n"
    )

    atteint_limit = False  # True quand stats["inserees"] >= limit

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
            "[green]Nouvelles entreprises insérées", total=limit
        )

        for dep in deps:
            if atteint_limit:
                break
            for naf_cfg, naf_api in zip(nafs_cfg, nafs_api):
                if atteint_limit:
                    break
                stats["combinaisons"] += 1
                page = 1
                total_pages = 1
                # Compteur de pages consécutives sans nouveauté pour ce couple.
                # Si PAGES_SANS_NOUVEAUTE_MAX est atteint, on passe au couple suivant.
                pages_sans_nouveaute = 0

                while True:
                    # Fetch avec retry
                    try:
                        data = fetch_page(session, dep, naf_api, page)
                    except requests.RequestException as exc:
                        console.print(
                            f"  [red][{dep}/{naf_cfg}] p{page} ERREUR : "
                            f"{exc} — combinaison interrompue[/red]"
                        )
                        break

                    stats["pages"] += 1
                    total_results = data.get("total_results", 0)
                    total_pages = data.get("total_pages", 1)
                    stats["total_api"] += total_results

                    # Sauvegarde JSON brute
                    sauvegarder_page(data, sources_dir, dep, naf_cfg, page)

                    results = data.get("results", [])
                    nb_etabs_page = 0
                    nb_nouveaux_page = 0

                    for result in results:
                        etabs = extraire_etablissements(result, dep)
                        for etab in etabs:
                            # Dédoublon SIREN en mémoire (9 premiers chiffres du
                            # SIRET) : la même unité légale est ignorée avant même
                            # de toucher la base, ce qui évite aussi de créer un
                            # prospect pour un établissement secondaire.
                            siret = etab["siret"]
                            siren = etab.get("siren") or siret[:9]
                            if siren and siren in sirens_vus:
                                stats["doublons"] += 1
                                stats["traitees"] += 1
                                nb_etabs_page += 1
                                continue
                            if siren:
                                sirens_vus.add(siren)
                            eid, is_new = upsert_entreprise(conn, etab)
                            # S'assurer qu'un prospect NOUVEAU existe pour chaque
                            # entreprise (même les doublons) : inserer_prospect est
                            # idempotent (ne crée rien si un prospect existe déjà).
                            # Cela garantit que les entreprises déjà en base sans
                            # prospect (par ex. suite à un run interrompu) en
                            # obtiennent un, et que les prospects NOUVEAU sans
                            # site_url seront traités par find_urls.
                            prospect_cree = inserer_prospect(conn, eid)
                            if prospect_cree:
                                stats["prospects_crees"] += 1
                            if is_new:
                                stats["inserees"] += 1
                                nb_nouveaux_page += 1
                                progress.advance(task, 1)
                            else:
                                stats["doublons"] += 1
                            stats["traitees"] += 1
                            nb_etabs_page += 1
                            if stats["inserees"] >= limit:
                                atteint_limit = True
                                break
                        if atteint_limit:
                            break

                    progress.console.print(
                        f"  [{dep}/{naf_cfg}] p{page}/{total_pages} — "
                        f"{len(results)} unités, {nb_etabs_page} établissements actifs "
                        f"({nb_nouveaux_page} nouveau(s), total API: {total_results})"
                    )

                    conn.commit()

                    if atteint_limit:
                        break

                    # Gestion des pages sans nouveauté (par couple) :
                    # - Si la page a des établissements mais aucun nouveau, on
                    #   incrémente le compteur. Si le compteur atteint
                    #   PAGES_SANS_NOUVEAUTE_MAX, on passe au couple suivant.
                    # - Sinon (au moins 1 nouveau), on réinitialise le compteur.
                    if nb_etabs_page > 0 and nb_nouveaux_page == 0:
                        pages_sans_nouveaute += 1
                        if pages_sans_nouveaute >= PAGES_SANS_NOUVEAUTE_MAX:
                            progress.console.print(
                                f"  [yellow][{dep}/{naf_cfg}] "
                                f"{pages_sans_nouveaute} pages consécutives sans "
                                f"nouveauté → passage au couple suivant.[/yellow]"
                            )
                            break
                    else:
                        pages_sans_nouveaute = 0

                    if page >= total_pages:
                        break
                    page += 1
                    time.sleep(sleep_sec)

    # Compter les prospects NOUVEAU sans site_url (à traiter par find_urls).
    # Ces prospects ne sont pas ignorés : find_urls les enrichira en site_url.
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM prospects p "
        "JOIN entreprises e ON e.id = p.entreprise_id "
        "WHERE p.statut = ? AND e.site_url IS NULL",
        (STATUT_NOUVEAU,),
    ).fetchone()
    stats["prospects_nouveau_sans_url"] = int(row["n"]) if row else 0

    conn.close()

    # Résumé
    _afficher_resume(stats, sources_dir)
    return stats


def _afficher_resume(stats: dict[str, Any], sources_dir: Path) -> None:
    """Affiche un tableau récapitulatif rich en fin de collecte."""
    table = Table(title="Sourcing API Entreprises — Résumé", show_lines=False)
    table.add_column("Métrique", style="cyan", no_wrap=True)
    table.add_column("Valeur", style="green", justify="right")
    table.add_row("Entreprises insérées", str(stats["inserees"]))
    table.add_row("Doublons ignorés", str(stats["doublons"]))
    table.add_row("Entreprises traitées", str(stats["traitees"]))
    table.add_row("Prospects NOUVEAU créés", str(stats["prospects_crees"]))
    table.add_row("Pages téléchargées", str(stats["pages"]))
    table.add_row("Combinaisons dep×NAF", str(stats["combinaisons"]))
    table.add_row("Total résultats API", str(stats["total_api"]))
    table.add_row(
        "Prospects NOUVEAU sans site_url",
        str(stats["prospects_nouveau_sans_url"]),
    )
    console.print()
    console.print(table)
    console.print(f"\n[dim]Pages JSON brutes sauvegardées dans : {sources_dir}[/dim]\n")


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(
    add_completion=False,
    help="Sourcing API Entreprises (recherche-entreprises.api.gouv.fr).",
)


@app.command()
def run(
    limit: int = typer.Option(
        10,
        "--limit",
        help="Nombre maximum de nouvelles entreprises à insérer (défaut: 10).",
    ),
    departements: str = typer.Option(
        "",
        "--departements",
        help="Départements séparés par virgules (défaut: config.toml).",
    ),
    codes_naf: str = typer.Option(
        "",
        "--codes-naf",
        help="Codes NAF séparés par virgules (défaut: config.toml).",
    ),
) -> None:
    """Collecte les entreprises depuis l'API publique et les insère en base."""
    deps = None
    if departements:
        deps = [d.strip() for d in departements.split(",") if d.strip()]

    nafs = None
    if codes_naf:
        nafs = [c.strip() for c in codes_naf.split(",") if c.strip()]

    stats = run_sourcing(limit=limit, departements=deps, codes_naf=nafs)

    if stats["inserees"] == 0 and stats["doublons"] > 0:
        console.print(
            f"[yellow]Aucune nouvelle entreprise : {stats['doublons']} "
            f"doublon(s) détecté(s) sur {stats['traitees']} traité(s) — "
            f"la base est à jour.[/yellow]"
        )
        raise typer.Exit(code=0)

    console.print(
        f"[bold green]{stats['inserees']} entreprise(s) insérée(s) "
        f"({stats['traitees']} traitée(s), {stats['doublons']} doublon(s)).[/bold green]"
    )
    if stats["prospects_nouveau_sans_url"] > 0:
        console.print(
            f"[cyan]{stats['prospects_nouveau_sans_url']} prospect(s) NOUVEAU sans "
            f"site_url — find_urls les enrichira.[/cyan]"
        )


def main() -> None:
    """Point d'entrée pour ``python -m prospection.sourcing.api_gouv``."""
    app()


if __name__ == "__main__":
    main()
