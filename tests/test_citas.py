from conftest import FakeLLM, attrs_dict

from rag_farmacia import db
from rag_farmacia.extract import (
    AtributosOS,
    buscar_cita,
    extraer_atributos,
    pagina_de,
    tool_definition,
    verificar_citas,
)

MD = (
    "<!-- page 1 -->\n# Norma\nLas recetas deben   tener\nmembrete del prestador.\n"
    "<!-- page 2 -->\n| Plan | Cobertura |\n|---|---|\n| Plan A | 40% |\n"
    "La receta vence a los 30 días."
)


def test_campos_del_modelo_coinciden_con_la_tabla():
    assert list(AtributosOS.model_fields) == db.CAMPOS


def test_schema_de_herramienta_sin_refs_ni_campo_interno():
    s = str(tool_definition()["input_schema"])
    assert "$ref" not in s and "cita_no_verificada" not in s


def test_cita_exacta_y_con_espacios_distintos():
    assert buscar_cita("membrete del prestador", MD) is not None
    assert buscar_cita("Las recetas deben tener membrete", MD) is not None  # saltos/espacios


def test_cita_de_tabla_sin_pipes():
    assert buscar_cita("Plan A 40%", MD) is not None


def test_cita_inventada_no_verifica():
    assert buscar_cita("La receta vence a los 60 días.", MD) is None
    assert buscar_cita("", MD) is None


def test_cita_no_cruza_marcas_de_pagina_como_texto():
    assert buscar_cita("page 2", MD) is None


def test_pagina_de_posicion():
    assert pagina_de(MD, MD.index("membrete")) == 1
    assert pagina_de(MD, MD.index("vence")) == 2


def test_verificar_marca_y_corrige_pagina():
    data = attrs_dict(
        requiere_membrete={"valor": "si", "cita_textual": "membrete del prestador", "pagina": 5},
        validez_prescripcion_dias={"valor": 60, "cita_textual": "vence a los 60 días", "pagina": 2},
    )
    a = verificar_citas(AtributosOS.model_validate(data), MD)
    assert a.requiere_membrete.cita_no_verificada is False
    assert a.requiere_membrete.pagina == 1  # corregida por la posición real
    assert a.validez_prescripcion_dias.cita_no_verificada is True
    assert a.codigo_os.cita_no_verificada is False  # no_especificado sin cita


def test_extraccion_reintenta_una_vez_con_el_error():
    malo = attrs_dict(requiere_membrete={"valor": "quizas", "cita_textual": "", "pagina": None})
    bueno = attrs_dict(requiere_membrete={"valor": "si", "cita_textual": "membrete del prestador", "pagina": 1})
    llm = FakeLLM(extraccion=[malo, bueno])
    a = extraer_atributos(llm, "IOMA", MD)
    assert a.requiere_membrete.valor == "si"
    assert llm.n("registrar_atributos") == 2
    assert "no pasó la validación" in llm.calls[1]["messages"][0]["content"]
