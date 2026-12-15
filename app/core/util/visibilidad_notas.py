"""
¿Puede el alumno ver sus notas en el campus?

Dos interruptores, que el colegio maneja en Gestión de Estudiantes → Notas
Finales:
  - `visibles`: los alumnos pueden ver sus notas (encendido por defecto, que
    es como funcionaba el campus antes de este cambio).
  - `solo_al_dia`: solo las ven quienes no tienen cuotas vencidas (apagado por
    defecto). Únicamente tiene efecto si `visibles` está encendido; si no, se
    guarda igual, para que al volver a encender las notas se recupere.

«Al día» es la misma regla que ya usan los trámites que exigen pensiones al
día (`finance.router._deuda_vencida`): cuentan las cuotas VENCIDAS, no las que
todavía no vencen. Así el alumno ve el mismo criterio en los dos sitios.

Solo afecta a lo que ve el ALUMNO: su página de notas, la nota de cada tarea
en el aula virtual y los avisos «Nota recibida» de la campana. Docentes,
auxiliares y administradores ven todo como siempre.

Se guarda como JSON en `pagina_configuracion` (clave y sección
`visibilidad_notas`), así que no hace falta SQL. El JSON lleva también el id
de usuario de quien hizo el último cambio y cuándo (solo el id: GET
/configuracion/ es público, y el nombre lo pone la ruta del panel).

Errores:
  - Si la configuración no se puede leer, se usa la última que se leyó bien y,
    si nunca se leyó, la de siempre (notas visibles).
  - Si falla la consulta de deuda de un alumno, se le muestran las notas y se
    deja constancia en el registro: un fallo del sistema no castiga al alumno
    (mismo criterio que los trámites).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.db.database import SessionLocal

logger = logging.getLogger("visibilidad_notas")

CLAVE_CONFIG = "visibilidad_notas"
SECCION_CONFIG = "visibilidad_notas"
CACHE_SEGUNDOS = 60

DEFECTO = {"visibles": True, "solo_al_dia": False}
INTERRUPTORES = tuple(DEFECTO)

# Motivos por los que un alumno no ve sus notas.
DESACTIVADAS = "DESACTIVADAS"
DEUDA = "DEUDA"

# Código que acompaña al 403 de las rutas que devuelven notas, para que la
# pantalla distinga «notas ocultas» de cualquier otro error.
CODIGO_OCULTAS = "NOTAS_NO_DISPONIBLES"


# --- Lectura con caché por proceso ------------------------------------------
_lock = threading.Lock()
_cache: Optional[dict] = None
_cache_hasta = 0.0


def _interpretar(valor: Optional[str]) -> dict:
    """El JSON guardado → configuración completa, descartando lo que no se entienda."""
    salida = dict(DEFECTO)
    salida["actualizado_por"] = None
    salida["actualizado_en"] = None
    if not valor:
        return salida
    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        logger.warning("La configuración de visibilidad de notas no es un JSON válido; se usa la de siempre.")
        return salida
    if not isinstance(datos, dict):
        return salida
    for clave in INTERRUPTORES:
        if isinstance(datos.get(clave), bool):
            salida[clave] = datos[clave]
    if isinstance(datos.get("actualizado_por"), int) and not isinstance(datos.get("actualizado_por"), bool):
        salida["actualizado_por"] = datos["actualizado_por"]
    if isinstance(datos.get("actualizado_en"), str):
        salida["actualizado_en"] = datos["actualizado_en"]
    return salida


def _leer_de_la_base() -> dict:
    from app.modules.pagina_principal.models import PaginaConfiguracion

    sesion = SessionLocal()
    try:
        fila = sesion.query(PaginaConfiguracion).filter(
            PaginaConfiguracion.clave == CLAVE_CONFIG
        ).first()
        return _interpretar(fila.valor if fila else None)
    finally:
        sesion.close()


def configuracion() -> dict:
    """La configuración vigente. Usa su propia sesión: un fallo aquí no deja a
    medias la sesión de la petición que la llama."""
    global _cache, _cache_hasta
    ahora = time.monotonic()
    with _lock:
        if _cache is not None and ahora < _cache_hasta:
            return _cache
    try:
        leida = _leer_de_la_base()
    except SQLAlchemyError as e:
        logger.warning("No se pudo leer la visibilidad de notas: %s",
                       str(e).splitlines()[0][:150])
        with _lock:
            _cache_hasta = ahora + 10   # se reintenta pronto, no en cada petición
            return _cache if _cache is not None else _interpretar(None)
    with _lock:
        _cache = leida
        _cache_hasta = ahora + CACHE_SEGUNDOS
    return leida


def olvidar_cache() -> None:
    global _cache, _cache_hasta
    with _lock:
        _cache = None
        _cache_hasta = 0.0


# --- ¿Este alumno ve sus notas? ---------------------------------------------

def _visible() -> dict:
    return {"visible": True, "motivo": None, "mensaje": None,
            "cuotas_vencidas": 0, "monto_vencido": 0.0}


def estado_para_alumno(db, id_alumno: Optional[int], cfg: Optional[dict] = None) -> dict:
    """Lo que decide si se le enseñan las notas a un alumno.

    Devuelve {visible, motivo, mensaje, cuotas_vencidas, monto_vencido}. La
    deuda solo se consulta si «solo con pagos al día» está encendido.
    """
    cfg = configuracion() if cfg is None else cfg

    if not cfg.get("visibles", True):
        return {"visible": False, "motivo": DESACTIVADAS,
                "mensaje": ("Las notas no están disponibles por ahora. "
                            "El colegio las habilitará pronto."),
                "cuotas_vencidas": 0, "monto_vencido": 0.0}

    if not cfg.get("solo_al_dia", False) or not id_alumno:
        return _visible()

    try:
        # Import aquí: finance.router es un módulo grande y no hace falta
        # cargarlo hasta que de verdad se consulte una deuda.
        from app.modules.finance.router import _deuda_vencida
        deuda = _deuda_vencida(db, id_alumno)
    except Exception:
        # Sin rollback a propósito: un SELECT que falla no deja la sesión
        # inservible, y deshacer aquí podría tirar lo que la ruta que llama
        # tuviera pendiente de guardar.
        logger.exception("No se pudo consultar la deuda del alumno %s para la "
                         "visibilidad de notas; se le muestran.", id_alumno)
        return _visible()

    if deuda.get("al_dia", True):
        return _visible()

    n = int(deuda.get("cuotas_vencidas") or 0)
    monto = float(deuda.get("monto_vencido") or 0)
    plural = "s" if n != 1 else ""
    return {
        "visible": False, "motivo": DEUDA,
        "mensaje": (f"Para ver tus notas debes estar al día con tus pagos. "
                    f"Tienes {n} cuota{plural} vencida{plural} por S/ {monto:,.2f}. "
                    "Cuando se registre el pago podrás verlas de inmediato."),
        "cuotas_vencidas": n, "monto_vencido": round(monto, 2),
    }


def estado_para_usuario(db, current_user: dict, id_alumno: Optional[int] = None,
                        cfg: Optional[dict] = None) -> dict:
    """Igual que `estado_para_alumno`, pero solo restringe al rol ALUMNO.

    Para rutas que también usan el administrador o el docente: a ellos nunca
    se les oculta nada.
    """
    if (current_user or {}).get("rol") != "ALUMNO":
        return _visible()
    if id_alumno is None:
        from app.modules.users.alumno.models import Alumno
        fila = db.query(Alumno.id_alumno).filter(
            Alumno.id_usuario == current_user.get("id")).first()
        id_alumno = fila[0] if fila else None
    return estado_para_alumno(db, id_alumno, cfg)


def detalle_403(estado: dict) -> dict:
    """Cuerpo del 403 de las rutas que solo devuelven notas."""
    return {"codigo": CODIGO_OCULTAS, "motivo": estado["motivo"],
            "mensaje": estado["mensaje"],
            "cuotas_vencidas": estado["cuotas_vencidas"],
            "monto_vencido": estado["monto_vencido"]}


def resumen_publico(estado: dict) -> Optional[dict]:
    """Lo que se añade a una respuesta mixta (curso, tarea) cuando la nota se oculta."""
    if estado["visible"]:
        return None
    return {"motivo": estado["motivo"], "mensaje": estado["mensaje"]}


# --- Panel --------------------------------------------------------------------

def alumnos_con_deuda(db) -> dict:
    """Cuántos alumnos matriculados no verían sus notas por deuda vencida.

    Se cuenta sobre el año activo; si no hay ninguno activo (entre un año y
    otro), sobre el último año con matrículas.
    """
    from app.modules.academic import consultas as consultas_ac
    from app.modules.enrollment.models import Matricula
    from app.modules.finance import models as models_fi
    from app.modules.finance.router import condicion_cuota_vencida

    anio = consultas_ac.id_anio_activo(db)
    if not anio:
        anio = db.query(func.max(Matricula.id_anio_escolar)).scalar()
    if not anio:
        return {"anio": None, "matriculados": 0, "con_deuda": 0}

    alumnos_del_anio = db.query(Matricula.id_alumno).filter(
        Matricula.id_anio_escolar == anio,
        Matricula.estado != "RETIRADO",
    )
    matriculados = db.query(func.count(func.distinct(Matricula.id_alumno))).filter(
        Matricula.id_anio_escolar == anio,
        Matricula.estado != "RETIRADO",
    ).scalar() or 0
    con_deuda = db.query(func.count(func.distinct(models_fi.Pago.id_alumno))).filter(
        models_fi.Pago.id_alumno.in_(alumnos_del_anio),
        condicion_cuota_vencida(date.today()),
    ).scalar() or 0
    return {"anio": anio, "matriculados": int(matriculados), "con_deuda": int(con_deuda)}


class ConfiguracionInvalida(ValueError):
    pass


def guardar(db, cambios: dict, id_usuario: Optional[int]) -> dict:
    """Guarda los interruptores recibidos y devuelve la configuración completa.

    Valida todo antes de escribir; bloquea la fila para que dos administradores
    guardando a la vez no se pisen un interruptor al otro.
    """
    from app.modules.pagina_principal.models import PaginaConfiguracion

    if not isinstance(cambios, dict) or not cambios:
        raise ConfiguracionInvalida("No se recibió ningún cambio.")
    desconocidas = [k for k in cambios if k not in INTERRUPTORES]
    if desconocidas:
        raise ConfiguracionInvalida("Opción desconocida: " + ", ".join(sorted(desconocidas)[:5]))
    if any(not isinstance(v, bool) for v in cambios.values()):
        raise ConfiguracionInvalida("Cada opción debe ser activada o desactivada (sí/no).")

    fila = db.query(PaginaConfiguracion).filter(
        PaginaConfiguracion.clave == CLAVE_CONFIG
    ).with_for_update().first()
    nuevo = _interpretar(fila.valor if fila else None)
    nuevo.update(cambios)
    nuevo["actualizado_por"] = id_usuario if isinstance(id_usuario, int) else None
    nuevo["actualizado_en"] = datetime.now().isoformat(timespec="seconds")
    texto = json.dumps(nuevo, ensure_ascii=False)

    if fila:
        fila.valor = texto
        fila.seccion = SECCION_CONFIG
    else:
        db.add(PaginaConfiguracion(clave=CLAVE_CONFIG, seccion=SECCION_CONFIG,
                                   valor=texto, tipo="json"))
    db.commit()
    olvidar_cache()
    return nuevo
