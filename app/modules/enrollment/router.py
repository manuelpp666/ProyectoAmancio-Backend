from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_
from typing import List, Optional
from datetime import date
from app.db.database import get_db
from app.core.util.security import require_roles
from app.core.util.permisos import requiere_permiso
from . import models, schemas
from app.core.util.security import get_current_user

# Importamos modelos de alumno para asegurar relaciones si es necesario
from app.modules.users.alumno import models as alumno_models
from app.modules.virtual.traslado import trasladar_entregas
from app.modules.users import models as users_models
from app.modules.academic import models as academic_models
from app.modules.finance import models as finance_models
from app.core.util.errores_bd import avisar_si_falla_la_base
from app.core.util.permisos import (CON_DEUDA, CONDICIONADA, REPITENTES, exigir_permiso, puede,
                                    tiene_permiso)
from sqlalchemy.exc import SQLAlchemyError
from pydantic import BaseModel, Field
import logging
from . import servicio_matricula, deuda_renovacion
from .servicio_matricula import ErrorMatricula
from app.modules.nivelacion import service as nivelacion

logger = logging.getLogger("matricula")


def _permisos_condicion(db: Session, current_user: dict) -> tuple:
    """Cuáles de «Aprobar matrícula condicionada» y «Renovar a quien repite» tiene."""
    return tuple(p for p in (CONDICIONADA, REPITENTES)
                 if puede(db, current_user, "gestion_estudiantes", "renovaciones", p))

# CAMBIO CLAVE: Prefijo "/enrollment" para coincidir con el frontend
router = APIRouter(prefix="/enrollment", tags=["Matrícula"])

