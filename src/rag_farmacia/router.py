"""Ruteo de preguntas: comparativa | puntual | abierta. Reglas primero.

El LLM solo desempata cuando las reglas son ambiguas (intención comparativa y
a la vez obras sociales nombradas). Cada desempate se loguea.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from rapidfuzz import fuzz

from .llm import LLM, Usage
from .prompts import ROUTER_SYSTEM

log = logging.getLogger(__name__)

RUTAS = ("comparativa", "puntual", "abierta")

# Frases de intención comparativa (ya normalizadas: minúsculas y sin tildes).
KEYWORDS_COMPARATIVA = [
    "cuales", "que obras sociales", "todas", "comparar", "compara", "comparativa",
    "diferencia", "listar", "lista", "tabla", "cada una", "en cada", "de cada",
    "cada obra social", "todas las obras sociales",
]

# Palabras clave → campos de v_comparativa (para acotar el contexto comparativo).
KEYWORDS_CAMPOS: dict[str, list[str]] = {
    "membrete": ["requiere_membrete"],
    "electronica": ["acepta_receta_electronica"],
    "digital": ["acepta_receta_electronica"],
    "validez": ["validez_prescripcion_dias"],
    "vence": ["validez_prescripcion_dias"],
    "vigencia": ["validez_prescripcion_dias"],
    "dias": ["validez_prescripcion_dias"],
    "cobertura": ["cobertura_por_plan"],
    "plan": ["cobertura_por_plan"],
    "porcentaje": ["cobertura_por_plan"],
    "descuento": ["cobertura_por_plan"],
    "recetario": ["recetarios_aceptados"],
    "productos": ["productos_por_receta"],
    "renglones": ["productos_por_receta"],
    "por receta": ["productos_por_receta"],
    "envases": ["productos_por_receta", "unidades_por_renglon"],
    "unidades": ["unidades_por_renglon"],
    "por renglon": ["unidades_por_renglon"],
    "online": ["validacion_online_obligatoria"],
    "validacion": ["validacion_online_obligatoria"],
    "troquel": ["troqueles"],
    "firma": ["firma_sello_farmaceutico"],
    "sello": ["firma_sello_farmaceutico"],
    "coseguro": ["rol"],
    "primaria": ["rol"],
    "psicofarmaco": ["psicofarmacos_duplicados"],
    "duplicado": ["psicofarmacos_duplicados"],
    "exclu": ["exclusiones"],
    "codigo": ["codigo_os"],
    "actualiz": ["fecha_ultima_modificacion"],
    "modificacion": ["fecha_ultima_modificacion"],
}


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto.lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"[^a-z0-9ñ ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def cargar_aliases(path: Path, os_ids_extra: list[str] | None = None) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for os_id, aliases in raw.items():
            data[str(os_id)] = [str(a) for a in (aliases or [])]
    for os_id in os_ids_extra or []:
        data.setdefault(os_id, [])
    # el propio os_id siempre es alias
    return {os_id: sorted({normalizar(a) for a in [os_id, *al] if normalizar(a)}) for os_id, al in data.items()}


def detectar_os(pregunta: str, aliases: dict[str, list[str]], umbral: int) -> list[str]:
    q = normalizar(pregunta)
    tokens = q.split()
    encontradas: list[tuple[int, str]] = []
    for os_id, als in aliases.items():
        pos_min = None
        for alias in als:
            m = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", q)
            if m:
                pos_min = m.start() if pos_min is None else min(pos_min, m.start())
                continue
            # fuzzy: compara el alias contra n-gramas de igual cantidad de palabras
            if len(alias) < 4:
                continue
            n = len(alias.split())
            for i in range(len(tokens) - n + 1):
                gram = " ".join(tokens[i : i + n])
                if fuzz.ratio(alias, gram) >= umbral:
                    p = q.find(gram)
                    pos_min = p if pos_min is None else min(pos_min, p)
                    break
        if pos_min is not None:
            encontradas.append((pos_min, os_id))
    return [os_id for _, os_id in sorted(encontradas)]


def tiene_intencion_comparativa(pregunta: str) -> bool:
    q = f" {normalizar(pregunta)} "
    return any(f" {kw} " in q for kw in KEYWORDS_COMPARATIVA)


def detectar_campos(pregunta: str) -> list[str]:
    q = normalizar(pregunta)
    campos: list[str] = []
    for kw, cs in KEYWORDS_CAMPOS.items():
        if kw in q:
            for c in cs:
                if c not in campos:
                    campos.append(c)
    return campos


@dataclass
class Decision:
    ruta: str
    os_detectadas: list[str]
    campos: list[str] = field(default_factory=list)
    por_llm: bool = False
    motivo: str = ""


def clasificar_con_llm(llm: LLM, pregunta: str, usage: Usage | None = None) -> str | None:
    resp = llm.complete(ROUTER_SYSTEM, [{"role": "user", "content": pregunta}], max_tokens=1000)
    if usage is not None:
        usage.add(resp)
    etiqueta = normalizar(resp.text).split(" ")[0] if resp.text else ""
    return etiqueta if etiqueta in RUTAS else None


def rutear(
    pregunta: str,
    aliases: dict[str, list[str]],
    umbral: int,
    llm: LLM | None = None,
    usage: Usage | None = None,
) -> Decision:
    os_det = detectar_os(pregunta, aliases, umbral)
    comp = tiene_intencion_comparativa(pregunta)
    campos = detectar_campos(pregunta)

    if not os_det:
        ruta = "comparativa" if comp else "abierta"
        return Decision(ruta, [], campos, False, "reglas: sin OS nombradas")
    if not comp:
        if len(os_det) <= 2:
            return Decision("puntual", os_det, campos, False, "reglas: 1-2 OS nombradas")
        return Decision("comparativa", os_det, campos, False, "reglas: 3+ OS nombradas")

    # Ambiguo: intención comparativa + OS nombradas → desempata el LLM.
    defecto = "puntual" if len(os_det) <= 2 else "comparativa"
    if llm is None:
        return Decision(defecto, os_det, campos, False, "ambiguo sin LLM: regla por defecto")
    try:
        etiqueta = clasificar_con_llm(llm, pregunta, usage)
    except Exception as e:  # noqa: BLE001
        log.warning("Clasificador LLM falló (%s); uso regla por defecto", e)
        etiqueta = None
    if etiqueta is None:
        return Decision(defecto, os_det, campos, True, "ambiguo: LLM sin etiqueta válida, regla por defecto")
    if etiqueta == "abierta":  # nombró OS: no tiene sentido ir a búsqueda abierta global
        etiqueta = defecto
    log.info("Ruteo por LLM: %r → %s (OS=%s)", pregunta, etiqueta, os_det)
    return Decision(etiqueta, os_det, campos, True, "ambiguo: desempate por LLM")
