# -*- coding: utf-8 -*-
"""
Reporte «Estudiantes matriculados»: los alumnos de un año académico, separados
por sección, con sus datos y los de su apoderado principal.

QUIÉN SALE
    Todo el que tiene matrícula en ese año. Quien aún debe la vacante o la
    matrícula también sale, marcado «Pendiente de pago»: ya ocupa su sitio en
    el aula, y quitarlo en silencio haría que la lista no cuadre con ella.
    Los retirados no salen salvo que se pidan. Retirar a un alumno no toca su
    matrícula (users/alumno/router.py), por eso se mira también su estado.

APODERADO PRINCIPAL
    No hay una marca en la base. Manda `PRIORIDAD_PARENTESCO`, la misma regla
    con la que el sistema elige a quién escribirle: apoderado, madre, padre. A
    igual parentesco, el que tenga teléfono.
"""
from __future__ import annotations

import datetime as dt
import io
import re
from typing import Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.util.correo_usuario import PRIORIDAD_PARENTESCO
from app.modules.academic.models import AnioEscolar, Grado, Nivel, Seccion
from app.modules.enrollment.models import Matricula
from app.modules.finance.models import Pago, TipoPago
from app.modules.users.alumno import estados
from app.modules.users.alumno.models import Alumno
from app.modules.users.relacion_familiar.models import RelacionFamiliar

MATRICULADO = "Matriculado"
PENDIENTE = "Pendiente de pago"
RETIRADO = "Retirado"


def _texto(valor) -> Optional[str]:
    return " ".join(str(valor or "").split()) or None


def _nombre(persona) -> Optional[str]:
    return _texto(f"{persona.apellidos or ''}, {persona.nombres or ''}".strip(" ,"))


def _grado_corto(grado: Optional[Grado]) -> str:
    """«1ero» de PRIMARIA → «1° Primaria»."""
    if not grado:
        return "Sin grado"
    numero = re.search(r"\d+", grado.nombre or "")
    nivel = (grado.nivel.nombre if grado.nivel else "") or ""
    return f"{numero.group(0) + '°' if numero else grado.nombre} {nivel.title()}".strip()


def _aula(grado: Optional[Grado], seccion: Optional[Seccion]) -> str:
    """«1° Amarillo Primaria», igual que en el reporte de deudores."""
    if not seccion:
        return f"{_grado_corto(grado)} - Sin sección"
    partes = _grado_corto(grado).split(" ", 1)
    return " ".join([partes[0], (seccion.nombre or "").strip(), *partes[1:]])


# ---------------------------------------------------------------------------
# Años
# ---------------------------------------------------------------------------
def anios_disponibles(db: Session) -> dict:
    """Los años para el desplegable, del más nuevo al más antiguo, y cuál
    conviene enseñar primero: el último regular que ya empezó y tiene alumnos."""
    conteo = dict(
        db.query(Matricula.id_anio_escolar, func.count(func.distinct(Matricula.id_alumno)))
        .join(Alumno, Alumno.id_alumno == Matricula.id_alumno)
        .filter(func.coalesce(Matricula.estado, "").notin_(["RETIRADO", "ANULADO"]),
                func.coalesce(Alumno.estado_ingreso, "").notin_([estados.RETIRADO, estados.RECHAZADO]))
        .group_by(Matricula.id_anio_escolar).all())
    filas = (db.query(AnioEscolar)
             .order_by(AnioEscolar.fecha_inicio.desc(), AnioEscolar.id_anio_escolar.desc()).all())
    anios = [{
        "id": str(a.id_anio_escolar).strip(),
        "tipo": (a.tipo or "REGULAR").strip().upper(),
        "matriculados": int(conteo.get(a.id_anio_escolar, 0)),
        "empezado": bool(a.fecha_inicio and a.fecha_inicio <= dt.date.today()),
    } for a in filas]
    con_alumnos = [a for a in anios if a["matriculados"]]
    elegido = next((a for a in con_alumnos if a["tipo"] != "VERANO" and a["empezado"]),
                   (con_alumnos or anios or [None])[0])
    return {"anios": anios, "sugerido": elegido["id"] if elegido else None}


