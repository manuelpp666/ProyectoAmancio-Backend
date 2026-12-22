import logging
from fastapi import APIRouter, Depends, HTTPException, status, Query, Body, BackgroundTasks
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.db.database import get_db
from app.core.util.errores_bd import avisar_si_falla_la_base
from app.core.util.permisos import requiere_permiso
from . import models, schemas, consultas
from typing import List, Optional
from datetime import date, timedelta
from pydantic import BaseModel  # <--- NUEVO: Importación para el endpoint de edición
from app.core.util.security import get_current_user
from app.modules.management.models import CargaAcademica  # <--- Importar CargaAcademica
from app.modules.users.models import Usuario, RolEnum     # <--- Importar Usuario y RolEnum
from app.modules.users.docente.models import Docente      # <--- Importar Docente

router = APIRouter(prefix="/academic", tags=["Académico"])
logger = logging.getLogger("academic")

# --- NUEVO: Esquema local para editar el año ---
class EditarAnioRequest(BaseModel):
    fecha_inicio: date
    fecha_fin: date
    tipo: str
    # Si el año ya se cerró y las fechas nuevas lo vuelven a abrir, hay que
    # confirmar que se deshaga el cierre. Sin esto el servidor responde 409
    # con el resumen de lo que se va a deshacer.
    revertir_cierre: bool = False

# --- AÑO ESCOLAR ---
def _encolar_correos(correos: list, background: Optional[BackgroundTasks] = None):
    """Envía el lote fuera de la petición: nunca debe bloquear la respuesta HTTP.

    Usa BackgroundTasks si el endpoint lo proporcionó; si no (el cierre puede
    dispararse desde un GET que no lo declara), cae a un hilo suelto.
    """
    from app.core.util.email import enviar_correos

    if background is not None:
        background.add_task(enviar_correos, correos)
        return

    import threading
    threading.Thread(target=enviar_correos, args=(correos,), daemon=True).start()


def _procesar_cierre_automatico(db: Session, anio_id: str, background: Optional[BackgroundTasks] = None):
    """Cierre automático de un año que acaba de terminar (por fecha).

    Inhabilita a los docentes del año y ejecuta la evaluación de fin de año,
    todo en una transacción y anotado en `cierre_anio` (ver cierre.py), para
    poder deshacerlo si la fecha estaba mal y el año se aplaza. Los correos a
    los padres solo salen si todo se guardó.
    """
    from app.core.util import notificaciones as notif
    from . import cierre

    try:
        hecho = cierre.procesar_cierre(db, anio_id, con_correos=notif.activa("APODERADO.fin_anio"))
    except Exception:
        db.rollback()
        logger.exception("No se pudo cerrar el año %s: no se cambió nada (ni docentes ni evaluación).", anio_id)
        return
    if hecho["correos"]:
        _encolar_correos(hecho["correos"], background)


def actualizar_estado_anios(db: Session, background: Optional[BackgroundTasks] = None):
    """
    Recorre todos los años y actualiza su estado 'activo' según la fecha actual.
    Cuando un año pasa de activo a inactivo (terminó su periodo), se ejecuta el
    cierre automático (inhabilitar docentes + evaluación de fin de año).
    """
    hoy = date.today()
    anios = db.query(models.AnioEscolar).all()
    cambios = False
    recien_cerrados = []

    for anio in anios:
        # Lógica: Está activo SI hoy es >= inicio Y hoy <= fin
        deberia_estar_activo = anio.fecha_inicio <= hoy <= anio.fecha_fin

        if anio.activo != deberia_estar_activo:
            # Transición activo -> inactivo = el año acaba de terminar
            if anio.activo and not deberia_estar_activo:
                recien_cerrados.append(anio.id_anio_escolar)
            anio.activo = deberia_estar_activo
            cambios = True

    if cambios:
        db.commit()
        # El año activo está cacheado (se consulta en cada notificación de cada
        # usuario): si acaba de cambiar hay que olvidarlo ya, sin esperar a que
        # caduque.
        consultas.olvidar_anio_activo()

    # Cierre automático de los años que acaban de terminar (idempotente)
    for anio_id in recien_cerrados:
        try:
            _procesar_cierre_automatico(db, anio_id, background)
        except Exception as e:
            print(f"Error en cierre automático del año {anio_id}: {e}")

    # El año que ya estaba cerrado cuando llegó el estado SIN MATRICULA.
    from . import cierre
    cierre.completar_cierre_anterior(db)

@router.get("/anios/ultimo", response_model=schemas.AnioEscolarResponse)
def obtener_ultimo_anio_creado(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user) ):
    # Buscamos el año con la fecha de inicio más alta (el más nuevo en el calendario)
    anio = db.query(models.AnioEscolar).order_by(models.AnioEscolar.fecha_inicio.desc()).first()
    
    if not anio:
        raise HTTPException(status_code=404, detail="No hay años escolares registrados")
        
    return anio

