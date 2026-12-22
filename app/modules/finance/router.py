import os
import uuid
import calendar
from fastapi import APIRouter, Depends, HTTPException, status,File, UploadFile, Form
from sqlalchemy.orm import Session, joinedload
from datetime import datetime, date, timedelta
from typing import List,Optional
from decimal import Decimal
from sqlalchemy import func, extract, or_, and_
from app.db.database import get_db
from app.core.util.errores_bd import avisar_si_falla_la_base
from app.core.util.permisos import requiere_permiso, exigir_permiso
from sqlalchemy.exc import SQLAlchemyError
from . import models, schemas
from . import ajustes
from . import cargos_anuales
from . import exoneracion_pago
from . import vencimientos
from app.modules.academic import models as academic_models
from app.modules.users.alumno import models as user_models
from app.modules.enrollment import models as er_models
from .service import FinanceService
from .crep import normalizar_operacion
from app.core.util.security import get_current_user, require_roles, require_service_key
from app.core.util import busqueda as busqueda_util
from app.core.util import archivos
from app.core.util import media as media_util


router = APIRouter(prefix="/finance", tags=["Finanzas"])


# Configuración básica (puedes moverla a tu archivo de constantes)
# 1. Obtenemos la ruta de este archivo (virtual)
FILE_DIR = os.path.dirname(os.path.abspath(__file__)) 

# 2. Subimos 3 niveles: virtual -> modules -> app -> Backend
# Esto garantiza que BASE_DIR sea la carpeta raíz del proyecto Backend
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(FILE_DIR)))
UPLOAD_DIR = "media/tramites_adjuntos"
ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
# ==========================================
# 1. GESTIÓN DE TIPOS DE TRÁMITE (ADMIN)
# ==========================================

