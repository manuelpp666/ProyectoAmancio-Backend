# -*- coding: utf-8 -*-
"""
Reporte «Alumnos desaprobados»: los alumnos de un año académico con algún ÁREA
desaprobada, separados por grado, y dentro de cada área los cursos que debe.

DE DÓNDE SALE
    Del promedio de cada área, el mismo de la libreta (nivelacion/areas.py):
    10.50 cuenta como 11. Un curso desaprobado dentro de un área aprobada no
    sale. A los exonerados de Religión no se les cuenta ese curso.
    La situación —repite, requiere nivelación, recuperó— es la del cierre del
    año y lo que haya pasado después con sus exámenes (nivelacion/service.py).
    En un año que sigue en curso no hay situación todavía y el promedio es el
    que llevan. En un verano no hay áreas: se mira curso por curso.

QUIÉN SALE SIN ÁREAS DESAPROBADAS ESE AÑO
    En secundaria se suman las que quedaron sin recuperar de años anteriores:
    también sale, con esas áreas y su año.
"""
from __future__ import annotations

import datetime as dt
import io
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.modules.academic.models import AnioEscolar, Grado
from app.modules.enrollment.models import Matricula
from app.modules.nivelacion import areas as calculo
from app.modules.nivelacion import service as nivelacion
from app.modules.reportes.matriculados import _grado_corto, _nombre, _texto
from app.modules.users.alumno import estados
from app.modules.users.alumno.models import Alumno
from app.modules.verano.service import get_nota_minima

REPITE, NIVELACION, PROMOVIDO = nivelacion.REPITE, nivelacion.REQUIERE_NIVELACION, nivelacion.PROMOVIDO
RECUPERADO, NO_RECUPERADO = nivelacion.RECUPERADO, nivelacion.NO_RECUPERADO
ETIQUETAS = {REPITE: "Repite", nivelacion.EN_NIVELACION: "Requiere nivelación",
             NO_RECUPERADO: "No recuperó", PROMOVIDO: "Promovido", RECUPERADO: "Recuperó"}
OPCIONES = {nivelacion.EXAMEN: "dará examen", nivelacion.VERANO: "irá a verano"}
FILTROS = {REPITE: "Solo los que repiten", NIVELACION: "Solo los que requieren nivelación"}


