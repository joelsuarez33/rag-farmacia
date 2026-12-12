"""Evaluación contra `eval/golden_set.csv`.

Columnas: id, pregunta, tipo (comparativa|puntual|abierta), os_esperadas,
respuesta_esperada, campo_esperado (opcional), cita_esperada (opcional).

Formatos:
- os_esperadas: "IOMA;OSDE" o "*" (todas las activas).
- campo_esperado + respuesta_esperada: valor único para todas las OS esperadas
  ("si") o por OS ("IOMA=si;OSDE=no"). Se compara contra v_comparativa.
- cita_esperada: "IOMA:3;OSDE:2" (obra social y página que deben citarse).
"""
from __future__ import annotations

import csv
import json
import re
import statistics
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import db
from .answer import ask
from .config import Settings
from .llm import LLM, Usage, estimate_cost, get_llm
from .prompts import JUEZ_SYSTEM
from .router import normalizar

CITA_RE = re.compile(r"\[\s*([A-Za-z0-9_\-ÁÉÍÓÚÑáéíóúñ ]+?)\s*,\s*p[aá]g\.?\s*(\d+)", re.IGNORECASE)

JUEZ_TOOL = {
    "name": "calificar",
    "description": "Registra la calificación de la respuesta.",
    "input_schema": {
        "type": "object",
        "properties": {
            "puntaje": {"type": "integer", "enum": [0, 1, 2]},
            "justificacion": {"type": "string"},
        },
        "required": ["puntaje", "justificacion"],
    },
}


@dataclass
class FilaEval:
    batch_id: str
    id: str
    run_id: str | None
    tipo: str
    ruta: str
    ruta_ok: int
    os_ok: int | None
    campo_ok: int | None
    cita_ok: int | None
    juez_puntaje: int | None
    juez_justificacion: str | None
    juez_costo_usd: float | None


def _split(s: str | None) -> list[str]:
    return [x.strip() for x in re.split(r"[;,]", s or "") if x.strip()]


def citas_en(texto: str) -> set[tuple[str, int]]:
    return {(normalizar(o).replace(" ", "_").upper(), int(p)) for o, p in CITA_RE.findall(texto or "")}


def _norm_valor(v: Any) -> str:
    if v is None:
        return "no_especificado"
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (json.JSONDecodeError, ValueError):
            pass
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, list):
        return ";".join(sorted(_norm_valor(x) for x in v))
    if isinstance(v, dict):
        return ";".join(f"{k}={_norm_valor(x)}" for k, x in sorted(v.items()))
    return normalizar(str(v)).replace(" ", "_")


def chequear_campo(conn, campo: str, esperado: str, os_esp: list[str]) -> int:
    filas = {r["os_id"]: r for r in db.comparativa_rows(conn)}
    if "=" in esperado:
        mapa = dict(x.split("=", 1) for x in _split(esperado))
    else:
        mapa = {o: esperado for o in os_esp}
    if not mapa:
        return 0
    for os_id, val in mapa.items():
        fila = filas.get(os_id.strip())
        if fila is None or _norm_valor(fila.get(campo)) != _norm_valor(val.strip()):
            return 0
    return 1


def juzgar(llm: LLM, pregunta: str, esperada: str, obtenida: str, usage: Usage) -> tuple[int | None, str]:
    user = (
        f"PREGUNTA: {pregunta}\n\nRESPUESTA ESPERADA: {esperada}\n\n"
        f"RESPUESTA DEL SISTEMA: {obtenida}\n\nCalificá con la herramienta `calificar`."
    )
    r = llm.complete(JUEZ_SYSTEM, [{"role": "user", "content": user}], max_tokens=2000, tools=[JUEZ_TOOL])
    usage.add(r)
    if r.tool_input and r.tool_input.get("puntaje") in (0, 1, 2):
        return int(r.tool_input["puntaje"]), str(r.tool_input.get("justificacion", ""))
    m = re.search(r"\b([012])\b", r.text or "")
    return (int(m.group(1)) if m else None), (r.text or "")


