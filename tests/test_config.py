"""Tests unitaires pour prospection.config (parsing TOML + env).

Tests que la configuration se charge correctement depuis config.toml et .env,
et que les valeurs par defaut sont coherentes.
"""
from __future__ import annotations

from prospection.config import (
    EnvoiConfig,
    RelanceConfig,
    _build_env,
    _clean_env,
    get_config,
    load_env,
    reload_config,
)


class TestConfigChargement:
    """Tests du chargement de la configuration depuis config.toml."""

    def test_get_config_retourne_config(self):
        """get_config() retourne un objet Config valide."""
        cfg = get_config()
        assert cfg is not None
        assert cfg.profil is not None
        assert cfg.geographie is not None
        assert cfg.sourcing is not None
        assert cfg.crawl is not None
        assert cfg.llm is not None
        assert cfg.envoi is not None
        assert cfg.relance is not None
        assert cfg.env is not None

    def test_get_config_cache(self):
        """get_config() est mis en cache (meme instance)."""
        cfg1 = get_config()
        cfg2 = get_config()
        assert cfg1 is cfg2

    def test_reload_config(self):
        """reload_config force la reconstruction."""
        cfg1 = get_config()
        cfg2 = reload_config()
        # Apres reload, c'est une nouvelle instance (frozen dataclass)
        assert cfg1 is not cfg2
        # Mais les valeurs sont identiques
        assert cfg1.profil.intitule == cfg2.profil.intitule

    def test_profil(self):
        cfg = get_config()
        assert "Stage" in cfg.profil.intitule or "stage" in cfg.profil.intitule.lower()
        assert cfg.profil.duree_semaines > 0
        assert len(cfg.profil.competences) > 0
        assert cfg.profil.ville_base

    def test_geographie(self):
        cfg = get_config()
        assert len(cfg.geographie.villes) > 0
        assert cfg.geographie.rayon_km > 0
        assert len(cfg.geographie.departements) > 0

    def test_sourcing(self):
        cfg = get_config()
        assert len(cfg.sourcing.codes_naf) > 0
        assert "api_gouv" in cfg.sourcing.sources
        assert cfg.sourcing.page_sleep_sec >= 0

    def test_crawl(self):
        cfg = get_config()
        assert "/" in cfg.crawl.pages_cibles
        assert "/contact" in cfg.crawl.pages_cibles
        assert "/mentions-legales" in cfg.crawl.pages_cibles
        assert "/recrutement" in cfg.crawl.pages_cibles
        assert len(cfg.crawl.pages_cibles) == 4
        assert cfg.crawl.timeout_sec > 0
        assert cfg.crawl.concurrency > 0
        assert isinstance(cfg.crawl.respect_robots, bool)

    def test_llm(self):
        cfg = get_config()
        assert cfg.llm.model_qualif
        assert cfg.llm.model_relance
        assert 0.0 <= cfg.llm.temperature <= 2.0
        assert cfg.llm.max_tokens > 0
        assert cfg.llm.max_input_tokens > 0

    def test_envoi(self):
        cfg = get_config()
        assert isinstance(cfg.envoi, EnvoiConfig)
        assert cfg.envoi.smtp_port in (25, 465, 587, 2525)
        assert cfg.envoi.quota_journalier > 0
        assert cfg.envoi.delay_min_sec > 0
        assert cfg.envoi.delay_max_sec >= cfg.envoi.delay_min_sec
        assert cfg.envoi.pause_every > 0

    def test_relance(self):
        cfg = get_config()
        assert isinstance(cfg.relance, RelanceConfig)
        assert cfg.relance.delai_jours > 0
        assert cfg.relance.max_relances >= 1

    def test_db_path_existe_ou_cree(self):
        """cfg.db_path est un Path vers prospection.db."""
        cfg = get_config()
        assert cfg.db_path.name == "prospection.db"
        # Le dossier parent doit exister (cree par load_config)
        assert cfg.db_path.parent.exists()

    def test_data_dir_et_logs_dir(self):
        """cfg.data_dir et cfg.logs_dir existent."""
        cfg = get_config()
        assert cfg.data_dir.exists()
        assert cfg.logs_dir.exists()

    def test_pages_cibles_exactement_4(self):
        """AGENTS.md impose exactement 4 pages cibles."""
        cfg = get_config()
        assert len(cfg.crawl.pages_cibles) == 4, (
            f"Attendu 4 pages cibles, trouve {len(cfg.crawl.pages_cibles)}"
        )


