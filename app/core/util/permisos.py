"""
Permisos del panel de administración (lado servidor).

EL CATÁLOGO
    Es el espejo de ProyectoAmancio/src/config/permisos.ts: la misma estructura
    de apartado → pestaña → subpestaña. Si se añade una pestaña en el panel hay
    que añadirla en los dos sitios. Hasta septiembre de 2026 esta copia se había
    quedado atrás (le faltaban «Catálogo de Faltas» y «Reporte de Asistencia»),
    y como al guardar se pasa todo por `normalizar`, desmarcar esas casillas no
    se guardaba nunca: la clave desaparecía y la pantalla la daba por permitida.

    Una pestaña con acciones no es un booleano sino un diccionario:
        {"ver": True, "agregar": True, "editar": True, "eliminar": True}
    `ver` es la casilla de siempre (entrar a la pestaña). Las acciones solo
    aparecen en las pestañas que de verdad las tienen: «Reporte de Asistencia»
    solo lee, así que sigue siendo un booleano.

LO QUE SE COMPRUEBA AQUÍ
    Las ESCRITURAS. `requiere_permiso` va en el decorador de cada ruta que
    crea, cambia o borra algo desde el panel, y rechaza con 403 al
    administrador que no tenga esa acción marcada.

    Las lecturas no (salvo las descargas de Reportes, que se llevan los datos
    de todo el colegio): el mismo GET (niveles, grados, secciones...) lo usan
    muchas pantallas a la vez, y cerrarlo por pestaña rompería las demás. Que
    una pestaña no se vea sigue siendo cosa de la pantalla, como hasta ahora.

    Solo se mira al rol ADMIN. Un auxiliar o un docente que use una ruta
    compartida (asistencia, conducta) sigue igual: su acceso lo decide la
    propia ruta, como siempre.
"""

import logging

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.util.security import get_current_user
from app.db.database import get_db

logger = logging.getLogger("permisos")

ACCIONES = ("agregar", "editar", "eliminar")
# Acción propia de «Renovaciones de Matrícula»: renovar a mano a quien debe.
# Aparte de ACCIONES para que no aparezca en las pestañas que las llevan todas.
CON_DEUDA = "con_deuda"
# También propias de Renovaciones: aprobar la matrícula condicionada de quien
# no recuperó todas sus áreas, y renovar a quien repite de grado.
CONDICIONADA = "condicionada"
REPITENTES = "repitentes"
TODAS_LAS_ACCIONES = ACCIONES + (CON_DEUDA, CONDICIONADA, REPITENTES)


def _pestana(*acciones: str):
    """Pestaña con las acciones indicadas; sin acciones es un simple booleano."""
    if not acciones:
        return True
    return {"ver": True, **{a: True for a in acciones}}


# Cada entrada es una clave; si tiene hijos, es un diccionario anidado.
CATALOGO = {
    "panel_control": True,
    "gestion_estudiantes": {
        "estudiantes": _pestana("agregar", "editar", "eliminar"),
        "postulantes": _pestana("editar"),
        # editar = confirmar (aprobar o rechazar solicitudes); agregar = renovar
        # a mano; con_deuda = renovar a mano a quien debe, condicionada = a quien
        # no recuperó sus áreas y repitentes = a quien repite (las tres necesitan
        # agregar); eliminar = deshacer una renovación ya aprobada.
        "renovaciones": _pestana("editar", "agregar", CON_DEUDA, CONDICIONADA, REPITENTES, "eliminar"),
        # editar = marcar si dará examen o irá a verano; agregar = notas del examen.
        "recuperacion": _pestana("editar", "agregar"),
        "verano": _pestana("editar"),
        # Las notas en sí solo se leen; «editar» es encender o apagar si los
        # alumnos las ven en su campus (core/util/visibilidad_notas.py).
        "notas": _pestana("editar"),
        "asistencia": _pestana(),
        "faltas": _pestana("agregar", "editar", "eliminar"),
    },
    "gestion_personal": {
        "admin": _pestana(*ACCIONES),
        "docente": _pestana(*ACCIONES),
        "auxiliar": _pestana(*ACCIONES),
        "psicologo": _pestana(*ACCIONES),
    },
    "tramites_finanzas": {
        "config": _pestana("agregar", "editar"),
        "solicitudes": _pestana("editar"),
        "tipos_pagos": _pestana(*ACCIONES),
        "recaudacion": _pestana(*ACCIONES),
        "conciliacion": _pestana("agregar", "editar"),
    },
    "reportes": {
        "deudores": _pestana(),
        "matriculados": _pestana(),
        "desaprobados": _pestana(),
    },
    "academico": {
        "estructura": _pestana(*ACCIONES),
        "horarios": _pestana(*ACCIONES),
        "docentes": _pestana(*ACCIONES),
        "estudiantes": _pestana("editar"),
        "cursos": _pestana(*ACCIONES),
    },
    "contenido_web": {
        # Las secciones del Editor Web ya son, cada una, el permiso de
        # editarla: no llevan acciones aparte.
        "info_general": {
            "inicio": True,
            "login": True,
            "nosotros": True,
            "docentes": True,
            "calendario": True,
            "noticias": True,
            "admision": True,
            "footer": True,
        },
        "noticias": _pestana(*ACCIONES),
        "calendario": _pestana(*ACCIONES),
    },
    "chatbot": _pestana("agregar", "eliminar"),
    "mensajeria": True,
    "seguridad": _pestana("editar"),
    # Encender o apagar los avisos que manda el sistema (core/util/notificaciones.py).
    "notificaciones": _pestana("editar"),
}

