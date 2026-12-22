# -*- coding: utf-8 -*-
"""
Reporte «Alumnos desaprobados»: los alumnos de un año académico con algún curso
por debajo de la nota mínima, separados por grado.

DE DÓNDE SALE
    De los promedios finales (`resumen_nota`), con la misma regla que el cierre
    del año (verano/service.py): a los exonerados de Religión no se les cuenta. La situación
    —repite, requiere nivelación— es la que dejó escrita ese cierre. En un año
    que sigue en curso no hay situación todavía y el promedio es el que llevan.

QUIÉN SALE SIN CURSOS DESAPROBADOS ESE AÑO
    En secundaria los desaprobados se acumulan: puede repetir por los que
    arrastra de otros años. También sale, con esos cursos indicados aparte.
"""
from __future__ import annotations

import datetime as dt
import io
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.modules.academic.models import AnioEscolar, Curso, Grado
from app.modules.enrollment.models import Matricula
from app.modules.management.models import ResumenNota
from app.modules.reportes.matriculados import _grado_corto, _nombre, _texto
from app.modules.users.alumno import estados
from app.modules.users.alumno.models import Alumno
from app.modules.verano import service as verano_service
from app.modules.verano.models import CursoDesaprobado, EvaluacionFinal

REPITE, NIVELACION, PROMOVIDO = "REPITE", "REQUIERE_NIVELACION", "PROMOVIDO"
# Requería nivelación y ya aprobó en verano todos los cursos que debía.
RECUPERADO = "RECUPERADO"
ETIQUETAS = {REPITE: "Repite", NIVELACION: "Requiere nivelación",
             PROMOVIDO: "Promovido", RECUPERADO: "Recuperó en verano"}
FILTROS = {REPITE: "Solo los que repiten", NIVELACION: "Solo los que requieren nivelación"}


def _cursos(db: Session, id_anio: str, nota_minima) -> Dict[int, List[dict]]:
    """{id_matricula: [cursos desaprobados]}, sin Religión para sus exonerados."""
    exonerados = verano_service._cursos_exonerados(db, id_anio)
    recuperados = {(r.id_alumno, r.id_curso) for r in
                   db.query(CursoDesaprobado.id_alumno, CursoDesaprobado.id_curso)
                   .filter(CursoDesaprobado.id_anio_escolar == id_anio,
                           CursoDesaprobado.recuperado == True).all()}  # noqa: E712
    salida: Dict[int, List[dict]] = {}
    for r in (db.query(ResumenNota.id_matricula, Matricula.id_alumno, ResumenNota.id_curso,
                       ResumenNota.promedio_final, Curso.nombre)
              .join(Matricula, Matricula.id_matricula == ResumenNota.id_matricula)
              .join(Curso, Curso.id_curso == ResumenNota.id_curso)
              .filter(Matricula.id_anio_escolar == id_anio,
                      ResumenNota.promedio_final < nota_minima)
              .order_by(Curso.nombre).all()):
        if r.id_curso in exonerados.get(r.id_matricula, ()):
            continue
        salida.setdefault(r.id_matricula, []).append({
            "curso": _texto(r.nombre) or f"Curso {r.id_curso}",
            "promedio": float(r.promedio_final),
            "recuperado": (r.id_alumno, r.id_curso) in recuperados,
        })
    return salida


