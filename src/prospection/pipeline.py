"""Orchestration du pipeline de prospection (Module 6).

CLI Typer (``run``) qui enchaine proprement les etapes :
  1. ``api_gouv``    — sourcing API Entreprises (insertion entreprises + prospects NOUVEAU).
  2. ``find_urls``   — enrichissement ``site_url`` via DuckDuckGo.
  3. ``fetcher``     — crawl des 4 pages cibles (NOUVEAU -> CRAWLE / REFUSE / ERREUR_CRAWL).
  4. ``qualify``     — qualification LLM (CRAWLE -> QUALIFIE / REFUSE / ERREUR_LLM).
  5. ``followups``   — relances J+7 des prospects ENVOYE sans reponse.

L'etape 1 (sourcing) accepte 5 sources web selectionnables via ``--sources`` :
``api_gouv``, ``find_urls``, ``dork_radar``, ``github_orgs``,
``bonne_alternance`` (``all`` par defaut).
Les modules ``dork_radar``, ``github_orgs`` et ``bonne_alternance`` sont
optionnels : s'ils sont absents, la sous-etape est signalee et ignoree (le
pipeline continue).

IMPORTANT : Le pipeline **n'envoie jamais automatiquement** les nouveaux
prospects ``QUALIFIE``. Ils attendent toujours ``review.py`` pour la validation
humaine (transition ``QUALIFIE -> A_ENVOYER``). Le pipeline s'arrete apres
``qualify`` et laisse l'operateur valider manuellement via :
    python -m prospection.mail.review

L'etape ``followups`` est incluse car elle est **non destructive** en mode
``--dry-run`` (defaut) et ne touche que les prospects ``ENVOYE`` deja relances
ou non. Elle ne modifie pas les prospects ``QUALIFIE``.

CLI :
    python -m prospection.pipeline run --limit 10
    python -m prospection.pipeline run --limit 10 --no-dry-run
    python -m prospection.pipeline run --limit 5 --skip sourcing
    python -m prospection.pipeline run --limit 10 --sources dork_radar,github_orgs
    python -m prospection.pipeline status
"""
from __future__ import annotations

import logging
import sys
import time
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from prospection.config import get_config
from prospection.db import connect, lister_tables, compter_lignes

# Console Windows : forcer UTF-8 pour les caracteres accentues et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.pipeline")
console = Console()

app = typer.Typer(add_completion=False, help="Orchestration du pipeline de prospection.")

# Sources activables a l'etape 1 (option --sources, 'all' = les cinq).
SOURCES_ETAPE_1: tuple[str, ...] = (
    "api_gouv",
    "find_urls",
    "dork_radar",
    "github_orgs",
    "bonne_alternance",
)


# ---------------------------------------------------------------------------
# Etapes du pipeline
# ---------------------------------------------------------------------------
def _etape_sourcing(limit: int) -> dict[str, Any]:
    """Etape 1 : sourcing API Entreprises (api_gouv)."""
    from prospection.sourcing.api_gouv import run_sourcing

    console.print(Panel.fit("[bold cyan]Etape 1/5 : Sourcing API Entreprises[/bold cyan]", border_style="cyan"))
    stats = run_sourcing(limit=limit)
    return stats


def _etape_find_urls(limit: int, *, retry: bool = False) -> dict[str, Any]:
    """Etape 2 : enrichissement site_url via DuckDuckGo (find_urls).

    Si ``retry=True``, inclut aussi les prospects ``URL_NON_TROUVEE`` (en plus
    des ``NOUVEAU``) pour réessayer la recherche d'URL.
    """
    from prospection.sourcing.find_urls import run_find_urls

    console.print(Panel.fit("[bold cyan]Etape 2/5 : Enrichissement site_url (DuckDuckGo)[/bold cyan]", border_style="cyan"))
    stats = run_find_urls(limit=limit, retry=retry)
    return stats


