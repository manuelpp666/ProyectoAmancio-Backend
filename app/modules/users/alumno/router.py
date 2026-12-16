import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload
from typing import List
from datetime import date, datetime
from app.db.database import get_db
from app.core.util.permisos import exigir_permiso, requiere_permiso
from app.modules.users.models import Usuario 
from app.modules.users.relacion_familiar.models import RelacionFamiliar
from app.modules.users import models as al_models
from app.modules.users.familiar.models import Familiar
from app.modules.users.familiar import schemas as familiar_schemas
from app.modules.users.familiar import services as familiar_services
from app.modules.academic.models import Grado, Seccion
from app.modules.users.alumno import estados
from app.modules.finance import exoneracion_pago
from app.modules.finance import models as finance_models
from app.core.util.security import get_current_user
from app.core.util.password import get_password_hash
from app.core.util.usuarios import generar_username
from app.core.util import busqueda as busqueda_util
from . import models, schemas # Asegúrate de importar los modelos correctos

router = APIRouter(prefix="/alumnos", tags=["Alumnos"])
logger = logging.getLogger("alumnos")

def _solo_admin(current_user: dict):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No tienes permisos para esta operación")

def _filtrar_por_busqueda(query, termino: str):
    """
    Filtra alumnos por DNI o por nombre.

    Cada palabra escrita debe aparecer en algún dato del alumno, sin importar
    el orden: "castro carlos" encuentra a CASTRO CASTILLO, CARLOS ADRIÁN igual
    que "carlos castro".
    """
    return busqueda_util.filtrar(
        query, termino,
        models.Alumno.nombres, models.Alumno.apellidos, models.Alumno.dni,
    )


def asegurar_usuario(db: Session, alumno: models.Alumno) -> Usuario | None:
    """
    Garantiza que el alumno tenga cuenta para entrar al campus.

    Todo alumno que ya forma parte del colegio (ADMITIDO o ESTUDIANTE) necesita
    su usuario; el POSTULANTE todavía no, porque solo envió una solicitud desde
    la web pública y puede acabar rechazado.

    Se llama desde los tres sitios donde nace un alumno activo: el alta manual
    del panel (con y sin apoderado) y la aprobación de una admisión. Antes cada
    sitio lo resolvía por su cuenta y el alta manual sencillamente no lo hacía,
    así que el alumno quedaba registrado pero sin poder iniciar sesión.

    No hace commit: lo deja en la transacción de quien llama.
    """
    if alumno.id_usuario:
        usuario = db.query(Usuario).filter(Usuario.id_usuario == alumno.id_usuario).first()
        if usuario:
            usuario.activo = True
            return usuario

    if alumno.estado_ingreso not in estados.ACTIVOS:
        return None

    username = generar_username(alumno.dni, "ALUMNO")

    # Si ya existe la cuenta (un alumno que vuelve, o una carga previa), se
    # reutiliza y reactiva en vez de chocar contra el UNIQUE de usuario.username.
    usuario = db.query(Usuario).filter(Usuario.username == username).first()
    if not usuario:
        usuario = Usuario(
            username=username,
            # Contraseña inicial: su propio DNI. debe_cambiar_password queda en
            # su valor por defecto para obligarle a cambiarla al entrar.
            password_hash=get_password_hash(alumno.dni),
            rol="ALUMNO",
            activo=True,
        )
        db.add(usuario)
        db.flush()
    else:
        usuario.activo = True

    alumno.id_usuario = usuario.id_usuario
    return usuario


def _obtener_alumno(db: Session, id_alumno: int) -> models.Alumno:
    alumno = db.query(models.Alumno).filter(models.Alumno.id_alumno == id_alumno).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")
    return alumno

#---- Sacar id_usuario de id_alumno
# En tu router de alumnos o académico
@router.get("/alumnos/usuario/{id_usuario}")
def obtener_alumno_por_usuario(id_usuario: int, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("id") != id_usuario:
        raise HTTPException(status_code=403, detail="No puedes ver perfiles ajenos")
    alumno = db.query(models.Alumno).filter(models.Alumno.id_usuario == id_usuario).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")
    return {"id_alumno": alumno.id_alumno}

@router.post("/", response_model=schemas.AlumnoResponse, dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "agregar"))])
def crear_alumno(alumno: schemas.AlumnoCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user) ):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver modificar esta información")
    db_alumno = models.Alumno(**alumno.model_dump())
    db.add(db_alumno)
    db.flush()
    # Un alumno dado de alta ya admitido tiene que poder entrar al campus.
    asegurar_usuario(db, db_alumno)
    db.commit()
    db.refresh(db_alumno)
    return db_alumno

