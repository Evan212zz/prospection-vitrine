"""Chargement centralisé de la configuration prospection.

Deux sources sont fusionnées :
  * ``.env``  -> secrets et variables d'environnement (python-dotenv).
  * ``config.toml`` -> paramètres métier du pipeline (tomllib, stdlib 3.11+).

L'API publique est : ``get_config() -> Config`` (mis en cache, rechargé via
``reload_config()``). Tous les chemins sont des :class:`pathlib.Path` et tous
les fichiers sont lus en UTF-8.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Racine du projet : src/prospection/config.py -> parents[2] = racine
# ---------------------------------------------------------------------------
PROSPECTION_ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_TOML_PATH: Path = PROSPECTION_ROOT / "config.toml"
DEFAULT_ENV_PATH: Path = PROSPECTION_ROOT / ".env"
DEFAULT_DB_PATH: Path = PROSPECTION_ROOT / "prospection.db"
DEFAULT_DATA_DIR: Path = PROSPECTION_ROOT / "data"
DEFAULT_LOGS_DIR: Path = PROSPECTION_ROOT / "logs"


# ---------------------------------------------------------------------------
# Défauts sûrs des paramètres de suivi (aucun secret ici, que du métier)
# ---------------------------------------------------------------------------
# Jours d'envoi, convention ISO documentée : lundi=1 ... dimanche=7. Intent
# métier « mardi à jeudi » -> [2, 3, 4] (défaut aligné sur config.toml).
SEND_DAYS_DEFAUT: list[int] = [2, 3, 4]
SEND_HOUR_START_DEFAUT: int = 8
SEND_HOUR_END_DEFAUT: int = 10
RELANCE_MAX_DEFAUT: int = 2
RELANCE_MIN_DAYS_DEFAUT: int = 7
RELANCE_MAX_DAYS_DEFAUT: int = 10
CV_MAX_SIZE_MB_DEFAUT: int = 2

_JOURS_FR: dict[int, str] = {
    1: "lundi", 2: "mardi", 3: "mercredi", 4: "jeudi",
    5: "vendredi", 6: "samedi", 7: "dimanche",
}


# ---------------------------------------------------------------------------
# Dataclasses typées (une par section du TOML + env)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ProfilConfig:
    intitule: str
    formation: str
    periode: str
    duree_semaines: int
    competences: list[str]
    ville_base: str
    # Liens du candidat (GitHub personnel et portfolio/projet tutoriel).
    # Vides = non renseignés : l'expéditeur les omet alors dans le mail.
    github_url: str = ""
    portfolio_url: str = ""


@dataclass(frozen=True)
class GeographieConfig:
    villes: list[str]
    rayon_km: int
    departements: list[str]
    teletravail: bool


@dataclass(frozen=True)
class SourcingConfig:
    codes_naf: list[str]
    types_entreprise: list[str]
    sources: list[str]
    page_sleep_sec: float
    max_par_source: int


@dataclass(frozen=True)
class CrawlConfig:
    pages_cibles: list[str]
    timeout_sec: int
    concurrency: int
    user_agent: str
    respect_robots: bool


@dataclass(frozen=True)
class LlmConfig:
    model_qualif: str
    model_relance: str
    temperature: float
    max_tokens: int
    max_input_tokens: int


@dataclass(frozen=True)
class EnvoiConfig:
    smtp_host: str
    smtp_port: int
    use_starttls: bool
    delay_min_sec: int
    delay_max_sec: int
    pause_every: int
    pause_duration_min: int
    pause_duration_max: int
    quota_journalier: int
    # Fenêtre d'envoi : jours ISO (lundi=1 ... dimanche=7) et plage d'heures.
    # send_days est toujours une liste d'ints triée sans doublon, validée 1..7.
    send_days: list[int] = field(default_factory=lambda: list(SEND_DAYS_DEFAUT))
    send_hour_start: int = SEND_HOUR_START_DEFAUT
    send_hour_end: int = SEND_HOUR_END_DEFAUT
    # Taille maximale tolérée pour le CV joint (Mo) : au-delà l'envoi est
    # refusé avant même d'ouvrir la connexion SMTP.
    cv_max_size_mb: int = CV_MAX_SIZE_MB_DEFAUT


@dataclass(frozen=True)
class RelanceConfig:
    delai_jours: int = 7
    max_relances: int = RELANCE_MAX_DEFAUT
    # Fenêtre de relance en jours : pas avant relance_min_days, pas après
    # relance_max_days (relance_min_days >= delai_jours à l'usage).
    relance_min_days: int = RELANCE_MIN_DAYS_DEFAUT
    relance_max_days: int = RELANCE_MAX_DAYS_DEFAUT


@dataclass(frozen=True)
class EnvConfig:
    """Variables issues du fichier ``.env`` (secrets + paramètres runtime)."""

    openai_base_url: str
    openai_api_key: str
    model_reasoning: str
    model_fast: str
    model_long: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    email_from: str
    email_signature: str
    quota_journalier: int
    tavily_api_key: str
    ollama_base_url: str
    ollama_model: str
    ollama_timeout_sec: float
    # Chemin du CV PDF obligatoire en pièce jointe (variable .env CV_PDF_PATH).
    # Vide -> repli sur ``data_dir / "cv.pdf"`` (géré par mail.sender).
    cv_pdf_path: str = ""


@dataclass(frozen=True)
class Config:
    """Configuration agrégée du pipeline de prospection."""

    profil: ProfilConfig
    geographie: GeographieConfig
    sourcing: SourcingConfig
    crawl: CrawlConfig
    llm: LlmConfig
    envoi: EnvoiConfig
    relance: RelanceConfig
    env: EnvConfig
    root: Path
    db_path: Path
    data_dir: Path
    logs_dir: Path


# ---------------------------------------------------------------------------
# Helpers de lecture
# ---------------------------------------------------------------------------
def _require(value: Any, key: str, source: str) -> Any:
    if value is None or value == "":
        raise KeyError(f"Clé manquante ou vide : '{key}' (source : {source})")
    return value


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "oui", "on"}
    return default


def _as_int_list(value: Any, defaut: list[int]) -> list[int]:
    """Convertit une valeur en liste d'ints (défaut appliqué si rien de lisible).

    Accepte une liste TOML (``[1, 2, 3]``) ou une chaîne séparée par virgules
    / points-virgules (``"1,2,3"``), ce qui permet de surcharger le même
    paramètre depuis l'environnement sans parser spécifique.
    """
    if value is None:
        return list(defaut)
    if isinstance(value, (list, tuple)):
        bruts: list[Any] = list(value)
    elif isinstance(value, str):
        bruts = [x for x in value.replace(";", ",").split(",") if x.strip()]
    else:
        return list(defaut)
    resultat: list[int] = []
    for element in bruts:
        try:
            resultat.append(int(element))
        except (TypeError, ValueError):
            continue
    return resultat


def _jours_envoi(value: Any) -> list[int]:
    """Jours d'envoi valides : entiers 1..7 (ISO), triés, sans doublon."""
    jours = sorted({j for j in _as_int_list(value, SEND_DAYS_DEFAUT) if 1 <= j <= 7})
    return jours or list(SEND_DAYS_DEFAUT)