def _etape_dork_radar(limit: int) -> dict[str, Any]:
    """Etape 1 (dork_radar) : decouverte de sites web par requetes dork.

    Le module est optionnel : s'il n'est pas livre, la sous-etape est ignoree et
    des statistiques nulles sont retournees (le pipeline continue).
    """
    try:
        from prospection.sourcing.dork_radar import run_dork_radar
    except ImportError:
        console.print("[dim]Etape 1 (dork_radar) : module indisponible, ignoree.[/dim]\n")
        return {"erreur": "module indisponible", "traitees": 0, "inserees": 0, "doublons": 0}

    console.print(Panel.fit("[bold cyan]Etape 1/5 : Radar Dork (sites web)[/bold cyan]", border_style="cyan"))
    # sourcing = ecriture reelle (creations NOUVEAU uniquement) ; aucun envoi mail,
    # aucun changement de statut de prospect existant.
    stats = run_dork_radar(limit=limit, dry_run=False)
    return stats


def _etape_github_orgs(limit: int) -> dict[str, Any]:
    """Etape 1 (github_orgs) : decouverte d'entreprises via les organisations GitHub.

    Le module est optionnel : s'il n'est pas livre, la sous-etape est ignoree et
    des statistiques nulles sont retournees (le pipeline continue).
    """
    try:
        from prospection.sourcing.github_orgs import run_github_orgs
    except ImportError:
        console.print("[dim]Etape 1 (github_orgs) : module indisponible, ignoree.[/dim]\n")
        return {"erreur": "module indisponible", "traitees": 0, "inserees": 0, "doublons": 0}

    console.print(Panel.fit("[bold cyan]Etape 1/5 : Organisations GitHub[/bold cyan]", border_style="cyan"))
    # sourcing = ecriture reelle (creations NOUVEAU uniquement) ; aucun envoi mail,
    # aucun changement de statut de prospect existant.
    stats = run_github_orgs(limit=limit, dry_run=False)
    return stats


def _etape_bonne_alternance(limit: int) -> dict[str, Any]:
    """Etape 1 (bonne_alternance) : offres d'apprentissage LBA (ROME M1805/M1802/M1806).

    Le module est optionnel : s'il n'est pas livre, la sous-etape est ignoree et
    des statistiques nulles sont retournees (le pipeline continue). Sans
    ``LBA_API_KEY``, le module retourne lui-meme un statut ``skipped`` propre.
    """
    try:
        from prospection.sourcing.bonne_alternance import run_sourcing
    except ImportError:
        console.print("[dim]Etape 1 (bonne_alternance) : module indisponible, ignoree.[/dim]\n")
        return {"erreur": "module indisponible", "traitees": 0, "inserees": 0, "doublons": 0}

    console.print(
        Panel.fit(
            "[bold cyan]Etape 1/5 : La Bonne Alternance (ROME M1805/M1802/M1806)[/bold cyan]",
            border_style="cyan",
        )
    )
    # sourcing = ecriture reelle (creations NOUVEAU uniquement) ; aucun envoi mail,
    # aucun changement de statut de prospect existant.
    stats = run_sourcing(limit=limit)
    return stats


def _etape_crawl(limit: int) -> dict[str, Any]:
    """Etape 3 : crawl des 4 pages cibles (fetcher)."""
    from prospection.crawl.fetcher import run_crawl

    console.print(Panel.fit("[bold cyan]Etape 3/5 : Crawling des sites (4 pages cibles)[/bold cyan]", border_style="cyan"))
    stats = run_crawl(limit=limit)
    return stats


def _etape_qualify(limit: int) -> dict[str, Any]:
    """Etape 4 : qualification LLM (qualify)."""
    from prospection.llm.qualify import run_qualify

    console.print(Panel.fit("[bold cyan]Etape 4/5 : Qualification LLM (Qwen3.8_Flash-3)[/bold cyan]", border_style="cyan"))
    stats = run_qualify(limit=limit)
    return stats


def _etape_followups(limit: int, dry_run: bool) -> dict[str, Any]:
    """Etape 5 : relances J+7 (followups)."""
    from prospection.mail.followups import run_followups

    console.print(Panel.fit("[bold cyan]Etape 5/5 : Relances J+7 (ENVOYE sans reponse)[/bold cyan]", border_style="cyan"))
    stats = run_followups(limit=limit, dry_run=dry_run)
    return stats


