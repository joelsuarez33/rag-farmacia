"""Wrapper único del LLM. Proveedor y modelo salen de la configuración.

El resto del código depende solo de la interfaz `LLM` (método `complete`), así
los tests usan un LLM falso y cambiar de proveedor no toca la lógica.
Nunca se loguea la API key ni la configuración del cliente.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResponse:
    text: str
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    latency_ms: int = 0
    stop_reason: str | None = None


@dataclass
class Usage:
    """Acumula tokens de varias llamadas (p. ej. clasificador + respuesta)."""

    input_tokens: int = 0
    output_tokens: int = 0
    calls: list[tuple[int, int]] = field(default_factory=list)

    def add(self, r: LLMResponse) -> None:
        self.input_tokens += r.input_tokens
        self.output_tokens += r.output_tokens
        self.calls.append((r.input_tokens, r.output_tokens))


class LLM(Protocol):
    model: str

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...


def estimate_cost(settings: Settings, usage: Usage) -> float | None:
    """Costo estimado en USD con los precios de .env (por llamada, por tramo)."""
    if settings.price_in_per_mtok is None or settings.price_out_per_mtok is None:
        return None
    total = 0.0
    for tin, tout in usage.calls:
        p_in, p_out = settings.price_in_per_mtok, settings.price_out_per_mtok
        if (
            tin > settings.long_context_threshold
            and settings.price_in_per_mtok_long is not None
            and settings.price_out_per_mtok_long is not None
        ):
            p_in, p_out = settings.price_in_per_mtok_long, settings.price_out_per_mtok_long
        total += tin / 1e6 * p_in + tout / 1e6 * p_out
    return round(total, 6)


class AnthropicLLM:
    def __init__(self, settings: Settings):
        import anthropic

        settings.require_llm()
        self._anthropic = anthropic
        self._client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        self.model = settings.llm_model
        self._effort = settings.llm_effort
        self._temperature = settings.llm_temperature

    def complete(self, system, messages, max_tokens, tools=None) -> LLMResponse:
        a = self._anthropic
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = {"type": "auto"}
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        if self._temperature is not None:
            # Claude Haiku 5.5 rechaza valores de sampling no default (400) y el SDK 2.x
            # ya no expone `temperature`. Solo se envía si se configuró LLM_TEMPERATURE,
            # para modelos/proveedores que todavía lo acepten.
            kwargs["extra_body"] = {"temperature": self._temperature}
        t0 = time.perf_counter()
        try:
            msg = self._client.messages.create(**kwargs)
        except a.AuthenticationError as e:
            raise LLMError("API key inválida o sin permisos (revisá ANTHROPIC_API_KEY en .env).") from e
        except a.RateLimitError as e:
            raise LLMError("Límite de uso de la API alcanzado; reintentá en unos segundos.") from e
        except a.BadRequestError as e:
            raise LLMError(f"Pedido inválido al LLM: {e.message}") from e
        except a.APIStatusError as e:
            raise LLMError(f"Error de la API ({e.status_code}).") from e
        except a.APIConnectionError as e:
            raise LLMError("No hay conexión con la API del LLM.") from e
        latency = int((time.perf_counter() - t0) * 1000)
        if msg.stop_reason == "refusal":
            raise LLMError("El modelo declinó responder (stop_reason=refusal).")

        text_parts, tool_name, tool_input = [], None, None
        for block in msg.content:  # leer por tipo: puede haber bloques de thinking
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use" and tool_input is None:
                tool_name, tool_input = block.name, dict(block.input)
        return LLMResponse(
            text="".join(text_parts).strip(),
            tool_name=tool_name,
            tool_input=tool_input,
            input_tokens=msg.usage.input_tokens,
            output_tokens=msg.usage.output_tokens,
            model=msg.model,
            latency_ms=latency,
            stop_reason=msg.stop_reason,
        )


def get_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "anthropic":
        return AnthropicLLM(settings)
    raise LLMError(f"Proveedor de LLM no soportado: {settings.llm_provider}")
