# -*- coding: utf-8 -*-
"""Lo que comparten los Excel de Reportes: colores, celdas, título e impresión.

Se importa dentro de cada función `excel()`, para que openpyxl no se cargue
hasta que alguien descarga un reporte.
"""
import datetime as dt

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

GUINDA, AZUL, CREMA, GRIS = "701C32", "093E7A", "FFF1E3", "D9D9D9"

_lado = Side(style="thin", color=GRIS)
_borde = Border(top=_lado, bottom=_lado, left=_lado, right=_lado)
centro = Alignment(horizontal="center", vertical="center", wrap_text=True)
izquierda = Alignment(horizontal="left", vertical="center", wrap_text=True)
blanca = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
negrita = Font(name="Calibri", size=10, bold=True, color=GUINDA)
_normal = Font(name="Calibri", size=10)
_nota = Font(name="Calibri", size=9, italic=True, color="595959")


def relleno(color):
    return PatternFill("solid", start_color=color, end_color=color)


def poner(ws, fila, col, valor, fuente=None, fondo=None, alinear=izquierda):
    c = ws.cell(fila, col)
    if isinstance(valor, str):
        c.value = ILLEGAL_CHARACTERS_RE.sub("", valor)
        # Los nombres los escribe la gente en formularios públicos: uno que
        # empiece por «=» no puede convertirse en una fórmula.
        c.data_type = "s"
    else:
        c.value = valor
        if isinstance(valor, dt.date):
            c.number_format = "dd/mm/yyyy"
    c.font = fuente or _normal
    if fondo:
        c.fill = relleno(fondo)
    c.alignment, c.border = alinear, _borde
    return c


def cabecera(ws, titulo, subtitulo, columnas):
    fin = get_column_letter(columnas)
    ws.merge_cells(f"A1:{fin}1")
    ws.merge_cells(f"A2:{fin}2")
    ws["A1"], ws["A2"] = titulo, subtitulo
    ws["A1"].font = Font(name="Calibri", size=15, bold=True, color=GUINDA)
    ws["A1"].fill = relleno(CREMA)
    ws["A1"].alignment = centro
    ws["A2"].font = Font(name="Calibri", size=10, color="595959")
    ws.row_dimensions[1].height = 28


def notas_al_pie(ws, fila, notas, columnas):
    for i, n in enumerate(notas, fila):
        ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=columnas)
        ws.cell(i, 1, n).font = _nota
        ws.cell(i, 1).alignment = izquierda
        ws.row_dimensions[i].height = 26


def imprimir(ws, filas_titulo, horizontal=True):
    ws.page_setup.orientation = "landscape" if horizontal else "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.print_title_rows = filas_titulo
    ws.page_margins.left = ws.page_margins.right = 0.4