@router.get("/tramites-tipos/", response_model=List[schemas.TipoTramiteResponse])
def listar_tipos_tramite(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    """Lista todos los tipos de trámite configurados en el sistema."""
    return db.query(models.TipoTramite).all()

@router.get("/tramites-tipos/alumnos", response_model=List[schemas.TipoTramiteResponse])
def listar_tipos_tramite_alumnos(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ALUMNO":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    """
    Lista los tipos de trámite visibles para los alumnos.
    - Filtra automáticamente procesos de Matrícula y Vacante para evitar confusiones.
    - Filtra por el periodo académico vigente (REGULAR/VERANO) según el año escolar
      activo; los trámites marcados como 'AMBOS' se muestran siempre. Así, en el ciclo
      de Verano el alumno solo ve trámites de VERANO (y AMBOS), y viceversa.
    """
    query = db.query(models.TipoTramite).filter(
        models.TipoTramite.activo == True,
        ~models.TipoTramite.nombre.ilike("%VACANTE%"),
        ~models.TipoTramite.nombre.ilike("%MATRICULA%")
    )

    # Periodo vigente según el año escolar activo. Si no hay año activo, no filtramos
    # por periodo para no ocultar todos los trámites entre ciclos.
    anio_activo = db.query(academic_models.AnioEscolar).filter(
        academic_models.AnioEscolar.activo == True
    ).first()
    if anio_activo:
        periodo_actual = anio_activo.tipo or "REGULAR"
        query = query.filter(models.TipoTramite.periodo_academico.in_([periodo_actual, "AMBOS"]))

    return query.all()

@router.post("/tramites-tipos/", response_model=schemas.TipoTramiteResponse, dependencies=[Depends(requiere_permiso("tramites_finanzas", "config", "agregar"))])
def crear_tipo_tramite(tramite: schemas.TipoTramiteCreate, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    """Crea un nuevo tipo de trámite con validación de unicidad para VACANTE."""
    
    # 1. Convertimos el nombre a Mayúsculas para una comparación segura
    nombre_nuevo = tramite.nombre.upper()

    # 2. Validamos si el nombre contiene la palabra clave restrictiva
    if "VACANTE" in nombre_nuevo:
        # Buscamos en la base de datos si ya existe algún trámite que contenga 'VACANTE'
        existe_vacante = db.query(models.TipoTramite).filter(
            models.TipoTramite.nombre.ilike("%VACANTE%")
        ).first()
        
        if existe_vacante:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Operación denegada: Ya existe el trámite '{existe_vacante.nombre}'. "
                       f"Solo se permite un tipo de trámite de VACANTE."
            )

    # 3. Si pasa la validación, creamos el registro
    nuevo = models.TipoTramite(**tramite.model_dump())
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo

@router.put("/tramites-tipos/{id}", response_model=schemas.TipoTramiteResponse, dependencies=[Depends(requiere_permiso("tramites_finanzas", "config", "editar"))])
def editar_tipo_tramite(id: int, tramite: schemas.TipoTramiteCreate, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    """Edita un tipo de trámite existente con validación de integridad para VACANTE."""
    db_tramite = db.query(models.TipoTramite).filter(models.TipoTramite.id_tipo_tramite == id).first()
    
    if not db_tramite:
        raise HTTPException(status_code=404, detail="Trámite no encontrado")
    
    # 1. Convertimos el nuevo nombre a mayúsculas para comparar
    nombre_nuevo = tramite.nombre.upper()

    # 2. Si el usuario intenta ponerle "VACANTE" a un trámite...
    if "VACANTE" in nombre_nuevo:
        # Buscamos si ya existe OTRO trámite (con ID diferente) que tenga la palabra VACANTE
        existe_otro = db.query(models.TipoTramite).filter(
            models.TipoTramite.nombre.ilike("%VACANTE%"),
            models.TipoTramite.id_tipo_tramite != id  # Crucial: que no sea el mismo que estamos editando
        ).first()
        
        if existe_otro:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Conflicto de integridad: No se puede renombrar como '{tramite.nombre}' "
                       f"porque ya existe el trámite '{existe_otro.nombre}' configurado para procesos automáticos."
            )

    # 3. Aplicamos los cambios
    update_data = tramite.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_tramite, key, value)
    
    db.commit()
    db.refresh(db_tramite)
    return db_tramite

@router.patch("/tramites-tipos/{id}/estado", dependencies=[Depends(requiere_permiso("tramites_finanzas", "config", "editar"))])
def cambiar_estado_tramite(id: int, activo: bool, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ADMIN":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    """Activa o desactiva un trámite."""
    db_tramite = db.query(models.TipoTramite).filter(models.TipoTramite.id_tipo_tramite == id).first()
    if not db_tramite:
        raise HTTPException(status_code=404, detail="Trámite no encontrado")
    
    db_tramite.activo = activo
    db.commit()
    return {"message": "Estado actualizado"}


# ==========================================
# 2. SOLICITUDES DE TRÁMITE (ALUMNOS)
# ==========================================

def _validar_solicitud_propia(id_alumno: int, current_user: dict, db: Session):
    """Que el alumno del que habla la petición sea el que inició sesión.

    Comprobar solo el rol no bastaba: el id_alumno lo manda el navegador, así
    que un alumno podía escribir el de un compañero y con eso generarle un
    trámite —con su cobro incluido— o leer la lista de los suyos, que trae su
    nombre y su DNI. El rol seguía diciendo ALUMNO y la petición pasaba.

    Se comprueba contra la ficha del alumno, no contra lo que venga en el
    token: el vínculo alumno-usuario vive en la base.
    """
    alumno = db.query(user_models.Alumno).filter(
        user_models.Alumno.id_alumno == id_alumno).first()
    if not alumno or alumno.id_usuario != current_user.get("id"):
        raise HTTPException(
            status_code=403,
            detail="Solo puedes consultar y solicitar tus propios trámites")


@router.post("/solicitudes/", response_model=schemas.SolicitudTramiteResponse)
async def solicitar_tramite(
    id_alumno: int = Form(...),
    id_tipo_tramite: int = Form(...),
    comentario_usuario: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db), 
    current_user: dict = Depends(get_current_user)  
):
    if current_user.get("rol") != "ALUMNO":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    _validar_solicitud_propia(id_alumno, current_user, db)

    """
    Registra la solicitud, guarda el archivo adjunto si existe
    y genera el pago si el trámite tiene costo.
    """
    # 1. Validar Tipo de Trámite
    tipo_tramite = db.query(models.TipoTramite).filter(models.TipoTramite.id_tipo_tramite == id_tipo_tramite).first()
    if not tipo_tramite:
        raise HTTPException(status_code=404, detail="Tipo de trámite no encontrado")

    # 1.b Pensiones al día
    #
    # Va ANTES de guardar el adjunto y antes de crear nada: si se rechaza, no
    # puede quedar ni un archivo suelto en el disco ni media solicitud en la
    # base. El panel ya se lo dice al alumno antes de darle al botón, pero eso
    # depende de lo que tuviera cargado la pantalla; esta es la comprobación
    # que manda.
    if getattr(tipo_tramite, "requiere_pagos_al_dia", False):
        try:
            estado_cuenta = _deuda_vencida(db, id_alumno)
        except Exception:
            # Si la consulta de deuda falla, no se deja a todo el colegio sin
            # poder pedir trámites por un problema que no es del alumno.
            estado_cuenta = None

        if estado_cuenta and not estado_cuenta["al_dia"]:
            n = estado_cuenta["cuotas_vencidas"]
            plural = "s" if n != 1 else ""
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Este trámite exige tener las pensiones al día. Figuras "
                    f"con {n} cuota{plural} vencida{plural} por "
                    f"S/ {estado_cuenta['monto_vencido']:.2f}. Regulariza tu "
                    f"deuda y vuelve a solicitarlo."
                ),
            )

    # 2. Gestión de Archivo (Lógica similar a entregas-tarea)
    url_db = None
    # `file` a secas era verdadero aunque el navegador mandara el campo vacío,
    # y entonces `file.filename` valía "" y se guardaba un archivo sin nombre.
    if file and file.filename:
        absolute_folder = media_util.carpeta_de(UPLOAD_DIR)

        # Nombre único
        file_ext = os.path.splitext(file.filename)[1].lower()
        unique_filename = f"tramite_{id_alumno}_{uuid.uuid4().hex[:8]}{file_ext}"

        # Extensión y tamaño máximo. Va SIN cuota de carpeta: aquí caen los
        # adjuntos de todo el colegio en una sola carpeta, y una cuota que se
        # llenara dejaría a los alumnos sin poder pedir trámites. Cuánto ocupa
        # se vigila desde Panel → Mantenimiento.
        archivos.guardar_subida(file, absolute_folder, unique_filename,
                                extensiones=ALLOWED_EXTENSIONS, cuota_bytes=None)

        url_db = f"/{UPLOAD_DIR}/{unique_filename}".replace("\\", "/")

    # 3. Determinar estado inicial
    estado_inicial = "PAGADO_PENDIENTE_REV" if tipo_tramite.costo <= 0 else "PENDIENTE_PAGO"

    # 4. Crear la Solicitud en DB
    nueva_solicitud = models.SolicitudTramite(
        id_alumno=id_alumno,
        id_tipo_tramite=id_tipo_tramite,
        comentario_usuario=comentario_usuario,
        archivo_adjunto=url_db, # Este campo debe existir en tu modelo models.SolicitudTramite
        estado=estado_inicial
    )
    db.add(nueva_solicitud)
    db.commit()
    db.refresh(nueva_solicitud)

    # 5. Lógica de Pago: genera el pago pendiente del trámite
    if tipo_tramite.costo > 0:
        alumno = db.query(user_models.Alumno).filter(user_models.Alumno.id_alumno == id_alumno).first()
        id_usuario_responsable = alumno.id_usuario if alumno else None

        # El período puede ser un Enum; usamos su .value para el concepto legible
        periodo = getattr(tipo_tramite.periodo_academico, "value", tipo_tramite.periodo_academico)

        nuevo_pago = models.Pago(
            id_usuario=id_usuario_responsable,
            id_alumno=id_alumno,
            id_solicitud_tramite=nueva_solicitud.id_solicitud_tramite,
            concepto=f"TRAMITE: {tipo_tramite.nombre} ({periodo})",
            monto=tipo_tramite.costo,
            monto_total=tipo_tramite.costo,
            estado="PENDIENTE",
            mora=0,
            # Fecha de vencimiento para que el pago sea visible en Recaudación
            # y pueda confirmarse (además del pago vía BCP). El plazo lo define
            # el tipo de trámite (dias_vencimiento).
            # Un día que no tenga ya otra cuota suya: el BCP no admite dos el mismo día.
            fecha_vencimiento=vencimientos.dia_libre(
                db, id_alumno, date.today() + timedelta(days=(tipo_tramite.dias_vencimiento or 15))),
        )
        db.add(nuevo_pago)
        db.commit()

    return nueva_solicitud

@router.get("/solicitudes/alumno/{id_alumno}", response_model=List[schemas.SolicitudTramiteResponse])
def listar_mis_solicitudes(id_alumno: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("rol") != "ALUMNO":
        raise HTTPException(status_code=403, detail="No puedes ver esta información")
    _validar_solicitud_propia(id_alumno, current_user, db)

    return db.query(models.SolicitudTramite)\
             .options(joinedload(models.SolicitudTramite.tipo))\
             .filter(models.SolicitudTramite.id_alumno == id_alumno)\
             .order_by(models.SolicitudTramite.fecha_solicitud.desc())\
             .all()

# ==========================================
# 3. PAGOS
# ==========================================

# Estados de una cuota que todavía se debe (y viaja al archivo del BCP).
_VIVOS = ("PENDIENTE", "VENCIDO")
# Dos importes que difieren en menos de un céntimo son el mismo para el banco.
_CENTIMO = Decimal("0.01")
# Máximo de alumnos que devuelve el buscador del formulario de cobro.
_MAX_RESULTADOS_ALUMNO = 10


@router.get("/caja/alumnos", dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "agregar"))])
def buscar_alumnos_para_cobro(
    q: str = "",
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Buscador del formulario «Nuevo cobro»: por DNI, nombres o apellidos.

    Va aparte de /alumnos/ porque aquel exige el permiso de Gestión de
    Estudiantes y devuelve la ficha completa de todo el que coincida; aquí
    basta con poder cobrar, y solo se devuelve lo necesario para elegir bien
    al alumno, incluido lo que ya debe, para no crearle otra vez lo mismo.
    """
    termino = " ".join((q or "").split())[:80]
    # Con menos de 2 letras coincidiría medio colegio.
    if len(termino) < 2:
        return []

    try:
        query = db.query(user_models.Alumno).filter(
            user_models.Alumno.estado_ingreso != "RECHAZADO")
        query = busqueda_util.filtrar(
            query, termino,
            user_models.Alumno.dni, user_models.Alumno.apellidos, user_models.Alumno.nombres)
        alumnos = (query.order_by(user_models.Alumno.apellidos, user_models.Alumno.nombres)
                   .limit(_MAX_RESULTADOS_ALUMNO).all())

        deudas = {}
        if alumnos:
            ids = [a.id_alumno for a in alumnos]
            for id_alumno, cuantas, total in (
                db.query(models.Pago.id_alumno, func.count(models.Pago.id_pago),
                         func.coalesce(func.sum(models.Pago.monto_total), 0))
                .filter(models.Pago.id_alumno.in_(ids), models.Pago.estado.in_(_VIVOS))
                .group_by(models.Pago.id_alumno).all()
            ):
                deudas[id_alumno] = (int(cuantas), float(total or 0))
    except Exception as e:
        print(f"[CAJA][ERROR] Buscando alumnos para cobro: {type(e).__name__}: {str(e).splitlines()[0][:160]}")
        raise HTTPException(status_code=503, detail="No se pudo buscar al alumno. Inténtalo de nuevo en unos segundos.")

    return [{
        "id_alumno": a.id_alumno,
        "dni": a.dni,
        "nombre": f"{a.apellidos}, {a.nombres}".strip(", "),
        "estado_ingreso": a.estado_ingreso,
        "cuotas_pendientes": deudas.get(a.id_alumno, (0, 0.0))[0],
        "monto_pendiente": deudas.get(a.id_alumno, (0, 0.0))[1],
    } for a in alumnos]


@router.post("/pagos/", response_model=schemas.PagoGuardadoResponse, status_code=201,
             dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "agregar"))])
