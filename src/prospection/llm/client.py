"""Client LLM pour la qualification (Module 4).

Chaîne de qualification (primaire -> repli) :

  * PRIMAIRE : serveur Ollama local (``OLLAMA_BASE_URL``, défaut
    ``http://localhost:11434/v1``) avec le modèle ``qwen2.5-coder:14b``
    et un timeout court (``OLLAMA_TIMEOUT_SEC``, défaut 2 s). UN SEUL appel,
    sans retry tenacity : le timeout borne déjà la latence et le repli doit
    être immédiat. ``OLLAMA_BASE_URL`` vide => Ollama désactivé.
  * REPLI automatique : passerelle OpenAI-compatible
    (``https://api.example.com/v1``) avec ``Qwen3.8_Flash-3`` (modèle
    ``model_qualif``/``MODEL_FAST``), retry tenacity 3 essais, backoff
    exponentiel 2-30 s. Toute exception côté Ollama (timeout, connexion,
    HTTP, JSON invalide) déclenche le repli sans remonter à l'appelant.

Détails passerelle :

  * Configuration depuis ``config.env`` (``OPENAI_BASE_URL``, ``OPENAI_API_KEY``).
  * Retry ``tenacity`` : 3 essais, backoff exponentiel entre 2 et 30 secondes.
  * ``response_format={"type": "json_object"}`` pour forcer du JSON strict.
  * Compte des tokens (``prompt_tokens``, ``completion_tokens``) via
    ``resp.usage``.

Modèles (cf. ``config.env`` / ``config.toml``) :

  * Ollama ``qwen2.5-coder:14b`` -> qualification JSON locale (primaire).
  * ``MODEL_FAST`` = ``Qwen3.8_Flash-3``  -> repli rapide (< 100k tokens).
  * ``MODEL_LONG`` = ``MiniMax-M2.5``     -> contextes > 100k tokens (non utilisé ici).

Convention du projet (AGENTS.md) :

  * ``Qwen3.8_Flash-3`` au runtime pour les extractions JSON rapides.
  * ``MiniMax-M2.5`` uniquement pour les contextes > 100k tokens.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    OpenAI,
    RateLimitError,
)
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from prospection.config import get_config

logger = logging.getLogger("prospection.llm.client")

# Client mis en cache (évite de recréer une instance à chaque appel).
_CLIENT: OpenAI | None = None

# Client Ollama primaire, mis en cache lui aussi.
_OLLAMA_CLIENT: OpenAI | None = None

# Exceptions LLM sur lesquelles on retente (transitoires).
_RETRYABLE = (
    APIError,
    APITimeoutError,
    APIConnectionError,
    RateLimitError,
)


class LLMError(Exception):
    """Erreur lors de l'appel LLM (timeout, API, JSON invalide, ...)."""


@dataclass
class LLMResult:
    """Résultat structuré d'un appel LLM en mode JSON."""

    content: str
    """Contenu brut retourné (la chaîne JSON)."""

    json: dict[str, Any]
    """JSON parsé en dictionnaire."""

    tokens_in: int
    """Tokens en entrée (prompt)."""

    tokens_out: int
    """Tokens en sortie (completion)."""

    model: str
    """Modèle utilisé."""

    provider: str = "gateway"
    """Fournisseur ayant servi la réponse : ``"ollama"`` (primaire local) ou
    ``"gateway"`` (passerelle ``api.example.com``)."""


def get_client() -> OpenAI:
    """Retourne un client ``OpenAI`` configuré (mis en cache après le 1er appel).

    Utilise ``config.env.openai_base_url`` et ``config.env.openai_api_key``.
    Le timeout est fixé à 90 s (les passerelles lentes peuvent traîner en
    5xx/524 ; les retries tenacity de :func:`_call_chat` complètent) et
    ``max_retries=0`` (géré par tenacity ici).
    """
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    cfg = get_config()
    base_url = cfg.env.openai_base_url or "https://api.example.com/v1"
    api_key = cfg.env.openai_api_key or "EMPTY"
    _CLIENT = OpenAI(base_url=base_url, api_key=api_key, timeout=90.0, max_retries=0)
    return _CLIENT