# --- CREAR MATRÍCULA ---
@router.post("/matriculas/", response_model=schemas.MatriculaResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles("ADMIN")), Depends(requiere_permiso("academico", "estudiantes", "editar"))])
def crear_matricula(matricula: schemas.MatriculaCreate, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    # 1. Verificar si ya existe matrícula para ese alumno en ese año
    existe = db.query(models.Matricula).filter(
        models.Matricula.id_alumno == matricula.id_alumno,
        models.Matricula.id_anio_escolar == matricula.id_anio_escolar
    ).first()

    if existe:
        raise HTTPException(status_code=400, detail="El alumno ya está matriculado en este año escolar.")

    # 2. Crear
    nueva = models.Matricula(**matricula.model_dump())
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    return nueva

# --- LISTAR MATRÍCULAS (ESTE ES EL QUE FALTABA PARA EL ERROR 404) ---
@router.get("/matriculas/", response_model=List[schemas.MatriculaResponse])
def listar_matriculas(
    anio_id: str = None, 
    grado_id: int = None, 
    seccion_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    Lista las matrículas filtrando por Año y Grado.
    Esencial para la pantalla de 'Asignación de Estudiantes'.
    """
    query = db.query(models.Matricula).join(models.Matricula.alumno).options(
        joinedload(models.Matricula.alumno), # Cargar datos del alumno
        joinedload(models.Matricula.grado),
        joinedload(models.Matricula.seccion)
    ).filter(alumno_models.Alumno.estado_ingreso != "RETIRADO")

    if anio_id:
        query = query.filter(models.Matricula.id_anio_escolar == anio_id)
    
    if grado_id:
        query = query.filter(models.Matricula.id_grado == grado_id)
        
    if seccion_id:
        query = query.filter(models.Matricula.id_seccion == seccion_id)

    return query.all()

# --- ACTUALIZAR MATRÍCULA (Para asignar sección) ---
@router.put("/matriculas/{matricula_id}", response_model=schemas.MatriculaResponse, dependencies=[Depends(require_roles("ADMIN")), Depends(requiere_permiso("academico", "estudiantes", "editar"))])
def actualizar_matricula(
    matricula_id: int, 
    datos: schemas.MatriculaCreate, 
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    matricula = db.query(models.Matricula).filter(models.Matricula.id_matricula == matricula_id).first()
    if not matricula:
        raise HTTPException(status_code=404, detail="Matrícula no encontrada")

    # De dónde viene, antes de pisarlo: hace falta para llevarle sus notas.
    seccion_anterior = matricula.id_seccion

    # Actualizamos campos
    matricula.id_seccion = datos.id_seccion
    # Mantenemos otros datos para evitar inconsistencias
    if datos.id_grado: matricula.id_grado = datos.id_grado

    # Al cambiar de aula se le lleva lo que no viaja solo.
    #
    # Su expediente no necesita nada: notas oficiales, resumen, conducta y
    # asistencia cuelgan de la MATRÍCULA, que no cambia. Lo único que se queda
    # atrás son las calificaciones del aula virtual, porque ahí las notas
    # cuelgan de tareas y cada tarea pertenece a una sección. Sin esto, el
    # docente nuevo veía al alumno con promedio 0,0.
    traslado = None
    if seccion_anterior and seccion_anterior != datos.id_seccion:
        traslado = trasladar_entregas(
            db,
            id_alumno=matricula.id_alumno,
            id_seccion_origen=seccion_anterior,
            id_seccion_destino=datos.id_seccion,
            id_anio_escolar=matricula.id_anio_escolar,
        )

    db.commit()
    db.refresh(matricula)
    if traslado:
        print(f"[TRASLADO] alumno {matricula.id_alumno}: seccion {seccion_anterior} -> "
              f"{datos.id_seccion} · {traslado}")
    return matricula

# --- RENOVACIÓN DE MATRÍCULA (ALUMNO) ---

def _normalizar_nombre_seccion(nombre) -> str:
    """'  amarillo ' y 'Amarillo' son la misma sección para lo que nos importa."""
    return " ".join((nombre or "").split()).strip().lower()


def _heredar_seccion(db: Session, mat_origen, id_anio_destino: str,
                     id_grado_destino: int):
    """La sección del año nuevo que le corresponde por continuidad, o None.

    El colegio mantiene los mismos colores de aula año tras año: quien estuvo en
    1ero Amarillo suele seguir en 2do Amarillo. Antes la renovación dejaba la
    sección vacía y había que asignar a mano a casi seiscientos alumnos, uno por
    uno, arrastrándolos en la pantalla de asignación.

    OJO con lo que NO es esto: las secciones pertenecen a un año concreto, así
    que aquí no se "conserva" la sección anterior —esa fila ni siquiera sirve
    para el año nuevo—. Lo que se busca es la del MISMO NOMBRE dentro del grado
    al que pasa.

    Devuelve None, y la matrícula se queda sin sección para que la asigne un
    administrador, cuando:
      * el alumno no tenía sección el año anterior;
      * el grado nuevo no tiene un aula con ese nombre (p. ej. secundaria usa
        otros colores, o ese año se abrieron menos secciones);
      * el aula existe pero ya está llena. Respetar las vacantes es innegociable:
        colar a un alumno de más en un aula completa es peor que dejar el hueco
        a la vista.
    """
    # La regla vive en servicio_matricula (la usa también la renovación manual).
    return servicio_matricula.heredar_seccion(db, mat_origen, id_anio_destino, id_grado_destino)


def _calcular_siguiente_grado(db: Session, grado_actual: academic_models.Grado):
    """Calcula el grado al que pasaría el alumno el próximo año (o None si egresa)."""
    return servicio_matricula.siguiente_grado(db, grado_actual)


def _info_renovacion(db: Session, id_usuario: int, bloquear: bool = False):
    """Arma toda la información de renovación para un alumno.

    El año destino se busca por tipo y fechas (servicio_matricula.situacion_regular),
    no como «año activo + 1»: el código del año es libre y puede coincidir con
    el del verano, y en diciembre ya no hay año activo aunque sea cuando se
    renueva. `bloquear` toma la fila del alumno para que dos envíos a la vez no
    creen dos solicitudes.
    """
    q = db.query(alumno_models.Alumno).filter(alumno_models.Alumno.id_usuario == id_usuario)
    alumno = (q.with_for_update() if bloquear else q).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")

    sit = servicio_matricula.situacion_regular(db, alumno)
    origen = sit["origen"]
    destino = sit["destino"]
    anio_destino = destino.id_anio_escolar if destino else None

    # Grado destino: la misma regla que usa la aprobación (repite → mismo grado).
    calc = servicio_matricula.calcular_destino(db, alumno.id_alumno, origen)
    # En nivelación, con áreas sin recuperar o si repite, se renueva en el colegio.
    situacion = calc["situacion"]
    solo_en_el_colegio = bool(situacion) and situacion["situacion"] in nivelacion.SOLO_EN_EL_COLEGIO
    requiere_reincorporacion = sit["requiere_reincorporacion"]
    grado_destino = calc["grado"] if origen and not requiere_reincorporacion else None
    egresa = bool(origen and not requiere_reincorporacion and calc["egresa"])

    ya_matriculado_destino = sit["matricula_destino"] is not None

    solicitudes = db.query(models.SolicitudMatricula).filter(
        models.SolicitudMatricula.id_alumno == alumno.id_alumno
    ).order_by(models.SolicitudMatricula.fecha_solicitud.desc()).all()

    solicitud_en_curso = bool(anio_destino) and any(
        s.anio_destino == anio_destino and s.estado in ["PENDIENTE", "APROBADA"]
        for s in solicitudes
    )

    # --- VENTANA DE INSCRIPCIÓN DEL AÑO DESTINO ---
    hoy = date.today()
    inscripcion_estado = servicio_matricula.estado_inscripcion(destino) if destino else "NO_CONFIGURADO"
    inscripciones_abiertas = inscripcion_estado == "ABIERTA"
    fecha_inicio_insc = destino.inicio_inscripcion if destino else None
    fecha_fin_insc = destino.fin_inscripcion if destino else None

    # --- TENER PAGADO TODO EL AÑO (hasta diciembre, aunque no haya vencido) ---
    # Si no se puede revisar no se da por pagado: se corta aquí y la página
    # enseña el error con «Reintentar».
    id_alumno = alumno.id_alumno
    try:
        pagos = deuda_renovacion.revisar_uno(db, id_alumno, sit["anio_origen"], destino)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudieron revisar los pagos del alumno %s para renovar: %s",
                     id_alumno, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudieron revisar tus pagos en este momento. Inténtalo de nuevo en unos minutos.")

    return {
        "alumno": alumno,
        "anio_origen": sit["anio_origen"],
        "matricula": origen,
        "matricula_actual": sit["matricula_actual"],
        "matricula_destino": sit["matricula_destino"],
        "anio_destino": anio_destino,
        "grado_destino": grado_destino,
        "egresa": egresa,
        "repite": bool(origen and calc["repite"]),
        "condicion_academica": calc["evaluacion"],
        "situacion": situacion,
        "solo_en_el_colegio": solo_en_el_colegio,
        "ya_matriculado_destino": ya_matriculado_destino,
        "solicitudes": solicitudes,
        "solicitud_en_curso": solicitud_en_curso,
        "inscripcion_estado": inscripcion_estado,
        "inscripciones_abiertas": inscripciones_abiertas,
        "inscripcion_inicio": fecha_inicio_insc.isoformat() if fecha_inicio_insc else None,
        "inscripcion_fin": fecha_fin_insc.isoformat() if fecha_fin_insc else None,
        "al_dia": pagos["cantidad_vencida"] == 0,
        "deuda_vencida": pagos["total_vencido"],
        "pagos_vencidos": [c for c in pagos["cargos"] if c["vencido"]],
        "pagos": pagos,
        "requiere_reincorporacion": requiere_reincorporacion,
        "motivo_reincorporacion": sit["motivo_reincorporacion"],
        "puede_solicitar": (
            bool(origen) and bool(destino) and bool(grado_destino) and not egresa
            and not ya_matriculado_destino and not solicitud_en_curso
            and inscripciones_abiertas and pagos["completo"] and not requiere_reincorporacion
            and not solo_en_el_colegio
        )
    }


def _recuperacion_del_alumno(situacion: Optional[dict]) -> Optional[dict]:
    """Lo que ve el alumno en Matrícula sobre sus áreas desaprobadas."""
    if not situacion or situacion["situacion"] not in (*nivelacion.SOLO_EN_EL_COLEGIO, nivelacion.RECUPERADO):
        return None
    return {
        "situacion": situacion["situacion"],
        "opcion": situacion["opcion"],
        "anio": situacion["id_anio_escolar"],
        "mensaje": nivelacion.aviso_alumno(situacion),
        "bloquea": situacion["situacion"] in nivelacion.SOLO_EN_EL_COLEGIO,
        "areas": [{"nombre": a["nombre"], "anio": a["anio"] if a["anterior"] else None,
                   "recuperada": a["recuperada"],
                   "cursos": [{"nombre": c["nombre"], "promedio": c["promedio"], "nota": c["nota"],
                               "recuperado": c["recuperado"],
                               "pago": c["pago"] and {k: c["pago"][k] for k in ("estado", "monto", "vence", "vencido")}}
                              for c in a["cursos"]]}
                  for a in situacion["areas"]],
    }


@router.get("/renovacion/{id_usuario}")
@avisar_si_falla_la_base("No se pudo cargar la información de tu matrícula. Inténtalo de nuevo en un momento.")
def obtener_info_renovacion(id_usuario: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN" and current_user.get("id") != id_usuario:
        raise HTTPException(status_code=403, detail="No puedes acceder a esta información")

    info = _info_renovacion(db, id_usuario)
    alumno = info["alumno"]
    matricula = info["matricula_actual"]

    # Ya inscrito para el año que viene: ¿le falta pagar esa matrícula? Hasta
    # que la pague no es ESTUDIANTE de ese año ni tiene sus pensiones.
    por_pagar = None
    if info["matricula_destino"]:
        try:
            cobro = servicio_matricula.cobro_matricula_existente(
                db, alumno.id_alumno, info["matricula_destino"], info["anio_destino"])
        except SQLAlchemyError as e:
            logger.error("No se pudo leer el cobro de matrícula del alumno %s: %s",
                         alumno.id_alumno, str(e).splitlines()[0][:200])
            cobro = None
        if cobro and cobro.estado in ("PENDIENTE", "VENCIDO"):
            por_pagar = {
                "concepto": cobro.concepto,
                "monto": float(cobro.monto_total or 0),
                "fecha_vencimiento": cobro.fecha_vencimiento.isoformat() if cobro.fecha_vencimiento else None,
                "vencido": cobro.estado == "VENCIDO" or bool(cobro.fecha_vencimiento and cobro.fecha_vencimiento < date.today()),
            }

    return {
        "matricula_por_pagar": por_pagar,
        "alumno": {
            "id_alumno": alumno.id_alumno,
            "nombres": alumno.nombres,
            "apellidos": alumno.apellidos,
            "dni": alumno.dni
        },
        "matricula_actual": {
            "id_matricula": matricula.id_matricula,
            "anio": matricula.id_anio_escolar,
            "grado": servicio_matricula.nombre_grado(matricula.grado),
            "seccion": matricula.seccion.nombre if matricula.seccion else "Por asignar",
            "estado": matricula.estado,
            "tipo": matricula.tipo_matricula
        } if matricula else None,
        "anio_destino": info["anio_destino"],
        "grado_destino": info["grado_destino"],
        "egresa": info["egresa"],
        "repite": info["repite"],
        "condicion_academica": info["condicion_academica"],
        # Áreas por recuperar, qué eligió su apoderado y cómo va (None: nada que decir)
        "recuperacion": _recuperacion_del_alumno(info["situacion"]),
        "ya_matriculado_destino": info["ya_matriculado_destino"],
        "puede_solicitar": info["puede_solicitar"],
        "requiere_reincorporacion": info["requiere_reincorporacion"],
        "motivo_reincorporacion": info["motivo_reincorporacion"],
        "inscripcion_estado": info["inscripcion_estado"],
        "inscripciones_abiertas": info["inscripciones_abiertas"],
        "inscripcion_inicio": info["inscripcion_inicio"],
        "inscripcion_fin": info["inscripcion_fin"],
        # Estado de cuenta: la renovación exige tener pagado todo el año que
        # cursa (pagos_completos). al_dia/pagos_vencidos son solo lo vencido.
        "anio_pagos": info["pagos"]["anio"],
        "pagos_completos": info["pagos"]["completo"],
        "pagos_pendientes": info["pagos"]["cargos"],
        "total_pendiente": info["pagos"]["total"],
        "al_dia": info["al_dia"],
        "deuda_vencida": info["deuda_vencida"],
        "pagos_vencidos": info["pagos_vencidos"],
        "solicitudes": [
            schemas.SolicitudMatriculaResponse.model_validate(s) for s in info["solicitudes"]
        ]
    }


@router.post("/renovacion/", response_model=schemas.SolicitudMatriculaResponse, status_code=status.HTTP_201_CREATED)
@avisar_si_falla_la_base("No se pudo completar tu solicitud. Recarga la página para ver cómo quedó antes de volver a intentarlo.")
def solicitar_renovacion(data: schemas.SolicitudMatriculaCreate, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ALUMNO" or current_user.get("id") != data.id_usuario:
        raise HTTPException(status_code=403, detail="Solo el propio alumno puede solicitar su renovación")

    info = _info_renovacion(db, data.id_usuario, bloquear=True)

    if info.get("requiere_reincorporacion"):
        raise HTTPException(
            status_code=400,
            detail=info.get("motivo_reincorporacion") or "Tu situación académica requiere un proceso de reincorporación asistido por Administración."
        )

    if not info["matricula"]:
        raise HTTPException(status_code=400, detail="No tienes una matrícula regular desde la cual renovar.")
    if not info["anio_destino"]:
        raise HTTPException(status_code=400, detail="El colegio aún no ha creado el próximo año académico regular.")
    if info["egresa"]:
        raise HTTPException(status_code=400, detail="Estás culminando el último grado, no aplica renovación de matrícula")
    if info["ya_matriculado_destino"]:
        raise HTTPException(status_code=400, detail=f"Ya tienes matrícula registrada para el año {info['anio_destino']}")
    if info["solicitud_en_curso"]:
        raise HTTPException(status_code=409, detail=f"Ya tienes una solicitud de renovación en curso para el año {info['anio_destino']}.")
    if info["solo_en_el_colegio"]:
        raise HTTPException(status_code=409, detail=nivelacion.aviso_alumno(info["situacion"]))
    if not info["inscripciones_abiertas"]:
        if info["inscripcion_estado"] == "PROXIMAMENTE":
            raise HTTPException(status_code=400, detail="Las inscripciones para el próximo año aún no están abiertas")
        elif info["inscripcion_estado"] == "CERRADA":
            raise HTTPException(status_code=400, detail="El periodo de inscripciones para el próximo año ya cerró")
        else:
            raise HTTPException(status_code=400, detail="Las inscripciones del próximo año aún no han sido habilitadas por el colegio")
    if not info["pagos"]["completo"]:
        raise HTTPException(status_code=400, detail=deuda_renovacion.mensaje_alumno(info["pagos"]))
    if not info["puede_solicitar"]:
        raise HTTPException(status_code=400, detail="No es posible registrar tu solicitud de renovación en este momento")

    nueva = models.SolicitudMatricula(
        id_alumno=info["alumno"].id_alumno,
        id_anio_escolar_origen=info["matricula"].id_anio_escolar,
        anio_destino=info["anio_destino"],
        grado_destino=info["grado_destino"],
        comentario=(data.comentario or "").strip()[:500] or None,
        estado="PENDIENTE"
    )
    db.add(nueva)
    try:
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo registrar la solicitud de renovación del usuario %s: %s",
                     data.id_usuario, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudo registrar tu solicitud. Inténtalo de nuevo en unos minutos.")
    db.refresh(nueva)
    return nueva


# --- GESTIÓN DE RENOVACIONES (ADMIN) ---

@router.get("/renovacion-solicitudes/")
@avisar_si_falla_la_base("No se pudieron cargar las solicitudes de renovación. Inténtalo de nuevo en un momento.")
def listar_solicitudes_renovacion(
    estado: Optional[str] = None,
    anio_destino: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Lista todas las solicitudes de renovación de matrícula para el panel de administración."""
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No tienes permisos para ver esta información")

    query = db.query(models.SolicitudMatricula).options(
        joinedload(models.SolicitudMatricula.alumno)
    )
    if estado:
        query = query.filter(models.SolicitudMatricula.estado == estado)
    if anio_destino:
        query = query.filter(models.SolicitudMatricula.anio_destino == anio_destino)

    solicitudes = query.order_by(models.SolicitudMatricula.fecha_solicitud.desc()).all()

    # Grado con el que quedó matriculado cada uno en su año destino: de ahí sale
    # el nivel (primaria o secundaria) de las solicitudes ya aprobadas.
    matriculas_destino = {}
    if solicitudes:
        matriculas_destino = {
            (m.id_alumno, m.id_anio_escolar): m.grado for m in
            db.query(models.Matricula).options(joinedload(models.Matricula.grado)).filter(
                models.Matricula.id_alumno.in_({s.id_alumno for s in solicitudes}),
                models.Matricula.id_anio_escolar.in_({s.anio_destino for s in solicitudes})).all()}

    resultado = []
    for s in solicitudes:
        alumno = s.alumno
        # Grado y sección actuales (del año de origen)
        grado_actual = None
        if s.id_anio_escolar_origen and alumno:
            mat_origen = db.query(models.Matricula).options(
                joinedload(models.Matricula.grado)
            ).filter(
                models.Matricula.id_alumno == alumno.id_alumno,
                models.Matricula.id_anio_escolar == s.id_anio_escolar_origen
            ).first()
            if mat_origen and mat_origen.grado:
                grado_actual = mat_origen.grado

        resultado.append({
            "id_solicitud_matricula": s.id_solicitud_matricula,
            "id_alumno": s.id_alumno,
            "alumno_nombre": f"{alumno.nombres} {alumno.apellidos}" if alumno else "—",
            "alumno_nombres": alumno.nombres if alumno else None,
            "alumno_apellidos": alumno.apellidos if alumno else None,
            "alumno_dni": alumno.dni if alumno else None,
            "anio_origen": s.id_anio_escolar_origen,
            "anio_destino": s.anio_destino,
            "grado_actual": servicio_matricula.nombre_grado(grado_actual),
            "grado_destino": servicio_matricula.grado_destino_de(
                db, s.grado_destino, grado_actual,
                matriculas_destino.get((s.id_alumno, s.anio_destino)) if s.estado == "APROBADA" else None),
            "comentario": s.comentario,
            "estado": s.estado,
            "respuesta_admin": s.respuesta_admin,
            "fecha_solicitud": s.fecha_solicitud.isoformat() if s.fecha_solicitud else None,
            "pagos": None,
            "situacion": None,
        })

    # Lo que le falta pagar a cada alumno, solo en las que están por decidir.
    # Si falla, la lista se enseña igual y la pantalla avisa de que no se sabe.
    pendientes = [f for f in resultado if f["estado"] == "PENDIENTE"]
    if pendientes:
        try:
            anios = {a.id_anio_escolar: a for a in db.query(academic_models.AnioEscolar).all()}
            # Por año de origen: un alumno podría tener dos solicitudes abiertas
            # de años distintos.
            por_anios = {}
            for f in pendientes:
                por_anios.setdefault((f["anio_origen"], f["anio_destino"]), []).append(f)
            for (origen, destino), filas in por_anios.items():
                revisados = deuda_renovacion.revisar(
                    db, {f["id_alumno"]: anios.get(origen) for f in filas},
                    {f["id_alumno"]: anios.get(destino) for f in filas})
                for f in filas:
                    f["pagos"] = revisados[f["id_alumno"]]
            # Quien está en nivelación, no recuperó o repite no se aprueba
            # desde aquí: la pantalla lo dice antes de intentarlo.
            por_origen = {}
            for f in pendientes:
                por_origen.setdefault(f["anio_origen"], []).append(f)
            for origen, filas in por_origen.items():
                suyas = nivelacion.situaciones(db, origen, [f["id_alumno"] for f in filas]) if origen else {}
                for f in filas:
                    s = suyas.get(f["id_alumno"])
                    if s and s["situacion"] in nivelacion.SOLO_EN_EL_COLEGIO:
                        f["situacion"] = {"codigo": s["situacion"], "areas": nivelacion.texto_areas(s)}
        except SQLAlchemyError as e:
            db.rollback()
            logger.error("No se pudieron revisar los pagos de las solicitudes de renovación: %s",
                         str(e).splitlines()[0][:200])
            for f in pendientes:
                f["pagos"] = {"error": True}
    return resultado


@router.patch("/renovacion-solicitudes/{id_solicitud}/decidir", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "renovaciones", "editar"))])
@avisar_si_falla_la_base("No se pudo completar la operación. Recarga la página para ver cómo quedó antes de volver a intentarlo.")
def decidir_solicitud_renovacion(
    id_solicitud: int,
    decision: schemas.DecisionRenovacion,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """El administrador aprueba o rechaza una solicitud de renovación.

    Al aprobar se crea la matrícula del año destino: el grado se calcula solo
    (el siguiente, o el mismo si repite) y el aula se hereda por continuidad,
    buscando la del mismo nombre en ese grado. Si no existe o está llena, la
    matrícula queda sin sección y se asigna en 'Asignar Estudiante'."""
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No tienes permisos para esta acción")

    # Bloqueada: dos administradores aprobando a la vez no crean dos matrículas
    # ni dos cobros (el segundo la ve ya APROBADA).
    solicitud = db.query(models.SolicitudMatricula).filter(
        models.SolicitudMatricula.id_solicitud_matricula == id_solicitud
    ).with_for_update().first()
    if not solicitud:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")

    if solicitud.estado != "PENDIENTE":
        raise HTTPException(status_code=400, detail=f"La solicitud ya fue {solicitud.estado.lower()}")

    if not decision.aprobado:
        solicitud.estado = "RECHAZADA"
        solicitud.respuesta_admin = decision.respuesta_admin or "Solicitud rechazada por la administración."
        db.commit()
        db.refresh(solicitud)
        return {"mensaje": "Solicitud rechazada", "estado": solicitud.estado}

    # --- APROBAR: crear matrícula en el año destino ---
    # 1. Verificar que el año destino exista (debe existir si se abrió la inscripción)
    anio_destino_obj = db.query(academic_models.AnioEscolar).filter(
        academic_models.AnioEscolar.id_anio_escolar == solicitud.anio_destino
    ).first()
    if not anio_destino_obj:
        raise HTTPException(
            status_code=400,
            detail=f"El año escolar {solicitud.anio_destino} no existe. Créalo antes de aprobar la renovación."
        )
    # Ni de verano ni ya terminado: ahí no cabe una matrícula regular (el año
    # destino se calcula como «activo + 1» y puede coincidir con el de verano).
    try:
        servicio_matricula.validar_anio(db, solicitud.anio_destino)
    except ErrorMatricula as e:
        raise HTTPException(status_code=e.status,
                            detail=e.mensaje + " No se puede aprobar esta solicitud: usa «Renovar manualmente» "
                                               "y elige el año regular correcto.")

    # 2. Evitar duplicar matrícula
    ya_existe = db.query(models.Matricula).filter(
        models.Matricula.id_alumno == solicitud.id_alumno,
        models.Matricula.id_anio_escolar == solicitud.anio_destino
    ).first()

    if not ya_existe:
        # 3. Calcular el grado destino a partir de la matrícula de origen
        mat_origen = db.query(models.Matricula).options(
            joinedload(models.Matricula.grado)
        ).filter(
            models.Matricula.id_alumno == solicitud.id_alumno,
            models.Matricula.id_anio_escolar == solicitud.id_anio_escolar_origen
        ).first()

        # Grado y condición: la misma regla que la renovación manual
        # (servicio_matricula.calcular_destino): repite → mismo grado; si no,
        # el siguiente.
        destino_calc = servicio_matricula.calcular_destino(db, solicitud.id_alumno, mat_origen)
        id_grado_destino = destino_calc["id_grado"]
        tipo_matricula = destino_calc["tipo_matricula"]
        condicion_nueva = destino_calc["condicion"]

        if not id_grado_destino:
            raise HTTPException(
                status_code=400,
                detail="No se pudo determinar el grado destino del alumno."
            )

        # En nivelación todavía no puede; condicionado o repitente, solo a mano
        # y con su permiso. Pudo enviar la solicitud antes de esta regla.
        situacion = destino_calc["situacion"]
        if situacion and situacion["situacion"] in nivelacion.SOLO_EN_EL_COLEGIO:
            db.rollback()
            if situacion["situacion"] == nivelacion.EN_NIVELACION:
                motivo = "No se puede aprobar todavía. " + nivelacion.motivo_en_nivelacion(situacion)
            elif situacion["situacion"] == nivelacion.REPITE:
                motivo = ("El alumno repite de año por desaprobar 4 o más áreas: solo se acepta desde «Renovar "
                          "manualmente», con el permiso «Renovar a quien repite».")
            else:
                motivo = (f"Le quedó sin recuperar {nivelacion.texto_areas(situacion)}: solo puede pasar con "
                          "matrícula condicionada, desde «Renovar manualmente» y con el permiso «Aprobar "
                          "matrícula condicionada».")
            raise HTTPException(status_code=409, detail={
                "codigo": "SITUACION_SOLO_MANUAL", "mensaje": motivo,
                "situacion": {"codigo": situacion["situacion"], "areas": nivelacion.texto_areas(situacion)},
            })

        # Pagos del año de origen: pudo enviar la solicitud antes de esta regla,
        # habérsele creado un cargo después o extornado un pago. Con deuda solo
        # se renueva a mano, que tiene su propio permiso.
        anio_origen_obj = db.query(academic_models.AnioEscolar).filter(
            academic_models.AnioEscolar.id_anio_escolar == solicitud.id_anio_escolar_origen
        ).first() if solicitud.id_anio_escolar_origen else None
        try:
            pagos = deuda_renovacion.revisar_uno(db, solicitud.id_alumno, anio_origen_obj, anio_destino_obj)
        except SQLAlchemyError as e:
            db.rollback()
            logger.error("No se pudieron revisar los pagos al aprobar la renovación %s: %s",
                         id_solicitud, str(e).splitlines()[0][:200])
            raise HTTPException(status_code=503,
                                detail="No se pudieron revisar los pagos del alumno. No se cambió nada; inténtalo de nuevo.")
        if not pagos["completo"]:
            db.rollback()
            raise HTTPException(status_code=409, detail={
                "codigo": "DEUDA_SOLO_MANUAL",
                "mensaje": (f"El alumno tiene {deuda_renovacion.resumen(pagos)}. Con deuda no se puede aprobar "
                            "la solicitud: solo se acepta desde «Renovar manualmente»."),
                "pagos": pagos,
            })

        # Se le intenta dar el aula del mismo color en su grado nuevo. Si no
        # existe o está llena, queda en None y la asigna un administrador desde
        # 'Asignar Estudiante', igual que antes.
        id_seccion_destino = _heredar_seccion(
            db, mat_origen, solicitud.anio_destino, id_grado_destino
        )

        nueva_matricula = models.Matricula(
            id_anio_escolar=solicitud.anio_destino,
            id_alumno=solicitud.id_alumno,
            id_seccion=id_seccion_destino,
            id_grado=id_grado_destino,
            estado="MATRICULADO",
            tipo_matricula=tipo_matricula,
            condicion=condicion_nueva
        )
        db.add(nueva_matricula)

        # Cobro de matrícula del año nuevo, atado a esta matrícula: al pagarlo
        # se generan sus pensiones. Si falta la plantilla no se aprueba nada.
        alumno_sol = db.query(alumno_models.Alumno).filter(
            alumno_models.Alumno.id_alumno == solicitud.id_alumno).first()
        try:
            cobro, _ = servicio_matricula.crear_cobro_renovacion(db, alumno_sol, nueva_matricula, anio_destino_obj)
        except ErrorMatricula as e:
            db.rollback()
            raise HTTPException(status_code=e.status, detail=e.mensaje)
        except SQLAlchemyError as e:
            db.rollback()
            logger.error("No se pudo crear el cobro al aprobar la renovación %s: %s",
                         id_solicitud, str(e).splitlines()[0][:200])
            raise HTTPException(status_code=503,
                                detail="No se pudo guardar la aprobación. No se cambió nada; inténtalo de nuevo.")
        mensaje = ("Solicitud aprobada y matrícula registrada. Está exonerado de pagos: no se le generó cobro."
                   if cobro is None else
                   "Solicitud aprobada y matrícula registrada. Ya tenía pagada la matrícula de ese año."
                   if cobro.estado == "PAGADO" else
                   "Solicitud aprobada, matrícula registrada y cobro de matrícula generado")
    else:
        mensaje = "Solicitud aprobada (ya tenía matrícula en ese año)"

    solicitud.estado = "APROBADA"
    solicitud.respuesta_admin = decision.respuesta_admin or "Renovación aprobada. Tu matrícula para el próximo año fue registrada."
    try:
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo aprobar la renovación %s: %s", id_solicitud, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudo guardar la aprobación. No se cambió nada; inténtalo de nuevo.")
    db.refresh(solicitud)
    return {"mensaje": mensaje, "estado": solicitud.estado}