def crear_pago(datos: schemas.PagoManualCreate, db: Session = Depends(get_db),
               current_user: dict = Depends(require_roles("ADMIN"))):
    """Crea un cobro a mano: una deuda nueva o un pago ya recibido en caja.

    Todo se guarda en un solo commit: si algo falla, no queda ni la cuota a
    medias ni las pensiones de una matrícula generadas sin su pago.
    """
    # Crearlo ya cobrado es, en la práctica, crear + «Confirmar pago», que pide
    # el permiso de editar. Sin esto, quien solo puede crear deudas podría dar
    # por pagado lo que quisiera.
    if datos.ya_pagado:
        try:
            exigir_permiso(db, current_user, "tramites_finanzas", "recaudacion", "editar")
        except HTTPException as e:
            if e.status_code != 403:
                raise
            # El aviso genérico («no puedes cobrar y editar…») no explica por
            # qué falla algo que se llama «agregar»: se dice qué casilla falta
            # y qué sí puede hacer con la que tiene.
            raise HTTPException(
                status_code=403,
                detail="Para registrar un pago ya recibido en caja necesitas también el permiso "
                       "«Caja y Recaudación → Cobrar y editar». Sí puedes crear la deuda para que la paguen en el banco.")

    alumno = db.query(user_models.Alumno).filter(
        user_models.Alumno.id_alumno == datos.id_alumno).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Ese alumno ya no existe. Vuelve a buscarlo.")
    if alumno.estado_ingreso == "RECHAZADO":
        raise HTTPException(status_code=409, detail="La solicitud de ese alumno fue rechazada: no se le pueden registrar cobros.")
    if not datos.ya_pagado:
        if alumno.estado_ingreso == "RETIRADO":
            raise HTTPException(
                status_code=409,
                detail="El alumno está retirado: no se le pueden crear deudas nuevas. "
                       "Si te pagó algo, regístralo marcando «Ya lo pagó en caja».")
        # Mismo criterio que el CREP: sin documento la cuota no sale en el archivo.
        if not str(alumno.dni or "").strip().lstrip("0"):
            raise HTTPException(
                status_code=409,
                detail="El alumno no tiene DNI registrado, así que el banco no podría cobrarle esta deuda. "
                       "Corrige su ficha o registra el pago como «Ya lo pagó en caja».")

    tipo = None
    if datos.id_tipo_pago:
        tipo = db.query(models.TipoPago).filter(
            models.TipoPago.id_tipo_pago == datos.id_tipo_pago).first()
        if not tipo:
            raise HTTPException(status_code=404, detail="El tipo de pago elegido ya no existe. Recarga la página y elige otro.")

    monto = Decimal(datos.monto).quantize(_CENTIMO)
    mora = Decimal(datos.mora or 0).quantize(_CENTIMO)
    total = monto + mora
    vencimiento = datos.fecha_vencimiento or date.today()

    # Duplicados. Lo más común es el doble clic o que alguien registre lo que
    # otra persona ya había creado; y en el banco una cuota repetida le
    # aparece dos veces al apoderado.
    vivas = db.query(models.Pago).filter(
        models.Pago.id_alumno == alumno.id_alumno,
        models.Pago.estado.in_(_VIVOS)).all()
    for v in vivas:
        if " ".join((v.concepto or "").split()).upper() == datos.concepto:
            venc = f", vence el {v.fecha_vencimiento:%d/%m/%Y}" if v.fecha_vencimiento else ""
            raise HTTPException(
                status_code=409,
                detail=f"El alumno ya tiene «{v.concepto}» pendiente (S/ {Decimal(str(v.monto_total or 0)):.2f}{venc}). "
                       f"Si te lo pagó, usa «Confirmar pago» en esa fila; si es otro cobro, cambia el concepto.")
        # El banco identifica cada cuota por DNI + vencimiento: dos cuotas del
        # mismo alumno el mismo día hacen que rechace el archivo de cobranza
        # («… y Fecha de Vencimiento se encuentran repetido»), aunque el
        # importe sea distinto.
        if not datos.ya_pagado and v.fecha_vencimiento == vencimiento:
            libre = vencimientos.dia_libre(db, alumno.id_alumno, vencimiento, dni=alumno.dni)
            raise HTTPException(
                status_code=409,
                detail=f"El alumno ya tiene «{v.concepto}» que vence ese mismo día ({vencimiento:%d/%m/%Y}). "
                       f"El BCP no acepta dos cuotas del mismo alumno con la misma fecha de vencimiento: "
                       f"elige otro día (el {libre:%d/%m/%Y} está libre).")

    pago = models.Pago(
        id_usuario=current_user.get("id"),   # quién lo registró, sacado de la sesión
        id_alumno=alumno.id_alumno,
        id_tipo_pago=tipo.id_tipo_pago if tipo else None,
        concepto=datos.concepto,
        monto=monto,
        mora=mora,
        monto_total=total,
        estado="PENDIENTE",
        fecha_vencimiento=vencimiento,
    )
    cobro = None
    try:
        db.add(pago)
        db.flush()
        if datos.ya_pagado:
            fecha_pago = None
            if datos.fecha_pago and datos.fecha_pago != date.today():
                # Pagado otro día: se guarda a mediodía para que ningún cambio
                # de zona horaria lo mueva al día anterior.
                fecha_pago = datetime.combine(datos.fecha_pago, datetime.min.time()).replace(hour=12)
            cobro = _cobrar_en_caja(db, pago, fecha_pago)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as e:
        db.rollback()
        print(f"[CAJA][ERROR] Creando cobro manual: {type(e).__name__}: {str(e).splitlines()[0][:160]}")
        raise HTTPException(
            status_code=503,
            detail="No se pudo guardar el cobro y no se registró nada. Inténtalo de nuevo en unos minutos.")
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"No se registró el cobro: {e}.")

    db.refresh(pago)
    _anotar_cobro(pago, cobro)
    # Una deuda creada a mano entra en el archivo del BCP como una línea más;
    # queda anotada para poder justificarla cuando se cuadre con el banco. Si
    # nació pagada, el apunte dice que no altera el archivo.
    ajustes.anotar(ajustes.apunte(
        "ALTA", {}, ajustes.instantanea(pago), usuario=current_user,
        detalle=("Registrado en caja como ya pagado (MANUAL-CAJA)" if datos.ya_pagado
                 else "Deuda creada a mano desde el panel")))
    return pago