def _generar_estructura_para_anio(db: Session, anio_id: str) -> int:
    """Crea automáticamente las secciones de un año nuevo respetando su tipo (REGULAR vs VERANO).
    - Si ya tiene secciones, no hace nada.
    - Si es de tipo REGULAR:
      * Busca el año REGULAR previo más reciente que tenga secciones como plantilla.
      * Si no hay año regular previo, crea una sección 'A' por cada grado (1-11).
    - Si es de tipo VERANO:
      * Busca el año VERANO previo más reciente como plantilla.
      * Si no hay año de verano previo, inicializa las secciones exclusivas de los 7 grupos de verano
        (3 en Primaria, 3 en Secundaria y 1 en Pre Academia).
    Devuelve cuántas secciones se crearon."""
    ya_tiene = db.query(models.Seccion).filter_by(id_anio_escolar=anio_id).count()
    if ya_tiene:
        return 0

    anio_actual = db.query(models.AnioEscolar).filter_by(id_anio_escolar=anio_id).first()
    tipo_actual = anio_actual.tipo if anio_actual else "REGULAR"

    # Buscar año previo del MISMO TIPO como plantilla
    plantilla = None
    otros = db.query(models.AnioEscolar).filter(
        models.AnioEscolar.id_anio_escolar != anio_id,
        models.AnioEscolar.tipo == tipo_actual
    ).order_by(models.AnioEscolar.fecha_inicio.desc()).all()

    for a in otros:
        if db.query(models.Seccion).filter_by(id_anio_escolar=a.id_anio_escolar).count() > 0:
            plantilla = a.id_anio_escolar
            break

    count = 0
    if plantilla:
        for sec in db.query(models.Seccion).filter_by(id_anio_escolar=plantilla).all():
            db.add(models.Seccion(
                id_grado=sec.id_grado,
                id_anio_escolar=anio_id,
                nombre=sec.nombre,
                vacantes=sec.vacantes,
            ))
            count += 1
    else:
        if tipo_actual == "VERANO":
            # Estructura inicial limpia exclusiva para los 7 grupos de Verano:
            # Primaria agrupada (id_grado: 1, 3, 5) con nombres de color
            # Secundaria individual 1º a 3º (id_grado: 7, 8, 9)
            # Pre Academia (id_grado: 10)
            secciones_verano_default = [
                (1, "Amarillo", 30), # 1ro y 2do Primaria
                (3, "Amarillo", 30), # 3ro y 4to Primaria
                (5, "Amarillo", 30), # 5to y 6to Primaria
                (7, "A", 30),        # 1ro Secundaria
                (8, "A", 30),        # 2do Secundaria
                (9, "A", 30),        # 3ro Secundaria
                (10, "A", 30),       # Pre Academia
            ]
            for id_grado, nombre, vacantes in secciones_verano_default:
                db.add(models.Seccion(
                    id_grado=id_grado,
                    id_anio_escolar=anio_id,
                    nombre=nombre,
                    vacantes=vacantes,
                ))
                count += 1
        else:
            # Regular: una sección 'A' por cada grado existente (1 a 11)
            for grado in db.query(models.Grado).all():
                db.add(models.Seccion(
                    id_grado=grado.id_grado,
                    id_anio_escolar=anio_id,
                    nombre="A",
                    vacantes=30,
                ))
                count += 1

    db.commit()
    return count


@router.post("/anios/", response_model=schemas.AnioEscolarResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(requiere_permiso("academico", "estructura", "agregar"))])
def crear_anio(anio: schemas.AnioEscolarCreate, background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user) ):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")
    # 1. Validación de Fechas
    if anio.fecha_fin and anio.fecha_fin <= anio.fecha_inicio:
        raise HTTPException(
            status_code=400, 
            detail="La fecha de fin debe ser posterior a la fecha de inicio."
        )
    
    try:
        # 2. Calcular estado inicial según la fecha de hoy
        hoy = date.today()
        estado_inicial = anio.fecha_inicio <= hoy <= anio.fecha_fin

        # 3. Intentar Crear
        # Ignoramos el campo 'activo' que viene del front, usamos el calculado
        datos_anio = anio.model_dump()
        datos_anio['activo'] = estado_inicial
        
        nuevo = models.AnioEscolar(**datos_anio)
        db.add(nuevo)
        db.commit()
        db.refresh(nuevo)

        # Ejecutamos la revisión general por si hay solapamientos (opcional)
        actualizar_estado_anios(db, background_tasks)

        # Generar automáticamente los grados/secciones del nuevo año
        try:
            _generar_estructura_para_anio(db, nuevo.id_anio_escolar)
        except Exception as e:
            print(f"Error generando estructura para el año {nuevo.id_anio_escolar}: {e}")

        return nuevo

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400, 
            detail=f"El ID '{anio.id_anio_escolar}' ya existe. Por favor usa otro."
        )
    except Exception as e:
        db.rollback()
        print(f"Error no controlado: {e}")
        raise HTTPException(status_code=500, detail="Error interno del servidor")

