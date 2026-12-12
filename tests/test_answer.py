from dataclasses import replace

from conftest import FakeLLM, attrs_dict, fake_pdf_to_markdown, with_max_tokens, write_pdf

from rag_farmacia import db
from rag_farmacia.answer import Bloque, aplicar_guarda_tokens, ask, estimar_tokens
from rag_farmacia.ingest import ingest


def _membrete(md: str) -> dict:
    if "OSDE" in md:
        return attrs_dict(requiere_membrete={"valor": "no", "cita_textual": "No se requiere membrete.", "pagina": 1})
    return attrs_dict(requiere_membrete={"valor": "si", "cita_textual": "Requiere membrete.", "pagina": 1})


def _cargar(settings, conn, store, md_ioma="<!-- page 1 -->\n# IOMA\nRequiere membrete."):
    write_pdf(settings, "IOMA", md_ioma)
    write_pdf(settings, "OSDE", "<!-- page 1 -->\n# OSDE\nNo se requiere membrete.")
    write_pdf(settings, "PAMI", "<!-- page 1 -->\n# PAMI\nRequiere membrete.")
    ingest(settings, conn=conn, store=store, llm=FakeLLM(extraccion=_membrete), pdf_to_markdown=fake_pdf_to_markdown)


# ----------------------------------------------------------- guarda de tokens
def test_guarda_no_recorta_si_entra():
    bloques = [Bloque("IOMA", 1, "x" * 300, ["doc:IOMA:v1"])]
    out, recorto = aplicar_guarda_tokens(bloques, "sys", 1000, lambda o, k: [], 8)
    assert out == bloques and not recorto


def test_guarda_recorta_a_top_k_por_os_y_baja_k():
    grandes = [Bloque(o, 1, "x" * 30_000, [f"doc:{o}:v1"]) for o in ("IOMA", "OSDE")]
    pedidos = []

    def recuperar(os_id, k):
        pedidos.append((os_id, k))
        return [Bloque(os_id, 1, "y" * 600, [f"{os_id}:v1:{i}"]) for i in range(k)]

    out, recorto = aplicar_guarda_tokens(grandes, "sys", 1000, recuperar, 8)
    assert recorto
    assert {b.os_id for b in out} == {"IOMA", "OSDE"}
    assert sum(estimar_tokens(b.texto) for b in out) + estimar_tokens("sys") <= 1000
    assert pedidos[0] == ("IOMA", 8) and pedidos[-1][1] < 8


def test_ask_puntual_con_documento_enorme_recorta(settings, conn, store):
    _cargar(settings, conn, store, md_ioma="<!-- page 1 -->\n# IOMA\n" + "\n".join(f"## S{i}\n" + "texto " * 200 for i in range(60)))
    s = with_max_tokens(settings, 5000)
    r = ask("¿IOMA acepta receta electrónica?", s, conn=conn, store=store, llm=FakeLLM())
    assert r.ruta == "puntual" and r.recortado
    assert all(not i.startswith("doc:") for i in r.contexto_ids)


# --------------------------------------------------------------- rutas y runs
def test_comparativa_cubre_todas_las_os_y_registra_run(settings, conn, store):
    _cargar(settings, conn, store)
    llm = FakeLLM(respuesta="- IOMA: sí [IOMA, pág. 1, versión 1]")
    r = ask("¿Qué obras sociales piden membrete?", settings, conn=conn, store=store, llm=llm)
    assert r.ruta == "comparativa"
    assert set(r.os_cubiertas) == {"IOMA", "OSDE", "PAMI"}
    prompt = llm.calls[-1]["messages"][0]["content"]
    assert "respondé para TODAS" in prompt and "requiere_membrete" in prompt
    assert "validez_prescripcion_dias" not in prompt  # contexto acotado al campo pedido

    run = db.list_runs(conn)[0]
    assert run["ruta"] == "comparativa"
    assert run["input_tokens"] == 2000 and run["output_tokens"] == 100
    assert run["costo_usd_estimado"] > 0
    assert run["version_prompt"] and run["modelo"] == "fake-model"
    assert "IOMA" in run["hashes_docs"]


def test_puntual_os_no_cargada_responde_sin_llm(settings, conn, store):
    _cargar(settings, conn, store)
    (settings.pdfs_dir / "PAMI.pdf").unlink()
    ingest(settings, conn=conn, store=store, llm=FakeLLM(), pdf_to_markdown=fake_pdf_to_markdown)
    llm = FakeLLM()
    r = ask("¿PAMI acepta receta electrónica?", settings, conn=conn, store=store, llm=llm)
    assert "No hay una norma cargada de PAMI" in r.respuesta
    assert llm.calls == []


def test_error_del_llm_queda_registrado(settings, conn, store):
    _cargar(settings, conn, store)

    class Rompe(FakeLLM):
        def complete(self, *a, **k):
            raise RuntimeError("caída")

    r = ask("¿IOMA acepta receta electrónica?", settings, conn=conn, store=store, llm=Rompe())
    assert r.error and db.list_runs(conn)[0]["error"] == "caída"


def test_abierta_en_modo_full_usa_normas_completas_sin_store(settings, conn, store):
    _cargar(settings, conn, store)
    s = replace(settings, retrieval_mode="full")
    r = ask("¿Qué pasa si falta la firma?", s, conn=conn, llm=FakeLLM())
    assert r.ruta == "abierta" and not r.error
    assert set(r.contexto_ids) == {"doc:IOMA:v1", "doc:OSDE:v1", "doc:PAMI:v1"}
