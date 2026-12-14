"""Tests unitaires pour prospection.llm.client.

Deux volets (aucun acces reseau, tout est mocked) :
  * _parse_json : parsing JSON tolerant (marqueurs markdown, erreurs).
  * chat_json : primaire Ollama local, repli automatique sur la passerelle
    (gateway), extinction via ollama_base_url vide, et absence de tenacity
    sur le chemin Ollama (un seul appel).
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError

import prospection.llm.client as client_mod
from prospection.config import get_config
from prospection.llm.client import (
    LLMError,
    LLMResult,
    _call_chat,
    _call_chat_once,
    _get_ollama_client,
    _parse_json,
    _reset_client,
    chat_json,
)


class TestParseJson:
    """Tests de la fonction _parse_json."""

    def test_json_simple(self):
        data = _parse_json('{"key": "value"}')
        assert data == {"key": "value"}

    def test_json_complet(self):
        json_str = (
            '{"pertinent": 1, "score_pertinence": 85, "besoin_detecte": "ESN", '
            '"objet": "Objet", "corps_mail": "Corps", "rationale": "Raison"}'
        )
        data = _parse_json(json_str)
        assert data["pertinent"] == 1
        assert data["score_pertinence"] == 85
        assert data["besoin_detecte"] == "ESN"
        assert data["objet"] == "Objet"
        assert data["corps_mail"] == "Corps"
        assert data["rationale"] == "Raison"

    def test_json_avec_marqueurs_markdown(self):
        """Les marqueurs ```json ... ``` sont retires."""
        content = '```json\n{"key": "value"}\n```'
        data = _parse_json(content)
        assert data == {"key": "value"}

    def test_json_avec_marqueurs_markdown_sans_json(self):
        """Marqueurs ``` ... ``` sans prefix json."""
        content = '```\n{"key": "value"}\n```'
        data = _parse_json(content)
        assert data == {"key": "value"}

    def test_json_avec_espaces(self):
        """Les espaces avant/apres sont retires."""
        data = _parse_json('  \n  {"key": "value"}  \n  ')
        assert data == {"key": "value"}

    def test_json_non_objet_liste(self):
        """Un JSON qui est une liste leve LLMError."""
        with pytest.raises(LLMError, match="objet"):
            _parse_json('["a", "b"]')

    def test_json_non_objent_string(self):
        """Un JSON qui est un string leve LLMError."""
        with pytest.raises(LLMError, match="objet"):
            _parse_json('"just a string"')

    def test_json_non_objet_nombre(self):
        """Un JSON qui est un nombre leve LLMError."""
        with pytest.raises(LLMError, match="objet"):
            _parse_json("42")

    def test_json_invalide(self):
        """Un JSON invalide leve LLMError."""
        with pytest.raises(LLMError, match="non-JSON"):
            _parse_json("pas du json")

    def test_json_vide(self):
        """Un contenu vide leve LLMError."""
        with pytest.raises(LLMError):
            _parse_json("")

    def test_json_avec_accents(self):
        """Les accents Unicode sont preserves."""
        data = _parse_json('{"key": "Café éàè"}')
        assert data["key"] == "Café éàè"

    def test_json_avec_booleens(self):
        """Les booleens sont preserves (true/false)."""
        data = _parse_json('{"pertinent": true, "actif": false}')
        assert data["pertinent"] is True
        assert data["actif"] is False

    def test_json_avec_null(self):
        """null est preserve."""
        data = _parse_json('{"key": null}')
        assert data["key"] is None

    def test_json_avec_nombre_negatif(self):
        data = _parse_json('{"key": -42}')
        assert data["key"] == -42

    def test_json_avec_nombre_flottant(self):
        data = _parse_json('{"key": 3.14}')
        assert data["key"] == 3.14

    def test_json_avec_array_imbrique(self):
        data = _parse_json('{"key": [1, 2, 3]}')
        assert data["key"] == [1, 2, 3]

    def test_json_avec_objet_imbrique(self):
        data = _parse_json('{"outer": {"inner": "value"}}')
        assert data["outer"] == {"inner": "value"}

    def test_json_markdown_multiligne(self):
        """JSON sur plusieurs lignes avec marqueurs markdown."""
        content = '```json\n{\n  "pertinent": 1,\n  "score": 85\n}\n```'
        data = _parse_json(content)
        assert data["pertinent"] == 1
        assert data["score"] == 85

    def test_json_avec_texte_avant(self):
        """Un JSON préfixé de prose est extrait (extraction renforcée)."""
        data = _parse_json('Voici le JSON: {"key": "value"}')
        assert data == {"key": "value"}

    def test_json_avec_texte_apres(self):
        """Un JSON suivi de prose est extrait (extraction renforcée)."""
        data = _parse_json('{"key": "value"} Voila')
        assert data == {"key": "value"}

    def test_json_sans_objet_leve_erreur(self):
        """Un texte sans aucun objet JSON leve LLMError."""
        with pytest.raises(LLMError, match="non-JSON"):
            _parse_json("pas du json du tout")

    def test_json_accolades_dans_chaines(self):
        """Les accolades a l'interieur des chaines ne cassent pas l'extraction."""
        data = _parse_json('blabla {"corps": "Bonjour {a} (x) ok"} merci')
        assert data["corps"] == "Bonjour {a} (x) ok"


# ---------------------------------------------------------------------------
# Primaire Ollama / repli gateway (chat_json) — tout est mocked, pas de reseau
# ---------------------------------------------------------------------------
_JSON_OK = (
    '{"pertinent": 1, "score_pertinence": 85, "besoin_detecte": "ESN", '
    '"objet": "Objet", "corps_mail": "Corps", "rationale": "Raison"}'
)


@pytest.fixture(autouse=True)
def _reset_clients():
    """Reinitialise les DEUX caches de clients avant/apres chaque test."""
    _reset_client()
    yield
    _reset_client()


def _patch_cfg(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_url: str = "http://ollama.test:11434/v1",
    ollama_model: str = "qwen2.5-coder:14b",
    timeout: float = 2.0,
) -> None:
    """Force les champs ollama_* de la config (sans toucher au .env reel)."""
    cfg = get_config()
    env = replace(
        cfg.env,
        ollama_base_url=base_url,
        ollama_model=ollama_model,
        ollama_timeout_sec=timeout,
    )
    monkeypatch.setattr(client_mod, "get_config", lambda: replace(cfg, env=env))


def _fake_response(content: str, prompt_tokens: int = 11, completion_tokens: int = 7):
    """Reponse factice au format openai (choices + usage)."""
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content), finish_reason="stop"
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        ),
    )


class _FakeCompletions:
    """Enregistre les kwargs de create() et delegue au handler."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.handler(**kwargs)