# --- NUEVO ENDPOINT: Editar fechas de un año existente ---
@router.patch("/anios/{anio_id}", dependencies=[Depends(requiere_permiso("academico", "estructura", "editar"))])
@avisar_si_falla_la_base("No se pudo terminar de guardar el año. Recarga la página para ver cómo quedó antes de volver a intentarlo.")
def editar_anio(anio_id: str, datos: EditarAnioRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")
    
    db_anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == anio_id).first()
    if not db_anio:
        raise HTTPException(status_code=404, detail="Año no encontrado")
    
    if datos.fecha_fin <= datos.fecha_inicio:
        raise HTTPException(status_code=400, detail="La fecha de fin debe ser posterior a la fecha de inicio.")

    # ¿Las fechas nuevas vuelven a abrir un año que ya se cerró? Se mira ANTES
    # de cambiar nada: si la tabla del registro aún no existe, la consulta
    # hace rollback y no debe llevarse por delante las fechas nuevas.
    from . import cierre
    hoy = date.today()
    reabre = datos.fecha_inicio <= hoy <= datos.fecha_fin
    registro = cierre.cierre_vigente(db, anio_id, bloquear=True) if reabre else None
    if registro is not None and not datos.revertir_cierre:
        try:
            info = cierre.resumen(db, registro)
        except ValueError as e:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(e))
        db.rollback()
        raise HTTPException(status_code=409, detail={
            "codigo": "CIERRE_POR_REVERTIR",
            "mensaje": "Este año ya se cerró. Al aplazarlo se deshace lo que hizo el cierre.",
            "resumen": info,
        })

    db_anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == anio_id).first()
    db_anio.fecha_inicio = datos.fecha_inicio
    db_anio.fecha_fin = datos.fecha_fin
    db_anio.tipo = datos.tipo
    # `activo` NO se toca aquí: lo pone actualizar_estado_anios, que es quien
    # sabe ejecutar el cierre si las fechas nuevas dejan el año en el pasado.
    # Antes se ponía directamente y acortar un año en curso lo apagaba sin
    # cerrarlo (sin evaluación ni registro).

    revertido, apuntes = None, []
    try:
        if registro is not None:
            revertido = cierre.revertir(db, registro, current_user.get("id"), current_user, apuntes)
        db.commit()
    except ValueError as e:  # registro dañado, o ya hay exámenes de recuperación pagados
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except SQLAlchemyError:
        db.rollback()
        logger.exception("No se pudo editar el año %s", anio_id)
        raise HTTPException(status_code=503, detail=(
            "No se pudo guardar en la base de datos. No se cambió nada (ni las fechas ni el cierre); "
            "inténtalo de nuevo en un momento."))
    if apuntes:
        from app.modules.finance import ajustes
        ajustes.anotar(*apuntes)

    consultas.olvidar_anio_activo()
    actualizar_estado_anios(db, background_tasks)

    # Sin bimestres guardados, el año se reparte en cuatro tramos según sus
    # fechas, y en verano es un tramo único: cambiarlas también mueve reportes.
    conducta = _reacomodar_conducta(db, anio_id)

    # Al cambiar las fechas, las pensiones pendientes que quedaron fuera del nuevo
    # rango de meses ya no tienen sentido: se limpian automáticamente para los
    # alumnos matriculados en este año (respeta verano y no toca pensiones pagadas).
    from app.modules.enrollment import models as er_models
    from app.modules.finance.service import FinanceService
    ids_alumnos = [row[0] for row in db.query(er_models.Matricula.id_alumno).filter(
        er_models.Matricula.id_anio_escolar == anio_id
    ).distinct().all()]
    eliminadas = 0
    if ids_alumnos:
        eliminadas = FinanceService.limpiar_pensiones_fuera_de_rango(db, ids_alumnos=ids_alumnos)

    return {"message": "Año académico actualizado correctamente", "pensiones_fuera_de_rango_eliminadas": eliminadas,
            "conducta": conducta, "cierre_revertido": revertido}

@router.patch("/anios/{anio_id}/inscripciones", dependencies=[Depends(requiere_permiso("academico", "estructura", "editar"))])
def configurar_inscripciones(anio_id: str, fechas: schemas.InscripcionUpdate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    
    db_anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == anio_id).first()
    if not db_anio:
        raise HTTPException(status_code=404, detail="Año no encontrado")
    
    # Validación simple
    if fechas.fin_inscripcion < fechas.inicio_inscripcion:
        raise HTTPException(status_code=400, detail="La fecha de fin no puede ser anterior al inicio.")

    db_anio.inicio_inscripcion = fechas.inicio_inscripcion
    db_anio.fin_inscripcion = fechas.fin_inscripcion
    
    db.commit()
    return {"message": "Fechas de inscripción actualizadas correctamente"}

# --- BIMESTRES ---
# Números romanos para mensajes de error legibles por un administrador del
# colegio, que no tiene por qué saber qué es un índice de lista.
_ROMANO_BIMESTRE = {1: "I", 2: "II", 3: "III", 4: "IV"}


