"""Configuration centrale du logging pour le pipeline de prospection.

Tous les modules utilisent ``logging.getLogger("prospection.xxx")`` mais aucune
configuration centrale n'etait definie. Ce module fournit :

  * :func:`setup_logging` — configure le logger racine ``prospection`` avec
    un handler fichier (rotation 10 MB, 5 backups) dans ``logs/`` et un
    handler console (niveaux configurables).
  * :func:`get_logger` — raccourci pour obtenir un logger nomme ``prospection.xxx``.
  * CLI Typer : ``python -m prospection.logging_config init`` pour initialiser
    le logging et verifier la configuration.

Format de log :
    2026-12-11 14:30:00 [INFO] prospection.crawl.fetcher: Crawl de https://exemple.fr/

Fichier de log :
    logs/prospection.log           (fichier courant)
    logs/prospection.log.1         (backup 1)
    logs/prospection.log.2         (backup 2)
    ... jusqu'a 5 backups

Niveaux :
    --level DEBUG|INFO|WARNING|ERROR (defaut : INFO)
    --console-level DEBUG|INFO|WARNING|ERROR (defaut : WARNING, moins verbeux en console)
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.logging import RichHandler

from prospection.config import get_config

app = typer.Typer(
    name="logging_config",
    help="Configuration du logging (fichier logs/prospection.log avec rotation).",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()

# Niveaux de log supportes
_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

# Format du log fichier (sans couleur, pour analyse)
_FILE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_FILE_DATEFMT = "%Y-%m-%d %H:%M:%S"

# Drapeau pour eviter de reconfigurer le logging plusieurs fois
_LOGGING_CONFIGURED = False


def setup_logging(
    level: str = "INFO",
    console_level: str = "WARNING",
    log_file: Optional[Path] = None,
) -> logging.Logger:
    """Configure le logger racine ``prospection`` avec handlers fichier et console.

    Args:
        level: Niveau de log pour le fichier (DEBUG, INFO, WARNING, ERROR).
        console_level: Niveau de log pour la console (defaut WARNING, moins verbeux).
        log_file: Chemin du fichier de log (defaut : cfg.logs_dir / prospection.log).

    Returns:
        Le logger racine ``prospection`` configure.
    """
    global _LOGGING_CONFIGURED

    cfg = get_config()
    if log_file is None:
        log_file = cfg.logs_dir / "prospection.log"

    # Creer le dossier logs/ s'il n'existe pas
    log_file.parent.mkdir(parents=True, exist_ok=True)

    # Logger racine "prospection"
    root_logger = logging.getLogger("prospection")
    root_logger.setLevel(_LOG_LEVELS.get(level.upper(), logging.INFO))

    # Si deja configure, on garde la config existante (evite les doublons de handlers)
    if _LOGGING_CONFIGURED and root_logger.handlers:
        return root_logger

    # Supprimer les handlers existants (au cas ou)
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    # Handler fichier avec rotation (10 MB, 5 backups, UTF-8)
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(_LOG_LEVELS.get(level.upper(), logging.INFO))
    file_formatter = logging.Formatter(_FILE_FORMAT, datefmt=_FILE_DATEFMT)
    file_handler.setFormatter(file_formatter)
    root_logger.addHandler(file_handler)

    # Handler console (RichHandler pour couleurs)
    console_handler = RichHandler(
        console=console,
        show_time=True,
        show_level=True,
        show_path=False,
        markup=True,
        rich_tracebacks=True,
    )
    console_handler.setLevel(_LOG_LEVELS.get(console_level.upper(), logging.WARNING))
    root_logger.addHandler(console_handler)

    root_logger.propagate = False
    _LOGGING_CONFIGURED = True

    root_logger.debug(
        f"Logging configure : file={log_file} (level={level}), console_level={console_level}"
    )

    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Retourne un logger nomme ``prospection.{name}``.

    Si le logging n'a pas encore ete configure via :func:`setup_logging`,
    cette fonction le configure automatiquement avec les valeurs par defaut
    (INFO fichier, WARNING console).
    """
    if not _LOGGING_CONFIGURED:
        setup_logging()
    return logging.getLogger(f"prospection.{name}")


