import pytest
from conftest import FakeLLM

from rag_farmacia.router import (
    cargar_aliases,
    detectar_campos,
    detectar_os,
    normalizar,
    rutear,
    tiene_intencion_comparativa,
)


@pytest.fixture
def aliases(settings):
    return cargar_aliases(settings.aliases_path)


def test_normalizar_quita_tildes_y_mayusculas():
    assert normalizar("¿Qué ÓBRAS sociales?") == "que obras sociales"


def test_detecta_alias_sin_tildes_ni_mayusculas(aliases):
    assert detectar_os("¿El Instituto Obra Médico Asistencial acepta receta?", aliases, 88) == ["IOMA"]
    assert detectar_os("osde pide membrete?", aliases, 88) == ["OSDE"]


def test_fuzzy_tolera_typos(aliases):
    assert detectar_os("¿Que pide el instituto obra medico asistensial?", aliases, 88) == ["IOMA"]


def test_alias_corto_no_matchea_dentro_de_palabras(aliases):
    assert detectar_os("¿hay que pamitar algo?", aliases, 88) == []


def test_intencion_comparativa():
    assert tiene_intencion_comparativa("¿Qué obras sociales piden membrete?")
    assert tiene_intencion_comparativa("¿Qué validez tiene la receta en cada una?")
    assert not tiene_intencion_comparativa("¿IOMA acepta receta electrónica?")


def test_campos_detectados():
    assert detectar_campos("¿Qué obras sociales piden membrete?") == ["requiere_membrete"]
    assert "validez_prescripcion_dias" in detectar_campos("¿Qué validez tiene la receta?")


@pytest.mark.parametrize(
    "pregunta,ruta,os_",
    [
        ("¿IOMA acepta receta electrónica?", "puntual", ["IOMA"]),
        ("¿IOMA y OSDE aceptan receta electrónica?", "puntual", ["IOMA", "OSDE"]),
        ("¿Qué obras sociales piden membrete?", "comparativa", []),
        ("Listar la validez de las recetas", "comparativa", []),
        ("¿Cómo se procede si el troquel está dañado?", "abierta", []),
        ("Validez en IOMA, OSDE y PAMI", "comparativa", ["IOMA", "OSDE", "PAMI"]),
    ],
)
def test_rutas_por_reglas_sin_llm(aliases, pregunta, ruta, os_):
    llm = FakeLLM()
    d = rutear(pregunta, aliases, 88, llm)
    assert d.ruta == ruta
    assert d.os_detectadas == os_
    assert not d.por_llm
    assert llm.calls == []  # las reglas alcanzaron


def test_ambiguedad_desempata_llm(aliases):
    llm = FakeLLM(router_label="comparativa")
    d = rutear("¿Cuál es la diferencia entre IOMA y OSDE en validez?", aliases, 88, llm)
    assert d.por_llm and d.ruta == "comparativa"
    assert len(llm.calls) == 1


def test_llm_con_etiqueta_invalida_usa_regla(aliases):
    d = rutear("¿Cuáles recetarios acepta IOMA?", aliases, 88, FakeLLM(router_label="no sé"))
    assert d.ruta == "puntual" and d.por_llm