@router.get("/bcp/consulta/{dni}", response_model=List[schemas.PagoResponse])
def consulta_deuda_bcp(dni: str, db: Session = Depends(get_db), _svc: bool = Depends(require_service_key("BCP_API_KEY"))):
    """
    Endpoint que consumirá el BCP para consultar deudas pendientes por DNI.
    Requiere la credencial de servicio del banco (header X-Service-Key).
    """
    # Buscamos al alumno por DNI
    alumno = db.query(user_models.Alumno).filter(user_models.Alumno.dni == dni).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")

    # Buscamos todos sus pagos pendientes
    pagos_pendientes = db.query(models.Pago).filter(
        models.Pago.id_alumno == alumno.id_alumno,
        models.Pago.estado == "PENDIENTE"
    ).all()
    
    return pagos_pendientes

@router.post("/bcp/notificar-pago")
def notificar_pago_bcp(payload: schemas.BCPWebhookPayload, db: Session = Depends(get_db), _svc: bool = Depends(require_service_key("BCP_API_KEY"))):
    """
    Recibe la confirmación de pago del banco y actualiza el sistema.
    Requiere la credencial de servicio del banco (header X-Service-Key).
    """
    # 1. Buscar el pago en la base de datos (puedes buscar por ID o por concepto/alumno)
    # Aquí usamos una lógica simplificada: buscar el pago pendiente más antiguo del alumno
    alumno = db.query(user_models.Alumno).filter(user_models.Alumno.dni == payload.dni_alumno).first()
    if not alumno:
        raise HTTPException(status_code=404, detail="Alumno no encontrado")

    pago = db.query(models.Pago).filter(
        models.Pago.id_alumno == alumno.id_alumno,
        models.Pago.estado == "PENDIENTE",
        models.Pago.monto_total == payload.monto_pagado
    ).first()

    if not pago:
        raise HTTPException(status_code=404, detail="No se encontró un pago pendiente que coincida")

    # 2. Actualizar el pago
    pago.estado = "PAGADO"
    pago.fecha_pago = payload.fecha_operacion
    # Tecleado a mano: casi nadie escribe el cero de delante. Sin normalizar,
    # este pago no cruzaría con el cobro que mande el banco.
    pago.codigo_operacion_bcp = normalizar_operacion(payload.codigo_operacion)
    pago.json_respuesta_banco = str(payload.model_dump()) # Guardamos el log completo

    # 3. SI EL PAGO ERA UN TRÁMITE, actualizar la solicitud
    if pago.id_solicitud_tramite:
        solicitud = db.query(models.SolicitudTramite).filter(
            models.SolicitudTramite.id_solicitud_tramite == pago.id_solicitud_tramite
        ).first()
        if solicitud:
            solicitud.estado = "PAGADO_PENDIENTE_REV"

    # Una matrícula pagada por el banco genera sus pensiones igual que en caja.
    cargos_anuales.generar_por_pago_seguro(db, pago, "BCP-WEBHOOK")

    # Admisión a verano si el pago corresponde a una inscripción de verano
    try:
        from app.modules.verano import service as verano_service
        verano_service.procesar_pago_verano(db, pago)
    except Exception as e:
        print(f"Error procesando pago de verano {pago.id_pago}: {e}")

    db.commit()
    return {"status": "SUCCESS", "message": "Sistema actualizado"}