class DeshacerRenovacionRequest(BaseModel):
    # True: la solicitud queda RECHAZADA (el alumno ve el motivo y puede volver
    # a pedirla). False: vuelve a PENDIENTE, para decidirla otra vez.
    rechazar: bool = True
    motivo: Optional[str] = Field(None, max_length=500)


@router.get("/renovacion-solicitudes/{id_solicitud}/deshacer",
            dependencies=[Depends(requiere_permiso("gestion_estudiantes", "renovaciones", "eliminar"))])
def vista_previa_deshacer(id_solicitud: int, db: Session = Depends(get_db),
                          current_user: dict = Depends(require_roles("ADMIN"))):
    """Lo que se borraría al deshacer esa renovación, o por qué no se puede. No escribe nada."""
    try:
        return servicio_matricula.serializar_deshacer(servicio_matricula.analizar_deshacer(db, id_solicitud))
    except ErrorMatricula as e:
        raise _http(e)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo revisar la renovación %s para deshacerla: %s",
                     id_solicitud, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503, detail="No se pudo revisar la renovación. Inténtalo de nuevo.")


@router.post("/renovacion-solicitudes/{id_solicitud}/deshacer",
             dependencies=[Depends(requiere_permiso("gestion_estudiantes", "renovaciones", "eliminar"))])