# ---------------------------------------------------------------------------
# Datos del reporte
# ---------------------------------------------------------------------------
def _apoderados(db: Session, ids: List[int]) -> Dict[int, dict]:
    relaciones = (db.query(RelacionFamiliar).options(joinedload(RelacionFamiliar.familiar))
                  .filter(RelacionFamiliar.id_alumno.in_(ids)).all())

    def prioridad(rel):
        tipo = (rel.tipo_parentesco or "").strip().upper()
        orden = (PRIORIDAD_PARENTESCO.index(tipo) if tipo in PRIORIDAD_PARENTESCO
                 else len(PRIORIDAD_PARENTESCO))
        return orden, not _texto(rel.familiar.telefono), rel.id_relacion_familiar

    salida: Dict[int, dict] = {}
    for rel in sorted((r for r in relaciones if r.familiar), key=prioridad):
        f = rel.familiar
        salida.setdefault(rel.id_alumno, {
            "nombre": _nombre(f),
            "parentesco": (_texto(rel.tipo_parentesco) or "").capitalize() or None,
            "dni": _texto(f.dni),
            "telefono": _texto(f.telefono),
            "correo": _texto(f.email),
        })
    return salida


def _deben_inscripcion(db: Session, ids: List[int], id_anio: str) -> tuple[set, set]:
    """Quién debe la vacante o la matrícula: (por id_matricula, por id_alumno).

    El cobro va atado a la matrícula; los antiguos y los de caja son sueltos y
    solo nombran el año en el concepto.
    """
    filas = (db.query(Pago.id_matricula, Pago.id_alumno)
             .join(TipoPago, TipoPago.id_tipo_pago == Pago.id_tipo_pago)
             .filter(Pago.id_alumno.in_(ids), Pago.estado.in_(["PENDIENTE", "VENCIDO"]),
                     TipoPago.categoria.in_(["VACANTE", "MATRICULA"]),
                     or_(Pago.id_matricula.isnot(None), Pago.concepto.contains(id_anio, autoescape=True)))
             .all())
    return ({f.id_matricula for f in filas if f.id_matricula},
            {f.id_alumno for f in filas if not f.id_matricula})


