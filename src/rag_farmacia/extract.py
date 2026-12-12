"""Extracción estructurada de atributos de cada norma → tabla `atributos_os`.

Usa LLM porque cada norma redacta el mismo concepto de forma distinta
("receta digital", "prescripción electrónica", "RE"...). Lo determinístico:
validación Pydantic, verificación de citas contra el markdown, página real de
la cita y persistencia.
"""
from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any, Literal, Union

from pydantic import BaseModel, Field, ValidationError

from . import db
from .llm import LLM, Usage
from .prompts import EXTRACCION_SYSTEM

log = logging.getLogger(__name__)

NE = "no_especificado"
NoEsp = Literal["no_especificado"]


class _Campo(BaseModel):
    cita_textual: str = Field("", description="Subcadena exacta del documento que respalda el valor.")
    pagina: int | None = Field(None, description="Página de la cita (marca <!-- page N -->).")
    detalle: str | None = Field(None, description="Condiciones o matices, breve.")
    # Lo completa el código, no el LLM (se quita del schema de la herramienta).
    cita_no_verificada: bool = False


class CampoTexto(_Campo):
    valor: str = Field(..., description='Texto literal o "no_especificado".')


class CampoSiNo(_Campo):
    valor: Literal["si", "no", "no_especificado"]


class CampoMembrete(_Campo):
    valor: Literal["si", "no", "condicional", "no_especificado"]


class CampoEntero(_Campo):
    valor: Union[int, NoEsp]


class CampoLista(_Campo):
    valor: Union[list[str], NoEsp]


class PlanCobertura(BaseModel):
    plan: str
    porcentaje: Union[float, str] = Field(..., description="Porcentaje de cobertura, p. ej. 40 o '100% PMI'.")


class CampoCobertura(_Campo):
    valor: Union[list[PlanCobertura], NoEsp]


class CampoRol(_Campo):
    valor: Literal["primaria", "coseguro", "ambos", "no_especificado"]


class AtributosOS(BaseModel):
    codigo_os: CampoTexto
    fecha_ultima_modificacion: CampoTexto
    cobertura_por_plan: CampoCobertura
    recetarios_aceptados: CampoLista
    requiere_membrete: CampoMembrete
    acepta_receta_electronica: CampoSiNo
    validez_prescripcion_dias: CampoEntero
    productos_por_receta: CampoEntero
    unidades_por_renglon: CampoEntero
    validacion_online_obligatoria: CampoSiNo
    troqueles: CampoTexto
    firma_sello_farmaceutico: CampoSiNo
    rol: CampoRol
    psicofarmacos_duplicados: CampoSiNo
    exclusiones: CampoLista


TOOL_NAME = "registrar_atributos"


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resuelve $ref/$defs y quita `cita_no_verificada` (la pone el código)."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return walk(copy.deepcopy(defs[name]))
            out = {k: walk(v) for k, v in node.items() if k != "$defs"}
            if "properties" in out:
                out["properties"].pop("cita_no_verificada", None)
                out["required"] = [r for r in out.get("required", []) if r != "cita_no_verificada"]
            out.pop("title", None)
            return out
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(schema)


def tool_definition() -> dict[str, Any]:
    return {
        "name": TOOL_NAME,
        "description": "Registra los atributos de dispensa extraídos de la norma de una obra social.",
        "input_schema": _inline_refs(AtributosOS.model_json_schema()),
    }


# ------------------------------------------------------- verificación de citas
_PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->")
_STRIP_CHARS = set("|*#`>_")


def _normalize(text: str, loose: bool) -> tuple[str, list[int]]:
    """Normaliza espacios (y, si `loose`, formato markdown y mayúsculas).

    Devuelve el texto normalizado y el índice original de cada carácter.
    """
    out: list[str] = []
    idx: list[int] = []
    prev_space = True
    for i, ch in enumerate(text):
        if loose and ch in _STRIP_CHARS:
            ch = " "
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                idx.append(i)
            prev_space = True
            continue
        out.append(ch.casefold() if loose else ch)
        idx.append(i)
        prev_space = False
    return "".join(out).strip(), idx


def _sin_marcas(markdown: str) -> str:
    # Reemplaza las marcas de página por espacios del mismo largo (mantiene posiciones).
    return _PAGE_RE.sub(lambda m: " " * len(m.group(0)), markdown)