# ---------------------------------------------------------------------------
# Resume du pipeline
# ---------------------------------------------------------------------------
def _resume_pipeline(resultats: dict[str, dict[str, Any]], elapsed: float) -> None:
    """Affiche un tableau recapitulatif rich des etapes du pipeline."""
    table = Table(title="Pipeline — Resume", show_lines=False)
    table.add_column("Etape", style="cyan", no_wrap=True)
    table.add_column("Statut", justify="center", style="green")
    table.add_column("Metriques cles", style="white")

    etapes_info = [
        ("sourcing", "inserees", "doublons"),
        ("find_urls", "trouvees", "non_trouvees"),
        ("dork_radar", "inserees", "doublons"),
        ("github_orgs", "inserees", "doublons"),
        ("bonne_alternance", "inserees", "doublons"),
        ("crawl", "crawles_ok", "refuses"),
        ("qualify", "qualifies", "refuses"),
        ("followups", "relances", "bounces"),
    ]

    for nom, key1, key2 in etapes_info:
        stats = resultats.get(nom)
        if not stats:
            # Etape absente (--sources/--skip) ou sans statistique : ligne tolerante.
            table.add_row(nom, "[dim]skip[/dim]", "—")
            continue
        v1 = stats.get(key1, 0)
        v2 = stats.get(key2, 0)
        metrique = f"{key1}={v1}, {key2}={v2}"
        table.add_row(nom, "[green]OK[/green]", metrique)

    console.print()
    console.print(table)
    console.print(f"\n[dim]Temps total : {elapsed:.1f}s[/dim]\n")


def _afficher_statuts() -> None:
    """Affiche un resume rapide des statuts des prospects en base."""
    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        rows = conn.execute(
            "SELECT statut, COUNT(*) AS n FROM prospects GROUP BY statut ORDER BY n DESC"
        ).fetchall()
        if not rows:
            console.print("[yellow]Aucun prospect en base.[/yellow]")
            return
        table = Table(title="Prospects par statut", show_lines=False)
        table.add_column("Statut", style="cyan", no_wrap=True)
        table.add_column("Nombre", justify="right", style="green")
        couleurs = {
            "NOUVEAU": "white",
            "A_CRAWLER": "yellow",
            "CRAWLE": "blue",
            "A_QUALIFIER": "yellow",
            "QUALIFIE": "bold green",
            "A_ENVOYER": "cyan",
            "ENVOYE": "bold blue",
            "RELANCE": "magenta",
            "REPONDU": "green",
            "REFUSE": "dim",
            "BOUNCE": "red",
            "ERREUR_MX": "red",
            "ERREUR_CRAWL": "red",
            "ERREUR_LLM": "red",
            "URL_NON_TROUVEE": "yellow",
        }
        total = 0
        for r in rows:
            couleur = couleurs.get(r["statut"], "white")
            table.add_row(r["statut"], f"[{couleur}]{r['n']}[/{couleur}]")
            total += r["n"]
        console.print(table)
        console.print(f"[bold]Total : {total} prospects[/bold]\n")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
def _normaliser_sources(sources: str) -> set[str]:
    """Normalise l'option ``--sources`` en un sous-ensemble de :data:`SOURCES_ETAPE_1`.

    ``all`` (ou valeur vide) active les cinq sources. Une valeur inconnue
    declenche un simple avertissement jaune listant les valeurs valides, sans
    interrompre le pipeline.
    """
    demandes = {s.strip().lower() for s in sources.split(",") if s.strip()}
    if not demandes or "all" in demandes:
        demandes = set(SOURCES_ETAPE_1)
    inconnues = sorted(demandes - set(SOURCES_ETAPE_1))
    if inconnues:
        console.print(
            f"[yellow]Source(s) inconnue(s) ignoree(s) : {', '.join(inconnues)}. "
            f"Valeurs valides : {', '.join(SOURCES_ETAPE_1)}, all.[/yellow]"
        )
    return demandes & set(SOURCES_ETAPE_1)


