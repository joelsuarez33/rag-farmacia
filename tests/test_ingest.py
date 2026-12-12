from conftest import FakeLLM, attrs_dict, fake_pdf_to_markdown, write_pdf

from rag_farmacia import db
from rag_farmacia.ingest import ingest, sha256_file

MD_IOMA = "<!-- page 1 -->\n# IOMA\nSe acepta receta electrónica.\n<!-- page 2 -->\n## Validez\nLa receta vence a los 30 días."
MD_OSDE = "<!-- page 1 -->\n# OSDE\nNo se requiere membrete."
MD_PAMI = "<!-- page 1 -->\n# PAMI\nValidación online obligatoria."


def _run(settings, conn, store, llm, force=False):
    return ingest(settings, force, conn=conn, store=store, llm=llm, pdf_to_markdown=fake_pdf_to_markdown)


def _tres(settings):
    write_pdf(settings, "IOMA", MD_IOMA)
    write_pdf(settings, "OSDE", MD_OSDE)
    write_pdf(settings, "PAMI", MD_PAMI)


def test_sha256_cambia_con_el_contenido(settings):
    p = write_pdf(settings, "IOMA", "a")
    h1 = sha256_file(p)
    assert h1 == sha256_file(p)
    p.write_text("b", encoding="utf-8")
    assert sha256_file(p) != h1


def test_ingesta_completa_e_idempotente(settings, conn, store):
    _tres(settings)
    llm = FakeLLM()
    r1 = _run(settings, conn, store, llm)
    assert sorted(r1.procesados) == ["IOMA", "OSDE", "PAMI"]
    assert (settings.processed_dir / "IOMA.md").exists()
    assert settings.xlsx_path.exists()
    assert len(db.comparativa_rows(conn)) == 3
    assert conn.execute("SELECT COUNT(*) FROM atributos_os").fetchone()[0] == 3 * len(db.CAMPOS)
    assert all(store.versiones(o) == {1: store.versiones(o)[1]} for o in ("IOMA", "OSDE", "PAMI"))
    llamadas = len(llm.calls)

    r2 = _run(settings, conn, store, llm)
    assert r2.procesados == []
    assert sorted(r2.sin_cambios) == ["IOMA", "OSDE", "PAMI"]
    assert len(llm.calls) == llamadas  # no reprocesó nada
    assert all(d["version"] == 1 for d in db.list_documentos(conn))


def test_reemplazo_reprocesa_solo_esa_os(settings, conn, store):
    _tres(settings)
    llm = FakeLLM()
    _run(settings, conn, store, llm)
    sha_osde = db.get_documento(conn, "OSDE")["sha256"]

    write_pdf(settings, "IOMA", MD_IOMA + "\n<!-- page 3 -->\n## Nuevo\nSe agregan troqueles.")
    r = _run(settings, conn, store, llm)
    assert r.procesados == ["IOMA"]
    assert db.get_documento(conn, "IOMA")["version"] == 2
    assert db.get_documento(conn, "OSDE")["version"] == 1
    assert db.get_documento(conn, "OSDE")["sha256"] == sha_osde
    # No quedan chunks de la versión anterior en Chroma
    versiones = store.versiones("IOMA")
    assert set(versiones) == {2}
    # Atributos solo de la versión nueva
    vers = {r[0] for r in conn.execute("SELECT DISTINCT version FROM atributos_os WHERE os_id='IOMA'")}
    assert vers == {2}


def test_force_reprocesa_todo(settings, conn, store):
    _tres(settings)
    llm = FakeLLM()
    _run(settings, conn, store, llm)
    r = _run(settings, conn, store, llm, force=True)
    assert sorted(r.procesados) == ["IOMA", "OSDE", "PAMI"]
    assert all(d["version"] == 2 for d in db.list_documentos(conn))


def test_pdf_eliminado_queda_inactivo_sin_borrar_historial(settings, conn, store):
    _tres(settings)
    _run(settings, conn, store, FakeLLM())
    (settings.pdfs_dir / "PAMI.pdf").unlink()
    r = _run(settings, conn, store, FakeLLM())
    assert r.inactivados == ["PAMI"]
    assert db.get_documento(conn, "PAMI")["activo"] == 0
    assert {row["os_id"] for row in db.comparativa_rows(conn)} == {"IOMA", "OSDE"}
    assert conn.execute("SELECT COUNT(*) FROM atributos_os WHERE os_id='PAMI'").fetchone()[0] > 0


def test_cambio_de_hash_invalida_faqs(settings, conn, store):
    write_pdf(settings, "IOMA", MD_IOMA)
    _run(settings, conn, store, FakeLLM())
    sha = db.get_documento(conn, "IOMA")["sha256"]
    with db.tx(conn):
        conn.execute(
            "INSERT INTO faq_verificadas (pregunta, respuesta, os_id, sha256_doc) VALUES ('p','r','IOMA',?)", (sha,)
        )
    write_pdf(settings, "IOMA", MD_IOMA + "\nCambio.")
    _run(settings, conn, store, FakeLLM())
    assert conn.execute("SELECT estado FROM faq_verificadas").fetchone()[0] == "revisar"


def test_error_de_extraccion_no_registra_version(settings, conn, store):
    write_pdf(settings, "IOMA", MD_IOMA)
    malo = attrs_dict(requiere_membrete={"valor": "quizas", "cita_textual": "", "pagina": None})
    r = _run(settings, conn, store, FakeLLM(extraccion=[malo, malo]))
    assert "IOMA" in r.errores
    assert db.get_documento(conn, "IOMA") is None  # se reintenta en la próxima ingesta
