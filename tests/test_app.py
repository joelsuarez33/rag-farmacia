"""UI: login y arranque del deploy liviano. Sin LLM real."""
from __future__ import annotations

from pathlib import Path

import pytest
import streamlit as st
from conftest import FakeLLM
from streamlit.testing.v1 import AppTest

from rag_farmacia import config, llm

APP = str(Path(__file__).parents[1] / "app.py")


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(llm, "get_llm", lambda s: FakeLLM())
    for k, v in {"APP_USER": "usuario-test", "APP_PASSWORD": "clave-test", "RETRIEVAL_MODE": "full",
                 "DATA_DIR": str(tmp_path / "data"), "MAX_CONSULTAS_DIA": "1"}.items():
        monkeypatch.setenv(k, v)
    st.cache_resource.clear()


def _ingresar(usuario, clave):
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.text_input[0].input(usuario)
    at.text_input[1].input(clave)
    return at.button[0].click().run()


def test_sin_credenciales_configuradas_no_abre(entorno, monkeypatch):
    monkeypatch.delenv("APP_PASSWORD")
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert "APP_PASSWORD" in at.error[0].value and not at.tabs


def test_clave_incorrecta_no_entra(entorno):
    at = _ingresar("usuario-test", "otra")
    assert at.error and not at.tabs


def test_login_ok_consulta_y_tope_diario(entorno):
    at = _ingresar("usuario-test", "clave-test")
    assert not at.exception and len(at.tabs) == 3
    for _ in range(2):
        at.text_input[0].input("¿IOMA acepta receta electrónica?")
        next(b for b in at.button if b.label == "Consultar").click().run()
        assert not at.exception
    assert any("máximo de consultas" in w.value for w in at.warning)