@app.command()
def run(
    limit: int = typer.Option(
        10, "--limit", help="Nombre maximum de prospects a traiter par etape."
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Mode simulation pour les relances (defaut : True). "
        "N'affecte QUE l'etape followups ; les autres etapes sont toujours reelles.",
    ),
    skip: str = typer.Option(
        "", "--skip",
        help="Etapes a ignorer, separees par virgules (ex: 'sourcing,find_urls').",
    ),
    retry_urls: bool = typer.Option(
        False, "--retry-urls",
        help="Inclut les prospects URL_NON_TROUVEE dans l'etape find_urls "
        "(en plus des NOUVEAU) pour réessayer la recherche d'URL.",
    ),
    sources: str = typer.Option(
        "all",
        "--sources",
        help="Sources de l'etape 1, separees par virgules : "
        "api_gouv,find_urls,dork_radar,github_orgs,bonne_alternance (defaut: all).",
    ),
) -> None:
    """Enchaine les etapes du pipeline : sourcing -> find_urls -> crawl -> qualify -> followups.

    L'etape 1 (sourcing) regroupe CINQ sources web filtrables par --sources :
    api_gouv, find_urls, dork_radar, github_orgs, bonne_alternance. La valeur
    'all' (defaut) les active toutes ; --skip reste prioritaire sur --sources.
    Une valeur inconnue est signalee en avertissement sans interrompre le
    pipeline. Les modules dork_radar, github_orgs et bonne_alternance sont
    optionnels (sous-etape ignoree s'ils manquent).

    Le drapeau --dry-run/--no-dry-run ne pilote QUE les relances (etape 5). Les
    sources de l'etape 1 inserent reellement les nouvelles entreprises et leurs
    prospects NOUVEAU (le sourcing n'est jamais en simulation dans le pipeline),
    sans jamais envoyer de mail ni modifier le statut d'un prospect existant.

    IMPORTANT : Les prospects QUALIFIE ne sont JAMAIS envoyes automatiquement.
    Le pipeline s'arrete apres l'etape 'qualify' et laisse l'operateur valider
    manuellement via 'python -m prospection.mail.review' (transition QUALIFIE -> A_ENVOYER).
    L'etape 'followups' ne touche QUE les prospects ENVOYE de plus de J+7.
    """
    cfg = get_config()
    skip_set = {s.strip().lower() for s in skip.split(",") if s.strip()}
    sources_set = _normaliser_sources(sources)

    console.print(
        f"\n[bold cyan]Pipeline de prospection[/bold cyan] — limit={limit}, "
        f"dry_run={dry_run}, skip={skip_set or 'none'}\n"
        f"  Base : {cfg.db_path}\n"
        f"  Sources etape 1 : {', '.join(SOURCES_ETAPE_1)} (actives : "
        f"{', '.join(sorted(sources_set)) or 'none'})\n"
        f"  Quota : {cfg.envoi.quota_journalier}/jour | Relance J+{cfg.relance.delai_jours} "
        f"(max {cfg.relance.max_relances})\n"
    )

    resultats: dict[str, dict[str, Any]] = {}
    t0 = time.time()

    # --- Etape 1 : Sourcing (5 sources web, --skip prioritaire sur --sources) ---
    # Sous-bloc 1a : api_gouv.
    if "sourcing" in skip_set:
        console.print("[dim]Etape 1/5 (sourcing) : ignoree (--skip sourcing)[/dim]\n")
        resultats["sourcing"] = {}
    elif "api_gouv" not in sources_set:
        console.print("[dim]Etape 1/5 (api_gouv) : ignoree (--sources)[/dim]\n")
        resultats["sourcing"] = {}
    else:
        try:
            resultats["sourcing"] = _etape_sourcing(limit)
        except Exception as exc:
            logger.exception("Erreur etape sourcing")
            console.print(f"[red bold]Erreur sourcing : {exc}[/red bold]\n")
            resultats["sourcing"] = {"inserees": 0, "doublons": 0, "traitees": 0, "erreur": str(exc)}

    # Sous-bloc 1b : find_urls.
    if "find_urls" in skip_set or "urls" in skip_set:
        console.print("[dim]Etape 2/5 (find_urls) : ignoree (--skip)[/dim]\n")
        resultats["find_urls"] = {}
    elif "find_urls" not in sources_set:
        console.print("[dim]Etape 1/5 (find_urls) : ignoree (--sources)[/dim]\n")
        resultats["find_urls"] = {}
    else:
        try:
            resultats["find_urls"] = _etape_find_urls(limit, retry=retry_urls)
        except Exception as exc:
            logger.exception("Erreur etape find_urls")
            console.print(f"[red bold]Erreur find_urls : {exc}[/red bold]\n")
            resultats["find_urls"] = {"trouvees": 0, "non_trouvees": 0, "traitees": 0, "erreur": str(exc)}

    # Sous-bloc 1c : dork_radar.
    if "dork_radar" in skip_set or "dork" in skip_set:
        console.print("[dim]Etape 1/5 (dork_radar) : ignoree (--skip)[/dim]\n")
        resultats["dork_radar"] = {}
    elif "dork_radar" not in sources_set:
        console.print("[dim]Etape 1/5 (dork_radar) : ignoree (--sources)[/dim]\n")
        resultats["dork_radar"] = {}
    else:
        try:
            resultats["dork_radar"] = _etape_dork_radar(limit)
        except Exception as exc:
            logger.exception("Erreur etape dork_radar")
            console.print(f"[red bold]Erreur dork_radar : {exc}[/red bold]\n")
            resultats["dork_radar"] = {"inserees": 0, "doublons": 0, "traitees": 0, "erreur": str(exc)}

    # Sous-bloc 1d : github_orgs.
    if "github_orgs" in skip_set or "github" in skip_set:
        console.print("[dim]Etape 1/5 (github_orgs) : ignoree (--skip)[/dim]\n")
        resultats["github_orgs"] = {}
    elif "github_orgs" not in sources_set:
        console.print("[dim]Etape 1/5 (github_orgs) : ignoree (--sources)[/dim]\n")
        resultats["github_orgs"] = {}
    else:
        try:
            resultats["github_orgs"] = _etape_github_orgs(limit)
        except Exception as exc:
            logger.exception("Erreur etape github_orgs")
            console.print(f"[red bold]Erreur github_orgs : {exc}[/red bold]\n")
            resultats["github_orgs"] = {"inserees": 0, "doublons": 0, "traitees": 0, "erreur": str(exc)}

    # Sous-bloc 1e : bonne_alternance (La Bonne Alternance / InserJeune).
    if "bonne_alternance" in skip_set or "lba" in skip_set:
        console.print("[dim]Etape 1/5 (bonne_alternance) : ignoree (--skip)[/dim]\n")
        resultats["bonne_alternance"] = {}
    elif "bonne_alternance" not in sources_set:
        console.print("[dim]Etape 1/5 (bonne_alternance) : ignoree (--sources)[/dim]\n")
        resultats["bonne_alternance"] = {}
    else:
        try:
            resultats["bonne_alternance"] = _etape_bonne_alternance(limit)
        except Exception as exc:
            logger.exception("Erreur etape bonne_alternance")
            console.print(f"[red bold]Erreur bonne_alternance : {exc}[/red bold]\n")
            resultats["bonne_alternance"] = {"inserees": 0, "doublons": 0, "traitees": 0, "erreur": str(exc)}

    # Etape 3 : Crawl
    if "crawl" in skip_set or "fetcher" in skip_set:
        console.print("[dim]Etape 3/5 (crawl) : ignoree (--skip)[/dim]\n")
        resultats["crawl"] = {}
    else:
        try:
            resultats["crawl"] = _etape_crawl(limit)
        except Exception as exc:
            logger.exception("Erreur etape crawl")
            console.print(f"[red bold]Erreur crawl : {exc}[/red bold]\n")
            resultats["crawl"] = {"crawles_ok": 0, "refuses": 0, "erreurs": 0, "traitees": 0, "erreur": str(exc)}

    # Etape 4 : Qualification LLM
    if "qualify" in skip_set or "llm" in skip_set:
        console.print("[dim]Etape 4/5 (qualify) : ignoree (--skip)[/dim]\n")
        resultats["qualify"] = {}
    else:
        try:
            resultats["qualify"] = _etape_qualify(limit)
        except Exception as exc:
            logger.exception("Erreur etape qualify")
            console.print(f"[red bold]Erreur qualify : {exc}[/red bold]\n")
            resultats["qualify"] = {"qualifies": 0, "refuses": 0, "erreurs": 0, "traitees": 0, "erreur": str(exc)}

    # Etape 5 : Relances J+7 (dry-run par defaut, ne touche que les ENVOYE)
    if "followups" in skip_set or "relances" in skip_set:
        console.print("[dim]Etape 5/5 (followups) : ignoree (--skip)[/dim]\n")
        resultats["followups"] = {}
    else:
        try:
            resultats["followups"] = _etape_followups(limit, dry_run)
        except Exception as exc:
            logger.exception("Erreur etape followups")
            console.print(f"[red bold]Erreur followups : {exc}[/red bold]\n")
            resultats["followups"] = {"vus": 0, "relances": 0, "bounces": 0, "erreur": str(exc)}

    elapsed = time.time() - t0

    # Resume
    _resume_pipeline(resultats, elapsed)
    _afficher_statuts()

    # Rappel important : les prospects QUALIFIE necessitent une validation humaine
    conn = connect(cfg.db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM prospects WHERE statut = 'QUALIFIE'"
        ).fetchone()
        nb_qualifie = int(row["n"]) if row else 0
    finally:
        conn.close()

    if nb_qualifie > 0:
        console.print(
            f"[bold yellow]Rappel :[/bold yellow] {nb_qualifie} prospect(s) QUALIFIE "
            f"attende(nt) la validation humaine.\n"
            f"  -> Lancez : python -m prospection.mail.review\n"
            f"  -> Puis    : python -m prospection.mail.sender --no-dry-run\n"
        )
    else:
        console.print(
            "[dim]Aucun prospect QUALIFIE en attente de validation humaine.[/dim]\n"
        )