@router.patch("/admin/actualizar-precios-masivo", dependencies=[Depends(requiere_permiso("tramites_finanzas", "tipos_pagos", "editar"))])
def actualizar_precios_pension(payload: schemas.ActualizacionCostosMasiva, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    """
    Actualiza el costo de las pensiones restantes del año escolar activo.
    """
    # 1. Obtener el año escolar actual dinámicamente
    # Suponiendo que tienes un modelo AnioEscolar
    anio_activo = db.query(academic_models.AnioEscolar).filter(academic_models.AnioEscolar.activo == True).first()
    
    if not anio_activo:
        # Fallback al año actual si no hay uno marcado como activo
        anio_id = payload.id_anio_escolar 
    else:
        anio_id = anio_activo.id_anio_escolar

    # 2. Update masivo. El año correcto se asegura con una SUBCONSULTA sobre
    #    matrícula, no con un JOIN: SQLAlchemy no deja llamar a `update()` sobre
    #    una consulta que lleve join, y lanzaba
    #    «Can't call Query.update() when join() has been called», o sea un 500
    #    en cada intento. La condición es la misma: cuotas cuya matrícula
    #    pertenece a ese año escolar.
    matriculas_del_anio = (
        db.query(er_models.Matricula.id_matricula)
        .filter(er_models.Matricula.id_anio_escolar == anio_id)
    )
    query = db.query(models.Pago).filter(
        models.Pago.id_matricula.in_(matriculas_del_anio.scalar_subquery()),
        models.Pago.concepto.contains(payload.concepto_filtro),
        models.Pago.estado == "PENDIENTE",
        func.extract('month', models.Pago.fecha_vencimiento) >= payload.mes_inicio
    )

    # Se leen ANTES de tocarlas: despues del update masivo ya no hay forma de
    # saber cuánto valía cada una, y sin ese «antes» el apunte no sirve para
    # explicarle al banco por qué cambió el importe.
    afectadas = [ajustes.instantanea(p)
                 for p in query.options(joinedload(models.Pago.alumno)).all()]

    count = query.update({
        "monto": payload.nuevo_monto,
        "monto_total": payload.nuevo_monto + models.Pago.mora
    }, synchronize_session=False)

    db.commit()

    # Un apunte por cuota, no uno por la operación entera: el archivo del BCP
    # va cuota a cuota y así cada línea que cambie tiene su explicación.
    nuevo_monto = Decimal(str(payload.nuevo_monto))
    apuntes = []
    for antes in afectadas:
        despues = dict(antes)
        despues["monto"] = nuevo_monto
        apuntes.append(ajustes.apunte(
            "PRECIO_MASIVO", antes, despues, usuario=current_user,
            detalle=f"Cambio masivo de precio ({payload.concepto_filtro}) "
                    f"desde el mes {payload.mes_inicio} del ciclo {anio_id}"))
    ajustes.anotar(*apuntes)

    return {"message": f"Se actualizaron {count} registros de pago para el ciclo {anio_id}"}

@router.get("/solicitudes/pendientes-revision", response_model=List[schemas.SolicitudTramiteResponse])
def listar_solicitudes_pendientes(db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    """Lista las solicitudes que ya fueron pagadas pero aún no tienen dictamen administrativo."""
    return db.query(models.SolicitudTramite)\
             .options(joinedload(models.SolicitudTramite.tipo),
                 joinedload(models.SolicitudTramite.alumno))\
             .filter(models.SolicitudTramite.estado == "PAGADO_PENDIENTE_REV")\
             .all()

@router.get("/pagos/", response_model=List[schemas.PagoResponse])
def listar_pagos_filtrados(
    busqueda: str = None,
    tipo: str = None,
    anio: int = None,
    mes: int = None,
    criterio_fecha: str = None,
    estado: str = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roles("ADMIN"))
):
    """
    Listado de pagos del panel de caja y recaudación.

    `estado` acepta: PENDIENTE, VENCIDO, PAGADO, ANULADO o nada (todos).
    VENCIDO no se limita al estado guardado: también incluye los que siguen en
    PENDIENTE pero cuya fecha ya pasó, que es como los pinta la propia tabla.

    La fecha por la que se filtra el año se deduce del estado, sin que haya que
    elegirla aparte: los pagados se miran por su fecha de pago y los que se
    deben, por su fecha de vencimiento. `criterio_fecha` se mantiene por
    compatibilidad, pero solo se respeta si se envía explícitamente.

    `mes` (1-12) acota el listado dentro del año usando esa misma fecha, para
    poder revisar la caja mes a mes. Sin `mes` entra el año completo.
    """
    # Aplicar moras antes de devolver resultados para que los montos estén siempre actualizados
    FinanceService.aplicar_moras_pagos_vencidos(db)

    hoy = date.today()
    # joinedload: la respuesta incluye el nombre y DNI del alumno de cada pago.
    # Sin esto, con miles de filas se lanzaría una consulta por cada una.
    query = db.query(models.Pago).options(joinedload(models.Pago.alumno))
    filtro_anio = anio if anio else datetime.now().year

    estado = (estado or "").upper() or None

    # 1. ¿Por qué fecha se filtra el año?
    if criterio_fecha in ("pago", "vencimiento"):
        criterio = criterio_fecha
    elif estado == "PAGADO":
        criterio = "pago"
    elif estado in ("PENDIENTE", "VENCIDO"):
        criterio = "vencimiento"
    else:
        criterio = "ambos"

    filtro_mes = mes if mes and 1 <= mes <= 12 else None

    if criterio == "vencimiento":
        # Antes se forzaba estado == "PENDIENTE" aquí, lo que hacía imposible
        # ver los pagos VENCIDO. Ahora el estado se decide más abajo.
        query = query.filter(extract('year', models.Pago.fecha_vencimiento) == filtro_anio)
        if filtro_mes:
            query = query.filter(extract('month', models.Pago.fecha_vencimiento) == filtro_mes)
        if not estado:
            query = query.filter(models.Pago.estado.in_(["PENDIENTE", "VENCIDO"]))
        orden = models.Pago.fecha_vencimiento.asc()
    elif criterio == "pago":
        query = query.filter(extract('year', models.Pago.fecha_pago) == filtro_anio)
        if filtro_mes:
            query = query.filter(extract('month', models.Pago.fecha_pago) == filtro_mes)
        orden = models.Pago.fecha_pago.desc()
    else:
        # Sin filtro de estado entra todo lo del año, se haya pagado o no.
        query = query.filter(
            or_(
                extract('year', models.Pago.fecha_pago) == filtro_anio,
                extract('year', models.Pago.fecha_vencimiento) == filtro_anio,
            )
        )
        # Para el mes se usa la fecha que define a cada pago: la de cobro si ya
        # se pagó, y si no la de vencimiento. Comparando las dos por separado,
        # un pago de marzo cobrado en abril salía en los dos meses y las cuentas
        # por mes sumaban más que el año entero.
        fecha_relevante = func.coalesce(models.Pago.fecha_pago, models.Pago.fecha_vencimiento)
        if filtro_mes:
            query = query.filter(extract('month', fecha_relevante) == filtro_mes)
        orden = fecha_relevante.desc()

    # 1b. Filtro explícito por estado
    if estado:
        if estado == "VENCIDO":
            query = query.filter(
                or_(
                    models.Pago.estado == "VENCIDO",
                    and_(
                        models.Pago.estado == "PENDIENTE",
                        models.Pago.fecha_vencimiento != None,  # noqa: E711
                        models.Pago.fecha_vencimiento < hoy,
                    ),
                )
            )
        elif estado == "PENDIENTE":
            # Pendiente "de verdad": aún no le llega la fecha de vencimiento
            query = query.filter(
                models.Pago.estado == "PENDIENTE",
                or_(
                    models.Pago.fecha_vencimiento == None,  # noqa: E711
                    models.Pago.fecha_vencimiento >= hoy,
                ),
            )
        else:
            query = query.filter(models.Pago.estado == estado)

    # 2. Búsqueda avanzada: nombre del alumno, su DNI o el concepto del pago.
    # Cada palabra debe aparecer en alguno de esos datos, así que "castro
    # pension" acota a las pensiones de ese alumno.
    if busqueda:
        # Usamos outerjoin para evitar perder pagos sin alumno asignado por error
        query = busqueda_util.filtrar(
            query.outerjoin(user_models.Alumno, models.Pago.id_alumno == user_models.Alumno.id_alumno),
            busqueda,
            models.Pago.concepto,
            user_models.Alumno.nombres,
            user_models.Alumno.apellidos,
            user_models.Alumno.dni,
        )

    # 3. Filtro Exacto por CATEGORÍA (NUEVO)
    if tipo and tipo != "TODOS":
        query = query.outerjoin(models.TipoPago, models.Pago.id_tipo_pago == models.TipoPago.id_tipo_pago).filter(
            models.TipoPago.categoria == tipo
        )

    return query.order_by(orden).all()

@router.patch("/solicitudes/{id}/dictamen", dependencies=[Depends(requiere_permiso("tramites_finanzas", "solicitudes", "editar"))])
def dar_dictamen_solicitud(id: int, payload: schemas.DictamenSolicitud, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    solicitud = db.query(models.SolicitudTramite).filter(models.SolicitudTramite.id_solicitud_tramite == id).first()
    if not solicitud:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    
    solicitud.estado = payload.estado  # "APROBADO" o "RECHAZADO"
    solicitud.respuesta_administrativa = payload.respuesta_administrativa
    db.commit()
    return {"message": "Dictamen registrado correctamente"}

def calcular_fecha_real(mm_dd_str: str) -> date:
    mes, dia = map(int, mm_dd_str.split("-"))
    hoy = date.today()
    anio_pago = hoy.year
    if hoy.month >= 10 and mes <= 6:
        anio_pago += 1
    try:
        return date(anio_pago, mes, dia)
    except ValueError:
        return date(anio_pago, mes, dia - 1)

NOMBRES_MES = ["", "ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO",
               "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE"]

@router.patch("/pagos/{id_pago}/confirmar-manual", dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "editar"))])
def confirmar_pago_manual(id_pago: int, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    pago = db.query(models.Pago).filter(models.Pago.id_pago == id_pago).first()

    if not pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    if pago.estado == "PAGADO":
        raise HTTPException(status_code=400, detail="Este pago ya fue procesado")
    if pago.estado == "ANULADO":
        raise HTTPException(status_code=400, detail="Este pago está anulado: no se puede cobrar")

    # Cómo estaba la cuota antes de cobrarla. Se copia ahora porque después del
    # commit SQLAlchemy vuelve a leerla de la base y ya traería los datos nuevos.
    antes_manual = ajustes.instantanea(pago)

    try:
        cobro = _cobrar_en_caja(db, pago)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        print(f"[CAJA][ERROR] Confirmando pago {id_pago}: {type(e).__name__}: {str(e).splitlines()[0][:160]}")
        raise HTTPException(
            status_code=503,
            detail="No se pudo confirmar el pago; la cuota sigue pendiente. Inténtalo de nuevo en unos minutos.")
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"La cuota sigue pendiente: {e}.")

    # Cobrado en caja: la cuota deja de viajar al BCP y el archivo de mañana ya
    # no la lleva. Es el cambio manual que más descuadres explica al conciliar.
    ajustes.anotar(ajustes.apunte(
        "PAGO_MANUAL", antes_manual,
        {**antes_manual, "estado": "PAGADO"}, usuario=current_user,
        detalle="Cobrado en caja (MANUAL-CAJA)"))

    # `aviso`: se cobró, pero falta algo por resolver (p. ej. una matrícula que
    # no pudo generar sus pensiones). Antes la pantalla decía que todo fue bien.
    return {"message": cobro["mensaje"], "aviso": cobro["aviso"], "anio_cargos": cobro["anio"]}