# Pestañas nuevas que enseñan lo que antes estaba en otra. A quien nunca se le
# configuraron se le da lo que tenía en la de origen, y no «permitido» sin más:
# si no, quien no podía ver las deudas las vería al estrenar Reportes.
# Espejo de HEREDADOS en src/config/permisos.ts.
HEREDADOS = {
    ("reportes", "deudores"): ("tramites_finanzas", "conciliacion"),
    ("reportes", "matriculados"): ("gestion_estudiantes", "estudiantes"),
    ("reportes", "desaprobados"): ("gestion_estudiantes", "notas"),
    # Con acciones: cada una empieza como la del mismo nombre en la de origen.
    ("gestion_estudiantes", "recuperacion"): ("gestion_estudiantes", "renovaciones"),
}

# Acciones nuevas en una pestaña que ya existía. Sin esto, a quien tenía la
# pestaña configurada se le daría la acción nueva sin más (lo no configurado se
# da por permitido); así empieza igual que otra acción suya que se le parece.
# Espejo de ACCIONES_HEREDADAS en src/config/permisos.ts.
ACCIONES_HEREDADAS = {
    # «Deshacer renovaciones» empieza como «Confirmar renovaciones».
    ("gestion_estudiantes", "renovaciones", "eliminar"): "editar",
    # «Renovar manualmente» iba incluido en «Confirmar renovaciones».
    ("gestion_estudiantes", "renovaciones", "agregar"): "editar",
}

# Acciones delicadas que nadie recibe sin que se las marquen: al revés que el
# resto, lo no configurado es un NO (tampoco las trae un administrador nuevo).
# Espejo de SOLO_SI_SE_MARCA en src/config/permisos.ts.
SOLO_SI_SE_MARCA = (
    ("gestion_estudiantes", "renovaciones", CON_DEUDA),
    ("gestion_estudiantes", "renovaciones", CONDICIONADA),
    ("gestion_estudiantes", "renovaciones", REPITENTES),
)

# Acciones que no valen sin otra de su misma pestaña.
# Espejo de ACCION_REQUIERE en src/config/permisos.ts.
ACCION_REQUIERE = {CON_DEUDA: "agregar", CONDICIONADA: "agregar", REPITENTES: "agregar"}

