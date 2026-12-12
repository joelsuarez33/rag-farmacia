"""Esquema SQLite y helpers.

Todo el acceso a la base pasa por este módulo, para poder cambiar SQLite por
otro motor (p. ej. Postgres al servir en la nube) sin tocar el resto.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# Campos de la tabla comparativa. Fuente única: extract.AtributosOS debe tener
# exactamente estos campos (lo verifica un test).
CAMPOS: list[str] = [
    "codigo_os",
    "fecha_ultima_modificacion",
    "cobertura_por_plan",
    "recetarios_aceptados",
    "requiere_membrete",
    "acepta_receta_electronica",
    "validez_prescripcion_dias",
    "productos_por_receta",
    "unidades_por_renglon",
    "validacion_online_obligatoria",
    "troqueles",
    "firma_sello_farmaceutico",
    "rol",
    "psicofarmacos_duplicados",
    "exclusiones",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS documentos (
    os_id        TEXT PRIMARY KEY,
    archivo      TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    fecha_carga  TEXT NOT NULL,
    version      INTEGER NOT NULL DEFAULT 0,
    activo       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS atributos_os (
    os_id            TEXT NOT NULL,
    version          INTEGER NOT NULL,
    campo            TEXT NOT NULL,
    valor            TEXT,
    detalle          TEXT,
    cita             TEXT,
    pagina           INTEGER,
    cita_verificada  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (os_id, version, campo)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT PRIMARY KEY,
    batch_id            TEXT,
    timestamp           TEXT NOT NULL,
    pregunta            TEXT NOT NULL,
    ruta                TEXT,
    ruta_por_llm        INTEGER NOT NULL DEFAULT 0,
    os_detectadas       TEXT,
    contexto_ids        TEXT,
    hashes_docs         TEXT,
    modelo              TEXT,
    version_prompt      TEXT,
    respuesta           TEXT,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    costo_usd_estimado  REAL,
    latencia_ms         INTEGER,
    error               TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_batch ON runs(batch_id);

CREATE TABLE IF NOT EXISTS eval_resultados (
    batch_id        TEXT NOT NULL,
    id              TEXT NOT NULL,
    run_id          TEXT,
    tipo            TEXT,
    ruta            TEXT,
    ruta_ok         INTEGER,
    os_ok           INTEGER,
    campo_ok        INTEGER,
    cita_ok         INTEGER,
    juez_puntaje    INTEGER,
    juez_justificacion TEXT,
    juez_costo_usd  REAL,
    PRIMARY KEY (batch_id, id)
);

-- Fase 2 (preparado, sin lógica completa)
CREATE TABLE IF NOT EXISTS feedback (
    run_id      TEXT NOT NULL,
    rating      INTEGER,
    correccion  TEXT,
    autor       TEXT,
    timestamp   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS faq_verificadas (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pregunta    TEXT NOT NULL,
    respuesta   TEXT NOT NULL,
    os_id       TEXT NOT NULL,
    sha256_doc  TEXT NOT NULL,
    estado      TEXT NOT NULL DEFAULT 'vigente'
);
"""