@app.command()
def init(
    level: str = typer.Option(
        "INFO", "--level", "-l",
        help="Niveau de log fichier (DEBUG, INFO, WARNING, ERROR).",
    ),
    console_level: str = typer.Option(
        "WARNING", "--console-level", "-c",
        help="Niveau de log console (DEBUG, INFO, WARNING, ERROR).",
    ),
) -> None:
    """Initialise la configuration du logging et verifie le fichier de log."""
    if level.upper() not in _LOG_LEVELS:
        console.print(f"[red]Niveau invalide : {level!r}. Valeurs : {', '.join(_LOG_LEVELS)}[/red]")
        raise typer.Exit(code=2)
    if console_level.upper() not in _LOG_LEVELS:
        console.print(f"[red]Niveau console invalide : {console_level!r}. Valeurs : {', '.join(_LOG_LEVELS)}[/red]")
        raise typer.Exit(code=2)

    logger = setup_logging(level=level, console_level=console_level)

    cfg = get_config()
    log_file = cfg.logs_dir / "prospection.log"

    console.print()
    console.print("[bold cyan]Configuration du logging[/bold cyan]")
    console.print(f"  Dossier logs   : {cfg.logs_dir}")
    console.print(f"  Fichier log    : {log_file}")
    console.print(f"  Niveau fichier : {level.upper()}")
    console.print(f"  Niveau console : {console_level.upper()}")
    console.print(f"  Rotation       : 10 MB, 5 backups")
    console.print(f"  Format         : {_FILE_FORMAT}")
    console.print()

    # Verifier que le fichier de log est accessible en ecriture
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"# Logging initialise le {logging.Formatter().formatTime(logging.LogRecord('', 0, '', 0, '', (), None))}\n")
        console.print(f"[green]OK — Fichier de log accessible en ecriture.[/green]")
        size = log_file.stat().st_size
        console.print(f"  Taille actuelle : {size} octets ({size / 1024:.1f} KB)")
    except OSError as exc:
        console.print(f"[red]ERREUR — Impossible d'ecrire dans {log_file} : {exc}[/red]")
        raise typer.Exit(code=1)

    # Logguer un message de test a chaque niveau
    logger.debug("Message de test DEBUG")
    logger.info("Message de test INFO")
    logger.warning("Message de test WARNING")
    logger.error("Message de test ERROR")

    console.print()
    console.print("[dim]Messages de test ecrits dans le fichier de log.[/dim]")
    console.print(f"[dim]Voir : {log_file}[/dim]")


@app.command()
def show(
    lines: int = typer.Option(
        50, "--lines", "-n",
        help="Nombre de lignes a afficher (defaut : 50).",
    ),
    level: str = typer.Option(
        "", "--level", "-l",
        help="Filtrer par niveau (DEBUG, INFO, WARNING, ERROR).",
    ),
) -> None:
    """Affiche les dernieres lignes du fichier de log."""
    cfg = get_config()
    log_file = cfg.logs_dir / "prospection.log"

    if not log_file.exists():
        console.print(f"[yellow]Fichier de log introuvable : {log_file}[/yellow]")
        console.print("[dim]Lancez 'python -m prospection.logging_config init' pour le creer.[/dim]")
        raise typer.Exit(code=0)

    # Lire les dernieres lignes
    try:
        content = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        console.print(f"[red]Erreur de lecture : {exc}[/red]")
        raise typer.Exit(code=1)

    all_lines = content.splitlines()
    if level:
        level_upper = level.upper()
        all_lines = [l for l in all_lines if f"[{level_upper}]" in l]

    # Afficher les dernieres N lignes
    tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
    console.print(f"[bold cyan]Dernieres {len(tail)} lignes de {log_file}[/bold cyan]\n")
    for line in tail:
        # Coloriser par niveau
        if "[ERROR]" in line:
            console.print(f"[red]{line}[/red]")
        elif "[WARNING]" in line:
            console.print(f"[yellow]{line}[/yellow]")
        elif "[INFO]" in line:
            console.print(f"[dim]{line}[/dim]")
        elif "[DEBUG]" in line:
            console.print(f"[dim blue]{line}[/dim blue]")
        else:
            console.print(line)


@app.command()
def clear() -> None:
    """Vide le fichier de log courant (garde les backups .1, .2, ...)."""
    cfg = get_config()
    log_file = cfg.logs_dir / "prospection.log"

    if not log_file.exists():
        console.print(f"[yellow]Fichier de log introuvable : {log_file}[/yellow]")
        raise typer.Exit(code=0)

    size_before = log_file.stat().st_size
    log_file.write_text("", encoding="utf-8")
    console.print(
        f"[green]Fichier de log vide : {log_file}[/green] "
        f"[dim]({size_before} octets supprimes)[/dim]"
    )


def main() -> None:
    """Point d'entree pour ``python -m prospection.logging_config``."""
    app()


if __name__ == "__main__":
    main()