# Nombres para los mensajes de error: lo que el administrador ve en pantalla.
ETIQUETAS = {
    "panel_control": "Dashboard",
    "gestion_estudiantes": "Gestión de Estudiantes",
    "gestion_estudiantes.estudiantes": "Estudiantes",
    "gestion_estudiantes.postulantes": "Solicitudes de Admisión",
    "gestion_estudiantes.renovaciones": "Renovaciones de Matrícula",
    "gestion_estudiantes.recuperacion": "Recuperación",
    "gestion_estudiantes.verano": "Inscripciones de Verano",
    "gestion_estudiantes.notas": "Notas Finales",
    "gestion_estudiantes.asistencia": "Reporte de Asistencia",
    "gestion_estudiantes.faltas": "Catálogo de Faltas",
    "gestion_personal": "Gestión de Personal",
    "gestion_personal.admin": "Administradores",
    "gestion_personal.docente": "Docentes",
    "gestion_personal.auxiliar": "Auxiliares",
    "gestion_personal.psicologo": "Psicólogos",
    "tramites_finanzas": "Trámites y Finanzas",
    "tramites_finanzas.config": "Tarifario / Trámites",
    "tramites_finanzas.solicitudes": "Atención de Solicitudes",
    "tramites_finanzas.tipos_pagos": "Tipos de Pagos",
    "tramites_finanzas.recaudacion": "Caja y Recaudación",
    "tramites_finanzas.conciliacion": "Conciliación BCP",
    "reportes": "Reportes",
    "reportes.deudores": "Lista de Deudores",
    "reportes.matriculados": "Estudiantes Matriculados",
    "reportes.desaprobados": "Alumnos Desaprobados",
    "academico": "Cursos y Materias",
    "academico.estructura": "Estructura Escolar",
    "academico.horarios": "Gestión de Horarios",
    "academico.docentes": "Asignación de Docentes",
    "academico.estudiantes": "Asignación de Estudiantes",
    "academico.cursos": "Gestión de Cursos",
    "contenido_web": "Contenido Web",
    "contenido_web.info_general": "Editor Web",
    "contenido_web.noticias": "Gestión de Noticias",
    "contenido_web.calendario": "Calendario Anual",
    "chatbot": "Gestionar Chatbot",
    "mensajeria": "Mensajería",
    "seguridad": "Seguridad",
    "notificaciones": "Notificaciones",
}

VERBOS = {"agregar": "agregar", "editar": "editar", "eliminar": "eliminar", "ver": "entrar",
          CON_DEUDA: "renovar alumnos con deuda",
          CONDICIONADA: "aprobar matrículas condicionadas",
          REPITENTES: "renovar a quien repite"}

# Pestañas cuyas casillas tienen nombre propio en el panel (`nombresAcciones`
# en src/config/permisos.ts). El aviso de rechazo usa el mismo nombre que ve
# quien reparte los permisos, para que sepa exactamente qué casilla marcar.
VERBOS_POR_PESTANA = {
    "tramites_finanzas.recaudacion": {
        "agregar": "agregar pagos",
        "editar": "cobrar y editar pagos",
        "eliminar": "eliminar pagos",
    },
    "notificaciones": {
        "editar": "activar o desactivar notificaciones",
    },
    "gestion_estudiantes.notas": {
        "editar": "cambiar la visibilidad de las notas",
    },
    "gestion_estudiantes.renovaciones": {
        "editar": "confirmar renovaciones",
        "agregar": "renovar manualmente",
        CON_DEUDA: "renovar alumnos con deuda",
        CONDICIONADA: "aprobar matrículas condicionadas",
        REPITENTES: "renovar a quien repite",
        "eliminar": "deshacer renovaciones",
    },
    "gestion_estudiantes.recuperacion": {
        "editar": "elegir examen o verano",
        "agregar": "registrar notas de recuperación",
    },
}


def _copiar(plantilla, valor: bool):
    """Reproduce la forma del catálogo con todas sus hojas en `valor`."""
    if isinstance(plantilla, dict):
        return {k: _copiar(v, valor) for k, v in plantilla.items()}
    return valor


def permisos_completos() -> dict:
    """Lo que recibe un administrador recién creado: todo activado, menos lo
    que hay que marcar a propósito (SOLO_SI_SE_MARCA)."""
    return normalizar({})