# ---------------------------------------------------------------------------
# _clean_env et _build_env : strip des valeurs .env
# ---------------------------------------------------------------------------
class TestCleanEnv:
    """Tests de la fonction _clean_env (strip whitespace des valeurs .env)."""

    def test_clean_strip_espaces(self):
        """_clean_env retire les espaces en début et fin."""
        assert _clean_env("  smtp.gmail.com  ") == "smtp.gmail.com"

    def test_clean_strip_tabs(self):
        """_clean_env retire les tabulations."""
        assert _clean_env("\tuser@gmail.com\t") == "user@gmail.com"

    def test_clean_strip_crlf(self):
        """_clean_env retire les retours à la ligne (CRLF et LF)."""
        assert _clean_env("password\r\n") == "password"
        assert _clean_env("password\n") == "password"

    def test_clean_none(self):
        """_clean_env(None) retourne une chaîne vide."""
        assert _clean_env(None) == ""

    def test_clean_empty(self):
        """_clean_env('') retourne une chaîne vide."""
        assert _clean_env("") == ""

    def test_clean_deja_propre(self):
        """_clean_env ne modifie pas une valeur déjà propre."""
        assert _clean_env("smtp.gmail.com") == "smtp.gmail.com"

    def test_clean_password_avec_espaces_internes(self):
        """_clean_env préserve les espaces internes (utile pour app passwords)."""
        # Un app password Gmail peut être "abcd efgh ijkl mnop"
        assert _clean_env("abcd efgh ijkl mnop") == "abcd efgh ijkl mnop"


class TestBuildEnvStrip:
    """Tests de _build_env : vérifie que les valeurs .env sont strippées."""

    def _make_envoi(self) -> EnvoiConfig:
        """Crée un EnvoiConfig par défaut pour les tests."""
        return EnvoiConfig(
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            use_starttls=True,
            delay_min_sec=45,
            delay_max_sec=90,
            pause_every=10,
            pause_duration_min=15,
            pause_duration_max=30,
            quota_journalier=35,
        )

    def test_build_env_strips_smtp_host(self):
        """SMTP_HOST est strippé."""
        env = {"SMTP_HOST": "  smtp.gmail.com  "}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_host == "smtp.gmail.com"

    def test_build_env_strips_smtp_user(self):
        """SMTP_USER est strippé."""
        env = {"SMTP_USER": "  user@gmail.com\n"}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_user == "user@gmail.com"

    def test_build_env_strips_smtp_pass(self):
        """SMTP_PASS est strippé (pas d'espaces parasites)."""
        env = {"SMTP_PASS": "  app_password  "}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_pass == "app_password"

    def test_build_env_strips_email_from(self):
        """EMAIL_FROM est strippé."""
        env = {"EMAIL_FROM": "  user@gmail.com  "}
        result = _build_env(env, self._make_envoi())
        assert result.email_from == "user@gmail.com"

    def test_build_env_strips_email_signature(self):
        """EMAIL_SIGNATURE est strippé."""
        env = {"EMAIL_SIGNATURE": "  Alex Martin  "}
        result = _build_env(env, self._make_envoi())
        assert result.email_signature == "Alex Martin"

    def test_build_env_strips_smtp_port(self):
        """SMTP_PORT est strippé puis converti en int."""
        env = {"SMTP_PORT": "  587  "}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_port == 587

    def test_build_env_strips_all_at_once(self):
        """Toutes les valeurs .env sont strippées simultanément."""
        env = {
            "SMTP_HOST": "  smtp.gmail.com\n",
            "SMTP_PORT": " 587 ",
            "SMTP_USER": "  user@gmail.com  ",
            "SMTP_PASS": "  password  ",
            "EMAIL_FROM": "  user@gmail.com  ",
            "EMAIL_SIGNATURE": "  Signature  ",
        }
        result = _build_env(env, self._make_envoi())
        assert result.smtp_host == "smtp.gmail.com"
        assert result.smtp_port == 587
        assert result.smtp_user == "user@gmail.com"
        assert result.smtp_pass == "password"
        assert result.email_from == "user@gmail.com"
        assert result.email_signature == "Signature"

    def test_build_env_fallback_smtp_host(self):
        """Si SMTP_HOST est vide, on utilise envoi.smtp_host."""
        env = {"SMTP_HOST": "  "}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_host == "smtp.gmail.com"

    def test_build_env_password_preserves_internal_spaces(self):
        """Les espaces internes du password sont préservés (Gmail app password)."""
        # Gmail app passwords peuvent contenir des espaces : "abcd efgh ijkl mnop"
        env = {"SMTP_PASS": "abcd efgh ijkl mnop"}
        result = _build_env(env, self._make_envoi())
        assert result.smtp_pass == "abcd efgh ijkl mnop"


