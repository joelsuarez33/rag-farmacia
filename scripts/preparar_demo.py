"""Genera demo_data/ (lo único de data/ que se commitea, para el deploy).

Copia solo las obras sociales activas: markdown, documentos y atributos.
No incluye PDFs, historial de consultas ni resultados de evaluación.
Las normas tienen que ser públicas. Uso: python scripts/preparar_demo.py
"""
from __future__ import annotations

import shutil
from pathlib import Path

from rag_farmacia import db
from rag_farmacia.config import PROJECT_ROOT, load_settings


def preparar(origen: Path, destino: Path) -> list[str]:
    if destino.exists():
        shutil.rmtree(destino)
    (destino / "processed").mkdir(parents=True)
    src, dst = db.connect(origen / "app.db"), db.connect(destino / "app.db")
    docs = db.list_documentos(src, solo_activos=True)
    for d in docs:
        os_id = d["os_id"]
        shutil.copy2(origen / "processed" / f"{os_id}.md", destino / "processed")
        for tabla, sql in (
            ("documentos", "SELECT * FROM documentos WHERE os_id = ?"),
            ("atributos_os", "SELECT a.* FROM atributos_os a JOIN documentos d USING (os_id, version) WHERE os_id = ?"),
        ):
            for fila in src.execute(sql, (os_id,)).fetchall():
                cols = fila.keys()
                dst.execute(
                    f"INSERT INTO {tabla} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(fila)
                )
    dst.commit()
    src.close()
    dst.close()
    return [d["os_id"] for d in docs]


if __name__ == "__main__":
    print("demo_data:", ", ".join(preparar(load_settings().data_dir, PROJECT_ROOT / "demo_data")))