@router.post("/con-familiar", status_code=status.HTTP_201_CREATED, dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "agregar"))])
def crear_alumno_con_familiar(
    datos: schemas.AlumnoConFamiliarCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    Alta de un estudiante junto a su apoderado, en una sola transacción.
    Si falla cualquier paso no se guarda nada: evita dejar al alumno sin
    apoderado o al apoderado sin vincular.
    """
    _solo_admin(current_user)

    dni_ocupado = db.query(models.Alumno).filter(models.Alumno.dni == datos.alumno.dni).first()
    if dni_ocupado:
        raise HTTPException(status_code=400, detail="Ya existe un alumno registrado con ese DNI.")

    if datos.alumno.id_grado_ingreso is not None:
        grado = db.query(Grado).filter(Grado.id_grado == datos.alumno.id_grado_ingreso).first()
        if not grado:
            raise HTTPException(status_code=400, detail="El grado seleccionado no existe.")

    # Inscripción en el año elegido: se valida TODO antes de crear nada (año,
    # grado, sección con cupo y que existan las plantillas de los cobros).
    from app.modules.enrollment import servicio_matricula
    from app.modules.enrollment import models as enrollment_models

    anio_insc = None
    if datos.inscripcion:
        try:
            anio_insc = servicio_matricula.validar_anio(db, datos.inscripcion.id_anio_escolar)
            servicio_matricula.validar_grado(db, datos.alumno.id_grado_ingreso)
            servicio_matricula.validar_seccion(db, datos.inscripcion.id_seccion, anio_insc,
                                               datos.alumno.id_grado_ingreso)
            servicio_matricula.plantillas_inscripcion(db)
        except servicio_matricula.ErrorMatricula as e:
            raise HTTPException(status_code=e.status, detail=e.mensaje)

    matricula = None
    try:
        nuevo_alumno = models.Alumno(**datos.alumno.model_dump())
        db.add(nuevo_alumno)
        db.flush()  # Para obtener id_alumno

        # El panel da de alta al alumno ya ADMITIDO, así que necesita su cuenta
        # aquí mismo: no va a pasar por /decidir-admision.
        asegurar_usuario(db, nuevo_alumno)

        # Si el apoderado no indicó dirección, hereda la del alumno (regla de admisión)
        familiar_data = datos.familiar.model_copy()
        if not (familiar_data.direccion or "").strip():
            familiar_data.direccion = datos.alumno.direccion

        # vincular_familiar reutiliza el apoderado si ya existe por DNI (caso hermanos)
        familiar = familiar_services.vincular_familiar(db, nuevo_alumno.id_alumno, familiar_data)

        # Matrícula en el año elegido + cobros de vacante y matrícula, en la
        # misma transacción: si algo falla, no queda el alumno a medias.
        if anio_insc:
            # Se vuelve a comprobar el cupo aquí, justo antes de ocuparlo.
            servicio_matricula.validar_seccion(db, datos.inscripcion.id_seccion, anio_insc,
                                               datos.alumno.id_grado_ingreso)
            matricula = enrollment_models.Matricula(
                id_anio_escolar=anio_insc.id_anio_escolar,
                id_alumno=nuevo_alumno.id_alumno,
                id_grado=datos.alumno.id_grado_ingreso,
                id_seccion=datos.inscripcion.id_seccion or None,
                estado="MATRICULADO",
                tipo_matricula="REGULAR",
                condicion="NORMAL",
            )
            db.add(matricula)
            db.flush()
            servicio_matricula.crear_cobros_inscripcion(db, nuevo_alumno, matricula, anio_insc)

        db.commit()
        db.refresh(nuevo_alumno)
    except HTTPException:
        db.rollback()
        raise
    except servicio_matricula.ErrorMatricula as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=e.mensaje)
    except Exception as e:
        db.rollback()
        print(f"Error en crear_alumno_con_familiar: {e}")
        raise HTTPException(status_code=400, detail="No se pudo registrar al estudiante. Verifique los datos.")

    return {
        "message": ("Estudiante y apoderado registrados correctamente"
                    + (f", con matrícula en {anio_insc.id_anio_escolar} y sus cobros de vacante y matrícula."
                       if matricula else ".")),
        "id_alumno": nuevo_alumno.id_alumno,
        "id_matricula": matricula.id_matricula if matricula else None,
        "anio_escolar": anio_insc.id_anio_escolar if anio_insc else None,
        "familiar": familiar_services.serializar_familiar(familiar, datos.familiar.tipo_parentesco),
    }

@router.get("/", response_model=List[schemas.AlumnoResponse])
def listar_alumnos(
    busqueda: str = None,
    dni: str = None,
    estado: str = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver modificar esta información")

    # joinedload: la tabla muestra el usuario con el que cada alumno inicia
    # sesión. Sin esto, con casi 600 alumnos se lanzaría una consulta por fila
    # solo para leer su username.
    query = (
        db.query(models.Alumno)
        .options(joinedload(models.Alumno.usuario),
                 joinedload(models.Alumno.grado_ingreso).joinedload(Grado.nivel))
        .filter(models.Alumno.estado_ingreso != estados.RECHAZADO)
    )

    if estado:
        val_estado = estado.upper().strip()
        if val_estado == "ESTUDIANTE":
            # Solo ESTUDIANTE (decisión del colegio). El ADMITIDO, que aún no
            # paga vacante y matrícula, sale en «Todos» con sus cobros pendientes.
            query = query.filter(models.Alumno.estado_ingreso == estados.ESTUDIANTE)
        elif val_estado == "RETIRADO":
            query = query.filter(models.Alumno.estado_ingreso == estados.RETIRADO)
        elif val_estado in [estados.ADMITIDO, estados.POSTULANTE]:
            query = query.filter(models.Alumno.estado_ingreso == val_estado)
        elif estados.normalizar(val_estado) == estados.SIN_MATRICULA:
            query = query.filter(models.Alumno.estado_ingreso == estados.SIN_MATRICULA)

    # `dni` se sigue aceptando por compatibilidad con llamadas antiguas
    termino = (busqueda or dni or "").strip()
    if termino:
        query = _filtrar_por_busqueda(query, termino)

    alumnos = query.all()
    _anotar_cobros_ingreso_pendientes(db, alumnos)
    _anotar_renovacion_y_exoneracion(db, alumnos)
    _anotar_grado_actual(db, alumnos)
    return alumnos


def _anotar_grado_actual(db: Session, alumnos: list) -> None:
    """El grado y el año de la matrícula regular más reciente de cada alumno.

    `grado_ingreso` es con el que entró al colegio y no cambia al renovar. Una
    sola consulta para toda la lista; si falla, la lista sale igual y la
    pantalla muestra el grado de ingreso.
    """
    if not alumnos:
        return
    from app.modules.academic.models import AnioEscolar
    from app.modules.enrollment.models import Matricula

    recientes: dict[int, tuple] = {}
    try:
        filas = (
            db.query(Matricula.id_alumno, Matricula.id_anio_escolar, Grado)
            .join(AnioEscolar, AnioEscolar.id_anio_escolar == Matricula.id_anio_escolar)
            .join(Grado, Grado.id_grado == Matricula.id_grado)
            .options(joinedload(Grado.nivel))
            .filter(Matricula.id_alumno.in_([a.id_alumno for a in alumnos]),
                    # El verano no es el grado del alumno.
                    func.coalesce(AnioEscolar.tipo, "REGULAR") != "VERANO",
                    func.coalesce(Matricula.tipo_matricula, "REGULAR") != "VERANO")
            .order_by(AnioEscolar.fecha_inicio, Matricula.id_matricula)
            .all()
        )
        # De la más antigua a la más nueva: se queda la última.
        for id_alumno, anio, grado in filas:
            recientes[id_alumno] = (grado, anio)
    except SQLAlchemyError as e:
        logger.error("No se pudo leer el grado actual de los alumnos: %s",
                     str(e).splitlines()[0][:200])
        return
    for a in alumnos:
        a.grado_actual, a.anio_grado_actual = recientes.get(a.id_alumno, (None, None))


def _anotar_renovacion_y_exoneracion(db: Session, alumnos: list) -> None:
    """El % de exoneración de cada alumno y, a los SIN MATRICULA, el año en el
    que ya están inscritos (renovaron y falta que paguen). Si falla, la lista
    sale igual, sin ese detalle."""
    if not alumnos:
        return
    try:
        pcts = exoneracion_pago.porcentajes(db, [a.id_alumno for a in alumnos])
        vigentes = exoneracion_pago.matriculas_vigentes(
            db, [a.id_alumno for a in alumnos
                 if estados.normalizar(a.estado_ingreso) == estados.SIN_MATRICULA])
    except SQLAlchemyError as e:
        logger.error("No se pudo leer la renovación y la exoneración de los alumnos: %s",
                     str(e).splitlines()[0][:200])
        return
    for a in alumnos:
        a.exoneracion_pago = float(pcts.get(a.id_alumno, 0))
        a.anio_inscrito = vigentes.get(a.id_alumno, (None, None))[1]


@router.get("/{id_alumno}/exoneracion-pagos")
def ver_exoneracion_pagos(
    id_alumno: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Exoneración del alumno y los cobros sin pagar que ya tiene creados."""
    _solo_admin(current_user)
    exigir_permiso(db, current_user, "gestion_estudiantes", "estudiantes")
    _obtener_alumno(db, id_alumno)
    try:
        return exoneracion_pago.ficha(db, id_alumno)
    except SQLAlchemyError as e:
        logger.error("No se pudo leer la exoneración del alumno %s: %s", id_alumno, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503, detail="No se pudo leer la exoneración. Inténtalo de nuevo en unos segundos.")


@router.put("/{id_alumno}/exoneracion-pagos", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "editar"))])
def guardar_exoneracion_pagos(
    id_alumno: int,
    datos: schemas.ExoneracionPagoEntrada,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Pone, cambia o quita (0 %) la exoneración de matrícula, pensiones y módulos.

    Vale para los cobros que se creen desde ahora; los que ya existen no se
    tocan y se devuelve cuántos son, para revisarlos en Caja.
    """
    _solo_admin(current_user)
    try:
        exoneracion_pago.asegurar_tabla(db)
        alumno = db.query(models.Alumno).filter(
            models.Alumno.id_alumno == id_alumno).with_for_update().first()
        if not alumno:
            raise HTTPException(status_code=404, detail="Alumno no encontrado")
        if estados.normalizar(alumno.estado_ingreso) == estados.RECHAZADO:
            raise HTTPException(status_code=409, detail="La solicitud de ese alumno fue rechazada: no se le puede exonerar.")
        activado_en = exoneracion_pago.guardar(
            db, id_alumno, datos.porcentaje, datos.motivo, current_user.get("id"))
        db.commit()
        salida = exoneracion_pago.ficha(db, id_alumno)
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as e:
        db.rollback()
        logger.error("No se pudo guardar la exoneración del alumno %s: %s", id_alumno, str(e).splitlines()[0][:200])
        raise HTTPException(status_code=503, detail="No se pudo guardar la exoneración. No se cambió nada; inténtalo de nuevo.")

    mensaje = ("Exoneración retirada" if datos.porcentaje <= 0
               else f"Exoneración de {exoneracion_pago.texto(datos.porcentaje)} guardada")
    if activado_en:
        mensaje += f". Ya estaba inscrito en {activado_en}: pasó a ESTUDIANTE"
    return {**salida, "mensaje": mensaje + ".", "estado": alumno.estado_ingreso}


def _anotar_cobros_ingreso_pendientes(db: Session, alumnos: list) -> None:
    """Añade a cada alumno sus cobros de VACANTE / MATRÍCULA sin pagar.

    Una sola consulta para toda la lista. Si falla, la lista sale igual (sin
    el aviso): no saber si debe la matrícula no puede impedir ver a los alumnos.
    """
    if not alumnos:
        return
    hoy = date.today()
    pendientes: dict[int, list[dict]] = {}
    try:
        ids = [a.id_alumno for a in alumnos]
        filas = (
            db.query(finance_models.Pago.id_alumno, finance_models.TipoPago.categoria,
                     finance_models.Pago.concepto, finance_models.Pago.estado,
                     finance_models.Pago.fecha_vencimiento)
            .join(finance_models.TipoPago,
                  finance_models.TipoPago.id_tipo_pago == finance_models.Pago.id_tipo_pago)
            .filter(
                finance_models.Pago.id_alumno.in_(ids),
                finance_models.Pago.estado.in_(("PENDIENTE", "VENCIDO")),
                finance_models.TipoPago.categoria.in_(("VACANTE", "MATRICULA")),
            )
            .order_by(finance_models.Pago.fecha_vencimiento)
            .all()
        )
        for id_alumno, categoria, concepto, estado_pago, vence in filas:
            pendientes.setdefault(id_alumno, []).append({
                "categoria": categoria,
                "concepto": concepto or categoria,
                "vencido": estado_pago == "VENCIDO" or bool(vence and vence < hoy),
            })
    except SQLAlchemyError as e:
        # Sin rollback: invalidaría los alumnos ya cargados que se van a devolver.
        logger.error("No se pudieron leer los cobros de ingreso pendientes: %s",
                     str(e).splitlines()[0][:200])
        return
    for a in alumnos:
        a.cobros_ingreso_pendientes = pendientes.get(a.id_alumno, [])

@router.get("/solicitudes-pendientes", response_model=List[schemas.AlumnoResponse])
def listar_postulantes(
    busqueda: str = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para ver solicitudes de admisión"
        )
    query = db.query(models.Alumno).options(
        joinedload(models.Alumno.usuario),
        joinedload(models.Alumno.grado_ingreso).joinedload(Grado.nivel),
    ).filter(
        models.Alumno.estado_ingreso == estados.POSTULANTE
    )
    if busqueda and busqueda.strip():
        query = _filtrar_por_busqueda(query, busqueda.strip())
    return query.all()

@router.post("/decidir-admision/{id_alumno}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "postulantes", "editar"))])
def decidir_admision(
    id_alumno: int, 
    aprobado: bool, 
    motivo: str = None, 
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user) 
):
    
    """Admite o rechaza a un postulante.

    Al admitirlo, en la misma transacción: se crea su cuenta, se le inscribe en
    el año regular con las inscripciones abiertas y se generan sus cobros de
    vacante y matrícula, atados a esa matrícula. Si algo de eso no se puede
    hacer, sigue siendo postulante y se dice por qué.
    """
    _solo_admin(current_user)
    from app.modules.enrollment import servicio_matricula

    inscripcion = None
    try:
        # Bloqueado: un doble clic crearía dos veces los cobros.
        alumno = db.query(models.Alumno).filter(
            models.Alumno.id_alumno == id_alumno).with_for_update().first()
        if not alumno:
            raise HTTPException(status_code=404, detail="No se encontró el postulante")
        if estados.normalizar(alumno.estado_ingreso) != estados.POSTULANTE:
            raise HTTPException(
                status_code=409,
                detail=f"Esa postulación ya se decidió: está como {alumno.estado_ingreso}. Actualiza la lista.")

        if aprobado:
            alumno.estado_ingreso = estados.ADMITIDO
            alumno.motivo_rechazo = None
            # Su cuenta del campus (misma función que usa el alta manual)
            asegurar_usuario(db, alumno)
            db.flush()
            inscripcion = servicio_matricula.inscribir_admitido(db, alumno)
        else:
            alumno.estado_ingreso = estados.RECHAZADO
            alumno.motivo_rechazo = " ".join((motivo or "").split()) or None
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except servicio_matricula.ErrorMatricula as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=e.mensaje)
    except Exception as e:
        db.rollback()  # no queda nada a medias
        logger.error("No se pudo decidir la admisión del alumno %s: %s: %s", id_alumno,
                     type(e).__name__, str(e).splitlines()[0][:200] if str(e) else "")
        raise HTTPException(
            status_code=503,
            detail="No se pudo procesar la admisión. No se cambió nada; inténtalo de nuevo.")

    if not aprobado:
        return {"status": "success", "message": "Postulación rechazada."}
    return {
        "status": "success",
        "message": (f"Admitido e inscrito en {inscripcion['anio']}, {inscripcion['grado']}, con sus cobros "
                    "de ingreso. Asígnale su sección en «Asignación de Estudiantes»."),
        "anio": inscripcion["anio"],
        "id_matricula": inscripcion["id_matricula"],
    }

@router.get("/detalle-completo/{id_alumno}")
def obtener_detalle_postulante(id_alumno: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver modificar esta información")


    alumno = db.query(models.Alumno).filter(models.Alumno.id_alumno == id_alumno).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")
    
    # Obtenemos el nombre del grado si existe la relación
    # Ajusta 'grado_ingreso' al nombre de la relación en tu modelo Alumno
    nombre_grado = "No asignado"
    if alumno.grado_ingreso:
        nombre_grado = f"{alumno.grado_ingreso.nombre} ({alumno.grado_ingreso.nivel.nombre})"

    familiares_data = familiar_services.listar_familiares_de_alumno(db, alumno.id_alumno)

    return {
        "alumno": {
            "id_alumno": alumno.id_alumno,
            "nombres": alumno.nombres,
            "apellidos": alumno.apellidos,
            "dni": alumno.dni,
            "estado_ingreso": alumno.estado_ingreso,
            "grado": nombre_grado, # <--- AGREGAMOS ESTO
            "colegio_procedencia": alumno.colegio_procedencia,
            "enfermedad": alumno.enfermedad,
            "direccion": alumno.direccion,
            "fecha_nacimiento": alumno.fecha_nacimiento.isoformat() if alumno.fecha_nacimiento else None,
            "genero": alumno.genero,
            "talla_polo": alumno.talla_polo,
            "doc_dni_menor": alumno.doc_dni_menor,
            "doc_dni_apoderado": alumno.doc_dni_apoderado,
            "doc_fum": alumno.doc_fum,
            "doc_certificado_estudios": alumno.doc_certificado_estudios,
        },
        "familiares": familiares_data
    }


# ---------- EDICIÓN DEL ALUMNO Y SU USUARIO (PANEL DEL ADMINISTRADOR) ----------

@router.put("/{id_alumno}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "editar"))])
def editar_alumno(
    id_alumno: int,
    data: schemas.AlumnoUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Actualiza los datos del alumno y las credenciales de su usuario."""
    _solo_admin(current_user)
    alumno = _obtener_alumno(db, id_alumno)

    usuario = None
    if alumno.id_usuario:
        usuario = db.query(Usuario).filter(Usuario.id_usuario == alumno.id_usuario).first()

    if data.dni != alumno.dni:
        # El DNI identifica al alumno y es además su nombre de usuario
        dni_ocupado = db.query(models.Alumno).filter(
            models.Alumno.dni == data.dni,
            models.Alumno.id_alumno != id_alumno
        ).first()
        if dni_ocupado:
            raise HTTPException(status_code=400, detail="Ya existe otro alumno con ese DNI.")

        if usuario:
            # El username sigue al DNI, conservando el prefijo del rol
            nuevo_username = generar_username(data.dni, usuario.rol)
            username_ocupado = db.query(Usuario).filter(
                Usuario.username == nuevo_username,
                Usuario.id_usuario != usuario.id_usuario
            ).first()
            if username_ocupado:
                raise HTTPException(status_code=400, detail="Ya existe un usuario con ese DNI.")
            usuario.username = nuevo_username

    if data.id_grado_ingreso is not None:
        grado = db.query(Grado).filter(Grado.id_grado == data.id_grado_ingreso).first()
        if not grado:
            raise HTTPException(status_code=400, detail="El grado seleccionado no existe.")

    # Campos propios del alumno (estado_ingreso, credenciales y documentos de
    # admisión quedan fuera: la edición del admin no debe borrar los documentos).
    campos_alumno = data.model_dump(exclude={
        "password", "activo", "estado_ingreso",
        "doc_dni_menor", "doc_dni_apoderado", "doc_fum", "doc_certificado_estudios",
    })
    for campo, valor in campos_alumno.items():
        setattr(alumno, campo, valor)

    if usuario:
        if data.password:
            usuario.password_hash = get_password_hash(data.password)
        if data.activo is not None:
            usuario.activo = data.activo

    db.commit()
    db.refresh(alumno)

    return {
        "message": "Estudiante actualizado con éxito",
        "id_alumno": alumno.id_alumno,
        "username": usuario.username if usuario else None,
        "activo": usuario.activo if usuario else None,
    }


# ---------- FAMILIARES DEL ALUMNO ----------

@router.get("/{id_alumno}/familiares")
def listar_familiares_alumno(
    id_alumno: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Familiares vinculados a un alumno. Lo consultan admisión, psicología y auxiliares."""
    if current_user.get("rol") not in ("ADMIN", "PSICOLOGO", "AUXILIAR"):
        raise HTTPException(status_code=403, detail="No tienes permisos para ver esta información")
    _obtener_alumno(db, id_alumno)
    return familiar_services.listar_familiares_de_alumno(db, id_alumno)


@router.post("/{id_alumno}/familiares", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "editar"))])
def agregar_familiar_alumno(
    id_alumno: int,
    data: familiar_schemas.FamiliarAlumnoCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    _solo_admin(current_user)
    _obtener_alumno(db, id_alumno)

    familiar = familiar_services.vincular_familiar(db, id_alumno, data)
    db.commit()
    db.refresh(familiar)
    return {
        "message": "Familiar agregado con éxito",
        "familiar": familiar_services.serializar_familiar(familiar, data.tipo_parentesco),
    }


@router.put("/{id_alumno}/familiares/{id_familiar}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "editar"))])
def editar_familiar_alumno(
    id_alumno: int,
    id_familiar: int,
    data: familiar_schemas.FamiliarUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    _solo_admin(current_user)
    relacion = familiar_services.obtener_relacion(db, id_alumno, id_familiar)
    familiar = relacion.familiar

    if data.dni != familiar.dni:
        dni_ocupado = db.query(Familiar).filter(
            Familiar.dni == data.dni,
            Familiar.id_familiar != id_familiar
        ).first()
        if dni_ocupado:
            raise HTTPException(status_code=400, detail="Ya existe otro familiar con ese DNI.")

    familiar.dni = data.dni
    familiar.nombres = data.nombres.strip()
    familiar.apellidos = data.apellidos.strip()
    familiar.telefono = data.telefono
    familiar.email = data.email
    familiar.direccion = data.direccion
    # El parentesco vive en la relación: es lo que leen los demás módulos
    relacion.tipo_parentesco = data.tipo_parentesco

    db.commit()
    db.refresh(familiar)
    return {
        "message": "Familiar actualizado con éxito",
        "familiar": familiar_services.serializar_familiar(familiar, relacion.tipo_parentesco),
    }


@router.delete("/{id_alumno}/familiares/{id_familiar}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "editar"))])
def eliminar_familiar_alumno(
    id_alumno: int,
    id_familiar: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    _solo_admin(current_user)
    mensaje = familiar_services.desvincular_familiar(db, id_alumno, id_familiar)
    db.commit()
    return {"message": mensaje}


@router.post("/retirar/{id_alumno}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "eliminar"))])
def retirar_estudiante(
    id_alumno: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Retira a un estudiante del colegio.

    - Cambia su estado_ingreso a 'RETIRADO'.
    - Inactiva su cuenta de usuario para impedir el acceso al campus.
    - Elimina todos los pagos 'PENDIENTE' que NO estén vencidos (fecha_vencimiento >= hoy o sin fecha).
      Los pagos vencidos se conservan como deuda histórica.
    """
    _solo_admin(current_user)
    alumno = _obtener_alumno(db, id_alumno)

    # 1. Cambiar estado a RETIRADO
    alumno.estado_ingreso = estados.RETIRADO

    # 2. Desactivar cuenta de usuario asociada
    if alumno.id_usuario:
        usr = db.query(Usuario).filter(Usuario.id_usuario == alumno.id_usuario).first()
        if usr:
            usr.activo = False
    elif alumno.usuario:
        alumno.usuario.activo = False

    # 3. Eliminar únicamente pagos pendientes NO vencidos (futuros o sin vencimiento)
    hoy = date.today()
    pagos_eliminados = (
        db.query(finance_models.Pago)
        .filter(
            finance_models.Pago.id_alumno == id_alumno,
            finance_models.Pago.estado == "PENDIENTE",
            or_(
                finance_models.Pago.fecha_vencimiento >= hoy,
                finance_models.Pago.fecha_vencimiento.is_(None),
            ),
        )
        .delete(synchronize_session=False)
    )

    db.commit()

    return {
        "message": f"Estudiante {alumno.nombres} {alumno.apellidos} retirado con éxito",
        "id_alumno": id_alumno,
        "estado": estados.RETIRADO,
        "pagos_pendientes_eliminados": pagos_eliminados,
    }


@router.post("/reincorporar/{id_alumno}", dependencies=[Depends(requiere_permiso("gestion_estudiantes", "estudiantes", "agregar"))])
def reincorporar_estudiante(
    id_alumno: int,
    datos: schemas.ReincorporarAlumnoRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Reincorpora a un estudiante previamente RETIRADO.

    - Cambia su estado_ingreso a 'ESTUDIANTE'.
    - Reactiva su cuenta de usuario (o la crea si no existía).
    - Crea o actualiza su matrícula para el año escolar activo con el grado y sección indicados.
    - Genera la pensión / matrícula del año escolar activo según corresponda.
    """
    _solo_admin(current_user)
    alumno = _obtener_alumno(db, id_alumno)

    if alumno.estado_ingreso != estados.RETIRADO:
        raise HTTPException(
            status_code=400,
            detail=f"Solo se puede reincorporar a estudiantes en estado RETIRADO (estado actual: {alumno.estado_ingreso})"
        )

    # 1. Validar Grado
    grado = db.query(Grado).filter(Grado.id_grado == datos.id_grado).first()
    if not grado:
        raise HTTPException(status_code=404, detail="El grado seleccionado no existe.")

    # 2. Validar Sección si se envió
    if datos.id_seccion:
        seccion = db.query(Seccion).filter(Seccion.id_seccion == datos.id_seccion).first()
        if not seccion:
            raise HTTPException(status_code=404, detail="La sección seleccionada no existe.")

    # 3. Obtener año escolar activo
    from app.modules.academic import models as academic_models
    from app.modules.enrollment import models as enrollment_models
    from app.modules.finance.service import FinanceService

    anio_activo = db.query(academic_models.AnioEscolar).filter(
        academic_models.AnioEscolar.activo == True,
        academic_models.AnioEscolar.tipo == "REGULAR"
    ).first()
    if not anio_activo:
        anio_activo = db.query(academic_models.AnioEscolar).filter(academic_models.AnioEscolar.activo == True).first()

    if not anio_activo:
        raise HTTPException(status_code=400, detail="No hay un año escolar activo para matricular al estudiante.")

    # 4. Cambiar estado a ESTUDIANTE y actualizar grado de ingreso
    alumno.estado_ingreso = estados.ESTUDIANTE
    alumno.id_grado_ingreso = datos.id_grado

    # 5. Reactivar o asegurar usuario
    if alumno.id_usuario:
        usr = db.query(Usuario).filter(Usuario.id_usuario == alumno.id_usuario).first()
        if usr:
            usr.activo = True
    else:
        asegurar_usuario(db, alumno)

    # 6. Crear o actualizar matrícula en el año activo
    matricula_existente = db.query(enrollment_models.Matricula).filter(
        enrollment_models.Matricula.id_alumno == id_alumno,
        enrollment_models.Matricula.id_anio_escolar == anio_activo.id_anio_escolar
    ).first()

    if matricula_existente:
        matricula_existente.id_grado = datos.id_grado
        matricula_existente.id_seccion = datos.id_seccion
        matricula_existente.estado = "MATRICULADO"
        matricula_actual = matricula_existente
    else:
        matricula_actual = enrollment_models.Matricula(
            id_alumno=id_alumno,
            id_anio_escolar=anio_activo.id_anio_escolar,
            id_grado=datos.id_grado,
            id_seccion=datos.id_seccion,
            estado="MATRICULADO",
            tipo_matricula="REGULAR",
            condicion="NORMAL"
        )
        db.add(matricula_actual)
        db.flush()

    # 7. Generar pagos correspondientes al año escolar activo (si está habilitado)
    if datos.generar_pagos:
        hoy = date.today()
        # Generar pensión mensual para el mes actual y meses restantes si el año escolar está en curso
        if anio_activo.fecha_inicio and anio_activo.fecha_fin:
            inicio_mes = max(hoy.month, anio_activo.fecha_inicio.month)
            fin_mes = anio_activo.fecha_fin.month
            for m in range(inicio_mes, fin_mes + 1):
                try:
                    FinanceService.generar_pension_mensual(
                        db=db,
                        id_alumno=id_alumno,
                        id_matricula=matricula_actual.id_matricula,
                        tipo_periodo="REGULAR",
                        mes=m,
                        anio=hoy.year
                    )
                except Exception as ex:
                    print(f"Aviso al generar pensión mes {m}: {ex}")

    db.commit()
    db.refresh(alumno)

    return {
        "message": f"Estudiante {alumno.nombres} {alumno.apellidos} reincorporado exitosamente.",
        "id_alumno": alumno.id_alumno,
        "estado": alumno.estado_ingreso,
        "id_grado": datos.id_grado,
        "id_seccion": datos.id_seccion,
        "id_matricula": matricula_actual.id_matricula
    }