def deshacer_renovacion(id_solicitud: int, datos: DeshacerRenovacionRequest,
                        db: Session = Depends(get_db),
                        current_user: dict = Depends(require_roles("ADMIN"))):
    """Deshace una renovación aprobada por error: borra la matrícula del año
    destino y sus cobros sin pagar, todo junto o nada."""
    from app.modules.finance import ajustes

    if datos.rechazar and datos.motivo is not None and not datos.motivo.strip():
        datos.motivo = None
    try:
        hecho = servicio_matricula.deshacer_renovacion(db, id_solicitud, datos.rechazar, datos.motivo)
        db.commit()
    except ErrorMatricula as e:
        db.rollback()
        raise _http(e)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo deshacer la renovación %s: %s", id_solicitud, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudo deshacer la renovación. No se cambió nada; inténtalo de nuevo.")

    logger.info("Renovación %s deshecha por el usuario %s: %s, %s matrícula(s) y %s cobro(s) borrados; "
                "solicitud %s", id_solicitud, current_user.get("id"), hecho["alumno"],
                hecho["matriculas"], len(hecho["cobros"]), hecho["estado_solicitud"])
    # Cada cobro borrado sale del archivo del BCP: que quede constancia, como
    # cuando se borra una cuota en Caja. Nunca lanza.
    ajustes.anotar(*(ajustes.apunte("ELIMINACION", c, {}, usuario=current_user,
                                    detalle=f"Cobro eliminado al deshacer la renovación de matrícula "
                                            f"{hecho['anio']}") for c in hecho["cobros"]))

    partes = [f"Se deshizo la renovación de {hecho['alumno']} para {hecho['anio']}"]
    if hecho["cobros"]:
        partes.append(f"se eliminó{'n' if len(hecho['cobros']) > 1 else ''} "
                      f"{len(hecho['cobros'])} cobro{'s' if len(hecho['cobros']) > 1 else ''} sin pagar")
    if hecho["cambio_estado"]:
        partes.append(f"el alumno volvió a {hecho['estado_alumno']}")
    mensaje = ", ".join(partes) + (". La solicitud quedó rechazada." if hecho["estado_solicitud"] == "RECHAZADA"
                                   else ". La solicitud volvió a pendiente.")
    return {"mensaje": mensaje, "estado": hecho["estado_solicitud"]}


