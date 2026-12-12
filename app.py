"""UI mínima para la demo: streamlit run app.py

Pide login (APP_USER / APP_PASSWORD). Sin esas variables la app no abre.

Capa fina sobre `rag_farmacia.answer.ask`: no tiene lógica propia.
"""
from __future__ import annotations

import hmac
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

from rag_farmacia import db  # noqa: E402
from rag_farmacia.answer import ask  # noqa: E402
from rag_farmacia.config import ConfigError, load_settings  # noqa: E402
from rag_farmacia.llm import get_llm  # noqa: E402

st.set_page_config(page_title="Normas de dispensa", page_icon="💊", layout="wide")


def secretos_a_entorno() -> None:
    """En Streamlit Cloud la configuración llega por st.secrets; en local, por .env."""
    try:
        for k, v in st.secrets.items():
            if isinstance(v, (str, int, float)):
                os.environ.setdefault(k, str(v))
    except StreamlitSecretNotFoundError:
        pass


def login(s) -> None:
    """Corta la ejecución hasta que el usuario ingrese. Sin credenciales configuradas no deja pasar."""
    if not s.app_user or not s.app_password:
        st.error("Falta configurar APP_USER y APP_PASSWORD (.env en local, Secrets en Streamlit Cloud).")
        st.stop()
    if st.session_state.get("autenticado"):
        return
    _, centro, _ = st.columns([1, 1, 1])
    with centro:
        st.title("💊 Normas de dispensa")
        with st.form("login"):
            usuario = st.text_input("Usuario")
            clave = st.text_input("Contraseña", type="password")
            entrar = st.form_submit_button("Ingresar", type="primary")
        if entrar:
            ok_usuario = hmac.compare_digest(usuario.strip().encode(), s.app_user.encode())
            ok_clave = hmac.compare_digest(clave.encode(), s.app_password.encode())
            if ok_usuario and ok_clave:
                st.session_state["autenticado"] = True
                st.rerun()
            time.sleep(1)  # frena la prueba automática de claves
            st.error("Usuario o contraseña incorrectos.")
    st.stop()


@st.cache_resource(show_spinner="Cargando (solo la primera vez)…")
def recursos(_s):
    if not _s.db_path.exists() and (ROOT / "demo_data").exists():
        # Deploy: data/ no está en git, así que arranca desde la copia de demo_data/.
        shutil.copytree(ROOT / "demo_data", _s.data_dir, dirs_exist_ok=True)
    if _s.retrieval_mode == "full":
        return get_llm(_s), None
    from rag_farmacia.index import VectorStore

    store = VectorStore(_s.chroma_dir, None, _s.embedding_model)
    store.embedder  # precarga bge-m3: la primera consulta abierta no espera ~20 s
    return get_llm(_s), store


try:
    secretos_a_entorno()
    settings = load_settings()
    login(settings)
    llm, store = recursos(settings)
except ConfigError as e:
    st.error(str(e))
    st.stop()

conn = db.connect(settings.db_path)
activos = [d["os_id"] for d in db.list_documentos(conn, solo_activos=True)]

with st.sidebar:
    if st.button("Salir"):
        st.session_state.clear()
        st.rerun()

st.title("Normas de dispensa por obra social")
st.caption(f"Obras sociales cargadas: {', '.join(activos) if activos else 'ninguna (corré la ingesta)'}")

st.caption("Demo: verificá siempre la norma vigente. No ingreses datos de pacientes.")

tab_preg, tab_tabla, tab_hist = st.tabs(["Consulta", "Tabla comparativa", "Historial"])

with tab_preg:
    with st.form("consulta"):
        pregunta = st.text_input(
            "Pregunta", placeholder="¿IOMA acepta receta electrónica? · ¿Qué obras sociales piden membrete?",
            max_chars=500,
        )
        enviar = st.form_submit_button("Consultar", type="primary")
    hoy = datetime.now(timezone.utc).date().isoformat()
    if enviar and pregunta.strip() and db.count_runs_desde(conn, hoy) >= settings.max_consultas_dia:
        st.warning("Se alcanzó el máximo de consultas de hoy para la demo. Probá mañana.")
    elif enviar and pregunta.strip():
        with st.spinner("Buscando en las normas…"):
            r = ask(pregunta.strip(), settings, conn=conn, store=store, llm=llm)
        st.session_state.setdefault("run_ids", []).append(r.run_id)
        if r.error:
            st.error(r.respuesta)
        else:
            st.markdown(r.respuesta)
        detalle = st.expander("Detalle técnico")
        cols = detalle.columns(4)
        cols[0].metric("Ruta", r.ruta + (" (LLM)" if r.ruta_por_llm else ""))
        cols[1].metric("Tokens", f"{r.input_tokens:,} / {r.output_tokens:,}")
        cols[2].metric("Costo estimado", f"USD {r.costo_usd:.5f}" if r.costo_usd is not None else "-")
        cols[3].metric("Latencia", f"{r.latencia_ms:,} ms")
        if r.recortado:
            st.warning("El contexto superó el máximo de tokens y se recortó a los fragmentos más relevantes.")
        with detalle:
            st.write({"OS detectadas": r.os_detectadas, "OS en contexto": r.os_cubiertas, "ids": r.contexto_ids})

with tab_tabla:
    filas = db.comparativa_rows(conn)
    if not filas:
        st.info("Todavía no hay atributos extraídos.")
    else:
        df = pd.DataFrame(filas)
        completa = st.toggle("Mostrar detalle y página", value=False)
        if not completa:
            df = df[[c for c in df.columns if "__" not in c and c not in ("sha256", "fecha_carga")]]
        st.dataframe(df, hide_index=True)
        with st.expander("Citas (formato largo)"):
            st.dataframe(pd.DataFrame(db.citas_vigentes(conn)), hide_index=True)

with tab_hist:
    # Solo las consultas de esta sesión: la base es compartida entre todos los visitantes.
    propios = set(st.session_state.get("run_ids", []))
    runs = [r for r in db.list_runs(conn, limit=200) if r["run_id"] in propios]
    if not runs:
        st.info("Sin consultas en esta sesión.")
    else:
        df = pd.DataFrame(runs)
        for c in ("os_detectadas", "contexto_ids"):
            df[c] = df[c].map(lambda v: ", ".join(json.loads(v)) if v else "")
        st.dataframe(
            df[["timestamp", "pregunta", "ruta", "ruta_por_llm", "os_detectadas", "respuesta",
                "input_tokens", "output_tokens", "costo_usd_estimado", "latencia_ms", "batch_id", "error"]],
            hide_index=True,
        )
