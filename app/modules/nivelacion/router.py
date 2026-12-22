# -*- coding: utf-8 -*-
"""Pestaña «Recuperación» de Gestión de Estudiantes.

Tiene permisos propios: «Elegir examen o verano» (editar) y «Registrar notas»
(agregar). La lista también lo comprueba: enseña notas y cobros de los alumnos.
"""
import logging
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.util.errores_bd import avisar_si_falla_la_base
from app.core.util.permisos import requiere_permiso
from app.core.util.security import require_roles
from app.db.database import get_db
from app.modules.academic.models import AnioEscolar
from app.modules.enrollment.servicio_matricula import ErrorMatricula
from app.modules.finance import ajustes
from app.modules.nivelacion import service
from app.modules.verano.service import get_nota_minima

logger = logging.getLogger("nivelacion")

router = APIRouter(prefix="/nivelacion", tags=["Recuperación"],
                   dependencies=[Depends(require_roles("ADMIN")),
                                 Depends(requiere_permiso("gestion_estudiantes", "recuperacion"))])

ELEGIR = [Depends(requiere_permiso("gestion_estudiantes", "recuperacion", "editar"))]
CALIFICAR = [Depends(requiere_permiso("gestion_estudiantes", "recuperacion", "agregar"))]


class OpcionRequest(BaseModel):
    anio: str = Field(..., min_length=1, max_length=6)
    # None: quitar la elección (se marcó al alumno equivocado)
    opcion: Optional[Literal["EXAMEN", "VERANO"]] = None


class NotaExamen(BaseModel):
    id_curso_desaprobado: int
    nota: Optional[float] = None  # None: quitar la nota


class NotasRequest(BaseModel):
    anio: str = Field(..., min_length=1, max_length=6)
    notas: List[NotaExamen] = Field(..., min_length=1, max_length=60)


def _plantilla(db: Session, id_anio: str) -> dict:
    """Cuánto cuesta el examen y hasta cuándo, o por qué no se puede cobrar."""
    try:
        tipo = service.plantilla_examen(db)
        anio = db.query(AnioEscolar).filter(AnioEscolar.id_anio_escolar == id_anio).first()
        return {"nombre": tipo.nombre, "costo": float(tipo.costo or 0),
                "vence": service.fecha_limite(tipo, anio).isoformat() if anio else None, "error": None}
    except ErrorMatricula as e:
        return {"nombre": None, "costo": None, "vence": None, "error": e.mensaje}


@router.get("/")
@avisar_si_falla_la_base("No se pudo cargar la lista de alumnos en nivelación. Inténtalo de nuevo en un momento.")
def listar(anio: Optional[str] = Query(None, max_length=6), db: Session = Depends(get_db)):
    """Los alumnos que requieren nivelación del año (el último, si no se dice cuál)."""
    anios = service.anios_evaluados(db)
    elegido = anio.strip() if anio and anio.strip() else (anios[0] if anios else None)
    if elegido and elegido not in anios:
        raise HTTPException(404, f"El año {elegido} no tiene alumnos en nivelación. Elige otro de la lista.")
    return {
        "anios": anios,
        "anio": elegido,
        "nota_minima": float(get_nota_minima(db)),
        "falta_sql": not service.tablas_listas(db),
        "plantilla": _plantilla(db, elegido) if elegido else None,
        "alumnos": service.listar(db, elegido) if elegido else [],
    }


def _guardar(db: Session, id_alumno: int, id_anio: str, accion) -> tuple:
    """Ejecuta `accion` en una sola transacción: queda todo guardado o nada."""
    # Se suelta la lectura de los permisos: si no, tras esperar a otra persona
    # que esté guardando a este mismo alumno se verían los datos de antes.
    db.rollback()
    try:
        hecho = accion()
        db.commit()
    except ErrorMatricula as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=e.detalle())
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo guardar la recuperación del alumno %s (%s): %s",
                     id_alumno, id_anio, str(e).splitlines()[0][:200])
        raise HTTPException(503, "No se pudo guardar y no se cambió nada. Inténtalo de nuevo en un momento.")
    # Ya está guardado: si ahora falla la lectura, la pantalla recarga la lista.
    try:
        filas = service.listar(db, id_anio, [id_alumno])
    except SQLAlchemyError:
        db.rollback()
        filas = []
    return hecho, (filas[0] if filas else None)


def _plural(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


@router.post("/{id_alumno}/opcion", dependencies=ELEGIR)
def elegir_opcion(id_alumno: int, datos: OpcionRequest, db: Session = Depends(get_db),
                  current_user: dict = Depends(require_roles("ADMIN"))):
    """Lo que decidió el padre. Con «Examen» se crea un cobro por cada curso."""
    hecho, alumno = _guardar(db, id_alumno, datos.anio,
                             lambda: service.elegir(db, id_alumno, datos.anio, datos.opcion, current_user))
    ajustes.anotar(*hecho.pop("apuntes"))
    partes = [{"EXAMEN": "Dará examen de recuperación.", "VERANO": "Anotado: irá a verano.",
               None: "Elección quitada."}[datos.opcion]]
    if hecho["creados"]:
        partes.append(f"Se {'creó' if hecho['creados'] == 1 else 'crearon'} "
                      f"{_plural(hecho['creados'], 'cobro', 'cobros')} por S/ {hecho['total']:,.2f}.")
    elif datos.opcion == "EXAMEN":
        partes.append("Ya tenía creados todos sus cobros.")
    if hecho["anulados"]:
        partes.append(f"Se {'anuló' if hecho['anulados'] == 1 else 'anularon'} "
                      f"{_plural(hecho['anulados'], 'cobro', 'cobros')} sin pagar.")
    logger.info("Recuperación %s del alumno %s: %s por el usuario %s (%s creados, %s anulados)",
                datos.anio, id_alumno, datos.opcion, current_user.get("id"), hecho["creados"], hecho["anulados"])
    return {"mensaje": " ".join(partes), **hecho, "alumno": alumno}


@router.put("/{id_alumno}/notas", dependencies=CALIFICAR)
def guardar_notas(id_alumno: int, datos: NotasRequest, db: Session = Depends(get_db),
                  current_user: dict = Depends(require_roles("ADMIN"))):
    """Notas de los exámenes ya pagados. Recalcula el promedio de cada área."""
    notas = {n.id_curso_desaprobado: n.nota for n in datos.notas}
    hecho, alumno = _guardar(db, id_alumno, datos.anio,
                             lambda: service.registrar_notas(db, id_alumno, datos.anio, notas, current_user))
    if hecho["situacion"] == service.RECUPERADO:
        mensaje = "Notas guardadas. Recuperó todas sus áreas: ya puede renovar su matrícula."
    elif hecho["situacion"] == service.NO_RECUPERADO:
        mensaje = "Notas guardadas. Le quedó algún área sin recuperar: solo puede pasar con matrícula condicionada."
    else:
        mensaje = "Notas guardadas. Todavía faltan notas para saber si recuperó."
    if hecho["condicion_nueva"]:
        c = hecho["condicion_nueva"]
        mensaje += f" Su matrícula de {c['anio']} pasó a {c['condicion']}."
    logger.info("Notas de recuperación %s del alumno %s por el usuario %s: %s",
                datos.anio, id_alumno, current_user.get("id"), hecho["situacion"])
    return {"mensaje": mensaje, **hecho, "alumno": alumno}