# --- EXONERACIONES ---
@router.post("/exoneracion/", response_model=schemas.ExoneracionResponse, dependencies=[Depends(require_roles("ADMIN")), Depends(requiere_permiso("academico", "estudiantes", "editar"))])
def crear_exoneracion(exoneracion: schemas.ExoneracionCreate, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    nueva = models.Exoneracion(**exoneracion.model_dump())
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    return nueva


# --- CONTROL Y RETIRO DE NO RENOVADOS (ADMIN) ---

@router.get("/no-renovados/")
@avisar_si_falla_la_base("No se pudo cargar la lista de alumnos sin renovar. Inténtalo de nuevo en un momento.")
def listar_no_renovados(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    Lista los alumnos (ESTUDIANTE o SIN MATRICULA) que no se matricularon en el año regular
    siguiente al suyo (excluye a los que egresan).

    Los años se buscan por tipo y fechas, no por «año activo ± 1»: el código del
    año es libre (puede ser «2027-1» o coincidir con el del verano) y en
    diciembre ya no hay año activo. «Año en curso» es el último REGULAR que ya
    empezó, aunque haya terminado.
    """
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No tienes permisos para ver esta información")

    hoy = date.today()
    AE = academic_models.AnioEscolar
    anio_actual = (db.query(AE)
                   .filter(AE.tipo == "REGULAR", AE.fecha_inicio.isnot(None), AE.fecha_inicio <= hoy)
                   .order_by(AE.fecha_inicio.desc()).first())
    if not anio_actual:
        return {
            "anio_activo": None,
            "anio_destino": None,
            "inscripcion_estado": "NO_CONFIGURADO",
            "fin_inscripcion": None,
            "total_no_renovados": 0,
            "mensaje": "No hay ningún año regular registrado.",
            "alumnos": []
        }

    anio_siguiente = servicio_matricula.proximo_anio_regular(db, anio_actual)
    anio_anterior = (db.query(AE)
                     .filter(AE.tipo == "REGULAR", AE.fecha_inicio < anio_actual.fecha_inicio)
                     .order_by(AE.fecha_inicio.desc()).first())

    inscripcion_estado = (servicio_matricula.estado_inscripcion(anio_siguiente)
                          if anio_siguiente else "NO_CONFIGURADO")
    fin_inscripcion = (anio_siguiente.fin_inscripcion.isoformat()
                       if anio_siguiente and anio_siguiente.fin_inscripcion else None)
    id_siguiente = anio_siguiente.id_anio_escolar if anio_siguiente else None

    if inscripcion_estado == "CERRADA":
        # CASO 1: cerró la inscripción del año siguiente: quiénes del año en
        # curso no se matricularon.
        origen, destino = anio_actual, anio_siguiente
        mensaje = (f"Periodo de renovación para {destino.id_anio_escolar} cerrado el {fin_inscripcion}. "
                   "Los siguientes estudiantes no registraron matrícula.")
    elif anio_anterior and db.query(models.Matricula).filter(
            models.Matricula.id_anio_escolar == anio_anterior.id_anio_escolar).first():
        # CASO 2: rezagados del año anterior que no se matricularon en el año en curso.
        origen, destino = anio_anterior, anio_actual
        mensaje = (f"Alumnos matriculados en {anio_anterior.id_anio_escolar} que no registraron matrícula "
                   f"para el año {anio_actual.id_anio_escolar}.")
    else:
        # CASO 3: la inscripción del año siguiente no existe, está abierta o por
        # abrir: nadie se marca como no renovado antes de tiempo.
        return {
            "anio_activo": anio_actual.id_anio_escolar,
            "anio_destino": id_siguiente,
            "inscripcion_estado": inscripcion_estado,
            "fin_inscripcion": fin_inscripcion,
            "total_no_renovados": 0,
            "mensaje": (
                f"El periodo de inscripciones para {id_siguiente or 'el próximo año'} se encuentra '{inscripcion_estado}'. "
                "Los estudiantes activos continúan cursando sus clases normalmente hasta que venza el plazo de renovación."
            ),
            "alumnos": []
        }

    # 1. Matrículas del año origen de alumnos que siguen en el colegio
    matriculas_origen = (
        db.query(models.Matricula)
        .options(
            joinedload(models.Matricula.alumno).joinedload(alumno_models.Alumno.usuario),
            joinedload(models.Matricula.grado),
            joinedload(models.Matricula.seccion),
        )
        .join(alumno_models.Alumno, alumno_models.Alumno.id_alumno == models.Matricula.id_alumno)
        .filter(
            models.Matricula.id_anio_escolar == origen.id_anio_escolar,
            alumno_models.Alumno.estado_ingreso.in_(("ESTUDIANTE", "SIN MATRICULA"))
        )
        .all()
    )

    # 2. Quien tenga matrícula en CUALQUIER año regular posterior al origen ya
    # renovó (aunque no sea justo el siguiente): esta lista alimenta el retiro
    # masivo, así que ante la duda el alumno no entra.
    ids_con_matricula_posterior = {
        fila.id_alumno for fila in db.query(models.Matricula.id_alumno)
        .join(AE, AE.id_anio_escolar == models.Matricula.id_anio_escolar)
        .filter(AE.tipo == "REGULAR", AE.fecha_inicio > origen.fecha_inicio)
        .all()
    }

    # Los que repiten el último grado no egresan. Una sola consulta para todos.
    from app.modules.verano.models import EvaluacionFinal
    repiten = {i for (i,) in db.query(EvaluacionFinal.id_alumno).filter(
        EvaluacionFinal.id_anio_escolar == origen.id_anio_escolar,
        EvaluacionFinal.resultado == nivelacion.REPITE).all()}
    alumnos_no_renovados = []
    for m in matriculas_origen:
        alumno = m.alumno
        if not alumno or alumno.id_alumno in ids_con_matricula_posterior:
            continue

        # Egresa (terminó el último grado), salvo que repita: no es «no renovado».
        if m.grado and alumno.id_alumno not in repiten and _calcular_siguiente_grado(db, m.grado) is None:
            continue

        alumnos_no_renovados.append({
            "id_alumno": alumno.id_alumno,
            "id_matricula": m.id_matricula,
            "dni": alumno.dni or "—",
            "nombres": alumno.nombres or "",
            "apellidos": alumno.apellidos or "",
            "nombre_completo": f"{alumno.apellidos or ''}, {alumno.nombres or ''}".strip(),
            "grado_actual": m.grado.nombre if m.grado else "—",
            "seccion_actual": m.seccion.nombre if m.seccion else "—",
            "anio_origen": origen.id_anio_escolar,
            "anio_destino": destino.id_anio_escolar,
            "tiene_usuario": alumno.id_usuario is not None,
        })

    alumnos_no_renovados.sort(key=lambda a: a["nombre_completo"])

    return {
        "anio_activo": anio_actual.id_anio_escolar,
        "anio_destino": destino.id_anio_escolar,
        "anio_origen": origen.id_anio_escolar,
        "inscripcion_estado": inscripcion_estado,
        "fin_inscripcion": fin_inscripcion,
        "total_no_renovados": len(alumnos_no_renovados),
        "mensaje": mensaje,
        "alumnos": alumnos_no_renovados
    }


@router.post("/procesar-no-renovados/", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "renovaciones", "editar"))])
def procesar_retiro_no_renovados(
    payload: Optional[dict] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    Procesa el retiro de los alumnos no renovados:
    - Marca su estado_ingreso como 'RETIRADO'
    - Desactiva su cuenta de usuario
    - Elimina pagos pendientes no vencidos
    """
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No tienes permisos para esta operación")

    ids_alumnos_solicitados = (payload or {}).get("ids_alumnos")

    # Obtener el listado de no renovados
    data_no_renovados = listar_no_renovados(db=db, current_user=current_user)
    lista_candidatos = data_no_renovados.get("alumnos", [])

    if ids_alumnos_solicitados:
        ids_set = set(ids_alumnos_solicitados)
        candidatos_a_procesar = [a for a in lista_candidatos if a["id_alumno"] in ids_set]
    else:
        candidatos_a_procesar = lista_candidatos

    if not candidatos_a_procesar:
        return {
            "message": "No hay alumnos pendientes por procesar",
            "procesados": 0
        }

    ids_a_retirar = [a["id_alumno"] for a in candidatos_a_procesar]
    hoy = date.today()

    alumnos_db = db.query(alumno_models.Alumno).filter(alumno_models.Alumno.id_alumno.in_(ids_a_retirar)).all()
    
    # 1. Eliminar pagos pendientes no vencidos de estos alumnos
    db.query(finance_models.Pago).filter(
        finance_models.Pago.id_alumno.in_(ids_a_retirar),
        finance_models.Pago.estado == "PENDIENTE",
        or_(
            finance_models.Pago.fecha_vencimiento >= hoy,
            finance_models.Pago.fecha_vencimiento.is_(None)
        )
    ).delete(synchronize_session=False)

    # 2. Desactivar usuarios y cambiar estado a RETIRADO
    for al in alumnos_db:
        al.estado_ingreso = "RETIRADO"
        if al.id_usuario:
            usuario = db.query(users_models.Usuario).filter(users_models.Usuario.id_usuario == al.id_usuario).first()
            if usuario:
                usuario.activo = False

    try:
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo procesar el retiro de no renovados: %s", str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudo procesar el retiro. No se cambió nada; inténtalo de nuevo.")

    return {
        "message": f"Se procesó el retiro de {len(alumnos_db)} estudiante(s) no renovados exitosamente.",
        "procesados": len(alumnos_db),
        "ids_procesados": ids_a_retirar
    }


# ---------------------------------------------------------------------------
# INSCRIPCIÓN EN UN AÑO ELEGIDO Y RENOVACIÓN MANUAL (PANEL)
# ---------------------------------------------------------------------------
# La lógica está en servicio_matricula.py. Aquí solo permisos, transacción y
# traducción de errores.

def _exigir_alguno(db: Session, current_user: dict, *rutas: tuple) -> None:
    """403 si el ADMIN no puede entrar a ninguna de esas pestañas."""
    from app.modules.personal.models import Administrador
    admin = db.query(Administrador).filter(Administrador.id_usuario == current_user.get("id")).first()
    if not admin or not any(tiene_permiso(admin.permisos, *r) for r in rutas):
        raise HTTPException(status_code=403,
                            detail="No tienes permiso para inscribir ni renovar estudiantes.")


def _http(e: ErrorMatricula) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.detalle())