# ---------------------------------------------------------------------------
# Champs ollama_* : défauts, override et sémantique d'extinction
# ---------------------------------------------------------------------------
def _make_envoi_ollama() -> EnvoiConfig:
    """Crée un EnvoiConfig par défaut pour les tests Ollama."""
    return EnvoiConfig(
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        use_starttls=True,
        delay_min_sec=45,
        delay_max_sec=90,
        pause_every=10,
        pause_duration_min=15,
        pause_duration_max=30,
        quota_journalier=35,
    )


class TestBuildEnvOllama:
    """Tests de _build_env : champs ollama_* (défauts, override, extinction)."""

    def test_cles_absentes_defauts(self):
        """Sans aucune clé OLLAMA_*, les trois défauts sont appliqués."""
        result = _build_env({}, _make_envoi_ollama())
        assert result.ollama_base_url == "http://localhost:11434/v1"
        assert result.ollama_model == "qwen2.5-coder:14b"
        assert result.ollama_timeout_sec == 2.0
        assert isinstance(result.ollama_timeout_sec, float)

    def test_cle_base_url_vide_desactive(self):
        """OLLAMA_BASE_URL défini à une chaîne vide => désactivé ("")."""
        result = _build_env({"OLLAMA_BASE_URL": ""}, _make_envoi_ollama())
        assert result.ollama_base_url == ""

    def test_cle_base_url_whitespace_desactive(self):
        """OLLAMA_BASE_URL réduit à des espaces après strip => désactivé."""
        result = _build_env({"OLLAMA_BASE_URL": "   \t\r\n "}, _make_envoi_ollama())
        assert result.ollama_base_url == ""

    def test_override_des_trois_champs(self):
        """Les trois valeurs .env primer sur les défauts."""
        env = {
            "OLLAMA_BASE_URL": "http://192.168.1.10:11434/v1",
            "OLLAMA_MODEL": "llama3.2:3b",
            "OLLAMA_TIMEOUT_SEC": "5.5",
        }
        result = _build_env(env, _make_envoi_ollama())
        assert result.ollama_base_url == "http://192.168.1.10:11434/v1"
        assert result.ollama_model == "llama3.2:3b"
        assert result.ollama_timeout_sec == 5.5

    def test_base_url_strippée(self):
        """OLLAMA_BASE_URL est strippé (whitespace Windows parasite)."""
        env = {"OLLAMA_BASE_URL": "  http://ollama.local:11434/v1  "}
        result = _build_env(env, _make_envoi_ollama())
        assert result.ollama_base_url == "http://ollama.local:11434/v1"

    def test_timeout_invalide_defaut(self):
        """OLLAMA_TIMEOUT_SEC non convertible retombe sur le défaut 2.0."""
        env = {"OLLAMA_TIMEOUT_SEC": "pas-un-nombre"}
        result = _build_env(env, _make_envoi_ollama())
        assert result.ollama_timeout_sec == 2.0

    def test_model_vide_defaut(self):
        """OLLAMA_MODEL vide retombe sur le défaut qwen2.5-coder:14b."""
        env = {"OLLAMA_MODEL": "  "}
        result = _build_env(env, _make_envoi_ollama())
        assert result.ollama_model == "qwen2.5-coder:14b"


class TestOllamaConfigIntegree:
    """Tests d'intégration : présence et override des champs ollama_* via .env."""

    def test_champs_presents_dans_env_config(self):
        """EnvConfig expose les trois champs ollama_* typés."""
        cfg = get_config()
        assert isinstance(cfg.env.ollama_base_url, str)
        assert isinstance(cfg.env.ollama_model, str)
        assert isinstance(cfg.env.ollama_timeout_sec, float)

    def test_load_env_retourne_cles_ollama(self):
        """load_env inclut les trois clés OLLAMA_* dans son dictionnaire."""
        keys = set(load_env().keys())
        assert {"OLLAMA_BASE_URL", "OLLAMA_MODEL", "OLLAMA_TIMEOUT_SEC"} <= keys

    def test_override_os_environ_reload(self, monkeypatch):
        """Un override via os.environ est pris en compte par reload_config."""
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
        monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")
        monkeypatch.setenv("OLLAMA_TIMEOUT_SEC", "7.5")
        try:
            cfg = reload_config()
            assert cfg.env.ollama_base_url == "http://127.0.0.1:11434/v1"
            assert cfg.env.ollama_model == "qwen2.5:7b"
            assert cfg.env.ollama_timeout_sec == 7.5
        finally:
            # Restaure l'environnement puis le cache de config (.env réel).
            monkeypatch.undo()
            reload_config()

    def test_cle_vide_desactive_reload(self, monkeypatch):
        """OLLAMA_BASE_URL='' dans l'environnement => Ollama désactivé."""
        monkeypatch.setenv("OLLAMA_BASE_URL", "")
        try:
            cfg = reload_config()
            assert cfg.env.ollama_base_url == ""
        finally:
            monkeypatch.undo()
            reload_config()