def buscar_cita(cita: str, markdown: str) -> int | None:
    """Posición de la cita en el markdown original, o None si no es subcadena.

    Se acepta la cita si es subcadena tras normalizar espacios; o, como segundo
    nivel, tras quitar formato markdown de tablas/énfasis e ignorar mayúsculas.
    """
    if not cita or not cita.strip():
        return None
    base = _sin_marcas(markdown)
    for loose in (False, True):
        hay, idx = _normalize(base, loose)
        aguja, _ = _normalize(cita, loose)
        if not aguja:
            return None
        pos = hay.find(aguja)
        if pos >= 0:
            return idx[pos]
    return None


def pagina_de(markdown: str, pos: int) -> int | None:
    pagina = None
    for m in _PAGE_RE.finditer(markdown):
        if m.start() > pos:
            break
        pagina = int(m.group(1))
    return pagina


def verificar_citas(attrs: AtributosOS, markdown: str) -> AtributosOS:
    """Marca `cita_no_verificada` y corrige la página con la posición real de la cita."""
    for nombre in db.CAMPOS:
        campo: _Campo = getattr(attrs, nombre)
        valor = getattr(campo, "valor")
        if valor == NE and not campo.cita_textual.strip():
            campo.cita_no_verificada = False  # no afirma nada: no hay cita que verificar
            continue
        pos = buscar_cita(campo.cita_textual, markdown)
        if pos is None:
            campo.cita_no_verificada = True
            log.warning("Cita no verificada en %s", nombre)
            continue
        campo.cita_no_verificada = False
        real = pagina_de(markdown, pos)
        if real is not None and real != campo.pagina:
            log.info("Página corregida en %s: %s → %s", nombre, campo.pagina, real)
            campo.pagina = real
    return attrs


# ----------------------------------------------------------------- extracción
def extraer_atributos(llm: LLM, os_id: str, markdown: str, usage: Usage | None = None) -> AtributosOS:
    usage = usage if usage is not None else Usage()
    tool = tool_definition()
    base_msg = (
        f"Obra social (os_id): {os_id}\n\n<documento>\n{markdown}\n</documento>\n\n"
        f"Llamá a `{TOOL_NAME}` con los atributos."
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": base_msg}]
    ultimo_error = ""
    for intento in range(2):  # 1 intento + 1 reintento pasando el error
        resp = llm.complete(EXTRACCION_SYSTEM, messages, max_tokens=8000, tools=[tool])
        usage.add(resp)
        try:
            if resp.tool_input is None:
                raise ValueError("No se llamó a la herramienta registrar_atributos.")
            attrs = AtributosOS.model_validate(resp.tool_input)
            return verificar_citas(attrs, markdown)
        except (ValidationError, ValueError) as e:
            ultimo_error = str(e)[:3000]
            log.warning("Extracción %s: intento %d inválido: %s", os_id, intento + 1, ultimo_error[:300])
            messages = [
                {
                    "role": "user",
                    "content": base_msg
                    + "\n\nEl intento anterior no pasó la validación con este error:\n"
                    + ultimo_error
                    + "\nCorregilo y llamá de nuevo a la herramienta.",
                }
            ]
    raise RuntimeError(f"Extracción de {os_id} falló tras el reintento: {ultimo_error[:500]}")


def _serializar(valor: Any) -> str:
    if isinstance(valor, list):
        return json.dumps(
            [v.model_dump() if isinstance(v, BaseModel) else v for v in valor], ensure_ascii=False
        )
    return str(valor)


def filas_largas(os_id: str, version: int, attrs: AtributosOS) -> list[dict[str, Any]]:
    filas = []
    for nombre in db.CAMPOS:
        c: _Campo = getattr(attrs, nombre)
        filas.append(
            {
                "os_id": os_id,
                "version": version,
                "campo": nombre,
                "valor": _serializar(c.valor),
                "detalle": c.detalle,
                "cita": c.cita_textual or None,
                "pagina": c.pagina,
                "cita_verificada": int(not c.cita_no_verificada),
            }
        )
    return filas


def guardar_atributos(conn, os_id: str, version: int, attrs: AtributosOS) -> None:
    with db.tx(conn):
        db.delete_atributos(conn, os_id)
        db.insert_atributos(conn, filas_largas(os_id, version, attrs))


def exportar_xlsx(conn, path) -> None:
    import pandas as pd

    path.parent.mkdir(parents=True, exist_ok=True)
    comp = pd.DataFrame(db.comparativa_rows(conn))
    citas = pd.DataFrame(db.citas_vigentes(conn))
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        comp.to_excel(xw, sheet_name="comparativa", index=False)
        citas.to_excel(xw, sheet_name="citas", index=False)