def _view_sql() -> str:
    cols = []
    for c in CAMPOS:
        cols.append(f"MAX(CASE WHEN a.campo = '{c}' THEN a.valor END) AS {c}")
        cols.append(f"MAX(CASE WHEN a.campo = '{c}' THEN a.detalle END) AS {c}__detalle")
        cols.append(f"MAX(CASE WHEN a.campo = '{c}' THEN a.pagina END) AS {c}__pag")
    return (
        "CREATE VIEW v_comparativa AS\n"
        "SELECT d.os_id, d.version, d.sha256, d.fecha_carga,\n  "
        + ",\n  ".join(cols)
        + "\nFROM documentos d\n"
        "JOIN atributos_os a ON a.os_id = d.os_id AND a.version = d.version\n"
        "WHERE d.activo = 1\n"
        "GROUP BY d.os_id, d.version, d.sha256, d.fecha_carga\n"
        "ORDER BY d.os_id"
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute("DROP VIEW IF EXISTS v_comparativa")
    conn.execute(_view_sql())
    conn.commit()


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------- documentos
def get_documento(conn: sqlite3.Connection, os_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM documentos WHERE os_id = ?", (os_id,)).fetchone()


def list_documentos(conn: sqlite3.Connection, solo_activos: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM documentos"
    if solo_activos:
        sql += " WHERE activo = 1"
    return conn.execute(sql + " ORDER BY os_id").fetchall()


def upsert_documento(
    conn: sqlite3.Connection, os_id: str, archivo: str, sha256: str, version: int
) -> None:
    conn.execute(
        """
        INSERT INTO documentos (os_id, archivo, sha256, fecha_carga, version, activo)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT(os_id) DO UPDATE SET
            archivo = excluded.archivo, sha256 = excluded.sha256,
            fecha_carga = excluded.fecha_carga, version = excluded.version, activo = 1
        """,
        (os_id, archivo, sha256, now_iso(), version),
    )


def set_activo(conn: sqlite3.Connection, os_id: str, activo: bool) -> None:
    conn.execute("UPDATE documentos SET activo = ? WHERE os_id = ?", (int(activo), os_id))


# -------------------------------------------------------------- atributos_os
def delete_atributos(conn: sqlite3.Connection, os_id: str) -> None:
    conn.execute("DELETE FROM atributos_os WHERE os_id = ?", (os_id,))


def insert_atributos(conn: sqlite3.Connection, filas: list[dict[str, Any]]) -> None:
    conn.executemany(
        """
        INSERT OR REPLACE INTO atributos_os
            (os_id, version, campo, valor, detalle, cita, pagina, cita_verificada)
        VALUES (:os_id, :version, :campo, :valor, :detalle, :cita, :pagina, :cita_verificada)
        """,
        filas,
    )


def comparativa_rows(
    conn: sqlite3.Connection, os_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM v_comparativa"
    params: list[Any] = []
    if os_ids:
        sql += f" WHERE os_id IN ({','.join('?' * len(os_ids))})"
        params = list(os_ids)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def citas_vigentes(
    conn: sqlite3.Connection, os_ids: list[str] | None = None, campos: list[str] | None = None
) -> list[dict[str, Any]]:
    """Atributos en formato largo, solo última versión de obras sociales activas."""
    sql = (
        "SELECT a.* FROM atributos_os a JOIN documentos d "
        "ON a.os_id = d.os_id AND a.version = d.version WHERE d.activo = 1"
    )
    params: list[Any] = []
    if os_ids:
        sql += f" AND a.os_id IN ({','.join('?' * len(os_ids))})"
        params += list(os_ids)
    if campos:
        sql += f" AND a.campo IN ({','.join('?' * len(campos))})"
        params += list(campos)
    sql += " ORDER BY a.os_id, a.campo"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------- runs
RUN_COLUMNS = [
    "run_id", "batch_id", "timestamp", "pregunta", "ruta", "ruta_por_llm",
    "os_detectadas", "contexto_ids", "hashes_docs", "modelo", "version_prompt",
    "respuesta", "input_tokens", "output_tokens", "costo_usd_estimado",
    "latencia_ms", "error",
]


def insert_run(conn: sqlite3.Connection, run: dict[str, Any]) -> str:
    row = {c: run.get(c) for c in RUN_COLUMNS}
    row["run_id"] = row["run_id"] or str(uuid.uuid4())
    row["timestamp"] = row["timestamp"] or now_iso()
    for c in ("os_detectadas", "contexto_ids", "hashes_docs"):
        if row[c] is not None and not isinstance(row[c], str):
            row[c] = json.dumps(row[c], ensure_ascii=False)
    row["ruta_por_llm"] = int(bool(row["ruta_por_llm"]))
    with tx(conn):
        conn.execute(
            f"INSERT INTO runs ({','.join(RUN_COLUMNS)}) "
            f"VALUES ({','.join(':' + c for c in RUN_COLUMNS)})",
            row,
        )
    return row["run_id"]


def list_runs(conn: sqlite3.Connection, limit: int = 200, batch_id: str | None = None) -> list[dict]:
    if batch_id:
        rows = conn.execute(
            "SELECT * FROM runs WHERE batch_id = ? ORDER BY timestamp", (batch_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM runs ORDER BY timestamp DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def count_runs_desde(conn: sqlite3.Connection, desde: str) -> int:
    """Consultas registradas desde una fecha ISO en UTC (para el tope diario de la UI)."""
    return conn.execute("SELECT COUNT(*) FROM runs WHERE timestamp >= ?", (desde,)).fetchone()[0]


# --------------------------------------------------------------------- fase 2
def invalidar_faqs(conn: sqlite3.Connection, os_id: str, sha256_nuevo: str) -> int:
    """Si cambió el documento de una obra social, sus FAQs pasan a 'revisar'."""
    cur = conn.execute(
        "UPDATE faq_verificadas SET estado = 'revisar' "
        "WHERE os_id = ? AND sha256_doc != ? AND estado != 'revisar'",
        (os_id, sha256_nuevo),
    )
    return cur.rowcount
