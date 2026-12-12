"""Genera 3 normas FICTICIAS de ejemplo (OS_ALFA, OS_BETA, OS_GAMMA) en data/pdfs/.

Sirven para probar la demo de punta a punta sin datos reales. El contenido
está pensado para que el golden set de ejemplo tenga respuestas conocidas.

Uso:  python scripts/generar_pdfs_ejemplo.py [--variante-alfa]
  --variante-alfa  genera una versión modificada de OS_ALFA (para probar el reemplazo).
"""
from __future__ import annotations

import sys
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

DEST = Path(__file__).resolve().parents[1] / "data" / "pdfs"
ST = getSampleStyleSheet()


def tabla(filas):
    t = Table(filas, hAlign="LEFT")
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
    ]))
    return t


def pagina(titulo, parrafos, filas=None):
    out = [Paragraph(titulo, ST["Heading2"])]
    for p in parrafos:
        out += [Paragraph(p, ST["BodyText"]), Spacer(1, 6)]
    if filas:
        out += [Spacer(1, 6), tabla(filas)]
    return out


def construir(nombre: str, paginas: list[list]) -> None:
    DEST.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(DEST / f"{nombre}.pdf"), pagesize=A4)
    story = []
    for i, p in enumerate(paginas):
        story += p
        if i < len(paginas) - 1:
            story.append(PageBreak())
    doc.build(story)
    print("generado", DEST / f"{nombre}.pdf")


AVISO = "DOCUMENTO FICTICIO DE EJEMPLO - no corresponde a ninguna obra social real."


def alfa(variante: bool = False) -> None:
    validez = "45 días corridos" if variante else "30 días corridos"
    construir("OS_ALFA", [
        pagina("Obra Social Alfa - Normas de dispensa", [
            AVISO,
            "Código de obra social: 101. Última modificación: 01/03/2026.",
            "Las recetas deben estar confeccionadas en recetario con membrete del prestador.",
            "Se acepta receta electrónica emitida por plataformas habilitadas.",
            f"La prescripción tiene una validez de {validez} desde su fecha de emisión.",
        ], [["Plan", "Cobertura"], ["Plan A", "40%"], ["Plan B", "60%"]]),
        pagina("Requisitos de dispensa", [
            "Se admiten hasta 2 productos por receta y 1 unidad por renglón.",
            "La validación online es obligatoria antes de la dispensa.",
            "Se deben adherir los troqueles de todos los productos dispensados.",
            "Si el troquel está dañado, se debe adjuntar el código de barras del envase y una nota firmada por el farmacéutico.",
            "La receta debe llevar firma y sello del farmacéutico.",
        ]),
        pagina("Otras disposiciones", [
            "La Obra Social Alfa actúa como cobertura primaria.",
            "Los psicofármacos requieren receta por duplicado.",
            "Quedan excluidos los productos de venta libre y los cosméticos.",
        ]),
    ])


def beta() -> None:
    construir("OS_BETA", [
        pagina("Obra Social Beta - Normativa para farmacias", [
            AVISO,
            "Código: 202. Fecha de actualización: 15/05/2026.",
            "No se requiere membrete en las recetas.",
            "Se acepta receta electrónica.",
            "Validez de la receta: 60 días.",
        ], [["Plan", "Porcentaje"], ["Beta Joven", "50%"], ["Beta Familia", "70%"]]),
        pagina("Condiciones", [
            "Máximo 3 productos por receta y hasta 2 unidades por renglón.",
            "La validación online no es obligatoria.",
            "Firma y sello del farmacéutico: obligatorios.",
        ]),
        pagina("Coberturas especiales", [
            "Beta actúa exclusivamente como coseguro de otra obra social.",
            "Insulinas: cobertura del 100% con validación online previa.",
            "Recetarios aceptados: recetario oficial Beta y receta electrónica.",
        ]),
    ])


def gamma() -> None:
    construir("OS_GAMMA", [
        pagina("Obra Social Gamma - Instructivo de dispensa", [
            AVISO,
            "Código de entidad: 303.",
            "El membrete es obligatorio solo para recetas de psicofármacos.",
            "No se acepta receta electrónica.",
            "Las recetas vencen a los 30 días de emitidas.",
        ], [["Plan", "Cobertura"], ["Gamma Plata", "40%"], ["Gamma Oro", "80%"]]),
        pagina("Procedimiento", [
            "Hasta 2 productos por receta.",
            "Validación online obligatoria en todos los casos.",
            "Gamma puede actuar como cobertura primaria o como coseguro.",
        ]),
    ])


if __name__ == "__main__":
    if "--variante-alfa" in sys.argv:
        alfa(variante=True)
    else:
        alfa()
        beta()
        gamma()