def leer_golden(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def evaluar(settings: Settings, golden: Path | None = None, *, conn=None, store=None, llm: LLM | None = None) -> str:
    conn = conn or db.connect(settings.db_path)
    llm = llm or get_llm(settings)
    golden = golden or settings.eval_dir / "golden_set.csv"
    batch_id = f"eval-{db.now_iso().replace(':', '').replace('+0000', '')}-{uuid.uuid4().hex[:6]}"
    activos = [d["os_id"] for d in db.list_documentos(conn, solo_activos=True)]
    filas: list[FilaEval] = []
    detalle: list[dict[str, Any]] = []

    for g in leer_golden(golden):
        res = ask(g["pregunta"], settings, conn=conn, store=store, llm=llm, batch_id=batch_id)
        os_esp = activos if g.get("os_esperadas") == "*" else _split(g.get("os_esperadas"))
        tipo = g.get("tipo", "")

        os_ok: int | None
        if tipo == "puntual":
            os_ok = int(set(res.os_detectadas) == set(os_esp))
        elif tipo == "comparativa":
            os_ok = int(set(res.os_cubiertas) == set(os_esp))
        else:
            os_ok = int(set(os_esp) <= set(res.os_cubiertas)) if os_esp else None

        campo_ok = None
        if g.get("campo_esperado"):
            campo_ok = chequear_campo(conn, g["campo_esperado"], g.get("respuesta_esperada", ""), os_esp)

        cita_ok = None
        if g.get("cita_esperada"):
            esperadas = {
                (normalizar(o).replace(" ", "_").upper(), int(p))
                for o, p in (x.split(":", 1) for x in _split(g["cita_esperada"]))
            }
            cita_ok = int(esperadas <= citas_en(res.respuesta))

        juez_p, juez_j, juez_c = None, None, None
        if not g.get("campo_esperado") and g.get("respuesta_esperada"):
            u = Usage()
            try:
                juez_p, juez_j = juzgar(llm, g["pregunta"], g["respuesta_esperada"], res.respuesta, u)
            except Exception as e:  # noqa: BLE001
                juez_j = f"error del juez: {e}"
            juez_c = estimate_cost(settings, u)

        fila = FilaEval(
            batch_id, g["id"], res.run_id, tipo, res.ruta, int(res.ruta == tipo),
            os_ok, campo_ok, cita_ok, juez_p, juez_j, juez_c,
        )
        filas.append(fila)
        detalle.append({**asdict(fila), "pregunta": g["pregunta"], "respuesta": res.respuesta,
                        "costo_usd": res.costo_usd, "latencia_ms": res.latencia_ms, "error": res.error})
        with db.tx(conn):
            conn.execute(
                f"INSERT OR REPLACE INTO eval_resultados ({','.join(asdict(fila))}) "
                f"VALUES ({','.join(':' + k for k in asdict(fila))})",
                asdict(fila),
            )

    escribir_reporte(settings, batch_id, detalle, resumen(conn, batch_id))
    return batch_id


def _pct(vals: list[int | None]) -> str:
    v = [x for x in vals if x is not None]
    return f"{100 * sum(v) / len(v):.0f}% ({sum(v)}/{len(v)})" if v else "n/a"


def resumen(conn, batch_id: str) -> dict[str, Any]:
    ev = [dict(r) for r in conn.execute("SELECT * FROM eval_resultados WHERE batch_id = ?", (batch_id,))]
    runs = db.list_runs(conn, batch_id=batch_id)
    lat = sorted(r["latencia_ms"] or 0 for r in runs)

    def pctl(p: float) -> int | None:
        if not lat:
            return None
        return lat[min(len(lat) - 1, int(round(p * (len(lat) - 1))))]

    juez = [e["juez_puntaje"] for e in ev if e["juez_puntaje"] is not None]
    costo = sum(r["costo_usd_estimado"] or 0 for r in runs) + sum(e["juez_costo_usd"] or 0 for e in ev)
    return {
        "batch_id": batch_id,
        "preguntas": len(ev),
        "acierto_ruta": _pct([e["ruta_ok"] for e in ev]),
        "acierto_os": _pct([e["os_ok"] for e in ev]),
        "acierto_campo": _pct([e["campo_ok"] for e in ev]),
        "acierto_cita": _pct([e["cita_ok"] for e in ev]),
        "juez_promedio_0a2": f"{statistics.mean(juez):.2f} (n={len(juez)})" if juez else "n/a",
        "costo_total_usd": round(costo, 6),
        "latencia_p50_ms": pctl(0.5),
        "latencia_p95_ms": pctl(0.95),
        "errores": sum(1 for r in runs if r["error"]),
    }


def escribir_reporte(settings: Settings, batch_id: str, detalle: list[dict], res: dict[str, Any]) -> None:
    out = settings.eval_dir / "reports"
    out.mkdir(parents=True, exist_ok=True)
    if detalle:
        with (out / f"{batch_id}.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(detalle[0]))
            w.writeheader()
            w.writerows(detalle)
    lineas = [f"# Reporte de evaluación `{batch_id}`", "", "## Resumen", ""]
    lineas += [f"- **{k}**: {v}" for k, v in res.items()]
    lineas += ["", "## Detalle por pregunta", ""]
    for d in detalle:
        lineas += [
            f"### {d['id']} — {d['pregunta']}",
            f"- tipo esperado: {d['tipo']} · ruta: {d['ruta']} · ruta_ok: {d['ruta_ok']} · os_ok: {d['os_ok']}"
            f" · campo_ok: {d['campo_ok']} · cita_ok: {d['cita_ok']} · juez: {d['juez_puntaje']}",
            f"- costo: {d['costo_usd']} USD · latencia: {d['latencia_ms']} ms" + (f" · error: {d['error']}" if d["error"] else ""),
            "",
            "Respuesta:",
            "",
            "> " + (d["respuesta"] or "").replace("\n", "\n> "),
            "",
        ]
        if d["juez_justificacion"]:
            lineas += [f"Juez: {d['juez_justificacion']}", ""]
    (out / f"{batch_id}.md").write_text("\n".join(lineas), encoding="utf-8")


def comparar(conn, batch_a: str, batch_b: str) -> str:
    ra, rb = resumen(conn, batch_a), resumen(conn, batch_b)
    lineas = [f"| métrica | {batch_a} | {batch_b} |", "|---|---|---|"]
    lineas += [f"| {k} | {ra[k]} | {rb[k]} |" for k in ra if k != "batch_id"]
    a = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM eval_resultados WHERE batch_id=?", (batch_a,))}
    b = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM eval_resultados WHERE batch_id=?", (batch_b,))}
    cambios = []
    for qid in sorted(set(a) | set(b)):
        for m in ("ruta_ok", "os_ok", "campo_ok", "cita_ok", "juez_puntaje"):
            va, vb = a.get(qid, {}).get(m), b.get(qid, {}).get(m)
            if va != vb:
                cambios.append(f"| {qid} | {m} | {va} | {vb} |")
    if cambios:
        lineas += ["", "Cambios por pregunta:", "", "| id | métrica | A | B |", "|---|---|---|---|", *cambios]
    else:
        lineas += ["", "Sin cambios por pregunta."]
    return "\n".join(lineas)
