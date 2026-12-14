"""
Qué notificaciones manda el sistema, y cuáles ha apagado el colegio.

Hay dos clases de aviso:
  - CAMPANITA: los que se ven en la campana del campus. No se guardan en
    ninguna tabla; se arman al vuelo en management/router.py
    (`obtener_notificaciones` y `contador_notificaciones`).
  - CORREO: los que salen por email (asistencia, admisión, verano, fin de año,
    avisos a los administradores).

Cada aviso tiene una clave `ROL.aviso`. La configuración se guarda como un
JSON {clave: bool} en `pagina_configuracion` (clave `notificaciones_activas`,
sección `notificaciones`), así que no hace falta ningún SQL. Una clave que no
está en el JSON cuenta como ENCENDIDA: así un aviso nuevo nace activo y nadie
deja de recibir nada por actualizar el código.

Quedan fuera, a propósito, los correos de recuperación de contraseña (el
código y el aviso de «tu contraseña se cambió»): apagarlos dejaría a la gente
sin poder entrar o sin enterarse de que le cambiaron la contraseña.

Rendimiento: la campana la consulta cada usuario cada minuto. La
configuración se cachea por proceso durante CACHE_SEGUNDOS; al guardar se
olvida la caché del proceso que guardó, y los demás procesos de Passenger se
ponen al día como mucho CACHE_SEGUNDOS después.

Errores: si la configuración no se puede leer, se usa la última que se leyó
bien y, si nunca se leyó, todo encendido. Un fallo de lectura no debe tumbar
la campana ni el guardado de la asistencia.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError

from app.db.database import SessionLocal

logger = logging.getLogger("notificaciones")

CLAVE_CONFIG = "notificaciones_activas"
SECCION_CONFIG = "notificaciones"
CACHE_SEGUNDOS = 60

CAMPANITA = "CAMPANITA"
CORREO = "CORREO"


def _aviso(clave: str, nombre: str, canal: str, detalle: str) -> dict:
    return {"clave": clave, "nombre": nombre, "canal": canal, "detalle": detalle}


def _comunes(rol: str) -> list[dict]:
    """Avisos de la campana que reciben todos los roles con cuenta."""
    return [
        _aviso(f"{rol}.evento", "Eventos del calendario", CAMPANITA,
               "Los eventos activos del Calendario Anual."),
        _aviso(f"{rol}.mensaje", "Mensajes nuevos", CAMPANITA,
               "Mensajes sin leer de la mensajería del campus."),
    ]


# Orden = orden en pantalla. `rol` es el valor de RolEnum, salvo APODERADO,
# que no tiene cuenta: solo recibe correos.
CATALOGO: list[dict] = [
    {
        "rol": "ALUMNO",
        "nombre": "Alumnos",
        "avisos": [
            _aviso("ALUMNO.nota", "Notas de tareas", CAMPANITA,
                   "Cuando el docente califica una tarea del aula virtual."),
            _aviso("ALUMNO.pago", "Pagos pendientes", CAMPANITA,
                   "Cuotas pendientes del año en curso."),
            _aviso("ALUMNO.academico", "Situación académica", CAMPANITA,
                   "Resultado de fin de año: nivelación en verano o repitencia."),
            _aviso("ALUMNO.conducta", "Reportes de conducta", CAMPANITA,
                   "Cada falta que registran el auxiliar o el tutor."),
            _aviso("ALUMNO.cita", "Citas de psicología", CAMPANITA,
                   "Citas programadas que todavía no han pasado."),
            _aviso("ALUMNO.inscripcion", "Inscripciones abiertas", CAMPANITA,
                   "Matrícula del nuevo año o inscripción de verano abiertas."),
            *_comunes("ALUMNO"),
        ],
    },
    {
        "rol": "APODERADO",
        "nombre": "Apoderados",
        "avisos": [
            _aviso("APODERADO.asistencia_F", "Faltas", CORREO,
                   "Correo el día que el alumno falta."),
            _aviso("APODERADO.asistencia_T", "Tardanzas", CORREO,
                   "Correo el día que el alumno llega tarde."),
            _aviso("APODERADO.asistencia_J", "Faltas justificadas", CORREO,
                   "Correo cuando la falta se registra como justificada."),
            _aviso("APODERADO.fin_anio", "Resultado de fin de año", CORREO,
                   "Cursos desaprobados, nivelación o repitencia al cerrar el año."),
            _aviso("APODERADO.postulacion", "Postulación recibida", CORREO,
                   "Confirmación de la postulación de admisión o de verano."),
            _aviso("APODERADO.inscripcion_verano", "Inscripción a verano", CORREO,
                   "Confirmación de la inscripción de un alumno del colegio al verano."),
        ],
    },
    {
        "rol": "DOCENTE",
        "nombre": "Docentes",
        "avisos": [
            _aviso("DOCENTE.entrega", "Entregas de tareas", CAMPANITA,
                   "Cuando un alumno envía una tarea de sus cursos."),
            *_comunes("DOCENTE"),
        ],
    },
    {
        "rol": "AUXILIAR",
        "nombre": "Auxiliares",
        "avisos": _comunes("AUXILIAR"),
    },
    {
        "rol": "PSICOLOGO",
        "nombre": "Psicólogos",
        "avisos": _comunes("PSICOLOGO"),
    },
    {
        "rol": "ADMIN",
        "nombre": "Administradores",
        "avisos": [
            _aviso("ADMIN.solicitud_acceso", "Solicitudes de acceso", CORREO,
                   "Alguien deja un aviso de «no puedo entrar» en el inicio de sesión."),
            _aviso("ADMIN.disco", "Disco del servidor casi lleno", CORREO,
                   "Aviso del mantenimiento automático cuando el disco pasa el umbral."),
            *_comunes("ADMIN"),
        ],
    },
]

# Los que nunca se apagan. Solo se enseñan, para que se sepa que existen.
SIEMPRE_ACTIVOS: list[dict] = [
    _aviso("recuperacion.codigo", "Código para restablecer la contraseña", CORREO,
           "Sin él nadie podría recuperar su cuenta."),
    _aviso("recuperacion.cambio", "Aviso de contraseña cambiada", CORREO,
           "Es lo que alerta al dueño si otra persona le cambió la contraseña."),
]

CLAVES_VALIDAS: frozenset[str] = frozenset(
    a["clave"] for grupo in CATALOGO for a in grupo["avisos"]
)

# --- Caché por proceso ------------------------------------------------------
_lock = threading.Lock()
_cache: Optional[dict[str, bool]] = None
_cache_hasta = 0.0


def _interpretar(valor: Optional[str]) -> dict[str, bool]:
    """El JSON guardado → {clave: bool}, descartando lo que no se entienda.

    Una clave desconocida (un aviso que ya no existe) se ignora; un valor que
    no es booleano también, y entonces ese aviso queda encendido.
    """
    if not valor:
        return {}
    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        logger.warning("La configuración de notificaciones no es un JSON válido; se usan todas encendidas.")
        return {}
    if not isinstance(datos, dict):
        return {}
    return {k: v for k, v in datos.items() if k in CLAVES_VALIDAS and isinstance(v, bool)}


def _leer_de_la_base() -> dict[str, bool]:
    from app.modules.pagina_principal.models import PaginaConfiguracion

    sesion = SessionLocal()
    try:
        fila = sesion.query(PaginaConfiguracion).filter(
            PaginaConfiguracion.clave == CLAVE_CONFIG
        ).first()
        return _interpretar(fila.valor if fila else None)
    finally:
        sesion.close()


def configuracion() -> dict[str, bool]:
    """Los avisos apagados/encendidos guardados (solo los que difieren o se tocaron).

    Usa su propia sesión a propósito: así un fallo aquí no deja a medias la
    sesión de la petición que la llama (por ejemplo, la que guarda asistencia).
    """
    global _cache, _cache_hasta
    ahora = time.monotonic()
    with _lock:
        if _cache is not None and ahora < _cache_hasta:
            return _cache
    try:
        leida = _leer_de_la_base()
    except SQLAlchemyError as e:
        logger.warning("No se pudo leer la configuración de notificaciones: %s",
                       str(e).splitlines()[0][:150])
        with _lock:
            # Se reintenta en poco tiempo, no en cada petición.
            _cache_hasta = ahora + 10
            return _cache if _cache is not None else {}
    with _lock:
        _cache = leida
        _cache_hasta = ahora + CACHE_SEGUNDOS
    return leida


def olvidar_cache() -> None:
    global _cache, _cache_hasta
    with _lock:
        _cache = None
        _cache_hasta = 0.0


def activa(clave: str, config: Optional[dict[str, bool]] = None) -> bool:
    """¿Se manda este aviso? Lo desconocido se manda (encendido por defecto).

    `config` permite leer la configuración una vez por petición y consultar
    varias claves sin volver a la caché.
    """
    if clave not in CLAVES_VALIDAS:
        return True
    cfg = configuracion() if config is None else config
    return cfg.get(clave, True)


def activa_para_rol(rol: Optional[str], aviso: str, config: Optional[dict[str, bool]] = None) -> bool:
    """Igual que `activa`, con la clave armada a partir del rol del token."""
    if not rol:
        return True
    return activa(f"{rol}.{aviso}", config)


def estado_completo(config: Optional[dict[str, bool]] = None) -> dict[str, bool]:
    """Todas las claves del catálogo con su valor efectivo."""
    cfg = configuracion() if config is None else config
    return {clave: cfg.get(clave, True) for clave in CLAVES_VALIDAS}


class ConfiguracionInvalida(ValueError):
    pass


def guardar(db, valores: dict) -> dict[str, bool]:
    """Guarda los interruptores recibidos y devuelve el estado completo.

    Valida TODO antes de escribir: o se guarda el lote entero o nada. Solo
    se guarda el JSON completo (todas las claves), así lo que hay en la base se
    entiende sin mirar el código.
    """
    from app.modules.pagina_principal.models import PaginaConfiguracion

    if not isinstance(valores, dict) or not valores:
        raise ConfiguracionInvalida("No se recibió ningún cambio.")
    desconocidas = [k for k in valores if k not in CLAVES_VALIDAS]
    if desconocidas:
        raise ConfiguracionInvalida(
            "Notificación desconocida: " + ", ".join(sorted(desconocidas)[:5])
            + ". Recarga la página: puede que el catálogo haya cambiado.")
    no_bool = [k for k, v in valores.items() if not isinstance(v, bool)]
    if no_bool:
        raise ConfiguracionInvalida("Cada notificación debe ser activada o desactivada (sí/no).")

    fila = db.query(PaginaConfiguracion).filter(
        PaginaConfiguracion.clave == CLAVE_CONFIG
    ).with_for_update().first()
    actual = _interpretar(fila.valor if fila else None)
    nuevo = {clave: actual.get(clave, True) for clave in CLAVES_VALIDAS}
    nuevo.update(valores)
    texto = json.dumps(dict(sorted(nuevo.items())), ensure_ascii=False)

    if fila:
        fila.valor = texto
        fila.seccion = SECCION_CONFIG
    else:
        db.add(PaginaConfiguracion(clave=CLAVE_CONFIG, seccion=SECCION_CONFIG,
                                   valor=texto, tipo="json"))
    db.commit()
    olvidar_cache()
    return nuevo
