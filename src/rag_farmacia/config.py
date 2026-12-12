"""Configuración: se lee de `.env` con python-dotenv.

Nunca se imprime ni se loguea la API key. `Settings.__repr__` la oculta.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigError(RuntimeError):
    """Falta o es inválida una variable de configuración."""


def _get(name: str, default: str | None = None) -> str | None:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return val.strip()


def _require(name: str) -> str:
    val = _get(name)
    if val is None:
        raise ConfigError(
            f"Falta la variable de entorno {name}. "
            f"Copiá .env.example a .env y completá {name}."
        )
    return val


def _float(name: str, default: float | None = None, required: bool = False) -> float | None:
    raw = _require(name) if required else _get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} tiene que ser un número (valor actual inválido).") from exc


def _int(name: str, default: int) -> int:
    raw = _get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} tiene que ser un entero.") from exc


@dataclass(frozen=True)
class Settings:
    # LLM
    llm_provider: str = "anthropic"
    llm_model: str = "claude-haiku-5-5"
    llm_effort: str | None = "low"
    llm_temperature: float | None = None
    anthropic_api_key: str | None = field(default=None, repr=False)
    price_in_per_mtok: float | None = None
    price_out_per_mtok: float | None = None
    price_in_per_mtok_long: float | None = None
    price_out_per_mtok_long: float | None = None
    long_context_threshold: int = 100_000
    max_prompt_tokens: int = 90_000
    # Recuperación
    embedding_model: str = "BAAI/bge-m3"
    top_k: int = 8
    fuzzy_threshold: int = 88
    # vector: Chroma + embeddings locales. full: normas completas al contexto
    # (sin torch ni Chroma; es lo que usa el deploy liviano).
    retrieval_mode: str = "vector"
    # UI
    max_consultas_dia: int = 200
    app_user: str | None = field(default=None, repr=False)
    app_password: str | None = field(default=None, repr=False)
    # Rutas
    data_dir: Path = PROJECT_ROOT / "data"
    aliases_path: Path = PROJECT_ROOT / "aliases.yaml"
    eval_dir: Path = PROJECT_ROOT / "eval"

    @property
    def pdfs_dir(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def processed_dir(self) -> Path:
        return self.data_dir / "processed"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def xlsx_path(self) -> Path:
        return self.data_dir / "comparativa.xlsx"

    def require_llm(self) -> None:
        """Valida lo necesario para llamar al LLM. Falla con mensaje claro."""
        if self.llm_provider == "anthropic" and not self.anthropic_api_key:
            raise ConfigError(
                "Falta ANTHROPIC_API_KEY en .env (necesaria para extracción, respuestas y eval)."
            )
        if self.price_in_per_mtok is None or self.price_out_per_mtok is None:
            raise ConfigError(
                "Faltan PRICE_IN_PER_MTOK y/o PRICE_OUT_PER_MTOK en .env "
                "(se usan para estimar el costo de cada corrida)."
            )


def load_settings(env_file: Path | None = None) -> Settings:
    # override=True: el .env del proyecto manda sobre variables de Windows/terminal
    # (evita usar sin querer una ANTHROPIC_API_KEY de otro proyecto).
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=True)
    retrieval_mode = _get("RETRIEVAL_MODE", "vector")
    if retrieval_mode not in ("vector", "full"):
        raise ConfigError("RETRIEVAL_MODE tiene que ser 'vector' o 'full'.")
    data_dir = Path(_get("DATA_DIR", str(PROJECT_ROOT / "data")))
    if not data_dir.is_absolute():
        data_dir = PROJECT_ROOT / data_dir
    return Settings(
        llm_provider=_get("LLM_PROVIDER", "anthropic"),
        llm_model=_get("LLM_MODEL", "claude-haiku-5-5"),
        llm_effort=_get("LLM_EFFORT", "low"),
        llm_temperature=_float("LLM_TEMPERATURE"),
        anthropic_api_key=_get("ANTHROPIC_API_KEY"),
        price_in_per_mtok=_float("PRICE_IN_PER_MTOK"),
        price_out_per_mtok=_float("PRICE_OUT_PER_MTOK"),
        price_in_per_mtok_long=_float("PRICE_IN_PER_MTOK_LONG"),
        price_out_per_mtok_long=_float("PRICE_OUT_PER_MTOK_LONG"),
        long_context_threshold=_int("LONG_CONTEXT_THRESHOLD", 100_000),
        max_prompt_tokens=_int("MAX_PROMPT_TOKENS", 90_000),
        embedding_model=_get("EMBEDDING_MODEL", "BAAI/bge-m3"),
        top_k=_int("TOP_K", 8),
        fuzzy_threshold=_int("FUZZY_THRESHOLD", 88),
        retrieval_mode=retrieval_mode,
        max_consultas_dia=_int("MAX_CONSULTAS_DIA", 200),
        app_user=_get("APP_USER"),
        app_password=_get("APP_PASSWORD"),
        data_dir=data_dir,
        aliases_path=Path(_get("ALIASES_PATH", str(PROJECT_ROOT / "aliases.yaml"))),
        eval_dir=PROJECT_ROOT / "eval",
    )