@router.get("/opciones-inscripcion")
@avisar_si_falla_la_base("No se pudieron cargar los años y secciones. Inténtalo de nuevo en un momento.")
def opciones_inscripcion(
    id_anio: Optional[str] = None,
    id_grado: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Años en los que se puede inscribir, el sugerido, y —si se indica año y
    grado— sus secciones con cupo y los cobros que se generarían."""
    _exigir_alguno(db, current_user, ("gestion_estudiantes", "estudiantes"),
                   ("gestion_estudiantes", "renovaciones"), ("gestion_estudiantes", "postulantes"))
    anios = servicio_matricula.anios_inscribibles(db)
    abierto = servicio_matricula.anio_con_inscripcion_abierta(db)
    salida = {
        "anios": [servicio_matricula.serializar_anio(a) for a in anios],
        "anio_sugerido": servicio_matricula.anio_sugerido(anios),
        # En el que se inscribe a los postulantes al admitirlos (None: ninguno abierto)
        "anio_admision": abierto.id_anio_escolar if abierto else None,
        "secciones": [],
        "cobros": [],
        "aviso_cobros": None,
    }
    if id_anio:
        try:
            anio = servicio_matricula.validar_anio(db, id_anio)
            if id_grado:
                servicio_matricula.validar_grado(db, id_grado)
                salida["secciones"] = servicio_matricula.secciones_del_grado(db, anio.id_anio_escolar, id_grado)
        except ErrorMatricula as e:
            raise _http(e)
        try:
            salida["cobros"] = servicio_matricula.vista_cobros(db, anio)
        except ErrorMatricula as e:
            salida["aviso_cobros"] = e.mensaje
    return salida


@router.get("/renovacion-manual/vista-previa")
@avisar_si_falla_la_base("No se pudieron revisar los datos y pagos del alumno. Inténtalo de nuevo en un momento.")
def vista_previa_renovacion_manual(
    id_alumno: int,
    id_anio_destino: str,
    id_grado: Optional[int] = None,
    id_seccion: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Lo que pasaría al renovar: grado, condición, sección, deuda y avisos.
    No escribe nada."""
    exigir_permiso(db, current_user, "gestion_estudiantes", "renovaciones")
    try:
        analisis = servicio_matricula.analizar_renovacion(db, id_alumno, id_anio_destino, id_grado, id_seccion)
    except ErrorMatricula as e:
        raise _http(e)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo preparar la renovación del alumno %s: %s",
                     id_alumno, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudieron revisar los datos y pagos del alumno. Inténtalo de nuevo.")
    return {
        **servicio_matricula.serializar_analisis(analisis),
        # Lo dice el servidor y no la copia de permisos de la pantalla, que
        # puede ser de antes de que se los cambiaran.
        "puede_con_deuda": puede(db, current_user, "gestion_estudiantes", "renovaciones", CON_DEUDA),
        # True si no hace falta ningún permiso, o si tiene el que hace falta.
        "puede_condicion": (not analisis["permiso_condicion"]
                            or analisis["permiso_condicion"] in _permisos_condicion(db, current_user)),
    }


class RenovacionManualRequest(BaseModel):
    id_alumno: int
    id_anio_destino: str = Field(..., min_length=1, max_length=6)
    # Opcionales: sin ellos se usan el grado calculado y la sección heredada.
    id_grado: Optional[int] = None
    id_seccion: Optional[int] = None
    # Si le faltan pagos hay que confirmarlo (409 DEUDA_POR_CONFIRMAR si no) y
    # tener el permiso «Renovar con deuda» (403 DEUDA_SIN_PERMISO si no).
    confirmar_deuda: bool = False
    # Igual si quedará condicionada o repite (CONDICION_POR_CONFIRMAR / _SIN_PERMISO).
    confirmar_condicion: bool = False
    comentario: Optional[str] = Field(None, max_length=500)


@router.post("/renovacion-manual", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(requiere_permiso("gestion_estudiantes", "renovaciones", "agregar"))])
def renovar_matricula_manual(
    datos: RenovacionManualRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Renueva la matrícula de un alumno sin que la pida, en el año elegido.

    No depende de las fechas de inscripción. Crea la matrícula y deja la
    renovación como APROBADA (aprobando la pendiente si la había), todo en una
    sola transacción.
    """
    try:
        resultado = servicio_matricula.renovar(
            db, datos.id_alumno, datos.id_anio_destino, datos.id_grado, datos.id_seccion,
            datos.confirmar_deuda, datos.comentario,
            puede_con_deuda=puede(db, current_user, "gestion_estudiantes", "renovaciones", CON_DEUDA),
            permisos_condicion=_permisos_condicion(db, current_user),
            confirmar_condicion=datos.confirmar_condicion)
        db.commit()
    except ErrorMatricula as e:
        db.rollback()
        raise _http(e)
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo renovar la matrícula del alumno %s: %s",
                     datos.id_alumno, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503,
                            detail="No se pudo guardar la renovación. No se cambió nada; inténtalo de nuevo.")

    logger.info("Renovación manual por el usuario %s: alumno %s → %s, %s%s",
                current_user.get("id"), datos.id_alumno, resultado["anio"], resultado["grado"],
                f" CON DEUDA: {deuda_renovacion.resumen(resultado['deuda'])}"
                if not resultado["deuda"]["completo"] else "")
    return {
        "mensaje": (f"{resultado['alumno']} quedó matriculado en {resultado['anio']}, "
                    f"{resultado['grado']}" + (f" «{resultado['seccion']}»" if resultado["seccion"] else
                                                " (sin sección)") + ". "
                    + ("Está exonerado de pagos: no se le generó cobro." if not resultado["cobro"]
                       else "Se generó su cobro de matrícula." if resultado["cobro"]["nuevo"]
                       else "Ya tenía su cobro de matrícula de ese año; no se duplicó.")),
        **resultado,
    }