def _anotar_cobro(pago: "models.Pago", cobro: Optional[dict]) -> None:
    """Añade a la respuesta del pago lo que arrastró cobrarlo."""
    if cobro:
        pago.mensaje = cobro["mensaje"]
        pago.aviso = cobro["aviso"]
        pago.anio_cargos = cobro["anio"]


def _cobrar_en_caja(db: Session, pago: "models.Pago", fecha_pago: Optional[datetime] = None) -> dict:
    """Marca una cuota como cobrada en caja y lanza lo que eso arrastra.

    NO hace commit: lo hace quien la llama, para que la cuota y todo lo que
    genera (pensiones y módulos de una matrícula, la admisión a verano) se
    guarden juntos o no se guarde nada. La usan «Confirmar pago», el alta de un
    cobro que ya llega pagado y «Editar pago» al ponerlo en PAGADO, así las
    tres vías hacen exactamente lo mismo.

    Devuelve {"mensaje", "aviso", "anio"} para la pantalla.
    """
    pago.estado = "PAGADO"
    pago.fecha_pago = fecha_pago or datetime.now()
    pago.codigo_operacion_bcp = "MANUAL-CAJA"

    if pago.id_solicitud_tramite:
        solicitud = db.query(models.SolicitudTramite).filter(
            models.SolicitudTramite.id_solicitud_tramite == pago.id_solicitud_tramite
        ).first()
        if solicitud:
            solicitud.estado = "PAGADO_PENDIENTE_REV"

    # Una MATRÍCULA genera las pensiones y módulos de su año (el de la
    # matrícula del alumno, no necesariamente el activo). Es la misma función
    # que usan los pagos que llegan por el banco: ver finance/cargos_anuales.py.
    # Sin punto de guardado a propósito: en caja, si falla, no se cobra nada.
    cargos = cargos_anuales.generar_por_pago(db, pago)

    # Admisión a verano: si este pago corresponde a una inscripción de verano,
    # se admite al alumno y se crea su matrícula de verano.
    try:
        from app.modules.verano import service as verano_service
        verano_service.procesar_pago_verano(db, pago)
    except Exception as e:
        print(f"Error procesando pago de verano {pago.id_pago}: {e}")

    return {
        "mensaje": " ".join(filter(None, ["Pago confirmado.", cargos_anuales.describir(cargos)])),
        "aviso": cargos_anuales.es_aviso(cargos),
        # Solo si creó algo: es el año en el que hay que mirar para verlo.
        "anio": (cargos or {}).get("anio") if cargos and (cargos["pensiones"] or cargos["modulos"]) else None,
    }