def _heure(value: Any, defaut: int) -> int:
    """Heure bornée 0..23, défaut appliqué si la valeur est inexploitable."""
    try:
        return min(23, max(0, int(value)))
    except (TypeError, ValueError):
        return defaut


def load_env(env_path: Path | None = None) -> dict[str, str]:
    """Charge le fichier ``.env`` dans ``os.environ`` et retourne les paires."""
    path = Path(env_path) if env_path else DEFAULT_ENV_PATH
    if path.exists():
        load_dotenv(path, override=False, encoding="utf-8")
    # On renvoie une vue stable des variables qui nous intéressent.
    return {k: os.environ.get(k, "") for k in (
        "OPENAI_BASE_URL", "OPENAI_API_KEY", "MODEL_REASONING", "MODEL_FAST",
        "MODEL_LONG", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS",
        "EMAIL_FROM", "EMAIL_SIGNATURE", "QUOTA_JOURNALIER", "TAVILY_API_KEY",
        "OLLAMA_BASE_URL", "OLLAMA_MODEL", "OLLAMA_TIMEOUT_SEC", "CV_PDF_PATH",
    )}


def load_toml(toml_path: Path | None = None) -> dict[str, Any]:
    """Lit ``config.toml`` et retourne le dictionnaire brut."""
    path = Path(toml_path) if toml_path else DEFAULT_TOML_PATH
    if not path.exists():
        raise FileNotFoundError(f"config.toml introuvable : {path}")
    with path.open("rb") as fh:
        return tomllib.load(fh)