def _reparto_automatico_bimestres(inicio: date, fin: date) -> list[schemas.BimestreItem]:
    """El año escolar en cuatro tramos iguales, calculado al vuelo.

    Solo se usa como propuesta cuando el colegio todavía no guardó fechas
    reales (ver GET /bimestres/{anio_id}): nunca se escribe en la base desde
    aquí. Misma idea que `_repartido` en app/modules/behavior/bimestres.py,
    pero sin importar ese módulo para no acoplar un router a otro dominio.
    """
    dias = (fin - inicio).days
    tramos = []
    for n in range(1, 5):
        desde = inicio + timedelta(days=dias * (n - 1) // 4)
        hasta = inicio + timedelta(days=dias * n // 4)
        tramos.append(schemas.BimestreItem(numero=n, fecha_inicio=desde, fecha_fin=hasta))
    return tramos


@router.get("/bimestres/{anio_id}", response_model=schemas.BimestresResponse)
def obtener_bimestres(anio_id: str, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    """Los cuatro bimestres del año, para la pestaña Estructura Escolar.

    Si el colegio ya los guardó, se devuelven esos. Si no hay ninguno
    guardado todavía, se calcula al vuelo un reparto en cuatro tramos
    iguales (sin tocar la base) y se marca `guardado=False` para que el
    front avise de que son aproximados y hay que revisarlos.
    """
    anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == anio_id).first()
    if not anio:
        raise HTTPException(status_code=404, detail="El año escolar indicado no existe")

    # En años de verano no aplican bimestres (clases continuas)
    if anio.tipo == "VERANO":
        return schemas.BimestresResponse(
            id_anio_escolar=anio_id,
            guardado=True,
            bimestres=[],
        )

    guardados = db.query(models.Bimestre).filter(
        models.Bimestre.id_anio_escolar == anio_id
    ).order_by(models.Bimestre.numero).all()

    if guardados:
        return schemas.BimestresResponse(
            id_anio_escolar=anio_id,
            guardado=True,
            bimestres=[
                schemas.BimestreItem(numero=b.numero, fecha_inicio=b.fecha_inicio, fecha_fin=b.fecha_fin)
                for b in guardados
            ],
        )

    if not anio.fecha_fin or anio.fecha_fin <= anio.fecha_inicio:
        raise HTTPException(
            status_code=400,
            detail="El año escolar no tiene un periodo de clases válido (falta la fecha de fin, o es anterior al inicio). "
                   "Corrígelo primero en 'Editar Fechas' del año académico.",
        )

    return schemas.BimestresResponse(
        id_anio_escolar=anio_id,
        guardado=False,
        bimestres=_reparto_automatico_bimestres(anio.fecha_inicio, anio.fecha_fin),
    )


@router.put("/bimestres/{anio_id}", response_model=schemas.BimestresResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "editar"))])
def guardar_bimestres(anio_id: str, datos: schemas.BimestresUpdate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    """Guarda (upsert por número) las fechas reales de los cuatro bimestres.

    Todos los mensajes de error están pensados para que los lea un
    administrador del colegio, no un programador: dicen qué bimestre está
    mal y por qué.
    """
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == anio_id).first()
    if not anio:
        raise HTTPException(status_code=404, detail="El año escolar indicado no existe")

    if anio.tipo == "VERANO":
        raise HTTPException(
            status_code=400,
            detail="Los años de ciclo verano no utilizan calendario de bimestres ya que sus clases son continuas.",
        )

    if not anio.fecha_fin:
        raise HTTPException(
            status_code=400,
            detail="El año escolar no tiene fecha de fin configurada. Complétala en 'Editar Fechas' antes de guardar los bimestres.",
        )

    # 1) Deben venir los cuatro números 1-4, cada uno una sola vez.
    numeros = sorted(b.numero for b in datos.bimestres)
    if numeros != [1, 2, 3, 4]:
        raise HTTPException(
            status_code=400,
            detail="Debes enviar los cuatro bimestres (I, II, III y IV), cada uno exactamente una vez.",
        )

    ordenados = sorted(datos.bimestres, key=lambda b: b.numero)

    # 2) En cada bimestre, la fecha de inicio debe ser anterior a la de fin.
    for b in ordenados:
        if b.fecha_inicio >= b.fecha_fin:
            raise HTTPException(
                status_code=400,
                detail=f"En el bimestre {_ROMANO_BIMESTRE[b.numero]}, la fecha de inicio ({b.fecha_inicio.isoformat()}) "
                       f"debe ser anterior a la fecha de fin ({b.fecha_fin.isoformat()}).",
            )

    # 3) No pueden solaparse: cada bimestre debe empezar en la fecha en que
    # termina el anterior, o después (tocarse el mismo día está permitido —
    # es como sale el reparto automático, y así lo interpreta
    # `bimestre_de` en app/modules/behavior/bimestres.py: ese día pasa a
    # contar para el bimestre que empieza). Solo se rechaza si de verdad
    # empieza ANTES de que el anterior termine. Comparar pares consecutivos
    # ya ordenados por número basta para garantizar que ninguno se cruza.
    for anterior, actual in zip(ordenados, ordenados[1:]):
        if actual.fecha_inicio < anterior.fecha_fin:
            raise HTTPException(
                status_code=400,
                detail=f"El bimestre {_ROMANO_BIMESTRE[actual.numero]} empieza el {actual.fecha_inicio.isoformat()}, "
                       f"antes de que termine el bimestre {_ROMANO_BIMESTRE[anterior.numero]} "
                       f"({anterior.fecha_fin.isoformat()}). Ajusta las fechas para que no se crucen.",
            )

    # 4) Deben caer dentro del año escolar.
    for b in ordenados:
        if b.fecha_inicio < anio.fecha_inicio or b.fecha_fin > anio.fecha_fin:
            raise HTTPException(
                status_code=400,
                detail=f"El bimestre {_ROMANO_BIMESTRE[b.numero]} ({b.fecha_inicio.isoformat()} a {b.fecha_fin.isoformat()}) "
                       f"se sale del periodo del año escolar ({anio.fecha_inicio.isoformat()} a {anio.fecha_fin.isoformat()}). "
                       "Ajusta la fecha para que quede dentro de ese rango.",
            )

    # Upsert por número: actualiza si ya existe la fila de ese bimestre, la
    # crea si no.
    existentes = {
        b.numero: b for b in db.query(models.Bimestre).filter(
            models.Bimestre.id_anio_escolar == anio_id
        ).all()
    }
    for b in ordenados:
        fila = existentes.get(b.numero)
        if fila:
            fila.fecha_inicio = b.fecha_inicio
            fila.fecha_fin = b.fecha_fin
        else:
            db.add(models.Bimestre(
                id_anio_escolar=anio_id,
                numero=b.numero,
                fecha_inicio=b.fecha_inicio,
                fecha_fin=b.fecha_fin,
            ))

    db.commit()

    return schemas.BimestresResponse(id_anio_escolar=anio_id, guardado=True, bimestres=ordenados,
                                     conducta=_reacomodar_conducta(db, anio_id))