@router.put("/pagos/{id_pago}", response_model=schemas.PagoGuardadoResponse, dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "editar"))])
def editar_pago(id_pago: int, pago_data: schemas.PagoUpdate, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    pago = db.query(models.Pago).filter(models.Pago.id_pago == id_pago).first()
    if not pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    antes = ajustes.instantanea(pago)
    # Ponerlo en PAGADO desde aquí es cobrarlo, igual que «Confirmar pago».
    # Antes solo se cambiaba la palabra: sin fecha de pago, sin pensiones si era
    # una matrícula y con el alumno todavía ADMITIDO. Los que quedaron así (un
    # PAGADO sin fecha) se completan al volver a guardarlos.
    estaba_cobrado = pago.estado == "PAGADO" and pago.fecha_pago is not None
    cobro = None
    try:
        for key, value in pago_data.model_dump(exclude_unset=True).items():
            setattr(pago, key, value)
        if pago.estado == "PAGADO" and not estaba_cobrado:
            cobro = _cobrar_en_caja(db, pago)
        elif pago.estado == "ANULADO":
            # Exonerado del todo al que se le anula la matrícula ya creada.
            exoneracion_pago.activar_si_corresponde(db, pago.id_alumno)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        print(f"[CAJA][ERROR] Editando pago {id_pago}: {type(e).__name__}: {str(e).splitlines()[0][:160]}")
        raise HTTPException(
            status_code=503,
            detail="No se pudo guardar el pago y no se cambió nada. Inténtalo de nuevo en unos minutos.")
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"No se cambió el pago: {e}.")
    db.refresh(pago)
    _anotar_cobro(pago, cobro)

    # Solo se anota si cambió algo que el banco vaya a notar. Retocar el texto
    # del concepto no llena la tabla de ruido.
    despues = ajustes.instantanea(pago)
    tipo = ajustes.tipo_del_cambio(antes, despues)
    if tipo:
        ajustes.anotar(ajustes.apunte(
            tipo, antes, despues, usuario=current_user,
            detalle="Cuota editada desde el panel"))
    return pago