# ---------------------------------------------------------------------------
# Builders par section
# ---------------------------------------------------------------------------
def _build_profil(raw: dict[str, Any]) -> ProfilConfig:
    return ProfilConfig(
        intitule=str(_require(raw.get("intitule"), "profil.intitule", "config.toml")),
        formation=str(_require(raw.get("formation"), "profil.formation", "config.toml")),
        periode=str(_require(raw.get("periode"), "profil.periode", "config.toml")),
        duree_semaines=int(_require(raw.get("duree_semaines"), "profil.duree_semaines", "config.toml")),
        competences=[str(c) for c in raw.get("competences", [])],
        ville_base=str(_require(raw.get("ville_base"), "profil.ville_base", "config.toml")),
        github_url=str(raw.get("github_url", "") or "").strip(),
        portfolio_url=str(raw.get("portfolio_url", "") or "").strip(),
    )


def _build_geographie(raw: dict[str, Any]) -> GeographieConfig:
    return GeographieConfig(
        villes=[str(v) for v in raw.get("villes", [])],
        rayon_km=int(raw.get("rayon_km", 50)),
        departements=[str(d) for d in raw.get("departements", [])],
        teletravail=bool(raw.get("teletravail", False)),
    )


def _build_sourcing(raw: dict[str, Any]) -> SourcingConfig:
    return SourcingConfig(
        codes_naf=[str(c) for c in raw.get("codes_naf", [])],
        types_entreprise=[str(t) for t in raw.get("types_entreprise", [])],
        sources=[str(s) for s in raw.get("sources", [])],
        page_sleep_sec=_as_float(raw.get("page_sleep_sec", 0.3), 0.3),
        max_par_source=int(raw.get("max_par_source", 5000)),
    )


def _build_crawl(raw: dict[str, Any]) -> CrawlConfig:
    return CrawlConfig(
        pages_cibles=[str(p) for p in raw.get("pages_cibles", ["/", "/contact", "/mentions-legales", "/recrutement"])],
        timeout_sec=int(raw.get("timeout_sec", 15)),
        concurrency=int(raw.get("concurrency", 3)),
        user_agent=str(raw.get("user_agent", "Mozilla/5.0")),
        respect_robots=bool(raw.get("respect_robots", True)),
    )


def _build_llm(raw: dict[str, Any]) -> LlmConfig:
    return LlmConfig(
        model_qualif=str(raw.get("model_qualif", "Qwen3.8_Flash-3")),
        model_relance=str(raw.get("model_relance", "Qwen3.8_Flash-3")),
        temperature=_as_float(raw.get("temperature", 0.4), 0.4),
        max_tokens=int(raw.get("max_tokens", 600)),
        max_input_tokens=int(raw.get("max_input_tokens", 3500)),
    )


def _build_envoi(raw: dict[str, Any]) -> EnvoiConfig:
    quota_journalier = int(raw.get("quota_journalier", 35))
    send_hour_start = _heure(raw.get("send_hour_start"), SEND_HOUR_START_DEFAUT)
    send_hour_end = _heure(raw.get("send_hour_end"), SEND_HOUR_END_DEFAUT)
    if send_hour_start >= send_hour_end:
        # Fenêtre incohérente (nulle ou inversée) : retour sur les défauts sûrs.
        send_hour_start, send_hour_end = SEND_HOUR_START_DEFAUT, SEND_HOUR_END_DEFAUT
    cv_max_size_mb = int(_as_int(raw.get("cv_max_size_mb"), CV_MAX_SIZE_MB_DEFAUT))
    if cv_max_size_mb <= 0:
        cv_max_size_mb = CV_MAX_SIZE_MB_DEFAUT
    return EnvoiConfig(
        smtp_host=str(raw.get("smtp_host", "smtp.gmail.com")),
        smtp_port=int(raw.get("smtp_port", 587)),
        use_starttls=bool(raw.get("use_starttls", True)),
        delay_min_sec=int(raw.get("delay_min_sec", 45)),
        delay_max_sec=int(raw.get("delay_max_sec", 180)),
        pause_every=int(raw.get("pause_every", 10)),
        pause_duration_min=int(raw.get("pause_duration_min", 15)),
        pause_duration_max=int(raw.get("pause_duration_max", 30)),
        quota_journalier=quota_journalier,
        send_days=_jours_envoi(raw.get("send_days")),
        send_hour_start=send_hour_start,
        send_hour_end=send_hour_end,
        cv_max_size_mb=cv_max_size_mb,
    )