def _get_ollama_client() -> OpenAI:
    """Retourne le client ``OpenAI`` du serveur Ollama local (mis en cache).

    Utilise ``config.env.ollama_base_url`` avec une clé API factice
    (``"ollama"``, Ollama n'exige pas d'authentification), un timeout court
    (``config.env.ollama_timeout_sec``, défaut 2 s) et ``max_retries=0`` :
    en cas d'échec, :func:`chat_json` bascule immédiatement sur la
    passerelle sans retenter.
    """
    global _OLLAMA_CLIENT
    if _OLLAMA_CLIENT is not None:
        return _OLLAMA_CLIENT
    cfg = get_config()
    _OLLAMA_CLIENT = OpenAI(
        base_url=cfg.env.ollama_base_url,
        api_key="***",
        timeout=float(cfg.env.ollama_timeout_sec),
        max_retries=0,
    )
    return _OLLAMA_CLIENT


def _reset_client() -> None:
    """Réinitialise les clients mis en cache (tests / reconfiguration)."""
    global _CLIENT, _OLLAMA_CLIENT
    _CLIENT = None
    _OLLAMA_CLIENT = None


def _call_chat_once(
    client: OpenAI,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    response_format: dict[str, str] | None = None,
    extra_body: dict[str, Any] | None = None,
) -> Any:
    """Appel ``chat.completions.create`` unique, SANS retry (cœur de _call_chat).

    Utilisé tel quel pour le primaire Ollama (timeout court, pas de retry)
    et encapsulé par :func:`_call_chat` (tenacity) pour la passerelle.

    ``response_format`` est optionnel : certains endpoints OpenAI-compatibles
    (llama-cpp, vLLM...) ne supportent pas ``{"type": "json_object"}`` et
    renvoient une erreur 502/400. Passer ``None`` désactive le paramètre.

    ``extra_body`` permet de passer des paramètres non-standard (ex.
    ``chat_template_kwargs={"enable_thinking": False}`` pour Qwen3).
    """
    kwargs: dict[str, Any] = dict(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if response_format is not None:
        kwargs["response_format"] = response_format
    if extra_body is not None:
        kwargs["extra_body"] = extra_body
    return client.chat.completions.create(**kwargs)


@retry(
    retry=retry_if_exception_type(_RETRYABLE),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    reraise=True,
)
def _call_chat(
    client: OpenAI,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    response_format: dict[str, str] | None = None,
    extra_body: dict[str, Any] | None = None,
) -> Any:
    """Version retry de :func:`_call_chat_once` (tenacity : 3 essais, backoff 2-30 s).

    Comportement passerelle inchangé (cf. docstring de :func:`_call_chat_once`).
    """
    return _call_chat_once(
        client, model, messages, temperature, max_tokens, response_format, extra_body
    )


# Qwen3.8_Flash active le mode "thinking" par défaut, ce qui consomme
# massivement des tokens (le bloc reasoning_content peut dépasser 600 tokens
# avant même le JSON final). On désactive le thinking pour les extractions
# JSON structurées : gain de temps, de tokens, et de prévisibilité.
_DISABLE_THINKING_BODY: dict[str, Any] = {
    "chat_template_kwargs": {"enable_thinking": False}
}


def chat_json(
    system: str,
    user: str,
    *,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    disable_thinking: bool = True,
) -> LLMResult:
    """Appelle le LLM en mode JSON strict et retourne le résultat parsé.

    Chaîne primaire/repli :

      1. **Ollama local** (si ``config.env.ollama_base_url`` non vide) : UN
         SEUL appel via :func:`_call_chat_once` (pas de tenacity, le timeout
         court de 2 s suffit), modèle ``config.env.ollama_model``
         (``qwen2.5-coder:14b`` — jamais le paramètre ``model``, réservé à
         la passerelle), ``response_format={"type": "json_object"}`` et PAS
         d'``extra_body`` thinking (qwen2.5-coder ne connaît pas
         ``enable_thinking``). Toute exception (timeout, connexion, HTTP,
         JSON invalide) déclenche un repli automatique, transparent pour
         l'appelant, vers la passerelle.
      2. **Passerelle** (gateway) : tentative avec
         ``response_format={"type": "json_object"}`` ; si l'endpoint ne le
         supporte pas (502/400), repli sans ``response_format`` (le prompt
         système enforce le JSON strict et ``_parse_json`` tolère les
         marqueurs ```` ```json ````).

    Désactive le mode "thinking" de Qwen3 par défaut (``enable_thinking=False``)
    via ``extra_body`` : le thinking consomme inutilement des tokens pour une
    extraction JSON structurée.

    Parameters
    ----------
    system : str
        Prompt système (rôles, règles, format de sortie).
    user : str
        Prompt utilisateur (contexte entreprise + Markdown du site).
    model : str | None
        Modèle passerelle/fallback (défaut : ``config.llm.model_qualif``
        puis ``config.env.model_fast``). Ne s'applique jamais à Ollama.
    temperature : float | None
        Température (défaut : ``config.llm.temperature``).
    max_tokens : int | None
        Tokens max en sortie (défaut : ``config.llm.max_tokens``).
    disable_thinking : bool
        Désactiver le mode thinking de Qwen3 (défaut ``True``).

    Returns
    -------
    LLMResult
        Résultat avec le JSON parsé, le compte de tokens et le fournisseur
        ayant effectivement répondu (``provider`` = ``"ollama"`` ou
        ``"gateway"``).

    Raises
    ------
    LLMError
        Si l'API passerelle échoue après retries ou si la réponse n'est pas
        du JSON valide (le repli Ollama -> gateway ne lève jamais d'erreur
        tant que la passerelle répond).
    """
    cfg = get_config()
    model = model or cfg.llm.model_qualif or cfg.env.model_fast
    temperature = cfg.llm.temperature if temperature is None else temperature
    max_tokens = cfg.llm.max_tokens if max_tokens is None else max_tokens

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    # --- PRIMAIRE : Ollama local (si activé : ollama_base_url non vide). ---
    # UN SEUL appel via _call_chat_once, sans tenacity : le timeout court
    # (2 s) borne déjà la latence et 3 essais + backoff retarderaient le
    # repli. Pas d'extra_body thinking : qwen2.5-coder ne le supporte pas.
    if cfg.env.ollama_base_url:
        ollama_model = cfg.env.ollama_model
        try:
            resp = _call_chat_once(
                _get_ollama_client(),
                ollama_model,
                messages,
                temperature,
                max_tokens,
                response_format={"type": "json_object"},
            )
            if not resp or not resp.choices:
                raise LLMError("Réponse Ollama vide (aucun choice).")
            content = resp.choices[0].message.content or ""
            data = _parse_json(content)
            tokens_in = int(getattr(resp.usage, "prompt_tokens", 0) or 0) if resp.usage else 0
            tokens_out = int(getattr(resp.usage, "completion_tokens", 0) or 0) if resp.usage else 0
            logger.info(
                "Ollama : JSON servi par %s (%s).", ollama_model, cfg.env.ollama_base_url
            )
            return LLMResult(
                content=content,
                json=data,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=ollama_model,
                provider="ollama",
            )
        except Exception as e:
            # Repli transparent : toute exception (APITimeoutError,
            # APIConnectionError, erreur HTTP, JSON invalide...) continue
            # sur le flux passerelle ci-dessous, sans remonter à l'appelant.
            logger.warning(
                "Ollama indisponible/invalide (%s: %s) — repli automatique sur %s.",
                type(e).__name__,
                str(e)[:200],
                model,
            )

    # --- Flux passerelle (gateway) existant, inchangé. ---
    client = get_client()

    extra_body = _DISABLE_THINKING_BODY if disable_thinking else None

    # 1. Tentative AVEC response_format (JSON strict natif).
    try:
        resp = _call_chat(
            client, model, messages, temperature, max_tokens,
            response_format={"type": "json_object"},
            extra_body=extra_body,
        )
    except _RETRYABLE as e:
        # 2. Fallback SANS response_format (endpoints non compatibles -> 502/400).
        logger.warning(
            "response_format non supporte (%s: %s). Retentative sans response_format.",
            type(e).__name__,
            str(e)[:200],
        )
        try:
            resp = _call_chat(
                client, model, messages, temperature, max_tokens,
                response_format=None,
                extra_body=extra_body,
            )
        except _RETRYABLE as e2:
            raise LLMError(
                f"Échec API LLM après retries (avec et sans response_format) : "
                f"{type(e2).__name__} : {e2}"
            ) from e2
        except Exception as e2:
            raise LLMError(
                f"Erreur inattendue (fallback sans response_format) : "
                f"{type(e2).__name__} : {e2}"
            ) from e2
    except Exception as e:
        raise LLMError(f"Erreur inattendue lors de l'appel LLM : {type(e).__name__} : {e}") from e

    if not resp or not resp.choices:
        raise LLMError("Réponse LLM vide (aucun choice).")

    choice = resp.choices[0]
    content = choice.message.content or ""
    finish_reason = getattr(choice, "finish_reason", None)

    # Qwen3 en mode "thinking" peut renvoyer content=None (le bloc
    # reasoning_content a consommé tout max_tokens). On lève une erreur
    # claire pour que l'appelant puisse augmenter max_tokens ou désactiver
    # le thinking.
    if not content.strip():
        reasoning = getattr(choice.message, "reasoning_content", None) or ""
        hint = ""
        if finish_reason == "length":
            hint = f" (finish_reason=length, max_tokens={max_tokens} insuffisant"
            if reasoning:
                hint += f", thinking a consommé {len(reasoning)} car.)"
            else:
                hint += ")"
        else:
            hint = f" (finish_reason={finish_reason})"
        raise LLMError(
            f"Réponse LLM vide (content vide){hint}. "
            f"Activez disable_thinking ou augmentez max_tokens."
        )

    tokens_in = int(getattr(resp.usage, "prompt_tokens", 0) or 0) if resp.usage else 0
    tokens_out = int(getattr(resp.usage, "completion_tokens", 0) or 0) if resp.usage else 0

    data = _parse_json(content)
    return LLMResult(
        content=content,
        json=data,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=model,
        provider="gateway",
    )


def _extraire_objet_equilibre(texte: str) -> str | None:
    """Extrait le premier objet JSON ``{...}`` équilibré d'un texte.

    Tolère le prose avant/après l'objet, les backticks restants et les
    accolades dans les chaînes (les guillemets échappés sont gérés).
    Retourne ``None`` si aucun objet complet n'est trouvé.
    """
    debut = texte.find("{")
    if debut == -1:
        return None
    niveau = 0
    dans_chaine = False
    echapper = False
    for i in range(debut, len(texte)):
        c = texte[i]
        if dans_chaine:
            if echapper:
                echapper = False
            elif c == "\\":
                echapper = True
            elif c == '"':
                dans_chaine = False
            continue
        if c == '"':
            dans_chaine = True
        elif c == "{":
            niveau += 1
        elif c == "}":
            niveau -= 1
            if niveau == 0:
                return texte[debut : i + 1]
    return None


def _parse_json(content: str) -> dict[str, Any]:
    """Parse le contenu LLM en dictionnaire JSON.

    Tolérant (extraction JSON renforcée) :
      1. retire d'éventuels marqueurs ```json ... ``` si présents ;
      2. tente ``json.loads`` direct ;
      3. en repli, extrait le premier objet ``{...}`` équilibré du texte
         (le modèle peut préfixer/suffixer sa réponse d'une phrase, ou
         émettre un bloc reasoning résiduel avant le JSON).

    Lève ``LLMError`` si le JSON est invalide ou n'est pas un objet.
    """
    text = content.strip()
    # Retirer d'éventuels marqueurs markdown ```json ... ``` (au cas où).
    if text.startswith("```"):
        text = text.split("```", 2)
        # On prend le 2ème segment (entre les deux ```)
        if len(text) >= 2:
            text = text[1]
            # Retirer une éventuelle ligne "json" en début
            if text.lstrip().lower().startswith("json"):
                text = text.lstrip()[4:]
        else:
            text = content
    text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        # Repli : premier objet JSON équilibré dans le texte.
        objet = _extraire_objet_equilibre(text)
        if objet is not None:
            try:
                data = json.loads(objet)
            except json.JSONDecodeError:
                raise LLMError(
                    f"Réponse non-JSON : {e} | contenu (300c) : {content[:300]!r}"
                ) from e
            if not isinstance(data, dict):
                raise LLMError(f"JSON attendu comme objet, reçu : {type(data).__name__}")
            return data
        raise LLMError(f"Réponse non-JSON : {e} | contenu (300c) : {content[:300]!r}") from e

    if not isinstance(data, dict):
        raise LLMError(f"JSON attendu comme objet, reçu : {type(data).__name__}")

    return data


__all__ = [
    "LLMError",
    "LLMResult",
    "get_client",
    "chat_json",
]
