# -*- coding: utf-8 -*-
"""Aviso claro cuando la base de datos falla a mitad de una petición.

Sin esto FastAPI responde «Internal Server Error» en texto plano: la pantalla
espera JSON y acaba enseñando un mensaje técnico que no dice qué hacer.
"""
import functools
import logging

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger("base_de_datos")


def avisar_si_falla_la_base(mensaje: str):
    """Decorador para rutas síncronas, debajo de `@router...`:

        @router.get("/algo")
        @avisar_si_falla_la_base("No se pudo cargar algo. Inténtalo de nuevo.")
        def algo(db: Session = Depends(get_db)): ...

    Deshace lo que quedara a medias, lo anota en el registro y responde 503 con
    `mensaje`. Los HTTPException de la propia ruta pasan tal cual.
    """
    def decorador(ruta):
        @functools.wraps(ruta)
        def con_aviso(*args, **kwargs):
            try:
                return ruta(*args, **kwargs)
            except SQLAlchemyError as e:
                db = kwargs.get("db")
                if db is not None:
                    try:
                        db.rollback()
                    except SQLAlchemyError:
                        pass   # la conexión ya estaba caída: no hay nada que deshacer
                logger.error("%s: %s", ruta.__name__, str(e).splitlines()[0][:300])
                raise HTTPException(503, mensaje)
        return con_aviso
    return decorador