def _build_relance(raw: dict[str, Any]) -> RelanceConfig:
    """Construit RelanceConfig (délai, plafond de relances, fenêtre min/max).

    Les clés TOML s'écrivent ``relance_min_days`` / ``relance_max_days`` (mêmes
    noms que les attributs, pour lever toute ambiguïté avec la section
    ``[relance]``) ; les alias courts ``min_days`` / ``max_days`` sont acceptés
    par tolérance. La fenêtre est rendue cohérente : ``max_days >= min_days``.
    """
    delai_jours = int(raw.get("delai_jours", 7))
    relance_min_days = _as_int(
        raw.get("relance_min_days", raw.get("min_days")), RELANCE_MIN_DAYS_DEFAUT
    )
    if relance_min_days < 1:
        relance_min_days = RELANCE_MIN_DAYS_DEFAUT
    relance_max_days = _as_int(
        raw.get("relance_max_days", raw.get("max_days")), RELANCE_MAX_DAYS_DEFAUT
    )
    if relance_max_days < relance_min_days:
        relance_max_days = relance_min_days
    return RelanceConfig(
        delai_jours=delai_jours,
        # Défaut relevé à 2 (demande métier) : la valeur de config.toml prime.
        max_relances=int(raw.get("max_relances", RELANCE_MAX_DEFAUT)),
        relance_min_days=relance_min_days,
        relance_max_days=relance_max_days,
    )


def _clean_env(value: str | None) -> str:
    """Nettoie une valeur issue de .env : strip whitespace (espaces, tabs, CRLF).

    Les éditeurs Windows peuvent ajouter des espaces ou retours à la ligne
    en fin de ligne ; sans strip, les credentials SMTP (SMTP_USER, SMTP_PASS)
    et les en-têtes email (EMAIL_FROM) seraient corrompus, provoquant des
    échecs d'authentification (SMTPServerDisconnected) ou des envois vers une
    adresse mal formée.
    """
    return (value or "").strip()


SIGNATURE_DEFAUT: str = "Étudiant en 1ère année de BTS SIO (option SLAM) – Dole (39)"