def _fake_openai_client(handler):
    """Client factice .chat.completions.create(**kwargs) -> handler."""
    completions = _FakeCompletions(handler)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


def _mock_gateway(monkeypatch: pytest.MonkeyPatch, content: str = _JSON_OK) -> list:
    """Mocke le flux passerelle ; retourne la liste des modeles appeles."""
    appels: list = []

    def _gw_call(client, model, messages, temperature, max_tokens, **kwargs):
        appels.append(model)
        return _fake_response(content)

    monkeypatch.setattr(client_mod, "get_client", lambda: SimpleNamespace())
    monkeypatch.setattr(client_mod, "_call_chat", _gw_call)
    return appels


class TestDecorageTenacity:
    """Le coeur _call_chat_once est nu ; seul _call_chat porte tenacity."""

    def test_call_chat_once_non_decor_ete(self):
        """_call_chat_once n'a pas d'attribut .retry (aucun retry Ollama)."""
        assert not hasattr(_call_chat_once, "retry")

    def test_call_chat_decor_ete_tenacity(self):
        """_call_chat reste la version retry (3 essais, backoff 2-30s)."""
        assert hasattr(_call_chat, "retry")
        assert _call_chat.retry.stop.max_attempt_number == 3
        assert _call_chat.retry.wait.min == 2
        assert _call_chat.retry.wait.max == 30


class TestGetOllamaClient:
    """Construction du client Ollama depuis la config (sans reseau)."""

    def test_params_construction(self, monkeypatch: pytest.MonkeyPatch):
        """base_url, timeout court et max_retries=0 depuis config.env."""
        _patch_cfg(monkeypatch, base_url="http://ollama.test:11434/v1", timeout=3.5)
        cli = _get_ollama_client()
        assert "ollama.test" in str(cli.base_url)
        assert cli._client.timeout.connect == 3.5
        assert cli._client.timeout.read == 3.5
        assert cli.max_retries == 0