def datos(db: Session, id_anio: str, situacion: Optional[str] = None,
          retirados: bool = False) -> Optional[dict]:
    """El reporte completo, o None si el año no existe.

    `situacion` (REPITE o REQUIERE_NIVELACION) recorta la lista de alumnos; las
    cuentas de cada grado son siempre las de todos.
    """
    anio = db.query(AnioEscolar).filter(AnioEscolar.id_anio_escolar == id_anio).first()
    if not anio:
        return None
    nota_minima = verano_service.get_nota_minima(db)
    cursos = _cursos(db, anio.id_anio_escolar, nota_minima)
    evaluaciones = {e.id_alumno: e for e in db.query(EvaluacionFinal).filter(
        EvaluacionFinal.id_anio_escolar == anio.id_anio_escolar).all()}

    filas = (
        db.query(Matricula)
        .join(Alumno, Alumno.id_alumno == Matricula.id_alumno)
        .options(joinedload(Matricula.alumno), joinedload(Matricula.seccion),
                 joinedload(Matricula.grado).joinedload(Grado.nivel))
        .filter(Matricula.id_anio_escolar == anio.id_anio_escolar,
                func.coalesce(Matricula.estado, "") != "ANULADO",
                func.coalesce(Alumno.estado_ingreso, "") != estados.RECHAZADO)
        .all()
    )
    # Un alumno sale una sola vez: si tuviera dos matrículas, la que tiene aula.
    unicas = {m.id_alumno: m for m in sorted(
        filas, key=lambda m: (m.id_seccion is not None, m.id_matricula))}

    grupos: Dict[Optional[int], dict] = {}
    n_retirados = 0
    for m in unicas.values():
        a, grado = m.alumno, m.grado
        g = grupos.setdefault(m.id_grado, {
            "id": str(m.id_grado or 0),
            "grado": _grado_corto(grado),
            "nivel": (grado.nivel.nombre if grado and grado.nivel else "") or "",
            "orden": (grado.id_nivel or 99, grado.orden or 99) if grado else (99, 99),
            "matriculados": 0, "desaprobados": 0,
            "repiten": 0, "nivelacion": 0, "promovidos": 0,
            "alumnos": [],
        })
        retirado = "RETIRADO" in ((m.estado or "").strip().upper(),
                                  estados.normalizar(a.estado_ingreso))
        g["matriculados"] += not retirado

        suyos = cursos.get(m.id_matricula, [])
        ev = evaluaciones.get(m.id_alumno)
        resultado = ev.resultado if ev else None
        # Los dos números los guardó el cierre a la vez: la diferencia son los
        # que arrastraba de años anteriores (solo se acumulan en secundaria).
        anteriores = max(0, (ev.acumulado_desaprobados or 0) - (ev.total_desaprobados or 0)) if ev else 0
        if not suyos and not (resultado == REPITE and anteriores):
            continue
        if resultado == NIVELACION and all(c["recuperado"] for c in suyos):
            resultado = RECUPERADO

        if retirado:
            n_retirados += 1
            if not retirados:
                continue
        else:
            g["desaprobados"] += 1
            g["repiten"] += resultado == REPITE
            g["nivelacion"] += resultado == NIVELACION
            g["promovidos"] += resultado in (PROMOVIDO, RECUPERADO)
        if situacion and resultado != situacion:
            continue
        g["alumnos"].append({
            "id_alumno": a.id_alumno,
            "dni": _texto(a.dni),
            "alumno": _nombre(a),
            "seccion": _texto(m.seccion.nombre) if m.seccion else None,
            "cursos": suyos,
            "anteriores": anteriores,
            "situacion": resultado,
            "etiqueta": ETIQUETAS.get(resultado),
            "retirado": retirado,
        })

    grados = sorted(grupos.values(), key=lambda g: g["orden"])
    for g in grados:
        del g["orden"]
        g["alumnos"].sort(key=lambda x: (x["seccion"] is None, (x["seccion"] or "").lower(),
                                         (x["alumno"] or "").lower()))
    suma = lambda campo: sum(g[campo] for g in grados)
    return {
        "anio": str(anio.id_anio_escolar).strip(),
        "tipo": (anio.tipo or "REGULAR").strip().upper(),
        "nota_minima": float(nota_minima),
        # Ya pasó por el cierre: hay quien repite y quien requiere nivelación.
        "evaluado": bool(evaluaciones),
        "en_curso": not evaluaciones and (not anio.fecha_fin or anio.fecha_fin >= dt.date.today()),
        "con_notas": bool(cursos) or db.query(ResumenNota.id_resumen_notas).join(
            Matricula, Matricula.id_matricula == ResumenNota.id_matricula).filter(
            Matricula.id_anio_escolar == anio.id_anio_escolar,
            ResumenNota.promedio_final.isnot(None)).first() is not None,
        "filtro": situacion,
        "matriculados": suma("matriculados"),
        "desaprobados": suma("desaprobados"),
        "repiten": suma("repiten"),
        "nivelacion": suma("nivelacion"),
        "promovidos": suma("promovidos"),
        "retirados": n_retirados,
        "grados": grados,
    }


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
def _texto_cursos(x: dict) -> str:
    partes = [f"{c['curso']} ({c['promedio']:.2f}{', recuperado' if c['recuperado'] else ''})"
              for c in x["cursos"]]
    if x["anteriores"]:
        partes.append(f"{'más ' if partes else ''}{x['anteriores']} de años anteriores")
    return ", ".join(partes)


def _situacion(x: dict) -> str:
    return " - ".join(t for t in (x["etiqueta"], "Retirado" if x["retirado"] else None) if t) or "-"