def datos(db: Session, id_anio: str, retirados: bool = False) -> Optional[dict]:
    """El reporte completo, o None si el año no existe."""
    anio = db.query(AnioEscolar).filter(AnioEscolar.id_anio_escolar == id_anio).first()
    if not anio:
        return None
    id_anio = str(anio.id_anio_escolar).strip()

    filas = (
        db.query(Matricula)
        .join(Alumno, Alumno.id_alumno == Matricula.id_alumno)
        .options(joinedload(Matricula.alumno),
                 joinedload(Matricula.grado).joinedload(Grado.nivel),
                 joinedload(Matricula.seccion).joinedload(Seccion.grado).joinedload(Grado.nivel))
        .filter(Matricula.id_anio_escolar == anio.id_anio_escolar,
                func.coalesce(Matricula.estado, "") != "ANULADO",
                func.coalesce(Alumno.estado_ingreso, "") != estados.RECHAZADO)
        .all()
    )
    # Un alumno sale una sola vez: si tuviera dos matrículas, la que tiene aula.
    unicas = {m.id_alumno: m for m in sorted(
        filas, key=lambda m: (m.id_seccion is not None, m.id_matricula))}
    ids = list(unicas)
    apoderados = _apoderados(db, ids) if ids else {}
    deben_mat, deben_alu = _deben_inscripcion(db, ids, id_anio) if ids else (set(), set())

    grupos: Dict[tuple, dict] = {}
    n_retirados = n_pendientes = total = 0
    for m in unicas.values():
        a = m.alumno
        if "RETIRADO" in ((m.estado or "").strip().upper(), estados.normalizar(a.estado_ingreso)):
            n_retirados += 1
            if not retirados:
                continue
            situacion = RETIRADO
        elif m.id_matricula in deben_mat or a.id_alumno in deben_alu:
            situacion = PENDIENTE
            n_pendientes += 1
        else:
            situacion = MATRICULADO
        total += situacion != RETIRADO

        # En verano un aula junta varios grados: manda el grado del aula.
        grado = m.seccion.grado if m.seccion and m.seccion.grado else m.grado
        clave = ("s", m.id_seccion) if m.seccion else ("g", m.id_grado)
        g = grupos.setdefault(clave, {
            "id": f"{clave[0]}{clave[1]}",
            "aula": _aula(grado, m.seccion),
            "nivel": (grado.nivel.nombre if grado and grado.nivel else "") or "",
            "sin_seccion": m.seccion is None,
            "orden": ((grado.id_nivel or 99, grado.orden or 99) if grado else (99, 99),
                      m.seccion is None, (m.seccion.nombre or "") if m.seccion else ""),
            "alumnos": [],
        })
        g["alumnos"].append({
            "id_alumno": a.id_alumno,
            "dni": _texto(a.dni),
            "alumno": _nombre(a),
            "grado": _grado_corto(m.grado),
            "fecha_nacimiento": a.fecha_nacimiento,
            "sexo": _texto(a.genero),
            "direccion": _texto(a.direccion),
            "situacion": situacion,
            "apoderado": apoderados.get(a.id_alumno),
        })

    secciones = sorted(grupos.values(), key=lambda g: g["orden"])
    for g in secciones:
        del g["orden"]
        g["alumnos"].sort(key=lambda x: (x["alumno"] or "").lower())
        g["varios_grados"] = len({x["grado"] for x in g["alumnos"]}) > 1
        g["total"] = sum(x["situacion"] != RETIRADO for x in g["alumnos"])
        g["pendientes"] = sum(x["situacion"] == PENDIENTE for x in g["alumnos"])
    return {
        "anio": id_anio,
        "tipo": (anio.tipo or "REGULAR").strip().upper(),
        "total": total,
        "pendientes": n_pendientes,
        "retirados": n_retirados,
        "sin_apoderado": sum(not x["apoderado"] for g in secciones for x in g["alumnos"]),
        "secciones": secciones,
    }


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
GUINDA, AZUL, CREMA, GRIS = "701C32", "093E7A", "FFF1E3", "D9D9D9"


