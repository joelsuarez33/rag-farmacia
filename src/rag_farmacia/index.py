"""Chunking del markdown + embeddings locales + Chroma persistente.

El embedder y el vector store quedan detrás de interfaces chicas para poder
reemplazarlos (tests con embedder falso; en otro hosting, una API de embeddings).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

COLLECTION = "normas"
CHARS_POR_TOKEN = 4  # aproximación para el fallback de tamaño
CHUNK_TOKENS = 800
OVERLAP_TOKENS = 100

_PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->")
_HEADER_RE = re.compile(r"^#{1,6}\s+\S")


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str):
        from sentence_transformers import SentenceTransformer

        log.info("Cargando modelo de embeddings %s (la primera vez se descarga)", model_name)
        self._model = SentenceTransformer(model_name)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._model.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist()


_EMBEDDERS: dict[str, Embedder] = {}


def get_embedder(model_name: str) -> Embedder:
    if model_name not in _EMBEDDERS:
        _EMBEDDERS[model_name] = SentenceTransformerEmbedder(model_name)
    return _EMBEDDERS[model_name]


@dataclass
class Chunk:
    id: str
    text: str
    os_id: str
    version: int
    sha256: str
    pagina: int | None


def _split_largo(texto: str) -> list[str]:
    size = CHUNK_TOKENS * CHARS_POR_TOKEN
    overlap = OVERLAP_TOKENS * CHARS_POR_TOKEN
    if len(texto) <= size:
        return [texto]
    partes, start = [], 0
    while start < len(texto):
        partes.append(texto[start : start + size])
        if start + size >= len(texto):
            break
        start += size - overlap
    return partes


def chunk_markdown(markdown: str, os_id: str, version: int, sha256: str) -> list[Chunk]:
    """Corta por encabezados; si una sección es muy larga, ventanas de ~800 tokens."""
    secciones: list[tuple[int | None, list[str]]] = []
    pagina: int | None = None
    actual: list[str] = []
    pagina_inicio: int | None = None
    for linea in markdown.splitlines():
        m = _PAGE_RE.search(linea)
        if m:
            pagina = int(m.group(1))
            if not "".join(actual).strip():
                pagina_inicio = pagina
            continue
        if _HEADER_RE.match(linea) and "".join(actual).strip():
            secciones.append((pagina_inicio, actual))
            actual, pagina_inicio = [], pagina
        if not actual:
            pagina_inicio = pagina
        actual.append(linea)
    if "".join(actual).strip():
        secciones.append((pagina_inicio, actual))

    chunks: list[Chunk] = []
    for pag, lineas in secciones:
        texto = "\n".join(lineas).strip()
        for parte in _split_largo(texto):
            chunks.append(
                Chunk(
                    id=f"{os_id}:v{version}:{len(chunks)}",
                    text=parte,
                    os_id=os_id,
                    version=version,
                    sha256=sha256,
                    pagina=pag,
                )
            )
    return chunks


class VectorStore:
    def __init__(self, chroma_dir: Path, embedder: Embedder | None = None, embedding_model: str = ""):
        import chromadb

        chroma_dir.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(path=str(chroma_dir))
        self._col = self._client.get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})
        self._embedder = embedder
        self._embedding_model = embedding_model

    @property
    def embedder(self) -> Embedder:
        if self._embedder is None:
            self._embedder = get_embedder(self._embedding_model)
        return self._embedder

    def delete_os(self, os_id: str) -> None:
        self._col.delete(where={"os_id": os_id})

    def add(self, chunks: list[Chunk]) -> None:
        if not chunks:
            return
        embs = self.embedder.embed([c.text for c in chunks])
        self._col.add(
            ids=[c.id for c in chunks],
            documents=[c.text for c in chunks],
            embeddings=embs,
            metadatas=[
                {"os_id": c.os_id, "version": c.version, "sha256": c.sha256, "pagina": c.pagina or 0}
                for c in chunks
            ],
        )

    def versiones(self, os_id: str) -> dict[int, int]:
        """Cantidad de chunks por versión de una obra social (para verificar reemplazos)."""
        res = self._col.get(where={"os_id": os_id}, include=["metadatas"])
        out: dict[int, int] = {}
        for md in res["metadatas"] or []:
            out[int(md["version"])] = out.get(int(md["version"]), 0) + 1
        return out

    def query(self, texto: str, k: int, os_ids: list[str] | None = None) -> list[dict[str, Any]]:
        if self._col.count() == 0:
            return []
        where: dict[str, Any] | None = None
        if os_ids:
            where = {"os_id": os_ids[0]} if len(os_ids) == 1 else {"os_id": {"$in": list(os_ids)}}
        emb = self.embedder.embed([texto])[0]
        res = self._col.query(
            query_embeddings=[emb], n_results=k, where=where, include=["documents", "metadatas", "distances"]
        )
        out = []
        for i, cid in enumerate(res["ids"][0]):
            md = res["metadatas"][0][i]
            out.append(
                {
                    "id": cid,
                    "text": res["documents"][0][i],
                    "os_id": md["os_id"],
                    "version": int(md["version"]),
                    "pagina": int(md["pagina"]) or None,
                    "distancia": res["distances"][0][i],
                }
            )
        return out


def indexar(store: VectorStore, markdown: str, os_id: str, version: int, sha256: str) -> int:
    store.delete_os(os_id)
    chunks = chunk_markdown(markdown, os_id, version, sha256)
    store.add(chunks)
    return len(chunks)