@app.command()
def status() -> None:
    """Affiche un resume rapide des statuts des prospects en base."""
    _afficher_statuts()


@app.command()
def retry(
    statut: str = typer.Option(
        "",
        "--statut",
        help="Statut d'erreur a retenter : ERREUR_CRAWL ou ERREUR_LLM (defaut : les deux).",
    ),
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de prospects a retenter."
    ),
    dry_run: bool = typer.Option(
        True, "--dry-run/--no-dry-run",
        help="Si True (defaut), affiche seulement les prospects a retenter sans modifier la base.",
    ),
) -> None:
    """Remet les prospects en ERREUR_CRAWL/ERREUR_LLM dans le flux pour retraitement.

    Transitions autorisees (machine a etats) :
      * ERREUR_CRAWL -> A_CRAWLER (le fetcher reessaiera le crawl).
      * ERREUR_LLM   -> A_QUALIFIER (le qualifyur reessaiera la qualification LLM).

    En mode --dry-run (defaut), affiche uniquement les prospects concernes.
    En mode --no-dry-run, applique les transitions et relance le traitement.

    Apres retry, lancez les etapes appropriees :
      python -m prospection.crawl.fetcher --limit N    (pour ERREUR_CRAWL)
      python -m prospection.llm.qualify --limit N       (pour ERREUR_LLM)
    """
    from prospection.db import (
        STATUT_ERREUR_CRAWL,
        STATUT_ERREUR_LLM,
        STATUT_A_CRAWLER,
        STATUT_A_QUALIFIER,
        connect,
        transition,
    )

    statut = statut.upper().strip() if statut else ""
    statuts_a_traiter = []
    if statut in ("", "ERREUR_CRAWL"):
        statuts_a_traiter.append(STATUT_ERREUR_CRAWL)
    if statut in ("", "ERREUR_LLM"):
        statuts_a_traiter.append(STATUT_ERREUR_LLM)
    if statut and statut not in ("ERREUR_CRAWL", "ERREUR_LLM"):
        console.print(
            f"[red]Statut invalide : {statut!r}. "
            f"Valeurs acceptees : ERREUR_CRAWL, ERREUR_LLM (ou vide pour les deux).[/red]"
        )
        raise typer.Exit(code=2)

    console.print(
        f"\n[bold cyan]Retry[/bold cyan] — prospects en erreur reessayable "
        f"({', '.join(statuts_a_traiter)}) — limit={limit} — "
        f"{'DRY-RUN' if dry_run else 'REEL'}\n"
    )

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        # Recuperer les prospects en erreur
        placeholders = ",".join("?" * len(statuts_a_traiter))
        rows = conn.execute(
            f"""
            SELECT p.id AS prospect_id, p.statut, p.note, p.email_contact,
                   e.id AS entreprise_id, e.nom, e.site_url, e.ville
            FROM prospects p
            JOIN entreprises e ON e.id = p.entreprise_id
            WHERE p.statut IN ({placeholders})
            ORDER BY p.priorite DESC, p.id ASC
            LIMIT ?
            """,
            (*statuts_a_traiter, limit),
        ).fetchall()

        if not rows:
            console.print(
                f"[green]Aucun prospect en {', '.join(statuts_a_traiter)}. "
                f"Rien a retenter.[/green]"
            )
            raise typer.Exit(code=0)

        console.print(f"[bold]{len(rows)} prospect(s) a retenter :[/bold]\n")

        table = Table(title="Prospects en erreur reessayable", show_lines=False)
        table.add_column("ID", justify="right", style="cyan")
        table.add_column("Entreprise", style="white")
        table.add_column("Statut", style="yellow")
        table.add_column("Site", style="blue")
        table.add_column("Note", style="dim")
        for r in rows:
            couleur = "red" if r["statut"] == STATUT_ERREUR_CRAWL else "magenta"
            table.add_row(
                str(r["prospect_id"]),
                (r["nom"] or "")[:30],
                f"[{couleur}]{r['statut']}[/{couleur}]",
                (r["site_url"] or "")[:35],
                (r["note"] or "")[:50],
            )
        console.print(table)

        if dry_run:
            console.print(
                f"\n[yellow]DRY-RUN[/yellow] — {len(rows)} prospect(s) seraient remis dans le flux. "
                f"Relancez avec --no-dry-run pour appliquer."
            )
            raise typer.Exit(code=0)

        # Mode reel : appliquer les transitions
        console.print()
        nb_retries = 0
        nb_erreurs = 0
        for r in rows:
            pid = r["prospect_id"]
            ancien = r["statut"]
            if ancien == STATUT_ERREUR_CRAWL:
                cible = STATUT_A_CRAWLER
            elif ancien == STATUT_ERREUR_LLM:
                cible = STATUT_A_QUALIFIER
            else:
                continue
            try:
                a, n = transition(conn, pid, cible, note=f"Retry depuis {ancien}", commit=True)
                console.print(
                    f"  [green]#{pid}[/green] {r['nom'][:30]:<30} "
                    f"[{ancien} -> {cible}][/green]"
                )
                nb_retries += 1
            except ValueError as exc:
                console.print(
                    f"  [red]#{pid}[/red] {r['nom'][:30]:<30} "
                    f"ERREUR : {exc}[/red]"
                )
                nb_erreurs += 1

        console.print(
            f"\n[bold green]{nb_retries} prospect(s) remis dans le flux[/bold green] "
            f"({nb_erreurs} erreur(s))."
        )
        if nb_retries > 0:
            console.print(
                f"\n[bold]Prochaines etapes recommandees :[/bold]\n"
                f"  python -m prospection.crawl.fetcher --limit {limit}   "
                f"(pour ERREUR_CRAWL -> A_CRAWLER)\n"
                f"  python -m prospection.llm.qualify --limit {limit}      "
                f"(pour ERREUR_LLM -> A_QUALIFIER)\n"
                f"  python -m prospection.pipeline run --limit {limit} --skip sourcing,find_urls\n"
            )
    finally:
        conn.close()


def main() -> None:
    """Point d'entree pour ``python -m prospection.pipeline``."""
    app()


if __name__ == "__main__":
    main()