def excel(rep: dict, nombre_hoja) -> io.BytesIO:
    """Una hoja «Resumen» y una hoja por sección, listas para imprimir.

    `nombre_hoja(texto, usados)` da un nombre de hoja válido y sin repetir.
    """
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    lado = Side(style="thin", color=GRIS)
    borde = Border(top=lado, bottom=lado, left=lado, right=lado)
    relleno = lambda c: PatternFill("solid", start_color=c, end_color=c)
    centro = Alignment(horizontal="center", vertical="center", wrap_text=True)
    izquierda = Alignment(horizontal="left", vertical="center", wrap_text=True)

    def poner(ws, fila, col, valor, fuente=None, fondo=None, alinear=izquierda):
        c = ws.cell(fila, col)
        if isinstance(valor, str):
            valor = ILLEGAL_CHARACTERS_RE.sub("", valor)
            c.value = valor
            # Los nombres los escribe la gente en formularios públicos: uno que
            # empiece por «=» no puede convertirse en una fórmula.
            c.data_type = "s"
        else:
            c.value = valor
            if isinstance(valor, dt.date):
                c.number_format = "dd/mm/yyyy"
        c.font = fuente or Font(name="Calibri", size=10)
        if fondo:
            c.fill = relleno(fondo)
        c.alignment, c.border = alinear, borde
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

    def imprimir(ws, filas_titulo):
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.print_title_rows = filas_titulo
        ws.page_margins.left = ws.page_margins.right = 0.4

    blanca = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    negrita = Font(name="Calibri", size=10, bold=True, color=GUINDA)
    anio = f"{rep['anio']}{' (verano)' if rep['tipo'] == 'VERANO' else ''}"
    generado = f"Generado el {dt.date.today():%d/%m/%Y}"

    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    usados = {"resumen"}
    cabecera(ws, f"ESTUDIANTES MATRICULADOS {anio}", generado, 4)
    for c, t in enumerate(("Nivel", "Sección", "Matriculados", "Pendientes de pago"), 1):
        poner(ws, 4, c, t, blanca, GUINDA, centro)
    f = 5
    for g in rep["secciones"]:
        for c, v in enumerate((g["nivel"].title() or "-", g["aula"], g["total"], g["pendientes"]), 1):
            poner(ws, f, c, v, alinear=izquierda if c < 3 else centro)
        f += 1
    poner(ws, f, 1, "TOTAL", negrita, CREMA)
    poner(ws, f, 2, None, negrita, CREMA)
    for c in (3, 4):
        letra = get_column_letter(c)
        celda = poner(ws, f, c, None, negrita, CREMA, centro)
        celda.value = f"=SUM({letra}5:{letra}{f - 1})"
    notas = []
    if rep["pendientes"]:
        notas.append("«Pendientes de pago» ya están contados en «Matriculados»: aún deben la vacante o la matrícula.")
    if any(x["situacion"] == RETIRADO for g in rep["secciones"] for x in g["alumnos"]):
        notas.append("Los retirados aparecen en su sección, pero no se cuentan en los totales.")
    for i, n in enumerate(notas, f + 2):
        ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=4)
        ws.cell(i, 1, n).font = Font(name="Calibri", size=9, italic=True, color="595959")
        ws.cell(i, 1).alignment = izquierda
        ws.row_dimensions[i].height = 26
    for letra, ancho in zip("ABCD", (16, 34, 15, 20)):
        ws.column_dimensions[letra].width = ancho
    ws.freeze_panes = "A5"
    imprimir(ws, "4:4")
    ws.page_setup.orientation = "portrait"

    for g in rep["secciones"]:
        # (título, ancho, valor, centrado)
        del_alumno = [
            ("N°", 5, None, True),
            ("DNI", 11, lambda x: x["dni"], True),
            ("Apellidos y nombres", 36, lambda x: x["alumno"], False),
            *([("Grado", 14, lambda x: x["grado"], True)] if g["varios_grados"] else []),
            ("Fecha de nacimiento", 13, lambda x: x["fecha_nacimiento"], True),
            ("Sexo", 6, lambda x: x["sexo"], True),
            ("Dirección", 34, lambda x: x["direccion"], False),
            ("Situación", 13, lambda x: x["situacion"], True),
        ]
        ap = lambda campo: (lambda x: (x["apoderado"] or {}).get(campo))
        del_apoderado = [
            ("Apellidos y nombres", 34, ap("nombre"), False),
            ("Parentesco", 12, ap("parentesco"), True),
            ("DNI", 11, ap("dni"), True),
            ("Celular", 12, ap("telefono"), True),
            ("Correo", 28, ap("correo"), False),
        ]
        columnas = del_alumno + del_apoderado
        ws = wb.create_sheet(nombre_hoja(g["aula"], usados))
        cabecera(ws, f"{g['aula'].upper()} - MATRICULADOS {anio}",
                 f"{g['total']} {'estudiante' if g['total'] == 1 else 'estudiantes'}   |   {generado}", len(columnas))
        corte = len(del_alumno)
        for desde, hasta, texto, color in ((1, corte, "DATOS DEL ALUMNO", GUINDA),
                                           (corte + 1, len(columnas), "DATOS DEL APODERADO PRINCIPAL", AZUL)):
            for c in range(desde, hasta + 1):
                poner(ws, 3, c, texto if c == desde else None, blanca, color, centro)
                poner(ws, 4, c, columnas[c - 1][0], blanca, color, centro)
            ws.merge_cells(start_row=3, start_column=desde, end_row=3, end_column=hasta)
        for i, x in enumerate(g["alumnos"], 1):
            for c, (_, _, valor, centrado) in enumerate(columnas, 1):
                v = i if valor is None else valor(x)
                poner(ws, i + 4, c, "-" if v in (None, "") else v,
                      fondo=CREMA if i % 2 == 0 else None, alinear=centro if centrado else izquierda)
        for c, (_, ancho, _, _) in enumerate(columnas, 1):
            ws.column_dimensions[get_column_letter(c)].width = ancho
        ws.row_dimensions[4].height = 28
        ws.freeze_panes = "D5"
        imprimir(ws, "3:4")

    salida = io.BytesIO()
    wb.save(salida)
    salida.seek(0)
    return salida