def excel(rep: dict, nombre_hoja) -> io.BytesIO:
    """Una hoja «Resumen» y una hoja por grado, listas para imprimir.

    `nombre_hoja(texto, usados)` da un nombre de hoja válido y sin repetir.
    """
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from app.modules.reportes import hoja as h

    anio = f"{rep['anio']}{' (verano)' if rep['tipo'] == 'VERANO' else ''}"
    detalle = f"Nota mínima: {rep['nota_minima']:g}   |   Generado el {dt.date.today():%d/%m/%Y}"
    if rep["filtro"]:
        detalle = f"{FILTROS[rep['filtro']]}   |   {detalle}"

    # --- Resumen: siempre las cuentas de todos los grados ---
    columnas = [("Nivel", 16, "nivel"), ("Grado", 20, "grado"),
                ("Matriculados", 14, "matriculados"), ("Desaprobados", 14, "desaprobados")]
    if rep["evaluado"]:
        columnas += [("Repiten", 11, "repiten"), ("Requieren nivelación", 14, "nivelacion"),
                     ("Promovidos", 12, "promovidos")]
    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    usados = {"resumen"}
    h.cabecera(ws, f"ALUMNOS DESAPROBADOS {anio}", detalle, len(columnas))
    for c, (titulo, ancho, _) in enumerate(columnas, 1):
        h.poner(ws, 4, c, titulo, h.blanca, h.GUINDA, h.centro)
        ws.column_dimensions[get_column_letter(c)].width = ancho
    f = 5
    for g in rep["grados"]:
        for c, (_, _, campo) in enumerate(columnas, 1):
            valor = (g["nivel"].title() or "-") if campo == "nivel" else g[campo]
            h.poner(ws, f, c, valor, alinear=h.izquierda if c < 3 else h.centro)
        f += 1
    h.poner(ws, f, 1, "TOTAL", h.negrita, h.CREMA)
    h.poner(ws, f, 2, None, h.negrita, h.CREMA)
    for c in range(3, len(columnas) + 1):
        letra = get_column_letter(c)
        h.poner(ws, f, c, None, h.negrita, h.CREMA, h.centro).value = f"=SUM({letra}5:{letra}{f - 1})"
    notas = ["«Desaprobados» son los alumnos con al menos un curso por debajo de la nota mínima. "
             "A los exonerados de Religión no se les cuenta ese curso."]
    if rep["en_curso"]:
        notas.append("El año sigue en curso: son los promedios que llevan hasta hoy y pueden cambiar.")
    if rep["promovidos"]:
        notas.append("«Promovidos»: en 1.° de primaria se pasa de grado aunque haya cursos "
                     "desaprobados. También quienes ya recuperaron todos en verano.")
    if any(x["retirado"] for g in rep["grados"] for x in g["alumnos"]):
        notas.append("Los retirados aparecen en su grado, pero no se cuentan en los totales.")
    h.notas_al_pie(ws, f + 2, notas, len(columnas))
    ws.freeze_panes = "A5"
    h.imprimir(ws, "4:4", horizontal=False)

    # --- Una hoja por grado ---
    # (título, ancho, valor, centrado)
    del_grado = [
        ("N°", 5, None, True),
        ("DNI", 11, lambda x: x["dni"], True),
        ("Apellidos y nombres", 38, lambda x: x["alumno"], False),
        ("Sección", 14, lambda x: x["seccion"] or "Sin sección", True),
        ("Cursos", 8, lambda x: len(x["cursos"]), True),
        ("Cursos desaprobados y su promedio", 70, _texto_cursos, False),
    ]
    if rep["evaluado"] or any(x["retirado"] for g in rep["grados"] for x in g["alumnos"]):
        del_grado.append(("Situación", 24, _situacion, True))
    for g in rep["grados"]:
        if not g["alumnos"]:
            continue
        ws = wb.create_sheet(nombre_hoja(g["grado"], usados))
        n = len(g["alumnos"])
        h.cabecera(ws, f"{g['grado'].upper()} - DESAPROBADOS {anio}",
                   f"{n} {'alumno' if n == 1 else 'alumnos'}   |   {detalle}", len(del_grado))
        for c, (titulo, ancho, _, _) in enumerate(del_grado, 1):
            h.poner(ws, 4, c, titulo, h.blanca, h.GUINDA, h.centro)
            ws.column_dimensions[get_column_letter(c)].width = ancho
        for i, x in enumerate(g["alumnos"], 1):
            lineas = 1
            for c, (_, ancho, valor, centrado) in enumerate(del_grado, 1):
                v = i if valor is None else valor(x)
                # Renglones que ocupará, con margen porque las palabras no se parten.
                lineas = max(lineas, -(-len(str(v or "")) // max(1, ancho - ancho // 10 - 1)))
                h.poner(ws, i + 4, c, "-" if v in (None, "") else v,
                        fondo=h.CREMA if i % 2 == 0 else None,
                        alinear=h.centro if centrado else h.izquierda)
            # Excel no siempre ajusta solo el alto de una fila con varias líneas.
            ws.row_dimensions[i + 4].height = 4 + 13.5 * lineas
        ws.row_dimensions[4].height = 20
        ws.freeze_panes = "D5"
        h.imprimir(ws, "4:4")

    salida = io.BytesIO()
    wb.save(salida)
    salida.seek(0)
    return salida
