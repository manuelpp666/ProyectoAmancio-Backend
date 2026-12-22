# -*- coding: utf-8 -*-
"""
Panel → Reportes.

El Excel de deudores sigue en /finance/crep/deudores.xlsx (finance/router_crep.py):
solo cambió de pantalla. Aquí está su versión en Word, y lo de matriculados y
desaprobados.

A diferencia de otras lecturas del panel, estas SÍ comprueban el permiso en el
servidor: son una descarga con los datos personales de todo el colegio.
"""
import datetime as dt
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.util.permisos import requiere_permiso
from app.core.util.security import require_roles
from app.db.database import get_db
from app.modules.academic.models import AnioEscolar
from app.modules.reportes import desaprobados, deudores, matriculados

logger = logging.getLogger("reportes")

router = APIRouter(prefix="/reportes", tags=["Reportes"],
                   dependencies=[Depends(require_roles("ADMIN"))])

PERMISO_MATRICULADOS = [Depends(requiere_permiso("reportes", "matriculados"))]
PERMISO_DESAPROBADOS = [Depends(requiere_permiso("reportes", "desaprobados"))]
PERMISO_DEUDORES = [Depends(requiere_permiso("reportes", "deudores"))]


def _error_base(db: Session, e: Exception) -> HTTPException:
    db.rollback()
    logger.error("No se pudo leer el reporte: %s", str(e).splitlines()[0][:200])
    return HTTPException(503, "No se pudieron leer los datos del reporte. Inténtalo de nuevo en un momento.")


def _leer(db: Session, reporte, anio: str, **opciones) -> dict:
    """Los datos de `reporte` (matriculados o desaprobados) para ese año."""
    try:
        rep = reporte.datos(db, anio.strip(), **opciones)
    except SQLAlchemyError as e:
        raise _error_base(db, e)
    if rep is None:
        raise HTTPException(404, f"El año académico {anio} no existe. Elige otro de la lista.")
    return rep


@router.get("/anios")
def listar_anios(db: Session = Depends(get_db)):
    """Años para el desplegable, con cuántos matriculados tiene cada uno."""
    try:
        return matriculados.anios_disponibles(db)
    except SQLAlchemyError as e:
        raise _error_base(db, e)


@router.get("/matriculados", dependencies=PERMISO_MATRICULADOS)
def ver_matriculados(anio: str = Query(..., min_length=1, max_length=6),
                     retirados: bool = False, db: Session = Depends(get_db)):
    return _leer(db, matriculados, anio, retirados=retirados)


@router.get("/matriculados.xlsx", dependencies=PERMISO_MATRICULADOS)
def excel_matriculados(anio: str = Query(..., min_length=1, max_length=6),
                       retirados: bool = False, db: Session = Depends(get_db)):
    rep = _leer(db, matriculados, anio, retirados=retirados)
    if not rep["secciones"]:
        raise HTTPException(400, f"No hay estudiantes matriculados en {rep['anio']}: no hay nada que exportar.")
    # Import aquí: router_crep arrastra toda la conciliación.
    from app.modules.finance.router_crep import _nombre_hoja
    try:
        archivo = matriculados.excel(rep, _nombre_hoja)
    except Exception:
        logger.exception("No se pudo generar el Excel de matriculados de %s", rep["anio"])
        raise HTTPException(500, "No se pudo generar el Excel. Inténtalo de nuevo.")
    return StreamingResponse(
        archivo,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Matriculados_{rep["anio"]}.xlsx"'})


@router.get("/desaprobados", dependencies=PERMISO_DESAPROBADOS)
def ver_desaprobados(anio: str = Query(..., min_length=1, max_length=6),
                     situacion: Optional[Literal["REPITE", "REQUIERE_NIVELACION"]] = None,
                     retirados: bool = False, db: Session = Depends(get_db)):
    return _leer(db, desaprobados, anio, situacion=situacion, retirados=retirados)


@router.get("/desaprobados.xlsx", dependencies=PERMISO_DESAPROBADOS)
def excel_desaprobados(anio: str = Query(..., min_length=1, max_length=6),
                       situacion: Optional[Literal["REPITE", "REQUIERE_NIVELACION"]] = None,
                       retirados: bool = False, db: Session = Depends(get_db)):
    rep = _leer(db, desaprobados, anio, situacion=situacion, retirados=retirados)
    if not any(g["alumnos"] for g in rep["grados"]):
        raise HTTPException(400, f"No hay alumnos desaprobados en {rep['anio']}: no hay nada que exportar.")
    # Import aquí: router_crep arrastra toda la conciliación.
    from app.modules.finance.router_crep import _nombre_hoja
    try:
        archivo = desaprobados.excel(rep, _nombre_hoja)
    except Exception:
        logger.exception("No se pudo generar el Excel de desaprobados de %s", rep["anio"])
        raise HTTPException(500, "No se pudo generar el Excel. Inténtalo de nuevo.")
    return StreamingResponse(
        archivo,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Desaprobados_{rep["anio"]}.xlsx"'})


@router.get("/deudores.docx", dependencies=PERMISO_DEUDORES)
def word_deudores(anio: str = Query(..., min_length=1, max_length=6), db: Session = Depends(get_db)):
    """La misma lista que el Excel, con el formato que usa secretaría."""
    try:
        if not db.query(AnioEscolar.id_anio_escolar).filter(
                AnioEscolar.id_anio_escolar == anio.strip()).first():
            raise HTTPException(404, f"El año académico {anio} no existe. Elige otro de la lista.")
        rep = deudores.datos(db, anio.strip())
    except SQLAlchemyError as e:
        raise _error_base(db, e)
    if not rep["deudores"]:
        raise HTTPException(400, deudores.SIN_DEUDAS)
    try:
        archivo = deudores.word(rep)
    except ImportError:
        logger.exception("No se pudo cargar python-docx")
        raise HTTPException(503, "Falta la librería python-docx en el servidor para exportar a Word.")
    except Exception:
        logger.exception("No se pudo generar el Word de deudores de %s", rep["anio"])
        raise HTTPException(500, "No se pudo generar el Word. Inténtalo de nuevo.")
    nombre = f"Lista Deudores - {dt.date.today().strftime('%d-%m-%Y')}_{rep['anio']}.docx"
    return StreamingResponse(
        archivo,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'})
