"""
Panel → Notificaciones: qué avisos manda el sistema, separados por rol.

La lógica (catálogo, caché, guardado) vive en app/core/util/notificaciones.py,
porque la usan módulos que no dependen de este router (asistencia, verano,
admisión, seguridad, mantenimiento, la campana del campus).
"""
from __future__ import annotations

import logging
from typing import Dict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.util import notificaciones as notif
from app.core.util.permisos import exigir_permiso, requiere_permiso
from app.core.util.security import require_roles
from app.db.database import get_db

logger = logging.getLogger("notificaciones")

router = APIRouter(prefix="/config-notificaciones", tags=["Notificaciones"])


class CambiosNotificaciones(BaseModel):
    # Solo los interruptores que cambiaron: {"ALUMNO.pago": false, ...}
    valores: Dict[str, bool] = Field(..., min_length=1, max_length=200)


def _respuesta(estado: dict[str, bool]) -> dict:
    return {
        "grupos": [
            {
                "rol": g["rol"],
                "nombre": g["nombre"],
                "avisos": [{**a, "activa": estado.get(a["clave"], True)} for a in g["avisos"]],
            }
            for g in notif.CATALOGO
        ],
        "siempre_activos": notif.SIEMPRE_ACTIVOS,
    }


@router.get("/")
def ver_notificaciones(db: Session = Depends(get_db),
                       current_user: dict = Depends(require_roles("ADMIN"))):
    exigir_permiso(db, current_user, "notificaciones")
    # Se lee sin caché: quien entra a la pantalla tiene que ver lo guardado,
    # no lo que este proceso recordaba hace un minuto.
    notif.olvidar_cache()
    return _respuesta(notif.estado_completo())


@router.put("/", dependencies=[Depends(requiere_permiso("notificaciones", "editar"))])
def guardar_notificaciones(datos: CambiosNotificaciones,
                           db: Session = Depends(get_db),
                           current_user: dict = Depends(require_roles("ADMIN"))):
    try:
        estado = notif.guardar(db, datos.valores)
    except notif.ConfiguracionInvalida as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo guardar la configuración de notificaciones: %s",
                     str(e).splitlines()[0][:200])
        raise HTTPException(
            status_code=503,
            detail="No se pudo guardar en la base de datos. No se cambió nada; inténtalo de nuevo en un momento.")

    apagadas = sorted(k for k, v in estado.items() if not v)
    logger.info("Notificaciones guardadas por el usuario %s. Apagadas: %s",
                current_user.get("id"), ", ".join(apagadas) or "ninguna")
    return _respuesta(estado)