def _build_env(env: dict[str, str], envoi: EnvoiConfig) -> EnvConfig:
    """Construit EnvConfig en laissant config.toml primer pour le quota SMTP.

    Toutes les valeurs string de .env sont nettoyées via :func:`_clean_env`
    (strip) pour éviter les whitespace parasites qui corrompraient les
    credentials SMTP ou les en-têtes email.

    Sémantique d'extinction d'Ollama (``OLLAMA_BASE_URL``) : le défaut
    ``http://localhost:11434/v1`` ne s'applique QUE si la clé est
    absente du dict ``env``. Si la clé est PRÉSENTE mais vide (ou réduite à
    des espaces après strip — par exemple ``OLLAMA_BASE_URL=`` dans .env),
    alors ``ollama_base_url`` vaut ``""`` : Ollama est explicitement
    DÉSACTIVÉ et la qualification passe uniquement par la passerelle.
    Un simple ``x or défaut`` ne permet pas de distinguer « absent » de
    « défini à vide », d'où le test explicite ``"OLLAMA_BASE_URL" in env``.
    NB : :func:`load_env` inclut toujours cette clé dans son dictionnaire
    (valeur ``""`` quand la variable est absente de l'environnement) ; via
    un ``.env`` ne définissant pas ``OLLAMA_BASE_URL``, le résultat est donc
    « désactivé » — le défaut n'intervient que pour un dict construit
    manuellement sans la clé (tests, appels directs).
    """
    quota = _as_int(_clean_env(env.get("QUOTA_JOURNALIER")), envoi.quota_journalier)
    if "OLLAMA_BASE_URL" in env and not _clean_env(env["OLLAMA_BASE_URL"]):
        # Clé définie mais vide -> Ollama désactivé.
        ollama_base_url = ""
    else:
        ollama_base_url = (
            _clean_env(env.get("OLLAMA_BASE_URL")) or "http://localhost:11434/v1"
        )
    return EnvConfig(
        openai_base_url=_clean_env(env.get("OPENAI_BASE_URL")) or "https://api.example.com/v1",
        openai_api_key=_clean_env(env.get("OPENAI_API_KEY")),
        model_reasoning=_clean_env(env.get("MODEL_REASONING")) or "GLM5.2",
        model_fast=_clean_env(env.get("MODEL_FAST")) or "Qwen3.8_Flash-3",
        model_long=_clean_env(env.get("MODEL_LONG")) or "MiniMax-M2.5",
        smtp_host=_clean_env(env.get("SMTP_HOST")) or envoi.smtp_host,
        smtp_port=_as_int(_clean_env(env.get("SMTP_PORT")), envoi.smtp_port),
        smtp_user=_clean_env(env.get("SMTP_USER")),
        smtp_pass=_clean_env(env.get("SMTP_PASS")),
        email_from=_clean_env(env.get("EMAIL_FROM")),
        email_signature=_clean_env(env.get("EMAIL_SIGNATURE")) or SIGNATURE_DEFAUT,
        quota_journalier=quota,
        tavily_api_key=_clean_env(env.get("TAVILY_API_KEY")),
        ollama_base_url=ollama_base_url,
        ollama_model=_clean_env(env.get("OLLAMA_MODEL")) or "qwen2.5-coder:14b",
        ollama_timeout_sec=_as_float(_clean_env(env.get("OLLAMA_TIMEOUT_SEC")), 2.0),
        cv_pdf_path=_clean_env(env.get("CV_PDF_PATH")),
    )


# ---------------------------------------------------------------------------
# API publique
# ---------------------------------------------------------------------------
_CONFIG_CACHE: Config | None = None


def load_config(
    toml_path: Path | None = None,
    env_path: Path | None = None,
    *,
    reload: bool = False,
) -> Config:
    """Construit (et met en cache) l'objet :class:`Config` complet.

    Parameters
    ----------
    toml_path, env_path :
        Chemins explicites (utiles pour les tests). Par défaut on utilise
        ``DEFAULT_TOML_PATH`` et ``DEFAULT_ENV_PATH`` à la racine du projet.
    reload :
        Force la reconstruction même si un cache existe.
    """
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None and not reload:
        return _CONFIG_CACHE

    toml_data = load_toml(toml_path)
    env_data = load_env(env_path)

    profil = _build_profil(toml_data["profil"])
    geographie = _build_geographie(toml_data.get("geographie", {}))
    sourcing = _build_sourcing(toml_data.get("sourcing", {}))
    crawl = _build_crawl(toml_data.get("crawl", {}))
    llm = _build_llm(toml_data.get("llm", {}))
    envoi = _build_envoi(toml_data.get("envoi", {}))
    relance = _build_relance(toml_data.get("relance", {}))
    env = _build_env(env_data, envoi)

    # Chemins : on garantit l'existence des dossiers data/ et logs/.
    data_dir = DEFAULT_DATA_DIR
    logs_dir = DEFAULT_LOGS_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    cfg = Config(
        profil=profil,
        geographie=geographie,
        sourcing=sourcing,
        crawl=crawl,
        llm=llm,
        envoi=envoi,
        relance=relance,
        env=env,
        root=PROSPECTION_ROOT,
        db_path=DEFAULT_DB_PATH,
        data_dir=data_dir,
        logs_dir=logs_dir,
    )
    _CONFIG_CACHE = cfg
    return cfg


def get_config() -> Config:
    """Accès au :class:`Config` mis en cache (construit au premier appel)."""
    return load_config()


def reload_config(
    toml_path: Path | None = None,
    env_path: Path | None = None,
) -> Config:
    """Force le rechargement de la configuration (tests / hot-reload)."""
    return load_config(toml_path=toml_path, env_path=env_path, reload=True)


