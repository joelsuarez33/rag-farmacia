"""Armado de contexto por ruta + llamada al LLM + registro en `runs`.

`ask()` es la única entrada para consultar: la usan el CLI, la UI y la eval.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from . import db
from .config import ConfigError, Settings
from .index import VectorStore
from .llm import LLM, Usage, estimate_cost, get_llm
from .prompts import NO_FIGURA, RESPUESTA_SYSTEM, VERSION_PROMPT
from .router import Decision, cargar_aliases, rutear

log = logging.getLogger(__name__)

CHARS_POR_TOKEN_EST = 3.0  # conservador para español con tablas


def estimar_tokens(texto: str) -> int:
    return int(len(texto) / CHARS_POR_TOKEN_EST) + 1


@dataclass
class Bloque:
    os_id: str
    version: int | None
    texto: str
    ids: list[str]


@dataclass
class Resultado:
    respuesta: str
    ruta: str
    ruta_por_llm: bool
    os_detectadas: list[str]
    os_cubiertas: list[str]
    contexto_ids: list[str]
    input_tokens: int = 0
    output_tokens: int = 0
    costo_usd: float | None = None
    latencia_ms: int = 0
    run_id: str | None = None
    error: str | None = None
    recortado: bool = False
    hashes_docs: dict[str, str] = field(default_factory=dict)


Recuperador = Callable[[str, int], list[Bloque]]


def aplicar_guarda_tokens(
    bloques: list[Bloque], fijo: str, max_tokens: int, recuperar: Recuperador, k_inicial: int
) -> tuple[list[Bloque], bool]:
    """Si el prompt estimado supera `max_tokens`, recorta a top-k chunks por OS.

    Baja k hasta que entra (mínimo 1). Devuelve (bloques, hubo_recorte).
    """
    def total(bs: list[Bloque]) -> int:
        return estimar_tokens(fijo) + sum(estimar_tokens(b.texto) for b in bs)

    est = total(bloques)
    if est <= max_tokens:
        return bloques, False
    log.warning("Prompt estimado en %d tokens > %d: recorto a top-k por obra social", est, max_tokens)
    os_ids = list(dict.fromkeys(b.os_id for b in bloques))
    k = k_inicial
    while True:
        nuevos = [b for os_id in os_ids for b in recuperar(os_id, k)]
        est = total(nuevos)
        if est <= max_tokens or k <= 1:
            log.warning("Recorte aplicado: k=%d por OS, ~%d tokens", k, est)
            return nuevos, True
        k = max(1, k // 2)


def _fmt_valor(valor: str | None) -> str:
    if valor is None:
        return "no_especificado"
    try:
        v = json.loads(valor)
        if isinstance(v, list):
            return "; ".join(
                f"{x.get('plan')}: {x.get('porcentaje')}%" if isinstance(x, dict) else str(x) for x in v
            )
    except (json.JSONDecodeError, TypeError):
        pass
    return valor


def contexto_comparativa(conn, decision: Decision) -> list[Bloque]:
    activos = {r["os_id"]: r for r in db.list_documentos(conn, solo_activos=True)}
    os_ids = [o for o in decision.os_detectadas if o in activos] or sorted(activos)
    filas = db.citas_vigentes(conn, os_ids, decision.campos or None)
    bloques = []
    for os_id in os_ids:
        propias = [f for f in filas if f["os_id"] == os_id]
        ver = activos[os_id]["version"]
        lineas = [f"### {os_id} (versión {ver})"]
        ids = []
        for f in propias:
            partes = [f"- {f['campo']}: {_fmt_valor(f['valor'])}"]
            if f["detalle"]:
                partes.append(f"detalle: {f['detalle']}")
            if f["pagina"]:
                partes.append(f"pág. {f['pagina']}")
            if f["cita"]:
                partes.append(f'cita: "{f["cita"]}"' + ("" if f["cita_verificada"] else " (cita no verificada)"))
            lineas.append(" | ".join(partes))
            ids.append(f"fila:{os_id}:v{ver}:{f['campo']}")
        if not propias:
            lineas.append("- (sin atributos extraídos)")
        bloques.append(Bloque(os_id, ver, "\n".join(lineas), ids))
    return bloques


def contexto_puntual(conn, settings: Settings, decision: Decision) -> tuple[list[Bloque], list[str]]:
    bloques, faltantes = [], []
    for os_id in decision.os_detectadas:
        doc = db.get_documento(conn, os_id)
        md_path = settings.processed_dir / f"{os_id}.md"
        if doc is None or not doc["activo"] or not md_path.exists():
            faltantes.append(os_id)
            continue
        md = md_path.read_text(encoding="utf-8")
        texto = f"### Norma de {os_id} (versión {doc['version']})\n{md}"
        bloques.append(Bloque(os_id, doc["version"], texto, [f"doc:{os_id}:v{doc['version']}"]))
    return bloques, faltantes


def _chunks_a_bloques(chunks: list[dict]) -> list[Bloque]:
    return [
        Bloque(
            c["os_id"],
            c["version"],
            f"### {c['os_id']} (versión {c['version']}, pág. {c['pagina'] or '?'})\n{c['text']}",
            [c["id"]],
        )
        for c in chunks
    ]


def ask(
    pregunta: str,
    settings: Settings,
    *,
    conn=None,
    store: VectorStore | None = None,
    llm: LLM | None = None,
    batch_id: str | None = None,
) -> Resultado:
    t0 = time.perf_counter()
    conn = conn or db.connect(settings.db_path)
    usage = Usage()
    res = Resultado("", "", False, [], [], [])
    modelo = settings.llm_model
    try:
        llm = llm or get_llm(settings)
        modelo = llm.model
        docs = db.list_documentos(conn)
        aliases = cargar_aliases(settings.aliases_path, [d["os_id"] for d in docs])
        decision = rutear(pregunta, aliases, settings.fuzzy_threshold, llm, usage)
        res.ruta, res.ruta_por_llm, res.os_detectadas = decision.ruta, decision.por_llm, decision.os_detectadas
        activos = [d["os_id"] for d in docs if d["activo"]]

        def get_store() -> VectorStore:
            nonlocal store
            if store is None:
                store = VectorStore(settings.chroma_dir, None, settings.embedding_model)
            return store

        def recuperar(os_id: str, k: int) -> list[Bloque]:
            if settings.retrieval_mode == "full":
                raise ConfigError(
                    "Las normas superan MAX_PROMPT_TOKENS y con RETRIEVAL_MODE=full no hay búsqueda vectorial."
                )
            return _chunks_a_bloques(get_store().query(pregunta, k, [os_id]))

        faltantes: list[str] = []
        if decision.ruta == "comparativa":
            bloques = contexto_comparativa(conn, decision)
        elif decision.ruta == "puntual":
            bloques, faltantes = contexto_puntual(conn, settings, decision)
        elif settings.retrieval_mode == "full":
            bloques, faltantes = contexto_puntual(conn, settings, replace(decision, os_detectadas=activos))
        else:
            bloques = _chunks_a_bloques(get_store().query(pregunta, settings.top_k, activos)) if activos else []

        cubrir = list(dict.fromkeys(b.os_id for b in bloques))
        encabezado = ""
        if decision.ruta == "comparativa" and cubrir:
            encabezado = f"Obras sociales a cubrir (respondé para TODAS): {', '.join(cubrir)}\n\n"
        fijo = RESPUESTA_SYSTEM + encabezado + pregunta
        bloques, res.recortado = aplicar_guarda_tokens(
            bloques, fijo, settings.max_prompt_tokens, recuperar, settings.top_k
        )

        res.os_cubiertas = list(dict.fromkeys(b.os_id for b in bloques))
        res.contexto_ids = [i for b in bloques for i in b.ids]
        res.hashes_docs = {d["os_id"]: d["sha256"] for d in docs if d["os_id"] in res.os_cubiertas}

        avisos = [f"No hay una norma cargada de {o}." for o in faltantes]
        if not bloques:
            if not activos:
                res.respuesta = "No hay normas cargadas. Copiá los PDFs en data/pdfs y corré la ingesta."
            else:
                res.respuesta = "\n".join(avisos) or "No encontré información relacionada en las normas cargadas."
        else:
            contexto = "\n\n".join(b.texto for b in bloques)
            user = f"CONTEXTO:\n{contexto}\n\n{encabezado}PREGUNTA: {pregunta}"
            r = llm.complete(RESPUESTA_SYSTEM, [{"role": "user", "content": user}], max_tokens=4000)
            usage.add(r)
            res.respuesta = "\n".join([*avisos, r.text]).strip() if avisos else r.text
    except Exception as e:  # noqa: BLE001 - se registra en runs igual
        log.exception("Error en ask")
        res.error = str(e)
        res.respuesta = res.respuesta or f"Error: {e}"

    res.input_tokens, res.output_tokens = usage.input_tokens, usage.output_tokens
    res.costo_usd = estimate_cost(settings, usage)
    res.latencia_ms = int((time.perf_counter() - t0) * 1000)
    res.run_id = db.insert_run(
        conn,
        {
            "batch_id": batch_id,
            "pregunta": pregunta,
            "ruta": res.ruta,
            "ruta_por_llm": res.ruta_por_llm,
            "os_detectadas": res.os_detectadas,
            "contexto_ids": res.contexto_ids,
            "hashes_docs": res.hashes_docs,
            "modelo": modelo,
            "version_prompt": VERSION_PROMPT,
            "respuesta": res.respuesta,
            "input_tokens": res.input_tokens,
            "output_tokens": res.output_tokens,
            "costo_usd_estimado": res.costo_usd,
            "latencia_ms": res.latencia_ms,
            "error": res.error,
        },
    )
    return res


__all__ = ["ask", "Resultado", "aplicar_guarda_tokens", "estimar_tokens", "NO_FIGURA"]