def _areas(del_anio: List[calculo.AreaAnual], situacion: Optional[dict], minima) -> List[dict]:
    """Las áreas desaprobadas con los cursos que se deben, y cómo van sus
    exámenes. Primero las que arrastra de otros años."""
    seguimiento = situacion["areas"] if situacion else []
    salida = [{"nombre": a["nombre"], "anio": a["anio"], "promedio": a["promedio"],
               "promedio_final": a["promedio_final"], "recuperada": a["recuperada"],
               "cursos": [{"curso": c["nombre"], "promedio": c["promedio"], "nota": c["nota"],
                           "recuperado": c["recuperado"]} for c in a["cursos"]]}
              for a in seguimiento if a["anterior"]]
    de_hoy = {a["id_area"]: a for a in seguimiento if not a["anterior"]}
    for a in del_anio:
        debe = a.por_recuperar(minima)
        if not debe:
            continue
        suya = de_hoy.get(a.id_area) or {}
        cursos = {c["id_curso"]: c for c in suya.get("cursos", [])}
        salida.append({
            "nombre": a.nombre, "anio": None, "promedio": a.promedio,
            "promedio_final": suya.get("promedio_final"), "recuperada": bool(suya.get("recuperada")),
            "cursos": [{"curso": c.nombre, "promedio": float(c.promedio),
                        "nota": cursos.get(c.id_curso, {}).get("nota"),
                        "recuperado": bool(cursos.get(c.id_curso, {}).get("recuperado"))} for c in debe]})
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
    nota_minima = get_nota_minima(db)
    es_verano = (anio.tipo or "REGULAR").strip().upper() == "VERANO"
    areas = calculo.areas_por_matricula(db, id_anio=anio.id_anio_escolar, por_curso=es_verano)
    situaciones = {} if es_verano else nivelacion.situaciones(db, anio.id_anio_escolar, con_promedios=True)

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

        s = situaciones.get(m.id_alumno)
        suyas = _areas(areas.get(m.id_matricula, []), s, nota_minima)
        if not suyas:
            continue
        resultado = s["situacion"] if s else None

        if retirado:
            n_retirados += 1
            if not retirados:
                continue
        else:
            g["desaprobados"] += 1
            g["repiten"] += resultado == REPITE
            g["nivelacion"] += resultado in (nivelacion.EN_NIVELACION, NO_RECUPERADO)
            g["promovidos"] += resultado in (PROMOVIDO, RECUPERADO)
        if situacion and resultado not in (
                (REPITE,) if situacion == REPITE else (nivelacion.EN_NIVELACION, NO_RECUPERADO)):
            continue
        g["alumnos"].append({
            "id_alumno": a.id_alumno,
            "dni": _texto(a.dni),
            "alumno": _nombre(a),
            "seccion": _texto(m.seccion.nombre) if m.seccion else None,
            "areas": suyas,
            "situacion": resultado,
            "etiqueta": ETIQUETAS.get(resultado),
            # Lo que eligió el padre, mientras no se sepa si recupera
            "opcion": s["opcion"] if s and resultado == nivelacion.EN_NIVELACION else None,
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
        "evaluado": bool(situaciones),
        "en_curso": not situaciones and (not anio.fecha_fin or anio.fecha_fin >= dt.date.today()),
        "con_notas": bool(areas),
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
def _texto_areas(x: dict) -> str:
    """Un renglón por área: «COMUNICACION (10): Gramática 09.50, Plan Lector 08.00»."""
    renglones = []
    for a in x["areas"]:
        promedio = "" if a["promedio"] is None else f" ({a['promedio']:02d})"
        cursos = ", ".join(
            f"{c['curso']}" + ("" if c["promedio"] is None else f" {c['promedio']:05.2f}")
            + (f" (examen {c['nota']:g})" if c["nota"] is not None else "") for c in a["cursos"])
        final = " - RECUPERADA" if a["recuperada"] else ""
        if a["promedio_final"] is not None:
            final += f" (quedó en {a['promedio_final']:02d})"
        renglones.append(f"{a['nombre']}{' de ' + a['anio'] if a['anio'] else ''}{promedio}: {cursos}{final}")
    return "\n".join(renglones)


def _situacion(x: dict) -> str:
    return " - ".join(t for t in (x["etiqueta"], OPCIONES.get(x["opcion"]),
                                  "Retirado" if x["retirado"] else None) if t) or "-"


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
    if rep["tipo"] == "VERANO":
        notas = ["«Desaprobados» son los alumnos con al menos un curso por debajo de la nota mínima."]
    else:
        notas = ["«Desaprobados» son los alumnos con al menos un ÁREA por debajo de la nota mínima. El promedio "
                 "de cada área es el de la libreta (10.50 cuenta como 11). A los exonerados de Religión no se "
                 "les cuenta ese curso.",
                 "Con 1 a 3 áreas se requiere nivelación; con 4 o más se repite. Los cursos indicados son los "
                 "que hay que recuperar de cada área."]
    if rep["en_curso"]:
        notas.append("El año sigue en curso: son los promedios que llevan hasta hoy y pueden cambiar.")
    if rep["promovidos"]:
        notas.append("«Promovidos»: en 1.° de primaria se pasa de grado aunque haya áreas "
                     "desaprobadas. También quienes ya recuperaron todas.")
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
        ("Cursos" if rep["tipo"] == "VERANO" else "Áreas", 8, lambda x: len(x["areas"]), True),
        ("Cursos desaprobados" if rep["tipo"] == "VERANO" else "Áreas desaprobadas y cursos por recuperar", 78,
         _texto_areas, False),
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
                caben = max(1, ancho - ancho // 10 - 1)
                lineas = max(lineas, sum(max(1, -(-len(r) // caben)) for r in str(v or "").split("\n")))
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
