"""Fixtures comunes. El LLM, el embedder y docling se reemplazan por fakes."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from rag_farmacia import db
from rag_farmacia.config import Settings
from rag_farmacia.index import VectorStore
from rag_farmacia.llm import LLMResponse

CAMPOS_NE = {c: {"valor": "no_especificado", "cita_textual": "", "pagina": None} for c in db.CAMPOS}


def attrs_dict(**overrides) -> dict:
    d = {k: dict(v) for k, v in CAMPOS_NE.items()}
    for k, v in overrides.items():
        d[k] = v
    return d


class FakeLLM:
    """Responde según el system prompt: extracción, router, respuesta o juez."""

    model = "fake-model"

    def __init__(self, extraccion=None, router_label="puntual", respuesta="respuesta fake"):
        self.extraccion = extraccion  # dict | callable(markdown) -> dict | list de respuestas
        self.router_label = router_label
        self.respuesta = respuesta
        self.calls: list[dict] = []

    def complete(self, system, messages, max_tokens, tools=None):
        self.calls.append({"system": system, "messages": messages, "tools": tools})
        content = messages[-1]["content"]
        if tools and tools[0]["name"] == "registrar_atributos":
            ext = self.extraccion
            if isinstance(ext, list):
                ext = ext.pop(0)
            data = ext(content) if callable(ext) else (ext or attrs_dict())
            return LLMResponse(text="", tool_name="registrar_atributos", tool_input=data,
                               input_tokens=1000, output_tokens=200, model=self.model)
        if tools and tools[0]["name"] == "calificar":
            return LLMResponse(text="", tool_name="calificar", tool_input={"puntaje": 2, "justificacion": "ok"},
                               input_tokens=100, output_tokens=20, model=self.model)
        if "Clasificás preguntas" in system:
            return LLMResponse(text=self.router_label, input_tokens=50, output_tokens=5, model=self.model)
        text = self.respuesta(content) if callable(self.respuesta) else self.respuesta
        return LLMResponse(text=text, input_tokens=2000, output_tokens=100, model=self.model)

    def n(self, tool_name: str) -> int:
        return sum(1 for c in self.calls if c["tools"] and c["tools"][0]["name"] == tool_name)


class FakeEmbedder:
    def embed(self, texts):
        out = []
        for t in texts:
            h = hashlib.sha256(t.encode("utf-8")).digest()
            out.append([b / 255 for b in h[:16]])
        return out


def fake_pdf_to_markdown(path: Path) -> str:
    """Los "PDF" de los tests son texto plano: el contenido ya es el markdown."""
    return path.read_text(encoding="utf-8")


@pytest.fixture
def settings(tmp_path) -> Settings:
    aliases = tmp_path / "aliases.yaml"
    aliases.write_text(
        "IOMA: [ioma, instituto obra medico asistencial]\nOSDE: [osde]\nPAMI: [pami, inssjp]\n",
        encoding="utf-8",
    )
    s = Settings(
        data_dir=tmp_path / "data",
        aliases_path=aliases,
        eval_dir=tmp_path / "eval",
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.50,
        anthropic_api_key="test-no-real",
    )
    s.pdfs_dir.mkdir(parents=True)
    return s


@pytest.fixture
def conn(settings):
    return db.connect(settings.db_path)


@pytest.fixture
def store(settings):
    return VectorStore(settings.chroma_dir, embedder=FakeEmbedder())


def write_pdf(settings: Settings, os_id: str, markdown: str) -> Path:
    p = settings.pdfs_dir / f"{os_id}.pdf"
    p.write_text(markdown, encoding="utf-8")
    return p


def with_max_tokens(settings: Settings, n: int) -> Settings:
    return replace(settings, max_prompt_tokens=n)