def _reacomodar_conducta(db: Session, anio_id: str) -> Optional[dict]:
    """Pasa las notas de conducta al bimestre que les toca con las fechas nuevas.

    Va aparte y después del commit de las fechas: si fallara, las fechas ya
    quedaron guardadas y basta con volver a guardar para reintentarlo. Devuelve
    None en ese caso, para que la pantalla avise.
    """
    from app.modules.behavior.reacomodo import reacomodar_notas_conducta
    try:
        resumen = reacomodar_notas_conducta(db, anio_id)
        db.commit()
        if any(resumen.values()):
            print(f"[CONDUCTA] Año {anio_id}, notas reacomodadas a las fechas nuevas: {resumen}")
        return resumen
    except Exception as e:
        db.rollback()
        print(f"[CONDUCTA] No se pudieron reacomodar las notas del año {anio_id}: {e}")
        return None


# NOTA: el cierre de año ya NO es manual. Ocurre automáticamente cuando pasa la
# fecha de fin del año (ver `actualizar_estado_anios` -> `_procesar_cierre_automatico`),
# que inhabilita a los docentes y ejecuta la evaluación de fin de año + correos.

@router.post("/anios/copiar-estructura", dependencies=[Depends(requiere_permiso("academico", "estructura", "agregar"))])
def copiar_estructura(data: schemas.CopiarEstructuraRequest, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    # 1. Validar destino
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    anio_dest = db.query(models.AnioEscolar).filter_by(id_anio_escolar=data.anio_destino).first()
    if not anio_dest:
        raise HTTPException(status_code=404, detail="Año destino no existe")

    # 2. Obtener secciones origen
    secciones_origen = db.query(models.Seccion).filter_by(id_anio_escolar=data.anio_origen).all()
    
    if not secciones_origen:
        raise HTTPException(status_code=400, detail="El año origen no tiene secciones")

    count = 0
    for sec in secciones_origen:
        # Verificar si ya existe para no duplicar
        existe = db.query(models.Seccion).filter_by(
            id_anio_escolar=data.anio_destino,
            id_grado=sec.id_grado,
            nombre=sec.nombre
        ).first()

        if not existe:
            nueva = models.Seccion(
                id_grado=sec.id_grado,
                id_anio_escolar=data.anio_destino,
                nombre=sec.nombre,
                vacantes=sec.vacantes
            )
            db.add(nueva)
            count += 1
    
    db.commit()
    return {"message": f"Se copiaron {count} secciones correctamente."}

@router.get("/anios/", response_model=List[schemas.AnioEscolarResponse])
def listar_anios(background_tasks: BackgroundTasks, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    # ¡MAGIA AQUÍ!
    # Antes de devolver la lista, actualizamos los estados automáticamente
    actualizar_estado_anios(db, background_tasks)
    
    return db.query(models.AnioEscolar).all()


# --- NIVELES ---
@router.post("/niveles/", response_model=schemas.NivelResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "agregar"))])
def crear_nivel(nivel: schemas.NivelCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")


    nuevo = models.Nivel(**nivel.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

@router.get("/niveles/", response_model=List[schemas.NivelResponse])
def listar_niveles(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    # Sin ORDER BY el orden lo decide MySQL y no está garantizado: Primaria
    # (id 1) tiene que salir antes que Secundaria (id 2).
    return db.query(models.Nivel).order_by(models.Nivel.id_nivel).all()

@router.get("/niveles-cursos/", response_model=List[schemas.NivelConCursosResponse])
def listar_niveles_con_cursos(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes acceder esta información.")
    # El joinedload trae niveles, grados y cursos en una sola consulta con JOIN,
    # y el orden de las filas de ese JOIN no tiene por qué respetar el de la
    # tabla nivel: por eso salía Secundaria antes que Primaria. Se pide
    # explícitamente. (El orden de los grados dentro de cada nivel ya lo fija
    # el `order_by` de la relación Nivel.grados.)
    return db.query(models.Nivel).options(
        joinedload(models.Nivel.grados).joinedload(models.Grado.planes_estudio).joinedload(models.PlanEstudio.curso)
    ).order_by(models.Nivel.id_nivel).all()


# --- GRADOS ---
@router.post("/grados/", response_model=schemas.GradoResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "agregar"))])
def crear_grado(grado: schemas.GradoCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    nuevo = models.Grado(**grado.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

@router.get("/grados/", response_model=List[schemas.GradoResponse])
def listar_grados(nivel_id: int = None, db: Session = Depends(get_db)):
    # Agregamos filtro por nivel si se necesita
    query = db.query(models.Grado).options(joinedload(models.Grado.nivel))
    if nivel_id:
        query = query.filter(models.Grado.id_nivel == nivel_id)
    return query.all()

@router.put("/grados/{grado_id}", response_model=schemas.GradoResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "editar"))])
def actualizar_grado(grado_id: int, grado: schemas.GradoCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    db_grado = db.query(models.Grado).filter(models.Grado.id_grado == grado_id).first()
    if not db_grado:
        raise HTTPException(status_code=404, detail="Grado no encontrado")
    
    for key, value in grado.model_dump().items():
        setattr(db_grado, key, value)
    
    db.commit()
    db.refresh(db_grado)
    return db_grado

@router.delete("/grados/{grado_id}", dependencies=[Depends(requiere_permiso("academico", "estructura", "eliminar"))])
def eliminar_grado(grado_id: int, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    db_grado = db.query(models.Grado).filter(models.Grado.id_grado == grado_id).first()
    if not db_grado:
        raise HTTPException(status_code=404, detail="Grado no encontrado")
    
    # Verificar si tiene secciones (relación backref en models)
    # Nota: Asegúrate de que tu modelo Grado tenga la relación 'secciones' o haz query manual
    secciones_count = db.query(models.Seccion).filter(models.Seccion.id_grado == grado_id).count()
    if secciones_count > 0:
         raise HTTPException(
            status_code=400, 
            detail=f"No se puede eliminar: El grado tiene {secciones_count} secciones asignadas."
        )
    
    db.delete(db_grado)
    db.commit()
    return {"message": "Grado eliminado"}


# --- SECCIONES (¡MODIFICADO!) ---
@router.post("/secciones/", response_model=schemas.SeccionResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "agregar"))])
def crear_seccion(seccion: schemas.SeccionCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    # 1. Validar que el año escolar exista
    anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == seccion.id_anio_escolar).first()
    if not anio:
        raise HTTPException(status_code=404, detail="El año escolar indicado no existe")

    # 2. VALIDACIÓN DE DUPLICADOS (NUEVO)
    # Buscamos si ya existe una sección con el mismo nombre, en el mismo grado y año.
    seccion_existente = db.query(models.Seccion).filter(
        models.Seccion.id_anio_escolar == seccion.id_anio_escolar,
        models.Seccion.id_grado == seccion.id_grado,
        models.Seccion.nombre == seccion.nombre
    ).first()

    if seccion_existente:
        raise HTTPException(
            status_code=400, 
            detail=f"La sección '{seccion.nombre}' ya existe en este grado para el año {seccion.id_anio_escolar}."
        )

    # 3. Crear si no existe
    nuevo = models.Seccion(**seccion.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

@router.get("/secciones/", response_model=List[schemas.SeccionResponse])
def listar_secciones(
    grado_id: int = None, 
    anio_id: str = None, 
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    Lista secciones con filtros obligatorios para el frontend:
    - grado_id: Para ver secciones.
    - anio_id: Para ver solo las del año.
    """
    query = db.query(models.Seccion).options(joinedload(models.Seccion.grado))

    if grado_id:
        query = query.filter(models.Seccion.id_grado == grado_id)

    if anio_id:
        query = query.filter(models.Seccion.id_anio_escolar == anio_id)

    secciones = query.all()
    _adjuntar_ocupacion(db, secciones)
    return secciones


def _adjuntar_ocupacion(db: Session, secciones):
    """Calcula y adjunta el atributo 'ocupadas' (matrículas activas) y el 'desglose_grados' a cada sección."""
    from sqlalchemy import func
    from app.modules.enrollment import models as enrollment_models

    ids = [s.id_seccion for s in secciones]
    if not ids:
        return

    # 1. Conteo total de matrículas activas por sección
    conteos = dict(
        db.query(
            enrollment_models.Matricula.id_seccion,
            func.count(enrollment_models.Matricula.id_matricula)
        ).filter(
            enrollment_models.Matricula.id_seccion.in_(ids),
            enrollment_models.Matricula.estado.notin_(["RETIRADO", "ANULADO"])
        ).group_by(enrollment_models.Matricula.id_seccion).all()
    )

    # 2. Desglose de inscritos por grado para cada sección
    grados_dict = {g.id_grado: g.nombre for g in db.query(models.Grado).all()}

    desglose_filas = db.query(
        enrollment_models.Matricula.id_seccion,
        enrollment_models.Matricula.id_grado,
        func.count(enrollment_models.Matricula.id_matricula)
    ).filter(
        enrollment_models.Matricula.id_seccion.in_(ids),
        enrollment_models.Matricula.estado.notin_(["RETIRADO", "ANULADO"])
    ).group_by(
        enrollment_models.Matricula.id_seccion,
        enrollment_models.Matricula.id_grado
    ).all()

    desglose_por_seccion: Dict[int, list] = {}
    for id_sec, id_gra, total in desglose_filas:
        if id_sec not in desglose_por_seccion:
            desglose_por_seccion[id_sec] = []
        desglose_por_seccion[id_sec].append({
            "id_grado": id_gra,
            "nombre": grados_dict.get(id_gra, f"Grado {id_gra}"),
            "conteo": total
        })

    for s in secciones:
        s.ocupadas = conteos.get(s.id_seccion, 0)
        s.desglose_grados = desglose_por_seccion.get(s.id_seccion, [])

@router.get("/secciones/{anio_id}", response_model=List[schemas.SeccionResponse])
def listar_secciones_por_anio_url(anio_id: str, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    """
    Este endpoint ahora coincide con la ruta: /academic/secciones/2025-1
    """
    secciones = (
        db.query(models.Seccion)
        .options(joinedload(models.Seccion.grado).joinedload(models.Grado.nivel))
        .filter(models.Seccion.id_anio_escolar == anio_id)
        .all()
    )
    _adjuntar_ocupacion(db, secciones)
    return secciones

@router.get("/cursos-por-seccion/{seccion_id}", response_model=List[schemas.CursoResponse])
def obtener_cursos_de_seccion(seccion_id: int, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    # 1. Buscamos la sección para saber qué grado es
    seccion = (
        db.query(models.Seccion)
        .options(joinedload(models.Seccion.grado).joinedload(models.Grado.nivel))
        .filter(models.Seccion.id_seccion == seccion_id)
        .first()
    )
    if not seccion:
        raise HTTPException(status_code=404, detail="Sección no encontrada")

    anio = db.query(models.AnioEscolar).filter(models.AnioEscolar.id_anio_escolar == seccion.id_anio_escolar).first()
    if anio and anio.tipo == "VERANO":
        from app.modules.verano import service as verano_service
        grupo_clave, _ = verano_service.grupo_por_grado(seccion.grado)
        query_cursos = db.query(models.Curso).filter(models.Curso.es_verano == True)
        if grupo_clave:
            cursos = query_cursos.filter(
                (models.Curso.grupo_verano == grupo_clave) | (models.Curso.tipo_verano == "TALLER")
            ).all()
        else:
            cursos = query_cursos.all()
        return cursos

    # 2. Año regular: Buscamos los cursos vinculados a ese grado en el Plan de Estudios
    cursos = (
        db.query(models.Curso)
        .join(models.PlanEstudio, models.PlanEstudio.id_curso == models.Curso.id_curso)
        .filter(models.PlanEstudio.id_grado == seccion.id_grado)
        .all()
    )
    
    return cursos


@router.put("/secciones/{seccion_id}", response_model=schemas.SeccionResponse, dependencies=[Depends(requiere_permiso("academico", "estructura", "editar"))])
def actualizar_seccion(seccion_id: int, seccion: schemas.SeccionCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")


    db_seccion = db.query(models.Seccion).filter(models.Seccion.id_seccion == seccion_id).first()
    if not db_seccion:
        raise HTTPException(status_code=404, detail="Sección no encontrada")
    
    for key, value in seccion.model_dump().items():
        setattr(db_seccion, key, value)
    
    db.commit()
    db.refresh(db_seccion)
    return db_seccion

@router.delete("/secciones/{seccion_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(requiere_permiso("academico", "estructura", "eliminar"))])
def eliminar_seccion(seccion_id: int, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    db_seccion = db.query(models.Seccion).filter(models.Seccion.id_seccion == seccion_id).first()
    if not db_seccion:
        raise HTTPException(status_code=404, detail="Sección no encontrada")
    
    db.delete(db_seccion)
    db.commit()
    return None


# --- ÁREAS ---
def _asegurar_columnas_area(db: Session):
    """Garantiza que la tabla `area` tenga las columnas `orden_primaria` y `orden_secundaria`."""
    try:
        db.execute(text("ALTER TABLE `area` ADD COLUMN IF NOT EXISTS `orden_primaria` INT NULL AFTER `nombre`, ADD COLUMN IF NOT EXISTS `orden_secundaria` INT NULL AFTER `orden_primaria`"))
        db.commit()
    except Exception:
        db.rollback()
        try:
            res1 = db.execute(text("SHOW COLUMNS FROM `area` LIKE 'orden_primaria'")).fetchone()
            if not res1:
                db.execute(text("ALTER TABLE `area` ADD COLUMN `orden_primaria` INT NULL AFTER `nombre`"))
                db.commit()
            res2 = db.execute(text("SHOW COLUMNS FROM `area` LIKE 'orden_secundaria'")).fetchone()
            if not res2:
                db.execute(text("ALTER TABLE `area` ADD COLUMN `orden_secundaria` INT NULL AFTER `orden_primaria`"))
                db.commit()
        except Exception:
            db.rollback()

@router.post("/areas/", response_model=schemas.AreaResponse, dependencies=[Depends(requiere_permiso("academico", "cursos", "agregar"))])
def crear_area(area: schemas.AreaCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    try:
        nuevo = models.Area(**area.model_dump())
        db.add(nuevo)
        db.commit()
        db.refresh(nuevo)
        return nuevo
    except Exception:
        db.rollback()
        _asegurar_columnas_area(db)
        nuevo = models.Area(**area.model_dump())
        db.add(nuevo)
        db.commit()
        db.refresh(nuevo)
        return nuevo

@router.get("/areas/", response_model=List[schemas.AreaResponse])
def listar_areas(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    try:
        return db.query(models.Area).all()
    except Exception:
        db.rollback()
        _asegurar_columnas_area(db)
        return db.query(models.Area).all()


# --- CURSOS ---
@router.post("/cursos/", response_model=schemas.CursoResponse, dependencies=[Depends(requiere_permiso("academico", "cursos", "agregar"))])
def crear_curso(curso: schemas.CursoCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    nuevo = models.Curso(**curso.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

@router.get("/cursos/", response_model=List[schemas.CursoResponse])
def listar_cursos(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    # Puedes agregar joinedload(models.Curso.area) si quieres ver el nombre del área
    return db.query(models.Curso).all()

# Grupos de verano (clave -> etiqueta), en el orden en que se muestran
GRUPOS_VERANO = [
    ("PRIM_1_2", "1ro y 2do de Primaria"),
    ("PRIM_3_4", "3ro y 4to de Primaria"),
    ("PRIM_5_6", "5to y 6to de Primaria"),
    ("SEC_1", "1ro de Secundaria"),
    ("SEC_2", "2do de Secundaria"),
    ("SEC_3", "3ro de Secundaria"),
    ("PRE_ACADEMIA", "Pre Academia"),
]

@router.get("/cursos-verano/")
def listar_cursos_verano(db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    """Cursos de verano organizados por grupo (fijos) + talleres."""
    fijos = db.query(models.Curso).filter(
        models.Curso.es_verano == True,          # noqa: E712
        models.Curso.tipo_verano == "FIJO",
    ).all()
    talleres = db.query(models.Curso).filter(
        models.Curso.es_verano == True,          # noqa: E712
        models.Curso.tipo_verano == "TALLER",
    ).all()

    grupos = []
    for clave, etiqueta in GRUPOS_VERANO:
        cursos = [
            {"id_curso": c.id_curso, "nombre": c.nombre, "id_area": c.id_area, "minutos_semanales": c.minutos_semanales}
            for c in fijos if c.grupo_verano == clave
        ]
        grupos.append({"clave": clave, "etiqueta": etiqueta, "cursos": cursos})

    return {
        "grupos": grupos,
        "talleres": [
            {"id_curso": c.id_curso, "nombre": c.nombre, "id_area": c.id_area, "minutos_semanales": c.minutos_semanales}
            for c in talleres
        ],
    }

@router.put("/cursos/{curso_id}", response_model=schemas.CursoResponse, dependencies=[Depends(requiere_permiso("academico", "cursos", "editar"))])
def actualizar_curso(curso_id: int, curso_data: schemas.CursoCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    db_curso = db.query(models.Curso).filter(models.Curso.id_curso == curso_id).first()
    if not db_curso:
        raise HTTPException(status_code=404, detail="Curso no encontrado")
    
    for key, value in curso_data.model_dump().items():
        setattr(db_curso, key, value)
    
    db.commit()
    db.refresh(db_curso)
    return db_curso

@router.delete("/cursos/{curso_id}", dependencies=[Depends(requiere_permiso("academico", "cursos", "eliminar"))])
def eliminar_curso(
    curso_id: int, 
    grados_ids: Optional[List[int]] = Query(None), 
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    db_curso = db.query(models.Curso).filter(models.Curso.id_curso == curso_id).first()
    if not db_curso:
        raise HTTPException(status_code=404, detail="Curso no encontrado")
    
    if grados_ids:
        # Desvincular de grados específicos
        db.query(models.PlanEstudio).filter(
            models.PlanEstudio.id_curso == curso_id,
            models.PlanEstudio.id_grado.in_(grados_ids)
        ).delete(synchronize_session=False)
        mensaje = "Curso desvinculado de los grados seleccionados"
    else:
        # Eliminación total
        db.query(models.PlanEstudio).filter(models.PlanEstudio.id_curso == curso_id).delete(synchronize_session=False)
        db.delete(db_curso)
        mensaje = "Curso eliminado por completo del sistema"
    
    db.commit()
    return {"message": mensaje}


# --- PLAN ESTUDIO (Asignación Masiva) ---
@router.put("/plan-estudio/batch/{curso_id}", dependencies=[Depends(requiere_permiso("academico", "cursos", "editar"))])
def actualizar_plan_estudio_batch(
    curso_id: int, 
    grados: List[int] = Body(...), # Usamos Body explícito para recibir la lista [1, 2, 3]
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    # 1. Limpiar asignaciones previas
    db.query(models.PlanEstudio).filter(
        models.PlanEstudio.id_curso == curso_id
    ).delete(synchronize_session=False)
    
    # 2. Insertar nuevas
    for grado_id in grados:
        nuevo = models.PlanEstudio(id_curso=curso_id, id_grado=grado_id)
        db.add(nuevo)
    
    db.commit()
    return {"message": "Plan de estudio actualizado correctamente"}

@router.post("/plan-estudio/", response_model=schemas.PlanEstudioResponse, dependencies=[Depends(requiere_permiso("academico", "cursos", "editar"))])
def asignar_curso_a_grado(plan: schemas.PlanEstudioCreate, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes modificar esta información.")

    existe = db.query(models.PlanEstudio).filter(
        models.PlanEstudio.id_curso == plan.id_curso,
        models.PlanEstudio.id_grado == plan.id_grado
    ).first()
    
    if existe:
        raise HTTPException(status_code=400, detail="Este curso ya está asignado a este grado")

    nuevo = models.PlanEstudio(**plan.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

#--- Para el horario
@router.get("/secciones-horario/{anio_id}", response_model=List[schemas.SeccionHorarioResponse])
def obtener_secciones_para_constructor(anio_id: str, db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)):
    """
    Endpoint exclusivo para el constructor de horarios.
    Trae las secciones de un año específico incluyendo la info del grado y ordenadas por nivel y grado.
    """
    secciones = db.query(models.Seccion)\
        .join(models.Grado, models.Grado.id_grado == models.Seccion.id_grado)\
        .options(joinedload(models.Seccion.grado))\
        .filter(models.Seccion.id_anio_escolar == anio_id)\
        .order_by(models.Grado.id_nivel, models.Grado.orden, models.Seccion.nombre)\
        .all()
    
    return secciones