class TestPrimaireOllamaRepliGateway:
    """chat_json : primaire Ollama (1 appel), repli gateway transparent."""

    def test_a_ollama_succes_gateway_jamais_appelle(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Ollama repond -> provider='ollama', model=qwen2.5-coder:14b, gateway intact."""
        _patch_cfg(monkeypatch)
        fake, completions = _fake_openai_client(lambda **kw: _fake_response(_JSON_OK))
        monkeypatch.setattr(client_mod, "_get_ollama_client", lambda: fake)

        def _boom(*args, **kwargs):
            raise AssertionError(
                "le gateway ne doit jamais etre appele quand Ollama repond"
            )

        monkeypatch.setattr(client_mod, "get_client", _boom)
        monkeypatch.setattr(client_mod, "_call_chat", _boom)

        res = chat_json("SYS", "USER")
        assert res.provider == "ollama"
        assert res.model == "qwen2.5-coder:14b"
        assert res.json["pertinent"] == 1
        assert res.tokens_in == 11
        assert res.tokens_out == 7
        # UN SEUL appel (chemin Ollama sans tenacity) :
        assert len(completions.calls) == 1
        kwargs = completions.calls[0]
        assert kwargs["model"] == "qwen2.5-coder:14b"
        assert kwargs["response_format"] == {"type": "json_object"}
        # Pas d'extra_body thinking pour qwen2.5-coder :
        assert "extra_body" not in kwargs

    def test_b_ollama_timeout_repli_gateway(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        """APITimeoutError sur Ollama -> repli gateway, aucune exception."""
        import logging

        _patch_cfg(monkeypatch)

        def _raise(*args, **kwargs):
            req = httpx.Request("POST", "http://ollama.test:11434/v1/chat/completions")
            raise APITimeoutError(request=req)

        fake, completions = _fake_openai_client(_raise)
        monkeypatch.setattr(client_mod, "_get_ollama_client", lambda: fake)
        gw_appels = _mock_gateway(monkeypatch)

        cfg = get_config()
        attendu = cfg.llm.model_qualif or cfg.env.model_fast
        with caplog.at_level(logging.WARNING, logger="prospection.llm.client"):
            res = chat_json("SYS", "USER")
        assert res.provider == "gateway"
        assert res.model == attendu
        assert res.json["pertinent"] == 1
        assert gw_appels == [attendu]
        assert len(completions.calls) == 1  # Ollama tente une seule fois
        assert any("repli automatique" in m for m in caplog.messages)

    def test_c_ollama_desactive_gateway_uniquement(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """ollama_base_url='' -> client Ollama jamais cree, gateway seul."""
        _patch_cfg(monkeypatch, base_url="")

        def _boom(*args, **kwargs):
            raise AssertionError(
                "le client Ollama ne doit jamais etre cree quand desactive"
            )

        monkeypatch.setattr(client_mod, "_get_ollama_client", _boom)
        gw_appels = _mock_gateway(monkeypatch)

        res = chat_json("SYS", "USER")
        assert res.provider == "gateway"
        assert res.json["pertinent"] == 1
        assert len(gw_appels) == 1

    def test_d_ollama_reponse_non_json_repli_gateway(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Reponse Ollama hors JSON -> repli gateway transparent."""
        _patch_cfg(monkeypatch)
        fake, completions = _fake_openai_client(
            lambda **kw: _fake_response("désolé, voici ma réponse en prose")
        )
        monkeypatch.setattr(client_mod, "_get_ollama_client", lambda: fake)
        gw_appels = _mock_gateway(monkeypatch)

        res = chat_json("SYS", "USER")
        assert res.provider == "gateway"
        assert len(completions.calls) == 1
        assert len(gw_appels) == 1

    def test_e_llmresult_provider_defaut_gateway(self):
        """Sans provider explicite, LLMResult vaut 'gateway' (retrocompatibilité)."""
        res = LLMResult(content="{}", json={}, tokens_in=0, tokens_out=0, model="x")
        assert res.provider == "gateway"