__all__ = [
    "PROSPECTION_ROOT",
    "DEFAULT_TOML_PATH",
    "DEFAULT_ENV_PATH",
    "DEFAULT_DB_PATH",
    "DEFAULT_DATA_DIR",
    "DEFAULT_LOGS_DIR",
    "SEND_DAYS_DEFAUT",
    "SEND_HOUR_START_DEFAUT",
    "SEND_HOUR_END_DEFAUT",
    "RELANCE_MAX_DEFAUT",
    "RELANCE_MIN_DAYS_DEFAUT",
    "RELANCE_MAX_DAYS_DEFAUT",
    "CV_MAX_SIZE_MB_DEFAUT",
    "ProfilConfig",
    "GeographieConfig",
    "SourcingConfig",
    "CrawlConfig",
    "LlmConfig",
    "EnvoiConfig",
    "RelanceConfig",
    "EnvConfig",
    "Config",
    "load_env",
    "load_toml",
    "load_config",
    "get_config",
    "reload_config",
]


# ---------------------------------------------------------------------------
# CLI Typer : python -m prospection.config show
# ---------------------------------------------------------------------------
import typer  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

app = typer.Typer(
    name="config",
    help="Affiche et valide la configuration du pipeline (config.toml + .env).",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


def _masquer_secret(valeur: str) -> str:
    """Masque une valeur sensible : affiche seulement les 4 premiers et 4 derniers caracteres."""
    if not valeur or len(valeur) <= 12:
        return "***"
    return f"{valeur[:4]}...{valeur[-4:]}"


def _formater_jours(jours: list[int]) -> str:
    """Formate des jours ISO (1=lundi ... 7=dimanche) en libelles francais."""
    if not jours:
        return "(aucun)"
    return ", ".join(f"{j} ({_JOURS_FR.get(j, 'inconnu')})" for j in jours)


@app.command()
def show(
    secrets: bool = typer.Option(
        False, "--secrets",
        help="Affiche les secrets (.env) en clair (defaut : masques).",
    ),
) -> None:
    """Affiche la configuration chargee (config.toml + .env).

    Sans --secrets, les valeurs sensibles (API keys, mots de passe SMTP)
    sont masquees. Avec --secrets, elles sont affichees en clair.
    """
    cfg = get_config()

    console.print()
    console.print("[bold cyan]Configuration du pipeline de prospection[/bold cyan]")
    console.print(f"  Racine      : {cfg.root}")
    toml_ok = "[green]OK[/green]" if DEFAULT_TOML_PATH.exists() else "[red]MANQUANT[/red]"
    env_ok = "[green]OK[/green]" if DEFAULT_ENV_PATH.exists() else "[yellow]MANQUANT[/yellow]"
    db_ok = "[green]OK[/green]" if cfg.db_path.exists() else "[yellow]n existe pas encore[/yellow]"
    console.print(f"  config.toml : {DEFAULT_TOML_PATH} {toml_ok}")
    console.print(f"  .env        : {DEFAULT_ENV_PATH} {env_ok}")
    console.print(f"  Base SQLite : {cfg.db_path} {db_ok}")
    console.print(f"  data_dir    : {cfg.data_dir}")
    console.print(f"  logs_dir    : {cfg.logs_dir}")
    console.print()

    # --- Profil ---
    table = Table(title="Profil", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("intitule", cfg.profil.intitule)
    table.add_row("formation", cfg.profil.formation)
    table.add_row("duree_semaines", str(cfg.profil.duree_semaines))
    table.add_row("ville_base", cfg.profil.ville_base)
    table.add_row("competences", ", ".join(cfg.profil.competences))
    table.add_row("github_url", cfg.profil.github_url or "(non configure)")
    table.add_row("portfolio_url", cfg.profil.portfolio_url or "(non configure)")
    console.print(table)

    # --- Geographie ---
    table = Table(title="Geographie", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("villes", ", ".join(cfg.geographie.villes))
    table.add_row("departements", ", ".join(cfg.geographie.departements))
    table.add_row("rayon_km", str(cfg.geographie.rayon_km))
    table.add_row("teletravail", str(cfg.geographie.teletravail))
    console.print(table)

    # --- Sourcing ---
    table = Table(title="Sourcing", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("sources", ", ".join(cfg.sourcing.sources))
    table.add_row("codes_naf", ", ".join(cfg.sourcing.codes_naf))
    table.add_row("types_entreprise", ", ".join(cfg.sourcing.types_entreprise))
    table.add_row("max_par_source", str(cfg.sourcing.max_par_source))
    table.add_row("page_sleep_sec", str(cfg.sourcing.page_sleep_sec))
    console.print(table)

    # --- Crawl ---
    table = Table(title="Crawl", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("pages_cibles", ", ".join(cfg.crawl.pages_cibles))
    table.add_row("timeout_sec", str(cfg.crawl.timeout_sec))
    table.add_row("concurrency", str(cfg.crawl.concurrency))
    table.add_row("user_agent", cfg.crawl.user_agent)
    table.add_row("respect_robots", str(cfg.crawl.respect_robots))
    console.print(table)

    # --- LLM ---
    table = Table(title="LLM", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("model_qualif", cfg.llm.model_qualif)
    table.add_row("model_relance", cfg.llm.model_relance)
    table.add_row("temperature", str(cfg.llm.temperature))
    table.add_row("max_tokens", str(cfg.llm.max_tokens))
    table.add_row("max_input_tokens", str(cfg.llm.max_input_tokens))
    table.add_row("base_url", cfg.env.openai_base_url or "(non configure)")
    table.add_row("api_key", _masquer_secret(cfg.env.openai_api_key) if not secrets else (cfg.env.openai_api_key or ""))
    table.add_row("ollama_base_url", cfg.env.ollama_base_url or "(desactive)")
    table.add_row("ollama_model", cfg.env.ollama_model)
    table.add_row("ollama_timeout_sec", str(cfg.env.ollama_timeout_sec))
    console.print(table)

    # --- Envoi ---
    table = Table(title="Envoi SMTP", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("smtp_host", cfg.envoi.smtp_host or cfg.env.smtp_host or "(non configure)")
    table.add_row("smtp_port", str(cfg.envoi.smtp_port))
    table.add_row("use_starttls", str(cfg.envoi.use_starttls))
    table.add_row("email_from", cfg.env.email_from or "(non configure)")
    table.add_row("email_signature", cfg.env.email_signature or "(non configure)")
    table.add_row("quota_journalier", str(cfg.envoi.quota_journalier))
    table.add_row("delay_min_sec", str(cfg.envoi.delay_min_sec))
    table.add_row("delay_max_sec", str(cfg.envoi.delay_max_sec))
    table.add_row("pause_every", str(cfg.envoi.pause_every))
    table.add_row("smtp_user", cfg.env.smtp_user or "(non configure)")
    table.add_row("smtp_pass", _masquer_secret(cfg.env.smtp_pass) if not secrets else (cfg.env.smtp_pass or ""))
    table.add_row("send_days", _formater_jours(cfg.envoi.send_days))
    table.add_row("send_hour_start", str(cfg.envoi.send_hour_start))
    table.add_row("send_hour_end", str(cfg.envoi.send_hour_end))
    table.add_row("cv_max_size_mb", str(cfg.envoi.cv_max_size_mb))
    table.add_row("cv_pdf_path", cfg.env.cv_pdf_path or "(repli data/cv.pdf)")
    console.print(table)

    # --- Relance ---
    table = Table(title="Relance", show_lines=False)
    table.add_column("Cle", style="cyan")
    table.add_column("Valeur", style="white")
    table.add_row("delai_jours", str(cfg.relance.delai_jours))
    table.add_row("max_relances", str(cfg.relance.max_relances))
    table.add_row("relance_min_days", str(cfg.relance.relance_min_days))
    table.add_row("relance_max_days", str(cfg.relance.relance_max_days))
    console.print(table)

    # --- Verification des secrets ---
    console.print()
    console.print("[bold]Verification des secrets[/bold]")
    secrets_status = [
        ("OPENAI_API_KEY", bool(cfg.env.openai_api_key)),
        ("OPENAI_BASE_URL", bool(cfg.env.openai_base_url)),
        ("SMTP_HOST", bool(cfg.env.smtp_host or cfg.envoi.smtp_host)),
        ("SMTP_USER", bool(cfg.env.smtp_user)),
        ("SMTP_PASS", bool(cfg.env.smtp_pass)),
        ("EMAIL_FROM", bool(cfg.env.email_from)),
        ("EMAIL_SIGNATURE", bool(cfg.env.email_signature)),
        ("TAVILY_API_KEY", bool(cfg.env.tavily_api_key)),
    ]
    for name, present in secrets_status:
        icon = "[green]OK[/green]" if present else "[red]MANQUANT[/red]"
        console.print(f"  {name:<20} {icon}")

    manquants = [name for name, present in secrets_status if not present]
    if manquants:
        console.print()
        console.print(
            f"[yellow]{len(manquants)} secret(s) manquant(s) : {', '.join(manquants)}.[/yellow]\n"
            f"[dim]Configurez-les dans .env pour activer les fonctionnalites correspondantes.[/dim]"
        )
    else:
        console.print()
        console.print("[green]Tous les secrets sont configures.[/green]")


@app.command()
def validate() -> None:
    """Valide la configuration : verifie que tous les champs requis sont presents.

    Retourne un code d'erreur si des champs requis sont manquants.
    """
    try:
        cfg = get_config()
    except KeyError as exc:
        console.print(f"[red]ERREUR — Configuration invalide : {exc}[/red]")
        raise typer.Exit(code=1)
    except Exception as exc:
        console.print(f"[red]ERREUR — {exc}[/red]")
        raise typer.Exit(code=1)

    console.print("[green]Configuration valide — tous les champs requis sont presents.[/green]")
    console.print(f"  Base : {cfg.db_path}")
    console.print(f"  Sources : {', '.join(cfg.sourcing.sources)}")
    console.print(f"  Pages cibles : {len(cfg.crawl.pages_cibles)} (max 4)")
    if len(cfg.crawl.pages_cibles) > 4:
        console.print(f"[red]ERREUR — {len(cfg.crawl.pages_cibles)} pages cibles (max 4 autorisees)[/red]")
        raise typer.Exit(code=1)
    if cfg.envoi.quota_journalier <= 0:
        console.print("[red]ERREUR — quota_journalier doit etre > 0[/red]")
        raise typer.Exit(code=1)
    if cfg.relance.delai_jours <= 0:
        console.print("[red]ERREUR — relance.delai_jours doit etre > 0[/red]")
        raise typer.Exit(code=1)
    if cfg.envoi.delay_min_sec > cfg.envoi.delay_max_sec:
        console.print("[red]ERREUR — envoi.delay_min_sec > envoi.delay_max_sec[/red]")
        raise typer.Exit(code=1)
    if not cfg.envoi.send_days or any(j not in range(1, 8) for j in cfg.envoi.send_days):
        console.print(
            "[red]ERREUR — envoi.send_days doit contenir des jours ISO valides "
            "(1=lundi ... 7=dimanche)[/red]"
        )
        raise typer.Exit(code=1)
    if not 0 <= cfg.envoi.send_hour_start < cfg.envoi.send_hour_end <= 23:
        console.print(
            "[red]ERREUR — fenetre horaire d'envoi invalide "
            "(attendu send_hour_start < send_hour_end, entre 0 et 23)[/red]"
        )
        raise typer.Exit(code=1)
    if cfg.envoi.cv_max_size_mb <= 0:
        console.print("[red]ERREUR — envoi.cv_max_size_mb doit etre > 0[/red]")
        raise typer.Exit(code=1)
    if cfg.relance.max_relances < 0:
        console.print("[red]ERREUR — relance.max_relances doit etre >= 0[/red]")
        raise typer.Exit(code=1)
    if (
        cfg.relance.relance_min_days < 1
        or cfg.relance.relance_max_days < cfg.relance.relance_min_days
    ):
        console.print(
            "[red]ERREUR — fenetre de relance invalide "
            "(attendu relance_min_days >= 1 et <= relance_max_days)[/red]"
        )
        raise typer.Exit(code=1)
    console.print(
        f"  Fenetre d'envoi : {_formater_jours(cfg.envoi.send_days)} "
        f"{cfg.envoi.send_hour_start}h-{cfg.envoi.send_hour_end}h "
        f"(CV max {cfg.envoi.cv_max_size_mb} Mo)"
    )
    console.print("[green]Toutes les contraintes sont respectees.[/green]")


def main() -> None:
    """Point d'entree pour ``python -m prospection.config``."""
    app()


if __name__ == "__main__":
    main()