def normalizar(permisos, plantilla=None) -> dict:
    """
    Completa unos permisos guardados con el catálogo actual.

    Lo ya decidido se respeta; lo que nunca se configuró se da por activado,
    para que una pestaña nueva no deje fuera a quien tenía permisos de antes.
    Una rama guardada como booleano se propaga a todos sus hijos: así un
    administrador que tenía «Noticias» marcada de antes de existir las
    acciones conserva agregar, editar y eliminar.
    """
    raiz = plantilla is None
    plantilla = CATALOGO if raiz else plantilla
    guardado = permisos if isinstance(permisos, dict) else {}
    todo = guardado.get("all") is True

    salida = {}
    for clave, sub in plantilla.items():
        valor = True if todo else guardado.get(clave)

        if not isinstance(sub, dict):
            salida[clave] = True if valor is None else bool(valor)
            continue

        if valor is None or valor is True:
            salida[clave] = _copiar(sub, True)
        elif valor is False:
            salida[clave] = _copiar(sub, False)
        else:
            salida[clave] = normalizar(valor, sub)

    if raiz and not todo:
        # Primero las acciones: de ellas también se hereda.
        for (modulo, pestana, accion), origen in ACCIONES_HEREDADAS.items():
            rama = guardado.get(modulo)
            guardada = rama.get(pestana) if isinstance(rama, dict) else None
            if isinstance(guardada, dict) and accion not in guardada:
                salida[modulo][pestana][accion] = salida[modulo][pestana][origen]
        for (modulo, pestana), (modulo_origen, origen) in HEREDADOS.items():
            rama = guardado.get(modulo)
            if rama is None or (isinstance(rama, dict) and rama.get(pestana) is None):
                de_origen = salida[modulo_origen][origen]
                forma = CATALOGO[modulo][pestana]
                salida[modulo][pestana] = ({a: de_origen.get(a, de_origen["ver"]) for a in forma}
                                           if isinstance(forma, dict) else de_origen["ver"])
        for modulo, pestana, accion in SOLO_SI_SE_MARCA:
            rama = guardado.get(modulo)
            guardada = rama.get(pestana) if isinstance(rama, dict) else None
            salida[modulo][pestana][accion] = isinstance(guardada, dict) and guardada.get(accion) is True

        for pestanas in salida.values():
            for acciones in (pestanas.values() if isinstance(pestanas, dict) else ()):
                for accion, requisito in ACCION_REQUIERE.items():
                    if isinstance(acciones, dict) and accion in acciones and not acciones.get(requisito):
                        acciones[accion] = False

    # Sin «ver» no hay acciones: una acción marcada en una pestaña cerrada no
    # vale nada, y así no queda un permiso escondido que nadie ve en pantalla.
    for clave, valor in salida.items():
        if isinstance(valor, dict) and valor.get("ver") is False:
            for accion in TODAS_LAS_ACCIONES:
                if accion in valor:
                    valor[accion] = False
    return salida


def _alguno(valor) -> bool:
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, dict):
        return any(_alguno(v) for v in valor.values())
    return False


def tiene_permiso(permisos, *ruta: str) -> bool:
    """
    ¿Estos permisos dejan hacer esto?

        tiene_permiso(p, "gestion_estudiantes", "faltas", "agregar")
        tiene_permiso(p, "contenido_web", "info_general", "inicio")

    A diferencia de la pantalla, aquí una ruta que no existe en el catálogo es
    un NO: si alguien se equivoca al escribirla, mejor que falle cerrado.
    """
    actual = normalizar(permisos)
    for clave in ruta:
        if isinstance(actual, bool):
            return actual
        if not isinstance(actual, dict) or clave not in actual:
            return False
        # Una acción exige también poder entrar a la pestaña.
        if clave in TODAS_LAS_ACCIONES and actual.get("ver") is False:
            return False
        actual = actual[clave]

    if isinstance(actual, dict):
        if "ver" in actual:
            return actual["ver"] is True
        return _alguno(actual)
    return actual is True


def _mensaje(ruta) -> str:
    accion = ruta[-1] if ruta and ruta[-1] in TODAS_LAS_ACCIONES else None
    lugar = ruta[:-1] if accion else ruta
    etiqueta = None
    for i in range(len(lugar), 0, -1):
        etiqueta = ETIQUETAS.get(".".join(lugar[:i]))
        if etiqueta:
            break
    etiqueta = etiqueta or "este apartado"
    if accion:
        verbo = VERBOS_POR_PESTANA.get(".".join(lugar), {}).get(accion, VERBOS[accion])
        return (f"No tienes permiso para {verbo} en «{etiqueta}». "
                "Pídeselo a quien administra los permisos del panel.")
    verbo = "ver" if lugar and lugar[0] == "reportes" else "modificar"
    return (f"No tienes permiso para {verbo} «{etiqueta}». "
            "Pídeselo a quien administra los permisos del panel.")


def puede(db: Session, current_user: dict, *ruta: str) -> bool:
    """¿La sesión tiene ese permiso? A los demás roles no los limita. La cuenta
    ADMIN sin ficha de administrador no tiene permisos (la pantalla ya no le
    enseñaba nada), así que tampoco puede escribir.
    """
    if current_user.get("rol") != "ADMIN":
        return True
    # Import aquí para no crear una dependencia circular entre módulos.
    from app.modules.personal.models import Administrador

    admin = db.query(Administrador).filter(
        Administrador.id_usuario == current_user.get("id")
    ).first()
    return bool(admin) and tiene_permiso(admin.permisos, *ruta)