@router.delete("/pagos/{id_pago}", dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "eliminar"))])
def eliminar_pago(id_pago: int, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    pago = db.query(models.Pago).filter(models.Pago.id_pago == id_pago).first()
    if not pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    # Antes de borrar: luego el objeto ya no se puede leer y esta es la única
    # constancia que quedará de una deuda que desaparece del archivo del BCP.
    antes = ajustes.instantanea(pago)
    id_alumno = pago.id_alumno
    try:
        db.delete(pago)
        # Exonerado del todo al que se le borra la matrícula ya creada.
        if id_alumno:
            exoneracion_pago.activar_si_corresponde(db, id_alumno)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        print(f"[CAJA][ERROR] Eliminando pago {id_pago}: {type(e).__name__}: {str(e).splitlines()[0][:160]}")
        raise HTTPException(
            status_code=503,
            detail="No se pudo eliminar el pago y no se cambió nada. Inténtalo de nuevo en unos minutos.")
    ajustes.anotar(ajustes.apunte(
        "ELIMINACION", antes, {}, usuario=current_user,
        detalle="Cuota eliminada desde el panel"))
    return {"message": "Pago eliminado correctamente"}


def _validar_acceso_pagos_alumno(id_alumno: int, current_user: dict, db: Session):
    """ADMIN puede ver los pagos de cualquier alumno; un ALUMNO solo los suyos."""
    if current_user.get("rol") == "ADMIN":
        return
    alumno = db.query(user_models.Alumno).filter(user_models.Alumno.id_alumno == id_alumno).first()
    if not alumno or alumno.id_usuario != current_user.get("id"):
        raise HTTPException(status_code=403, detail="No puedes ver los pagos de otro alumno")


def condicion_cuota_vencida(hoy: date):
    """Filtro SQL de «cuota que el alumno ya debía haber pagado».

    Lo comparten `_deuda_vencida` y el conteo del panel de visibilidad de notas
    (core/util/visibilidad_notas.py), para que los dos cuenten lo mismo.
    """
    return and_(
        models.Pago.estado.in_(["PENDIENTE", "VENCIDO"]),
        or_(models.Pago.estado == "VENCIDO",
            and_(models.Pago.fecha_vencimiento.isnot(None),
                 models.Pago.fecha_vencimiento < hoy)),
    )


def _deuda_vencida(db: Session, id_alumno: int) -> dict:
    """Lo que el alumno debía haber pagado y no pagó.

    «Al día» no es «no deber nada»: una cuota que todavía no ha vencido no
    pone a nadie en falta. Se cuentan las que ya pasaron de fecha, más las que
    el sistema marcó VENCIDO (esas lo están por definición).

    Es el único sitio donde se decide qué significa estar al día. Lo usan el
    aviso del panel del alumno y la creación de la solicitud, para que los dos
    digan lo mismo.
    """
    hoy = date.today()
    cuotas = db.query(models.Pago).filter(
        models.Pago.id_alumno == id_alumno,
        condicion_cuota_vencida(hoy),
    ).order_by(models.Pago.fecha_vencimiento.asc()).all()

    total = Decimal("0.00")
    for c in cuotas:
        # El monto_total ya trae la mora incorporada cuando la hay; si viniera
        # vacío se cae al monto, y si tampoco lo hay, a cero. Sumar None
        # reventaría la petición entera por un dato incompleto.
        importe = c.monto_total if c.monto_total is not None else c.monto
        total += Decimal(str(importe or 0))

    return {
        "al_dia": len(cuotas) == 0,
        "cuotas_vencidas": len(cuotas),
        "monto_vencido": float(total),
        "detalle": [
            {"id_pago": c.id_pago, "concepto": c.concepto,
             "fecha_vencimiento": c.fecha_vencimiento,
             "monto": float(c.monto_total if c.monto_total is not None
                            else (c.monto or 0))}
            for c in cuotas[:10]   # con la lista completa no se hace nada
        ],
    }


@router.get("/alumnos/{id_alumno}/deuda-vencida")
def obtener_deuda_vencida_alumno(id_alumno: int, db: Session = Depends(get_db),
                                 current_user: dict = Depends(get_current_user)):
    """¿Este alumno está al día? Lo consulta su panel antes de pedir un trámite."""
    _validar_acceso_pagos_alumno(id_alumno, current_user, db)
    return _deuda_vencida(db, id_alumno)


@router.get("/alumnos/{id_alumno}/deudas")
def obtener_deudas_alumno(id_alumno: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    _validar_acceso_pagos_alumno(id_alumno, current_user, db)
    deudas = db.query(models.Pago).filter(
        models.Pago.id_alumno == id_alumno,
        models.Pago.estado == "PENDIENTE"
    ).order_by(models.Pago.fecha_vencimiento.asc()).all()
    return deudas

# Para el historial (Pagados)
@router.get("/pagos/historial/{id_alumno}")
def obtener_historial_alumno(id_alumno: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    _validar_acceso_pagos_alumno(id_alumno, current_user, db)
    return db.query(models.Pago).filter(
        models.Pago.id_alumno == id_alumno,
        models.Pago.estado == "PAGADO" # Asumo que cambias el estado a 'PAGADO' tras el pago
    ).order_by(models.Pago.fecha_pago.desc()).all()

#-- Estos deberiamos ajustarlos en el cron pero nse como hacerlo :C
@router.post("/tareas/generar-pensiones-mes")
def ejecutar_generacion_mensual(db: Session = Depends(get_db), _svc: bool = Depends(require_service_key("CRON_SECRET"))):
    """
    Endpoint diseñado para ser llamado por un Cron Job el día 1 de cada mes.
    """
    hoy = datetime.now()
    
    # 1. Buscamos años escolares que estén marcados como activos
    anios_activos = db.query(academic_models.AnioEscolar).filter(
        academic_models.AnioEscolar.activo == True
    ).all()
    
    if not anios_activos:
        return {"message": "No hay años escolares activos para generar pensiones."}

    total_generados = 0
    
    for anio in anios_activos:
        # 2. Buscamos todas las matrículas vigentes de ese año
        matriculas = db.query(er_models.Matricula).filter(
            er_models.Matricula.id_anio_escolar == anio.id_anio_escolar,
            er_models.Matricula.estado == "MATRICULADO"
        ).all()

        for m in matriculas:
            # 3. Usamos el Service para generar la pensión (el service ya evita duplicados)
            FinanceService.generar_pension_mensual(
                db=db,
                id_alumno=m.id_alumno,
                id_matricula=m.id_matricula,
                tipo_periodo=m.tipo_matricula, # REGULAR o VERANO
                mes=hoy.month,
                anio=hoy.year
            )
            total_generados += 1

    return {"message": f"Proceso completado. Se revisaron {total_generados} alumnos."}

@router.post("/tareas/actualizar-moras", dependencies=[Depends(requiere_permiso("tramites_finanzas", "recaudacion", "editar"))])
def actualizar_moras_diarias(db: Session = Depends(get_db), _svc: bool = Depends(require_service_key("CRON_SECRET"))):
    """
    Endpoint para ser llamado por un Cron Job diariamente a medianoche.
    """
    cantidad = FinanceService.aplicar_moras_pagos_vencidos(db)
    return {"message": f"Se aplicó mora a {cantidad} pagos vencidos."}

# ==========================================
# 5. TIPOS DE PAGO (Pensiones, Matriculas, etc)
# ==========================================
def _exigir_categoria_en_la_base(db: Session, categoria: str) -> None:
    """Sin el SQL 45 la base guardaría la categoría nueva en blanco, sin avisar."""
    if categoria == "RECUPERACION":
        from app.modules.nivelacion import service as nivelacion
        if not nivelacion.tablas_listas(db):
            raise HTTPException(status_code=409, detail=nivelacion.FALTA_SQL)


@router.get("/tipos-pago", response_model=List[schemas.TipoPagoResponse])
@avisar_si_falla_la_base("No se pudieron cargar los tipos de pago. Inténtalo de nuevo en un momento.")
def listar_tipos_pago(db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    return db.query(models.TipoPago).all()

@router.post("/tipos-pago", response_model=schemas.TipoPagoResponse, dependencies=[Depends(requiere_permiso("tramites_finanzas", "tipos_pagos", "agregar"))])
@avisar_si_falla_la_base("No se pudo guardar el tipo de pago. Recarga la lista para ver si quedó creado antes de volver a intentarlo. Si es de «Examen de recuperación», comprueba que se haya ejecutado el SQL 45.")
def crear_tipo_pago(tipo: schemas.TipoPagoCreate, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    _exigir_categoria_en_la_base(db, tipo.categoria)
    nuevo_tipo = models.TipoPago(**tipo.model_dump())
    db.add(nuevo_tipo)
    db.commit()
    db.refresh(nuevo_tipo)
    return nuevo_tipo

@router.put("/tipos-pago/{id}", response_model=schemas.TipoPagoResponse, dependencies=[Depends(requiere_permiso("tramites_finanzas", "tipos_pagos", "editar"))])
@avisar_si_falla_la_base("No se pudo guardar el tipo de pago. Recarga la lista para ver cómo quedó antes de volver a intentarlo.")
def editar_tipo_pago(id: int, tipo: schemas.TipoPagoCreate, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    db_tipo = db.query(models.TipoPago).filter(models.TipoPago.id_tipo_pago == id).first()
    if not db_tipo:
        raise HTTPException(status_code=404, detail="Tipo de pago no encontrado")
    _exigir_categoria_en_la_base(db, tipo.categoria)

    for key, value in tipo.model_dump().items():
        setattr(db_tipo, key, value)
        
    db.commit()
    db.refresh(db_tipo)
    return db_tipo

@router.delete("/tipos-pago/{id}", dependencies=[Depends(requiere_permiso("tramites_finanzas", "tipos_pagos", "eliminar"))])
@avisar_si_falla_la_base("No se pudo eliminar el tipo de pago y no se cambió nada. Si ya tiene cobros creados, desactívalo en vez de eliminarlo.")
def eliminar_tipo_pago(id: int, db: Session = Depends(get_db), current_user: dict = Depends(require_roles("ADMIN"))):
    db_tipo = db.query(models.TipoPago).filter(models.TipoPago.id_tipo_pago == id).first()
    if not db_tipo:
        raise HTTPException(status_code=404, detail="No encontrado")
    db.delete(db_tipo)
    db.commit()
    return {"message": "Eliminado correctamente"}