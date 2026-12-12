"""CLI: python -m rag_farmacia.cli <comando> (o `rag-farmacia <comando>`)."""
from __future__ import annotations

import logging
import sys

import typer
from rich.console import Console
from rich.table import Table

from . import db
from .config import ConfigError, load_settings

app = typer.Typer(add_completion=False, help="RAG de normas de dispensa por obra social.")
console = Console()


def _setup(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # Silenciar logs de HTTP de terceros (nunca exponen la key, pero hacen ruido)
    for n in ("httpx", "httpx2", "httpcore", "anthropic", "docling", "sentence_transformers", "huggingface_hub"):
        logging.getLogger(n).setLevel(logging.WARNING)
    # Aviso de "unauthenticated requests to the HF Hub": irrelevante con el modelo ya descargado
    logging.getLogger("huggingface_hub.utils._http").setLevel(logging.ERROR)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


def _fail(e: Exception) -> None:
    console.print(f"[red]Error:[/red] {e}")
    raise typer.Exit(1)


@app.command()
def ingest(
    force: bool = typer.Option(False, "--force", help="Reprocesa todo aunque el hash no cambie."),
    verbose: bool = typer.Option(True, "--verbose/--quiet"),
):
    """Ingesta incremental de data/pdfs/*.pdf."""
    _setup(verbose)
    from .ingest import ingest as run_ingest
    from .llm import estimate_cost

    try:
        s = load_settings()
        r = run_ingest(s, force=force)
    except ConfigError as e:
        _fail(e)
    console.print(f"Procesadas: {r.procesados or '-'}")
    console.print(f"Sin cambios: {r.sin_cambios or '-'}")
    console.print(f"Inactivadas: {r.inactivados or '-'}")
    if r.errores:
        for k, v in r.errores.items():
            console.print(f"[red]Error en {k}:[/red] {v}")
    if r.usage.calls:
        console.print(f"Extracción: {r.usage.input_tokens} in / {r.usage.output_tokens} out tokens, "
                      f"costo estimado USD {estimate_cost(s, r.usage)}")
    if r.errores:
        raise typer.Exit(1)


@app.command()
def ask(pregunta: str, verbose: bool = typer.Option(False, "--verbose/--quiet")):
    """Responde una pregunta e imprime respuesta, ruta y costo."""
    _setup(verbose)
    from .answer import ask as run_ask

    try:
        s = load_settings()
        r = run_ask(pregunta, s)
    except ConfigError as e:
        _fail(e)
    console.print(r.respuesta, markup=False, highlight=False)
    console.print(
        f"\n[dim]ruta={r.ruta}{' (desempate LLM)' if r.ruta_por_llm else ''} · OS={r.os_detectadas or '-'} · "
        f"tokens={r.input_tokens}/{r.output_tokens} · costo≈USD {r.costo_usd} · {r.latencia_ms} ms"
        f"{' · RECORTE de contexto' if r.recortado else ''} · run_id={r.run_id}[/dim]"
    )
    if r.error:
        raise typer.Exit(1)


@app.command()
def table(completa: bool = typer.Option(False, "--completa", help="Incluye detalle y página.")):
    """Imprime v_comparativa."""
    _setup(False)
    s = load_settings()
    conn = db.connect(s.db_path)
    rows = db.comparativa_rows(conn)
    if not rows:
        console.print("No hay obras sociales cargadas.")
        return
    cols = [c for c in rows[0] if completa or not ("__" in c or c in ("sha256", "fecha_carga"))]
    t = Table(show_lines=True)
    for c in cols:
        t.add_column(c, overflow="fold")
    for r in rows:
        t.add_row(*[str(r[c]) if r[c] is not None else "" for c in cols])
    console.print(t)


@app.command()
def chunks(os_id: str):
    """Cantidad de chunks en Chroma por versión de una obra social (verifica reemplazos)."""
    _setup(False)
    from .index import VectorStore

    s = load_settings()
    store = VectorStore(s.chroma_dir, embedder=None, embedding_model=s.embedding_model)
    doc = db.get_documento(db.connect(s.db_path), os_id)
    console.print(f"Versión vigente en SQLite: {doc['version'] if doc else '-'}")
    console.print(f"Chunks por versión en Chroma: {store.versiones(os_id) or '{}'}")


@app.command("eval")
def eval_cmd(verbose: bool = typer.Option(False, "--verbose/--quiet")):
    """Corre eval/golden_set.csv y genera el reporte en eval/reports/."""
    _setup(verbose)
    from .evaluate import evaluar, resumen

    try:
        s = load_settings()
        batch = evaluar(s)
    except ConfigError as e:
        _fail(e)
    for k, v in resumen(db.connect(s.db_path), batch).items():
        console.print(f"{k}: {v}")
    console.print(f"Reporte: eval/reports/{batch}.md y .csv")


@app.command("eval-compare")
def eval_compare(batch_a: str, batch_b: str):
    """Compara métricas de dos batch_id."""
    _setup(False)
    from .evaluate import comparar

    s = load_settings()
    console.print(comparar(db.connect(s.db_path), batch_a, batch_b), markup=False)


if __name__ == "__main__":
    app()
