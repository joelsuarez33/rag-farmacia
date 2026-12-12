from conftest import FakeLLM, attrs_dict, fake_pdf_to_markdown, write_pdf

from rag_farmacia import db
from rag_farmacia.evaluate import citas_en, comparar, evaluar
from rag_farmacia.ingest import ingest

GOLDEN = """id,pregunta,tipo,os_esperadas,respuesta_esperada,campo_esperado,cita_esperada
E1,¿Qué obras sociales piden membrete?,comparativa,*,IOMA=si;OSDE=no,requiere_membrete,IOMA:1
E2,¿IOMA acepta receta electrónica?,puntual,IOMA,si,acepta_receta_electronica,IOMA:1
E3,¿Cómo se procede con troqueles dañados?,abierta,,Se adjunta el código de barras.,,
"""


def _ext(md):
    if "OSDE" in md:
        return attrs_dict(requiere_membrete={"valor": "no", "cita_textual": "No requiere membrete.", "pagina": 1})
    return attrs_dict(
        requiere_membrete={"valor": "si", "cita_textual": "Requiere membrete.", "pagina": 1},
        acepta_receta_electronica={"valor": "si", "cita_textual": "Acepta receta electrónica.", "pagina": 1},
    )


def test_citas_en_texto():
    assert citas_en("Sí [IOMA, pág. 3, versión 1] y [OSDE, pag 2]") == {("IOMA", 3), ("OSDE", 2)}


def test_eval_genera_reporte_y_compara(settings, conn, store):
    write_pdf(settings, "IOMA", "<!-- page 1 -->\n# IOMA\nRequiere membrete. Acepta receta electrónica.")
    write_pdf(settings, "OSDE", "<!-- page 1 -->\n# OSDE\nNo requiere membrete.")
    ingest(settings, conn=conn, store=store, llm=FakeLLM(extraccion=_ext), pdf_to_markdown=fake_pdf_to_markdown)
    golden = settings.eval_dir / "golden_set.csv"
    golden.parent.mkdir(parents=True)
    golden.write_text(GOLDEN, encoding="utf-8")

    llm = FakeLLM(respuesta="Sí [IOMA, pág. 1, versión 1]")
    b1 = evaluar(settings, golden, conn=conn, store=store, llm=llm)
    assert (settings.eval_dir / "reports" / f"{b1}.md").exists()
    assert (settings.eval_dir / "reports" / f"{b1}.csv").exists()
    ev = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM eval_resultados WHERE batch_id=?", (b1,))}
    assert ev["E1"]["ruta_ok"] == 1 and ev["E1"]["os_ok"] == 1 and ev["E1"]["campo_ok"] == 1
    assert ev["E1"]["cita_ok"] == 1
    assert ev["E2"]["campo_ok"] == 1 and ev["E2"]["os_ok"] == 1
    assert ev["E3"]["juez_puntaje"] == 2
    assert len(db.list_runs(conn, batch_id=b1)) == 3

    b2 = evaluar(settings, golden, conn=conn, store=store, llm=llm)
    assert "acierto_ruta" in comparar(conn, b1, b2)