def exigir_permiso(db: Session, current_user: dict, *ruta: str) -> None:
    """Lanza 403 si el ADMIN de la sesión no tiene ese permiso, y 503 si no se
    puede comprobar: ante la duda no se deja pasar."""
    try:
        tiene = puede(db, current_user, *ruta)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudieron leer los permisos del usuario %s: %s",
                     current_user.get("id"), str(e).splitlines()[0][:200])
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No se pudieron comprobar tus permisos. Inténtalo de nuevo en un momento.")
    if not tiene:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_mensaje(ruta))


def requiere_permiso(*ruta: str):
    """
    Dependencia para el decorador de una ruta de escritura:

        @router.post("/faltas", dependencies=[Depends(requiere_permiso(
            "gestion_estudiantes", "faltas", "agregar"))])
    """
    def checker(current_user: dict = Depends(get_current_user),
                db: Session = Depends(get_db)) -> dict:
        exigir_permiso(db, current_user, *ruta)
        return current_user
    return checker


# --- Rutas cuyo permiso depende de un dato de la propia petición -----------

TIPOS_PERSONAL = ("admin", "docente", "auxiliar", "psicologo")

ROL_A_PESTANA = {
    "ADMIN": ("gestion_personal", "admin"),
    "DOCENTE": ("gestion_personal", "docente"),
    "AUXILIAR": ("gestion_personal", "auxiliar"),
    "PSICOLOGO": ("gestion_personal", "psicologo"),
    "ALUMNO": ("gestion_estudiantes", "estudiantes"),
}


def requiere_permiso_personal(accion: str):
    """Para /personal/{tipo}...: la pestaña la dice el `tipo` de la URL."""
    def checker(request: Request,
                current_user: dict = Depends(get_current_user),
                db: Session = Depends(get_db)) -> dict:
        tipo = request.path_params.get("tipo")
        if current_user.get("rol") == "ADMIN" and tipo not in TIPOS_PERSONAL:
            raise HTTPException(status_code=400, detail="Tipo de personal no válido")
        exigir_permiso(db, current_user, "gestion_personal", tipo, accion)
        return current_user
    return checker


def requiere_permiso_sobre_usuario(accion: str):
    """Para rutas por id_usuario: la pestaña sale del rol de esa cuenta."""
    def checker(request: Request,
                current_user: dict = Depends(get_current_user),
                db: Session = Depends(get_db)) -> dict:
        if current_user.get("rol") != "ADMIN":
            return current_user
        from app.modules.users.models import Usuario

        try:
            id_usuario = int(request.path_params.get("id_usuario"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Usuario no válido")
        usuario = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
        if not usuario:
            raise HTTPException(status_code=404, detail="Usuario no encontrado")
        pestana = ROL_A_PESTANA.get(usuario.rol)
        if not pestana:
            raise HTTPException(status_code=403, detail="No puedes modificar esta cuenta")
        exigir_permiso(db, current_user, *pestana, accion)
        return current_user
    return checker


# Sección de `pagina_configuracion` → permiso que hace falta para cambiarla.
SECCIONES_EDITOR_WEB = tuple(CATALOGO["contenido_web"]["info_general"].keys())
PERMISO_DE_SECCION = {
    "seguridad": ("seguridad", "editar"),
    "academico": ("academico", "estructura", "editar"),
}


def ruta_de_seccion(seccion: str):
    if seccion in SECCIONES_EDITOR_WEB:
        return ("contenido_web", "info_general", seccion)
    return PERMISO_DE_SECCION.get(seccion)


def requiere_permiso_configuracion():
    """Para PUT /configuracion/{clave}: el permiso depende de la sección.

    Manda la sección GUARDADA de la clave, no la que llega en la URL: si no,
    bastaría con mandar ?seccion=inicio para cambiar una clave de seguridad
    con el permiso del Editor Web.
    """
    def checker(request: Request,
                current_user: dict = Depends(get_current_user),
                db: Session = Depends(get_db)) -> dict:
        if current_user.get("rol") != "ADMIN":
            return current_user
        from app.modules.pagina_principal.models import PaginaConfiguracion

        clave = request.path_params.get("clave")
        fila = db.query(PaginaConfiguracion).filter(PaginaConfiguracion.clave == clave).first()
        seccion = fila.seccion if fila else request.query_params.get("seccion")
        ruta = ruta_de_seccion(seccion or "")
        if not ruta:
            raise HTTPException(status_code=403,
                                detail="No se puede modificar una sección de configuración desconocida")
        exigir_permiso(db, current_user, *ruta)
        return current_user
    return checker
