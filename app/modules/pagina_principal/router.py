import re
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_
from datetime import datetime,date
from sqlalchemy import extract,desc,asc
from sqlalchemy.orm import Session
from typing import List
from app.core.util.security import get_current_user
from app.db.database import get_db
from app.core.util.permisos import requiere_permiso_configuracion
from . import models, schemas


router = APIRouter(prefix="/configuracion", tags=["Configuracion de Pagina"])

# Los manuales de usuario que enlaza la pantalla de login. Acaban en un `href`
# de una página pública, así que solo se guardan enlaces https de YouTube: un
# «javascript:...» ahí se ejecutaría en el navegador de quien lo pulse.
ENLACES_YOUTUBE = {"login_manual_docente", "login_manual_alumno"}
_HOSTS_YOUTUBE = {"youtube.com", "www.youtube.com", "m.youtube.com",
                  "music.youtube.com", "youtu.be"}
_ENLACE_MAX = 500


def _validar_enlace_youtube(valor: str) -> str:
    """El enlace normalizado (https), o '' para quitarlo. 422 si no sirve."""
    limpio = (valor or "").strip()
    if not limpio:
        return ""
    if len(limpio) > _ENLACE_MAX:
        raise HTTPException(status_code=422,
                            detail=f"El enlace es demasiado largo (máximo {_ENLACE_MAX} caracteres).")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", limpio):
        limpio = "https://" + limpio
    no_sirve = HTTPException(status_code=422,
                             detail="El manual debe ser un enlace de YouTube "
                                    "(https://www.youtube.com/… o https://youtu.be/…).")
    try:
        partes = urlsplit(limpio)
        host = (partes.hostname or "").lower()
        con_credenciales = bool(partes.username or partes.password)
        con_puerto = partes.port is not None
    except ValueError:  # p. ej. un puerto que no es número
        raise no_sirve
    if (partes.scheme.lower() not in ("http", "https") or con_credenciales or con_puerto
            or host not in _HOSTS_YOUTUBE or any(c.isspace() for c in limpio)):
        raise no_sirve
    return urlunsplit(("https",) + tuple(partes)[1:])

# Obtener todos los elementos de una sección (ej: /configuracion/home)
@router.get("/{seccion}", response_model=List[schemas.ConfigRead])
def get_config_by_section(seccion: str, db: Session = Depends(get_db)):
    config = db.query(models.PaginaConfiguracion).filter(models.PaginaConfiguracion.seccion == seccion).all()
    if not config:
        raise HTTPException(status_code=404, detail="Sección no encontrada")
    return config

# Actualizar un valor específico por su clave (ej: /configuracion/hero_titulo)
@router.put("/{clave}", response_model=schemas.ConfigRead, dependencies=[Depends(requiere_permiso_configuracion())])
def update_or_create_config(
    clave: str, 
    config_update: schemas.ConfigUpdate, 
    seccion: str, # Pasamos la sección como query param
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user) 
):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver modificar esta información")

    if clave in ENLACES_YOUTUBE:
        config_update.valor = _validar_enlace_youtube(config_update.valor)

    item = db.query(models.PaginaConfiguracion).filter(
        models.PaginaConfiguracion.clave == clave
    ).first()
    
    if item:
        item.valor = config_update.valor
    else:
        item = models.PaginaConfiguracion(
            clave=clave,
            valor=config_update.valor,
            seccion=seccion,
            tipo="text"
        )
        db.add(item)
    
    db.commit()
    db.refresh(item)
    return item

# Endpoint especial para traer TODA la configuración y armar el objeto global
@router.get("/", response_model=List[schemas.ConfigRead])
def get_all_configs(db: Session = Depends(get_db)):
    return db.query(models.PaginaConfiguracion).all()