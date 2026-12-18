"""
Lo que arrastra cobrar una MATRÍCULA: las pensiones y los módulos del año.

Antes vivía dentro de `_cobrar_en_caja` (finance/router.py), así que solo
pasaba cuando la matrícula se cobraba en caja. Si se pagaba por el banco
(reporte de cobros del BCP, bandeja de conciliación, sincronización del CREP o
el aviso directo del BCP), el alumno se quedaba sin pensiones y nadie se
enteraba. Ahora todas esas vías llaman a este módulo.

¿DE QUÉ AÑO SON LAS PENSIONES?
    Antes, siempre del año ACTIVO. Con la inscripción anticipada eso está mal:
    un alumno que paga en diciembre la matrícula de 2027 recibía las pensiones
    de 2026. El año se decide así, en este orden:
      1. La matrícula a la que está atada la cuota (`pago.id_matricula`).
      2. Si no la tiene: el año que diga el concepto («Matrícula 2027»), si el
         alumno está matriculado en él.
      3. Si no: el año REGULAR más reciente en el que el alumno esté
         matriculado y que todavía no haya terminado.
      4. Si no hay ninguno: el año activo, como antes.
    En 1-3 solo valen años REGULARES que no hayan terminado: generar las
    pensiones de un año ya cerrado las dejaría todas vencidas de golpe. Y si
    la cuota es de un año terminado (una matrícula de 2026 pagada tarde), o de
    uno en el que el alumno aún no está inscrito, no se pasa al siguiente
    criterio: no se genera nada y se dice por qué. Antes se le cargaban las
    pensiones de otro año.

¿DESDE QUÉ MES?
    Desde el mes en que se le inscribió (`matricula.fecha_matricula`), no desde
    marzo: a quien entra o renueva en octubre se le crean octubre, noviembre y
    diciembre. Cuenta cuándo se inscribió y no cuándo paga, así que quien se
    inscribió antes de empezar las clases debe el año completo aunque pague la
    matrícula tarde. Los módulos se cobran siempre los dos.
    A quien entra tarde, lo que nacería vencido se le da con DIAS_GRACIA días.

ALUMNOS EXONERADOS (finance/exoneracion_pago.py)
    Con el 100 % no se crea nada; con un porcentaje menor, las pensiones y los
    módulos nacen ya con el descuento.

    Los pagos de una inscripción de VERANO no generan nada aquí (de eso se
    encarga verano_service.procesar_pago_verano).

NO DUPLICA
    Pensiones: no se crea una si el alumno ya tiene una con el mismo concepto
    («PENSION MARZO 2027»). Módulos: no se crea uno si ya tiene ese mismo tipo
    de módulo con vencimiento en el año que toca. Antes los módulos se buscaban
    sin mirar el año, y quien ya tenía el «Módulo 1» de 2026 nunca recibía el
    de 2027.

No hace commit: lo decide quien llama.
"""
from __future__ import annotations

import calendar
import logging
import re
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import extract
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.modules.academic import models as academic_models
from app.modules.enrollment import models as enrollment_models
from app.modules.finance import exoneracion_pago, models, vencimientos

logger = logging.getLogger("cargos_anuales")

# Para pagar lo que ya habría vencido cuando entra un alumno con las clases
# empezadas (los mismos que la matrícula: servicio_matricula.DIAS_GRACIA_COBRO).
DIAS_GRACIA = 7

NOMBRES_MES = ["", "ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO",
               "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE"]


def _vigente(anio: Optional[academic_models.AnioEscolar], hoy: date) -> bool:
    return bool(anio and anio.fecha_inicio and (anio.fecha_fin is None or anio.fecha_fin >= hoy))


def _es_regular(anio) -> bool:
    return (getattr(anio, "tipo", None) or "REGULAR").upper() == "REGULAR"


def _es_de_verano(db: Session, pago: "models.Pago", tipo: "models.TipoPago") -> bool:
    if str(getattr(tipo.periodo_academico, "value", tipo.periodo_academico) or "").upper() == "VERANO":
        return True
    try:
        from app.modules.verano import models as vr_models
        return db.query(vr_models.SolicitudVerano.id).filter(
            vr_models.SolicitudVerano.id_pago == pago.id_pago).first() is not None
    except Exception:
        return False


# Por qué una matrícula pagada no genera pensiones
ANIO_TERMINADO = "ANIO_TERMINADO"
NO_INSCRITO = "NO_INSCRITO"


def _nombra(anio, texto: str) -> bool:
    """¿El «2028» de un concepto se refiere a este año escolar?"""
    return (str(anio.id_anio_escolar).strip().startswith(texto)
            or bool(anio.fecha_inicio and anio.fecha_inicio.year == int(texto)))


def anio_para_cargos(db: Session, pago: "models.Pago") -> tuple[Optional[academic_models.AnioEscolar], Optional[int]]:
    """(año escolar, id_matricula) al que pertenecen las pensiones de esta matrícula."""
    anio, id_matricula, _ = _resolver_anio(db, pago)
    return anio, id_matricula


def _resolver_anio(db: Session, pago: "models.Pago") -> tuple[Optional[academic_models.AnioEscolar], Optional[int], Optional[str]]:
    """(año escolar, id_matricula, motivo). El motivo solo viene si no hay año."""
    hoy = date.today()
    Anio = academic_models.AnioEscolar
    Mat = enrollment_models.Matricula

    # 1. La matrícula a la que está atada la cuota
    if pago.id_matricula:
        fila = db.query(Mat, Anio).join(Anio, Anio.id_anio_escolar == Mat.id_anio_escolar).filter(
            Mat.id_matricula == pago.id_matricula).first()
        if fila and _es_regular(fila[1]):
            if _vigente(fila[1], hoy):
                return fila[1], fila[0].id_matricula, None
            return None, None, ANIO_TERMINADO

    # Matrículas del alumno en años regulares que no han terminado
    candidatas = [
        (m, a) for m, a in db.query(Mat, Anio)
        .join(Anio, Anio.id_anio_escolar == Mat.id_anio_escolar)
        .filter(Mat.id_alumno == pago.id_alumno, Mat.estado != "RETIRADO")
        .order_by(Anio.fecha_inicio.desc()).all()
        if _es_regular(a) and _vigente(a, hoy)
    ]

    # 2. El año que nombra el concepto, si el alumno está matriculado en él
    nombrados = re.findall(r"\b(20\d{2})\b", pago.concepto or "")
    for anio_texto in nombrados:
        for m, a in candidatas:
            if _nombra(a, anio_texto):
                return a, m.id_matricula, None
    # El concepto dice un año y no es ninguno de los suyos: o ya terminó, o
    # todavía no está inscrito en él. No se le cargan las pensiones de otro.
    if nombrados:
        regulares = [a for a in db.query(Anio).filter(Anio.tipo == "REGULAR").all()
                     if any(_nombra(a, t) for t in nombrados)]
        if any(_vigente(a, hoy) for a in regulares):
            return None, None, NO_INSCRITO
        if regulares or all(int(t) < hoy.year for t in nombrados):
            return None, None, ANIO_TERMINADO

    # 3. El más reciente
    if candidatas:
        m, a = candidatas[0]
        return a, m.id_matricula, None

    # 4. El año regular activo. Nunca el de verano: entre un año y otro es el
    # único activo, y sus meses no llevan pensión regular.
    activo = db.query(Anio).filter(Anio.activo == True, Anio.tipo == "REGULAR").first()  # noqa: E712
    if not activo or not activo.fecha_inicio or not activo.fecha_fin:
        return None, None, NO_INSCRITO
    mat = db.query(Mat).filter(Mat.id_alumno == pago.id_alumno,
                               Mat.id_anio_escolar == activo.id_anio_escolar).first()
    return activo, (mat.id_matricula if mat else None), None


def _inscrito_desde(db: Session, id_alumno: int, anio: academic_models.AnioEscolar,
                    id_matricula: Optional[int]) -> Optional[date]:
    """El mes (día 1) en que se inscribió, si fue con las clases ya empezadas.

    None: se inscribió a tiempo, o no se sabe cuándo; le toca el año completo.
    """
    Mat = enrollment_models.Matricula
    q = db.query(Mat.id_matricula, Mat.fecha_matricula)
    q = (q.filter(Mat.id_matricula == id_matricula) if id_matricula else
         q.filter(Mat.id_alumno == id_alumno, Mat.id_anio_escolar == anio.id_anio_escolar))
    fila = q.order_by(Mat.id_matricula.desc()).first()
    if not fila or not fila.fecha_matricula:
        logger.warning("El alumno %s no tiene fecha de inscripción en %s: se le crean las pensiones del año completo",
                       id_alumno, anio.id_anio_escolar)
        return None
    mes = fila.fecha_matricula.date().replace(day=1)
    return mes if mes > anio.fecha_inicio.replace(day=1) else None


def _reservar(ocupados: set, fecha: date, gracia: bool = False) -> date:
    """El día que le toca, o el siguiente libre. Con `gracia` (entró tarde), lo
    que ya pasó se corre a dentro de DIAS_GRACIA días, sin salir de su año: por
    él se sabe de qué año es un módulo."""
    hoy = date.today()
    if gracia and fecha < hoy <= date(fecha.year, 12, 31):
        fin = date(fecha.year, 12, 31)
        fecha = min(hoy + timedelta(days=DIAS_GRACIA), fin)
        libre = vencimientos.siguiente_libre(fecha, ocupados)
        if libre > fin:
            libre = vencimientos.anterior_libre(fin, ocupados, no_antes_de=hoy)
        ocupados.add(libre)
        return libre
    libre = vencimientos.siguiente_libre(fecha, ocupados)
    ocupados.add(libre)
    return libre


def generar_cargos_del_anio(db: Session, id_alumno: int, anio: academic_models.AnioEscolar,
                            id_matricula: Optional[int] = None) -> dict:
    """Crea las pensiones y módulos de `anio` que el alumno todavía no tenga,
    con su descuento si está exonerado en parte (y ninguno si lo está del todo)."""
    if not anio.fecha_inicio or not anio.fecha_fin:
        raise ValueError(f"El año {anio.id_anio_escolar} no tiene fechas de inicio y fin")

    # Lo pendiente de guardar en esta sesión (p. ej. las pensiones de otra
    # matrícula del mismo alumno aplicada en el mismo reporte del banco) tiene
    # que verse en las comprobaciones de «ya existe»: la sesión no hace autoflush.
    db.flush()

    pct = exoneracion_pago.porcentaje(db, id_alumno)
    # sin_plantilla: no hay ninguna pensión activa (y bien configurada) en
    # Tipos de Pagos, así que no se pudo crear ninguna. Hay que avisarlo.
    # desde: el mes de su primera pensión, si se inscribió con las clases empezadas.
    creadas = {"pensiones": 0, "modulos": 0, "sin_plantilla": True, "exoneracion": float(pct), "desde": None}
    if exoneracion_pago.es_total(pct):
        return {**creadas, "sin_plantilla": False}
    # Lo añadido en esta misma llamada todavía no está en la base (la sesión
    # no hace autoflush): sin esto, dos plantillas de pensión activas
    # duplicarían cada mes.
    conceptos_nuevos: set[str] = set()
    # Días en que ya le vence algo: el BCP no admite dos cuotas del mismo
    # alumno el mismo día, así que una nueva que caiga ahí se corre al siguiente.
    ocupados = vencimientos.dias_ocupados(db, id_alumno)

    tarde = _inscrito_desde(db, id_alumno, anio, id_matricula)
    if tarde:
        creadas["desde"] = NOMBRES_MES[tarde.month].lower()

    # --- PENSIONES: una por cada mes del año escolar desde que se inscribió ---
    plantillas_pension = db.query(models.TipoPago).filter(
        models.TipoPago.categoria == 'PENSION',
        models.TipoPago.activo == True,  # noqa: E712
    ).all()
    for plantilla in plantillas_pension:
        try:
            _, dia_venc = map(int, plantilla.fecha_vencimiento.split("-"))
        except (AttributeError, ValueError):
            logger.warning("La plantilla de pensión %s tiene una fecha de vencimiento inválida (%r)",
                           plantilla.id_tipo_pago, plantilla.fecha_vencimiento)
            continue
        creadas["sin_plantilla"] = False
        importe = exoneracion_pago.aplicar(plantilla.costo, pct)

        fecha_iter = tarde or anio.fecha_inicio.replace(day=1)
        fin = anio.fecha_fin.replace(day=1)
        while fecha_iter <= fin:
            mes, a = fecha_iter.month, fecha_iter.year
            concepto = f"PENSION {NOMBRES_MES[mes]} {a}"
            ultimo_dia = calendar.monthrange(a, mes)[1]

            existe = concepto in conceptos_nuevos or db.query(models.Pago.id_pago).filter(
                models.Pago.id_alumno == id_alumno,
                models.Pago.concepto == concepto,
            ).first()
            if not existe:
                conceptos_nuevos.add(concepto)
                db.add(models.Pago(
                    id_alumno=id_alumno,
                    id_matricula=id_matricula,
                    id_tipo_pago=plantilla.id_tipo_pago,
                    concepto=concepto,
                    monto=importe,
                    mora=0,
                    monto_total=importe,
                    estado="PENDIENTE",
                    fecha_vencimiento=_reservar(ocupados, date(a, mes, min(dia_venc, ultimo_dia)), bool(tarde)),
                ))
                creadas["pensiones"] += 1

            fecha_iter = date(a + 1, 1, 1) if mes == 12 else date(a, mes + 1, 1)

    # --- MÓDULOS: uno por plantilla activa, en el año de inicio de clases ---
    plantillas_modulo = db.query(models.TipoPago).filter(
        models.TipoPago.categoria == 'MODULO',
        models.TipoPago.activo == True,  # noqa: E712
    ).all()
    anio_venc = anio.fecha_inicio.year
    for plantilla in plantillas_modulo:
        try:
            mes_venc, dia_venc = map(int, plantilla.fecha_vencimiento.split("-"))
            ultimo_dia = calendar.monthrange(anio_venc, mes_venc)[1]
            fecha_venc = date(anio_venc, mes_venc, min(dia_venc, ultimo_dia))
        except (AttributeError, ValueError):
            logger.warning("La plantilla de módulo %s tiene una fecha de vencimiento inválida (%r)",
                           plantilla.id_tipo_pago, plantilla.fecha_vencimiento)
            continue

        existe = db.query(models.Pago.id_pago).filter(
            models.Pago.id_alumno == id_alumno,
            models.Pago.id_tipo_pago == plantilla.id_tipo_pago,
            extract("year", models.Pago.fecha_vencimiento) == anio_venc,
        ).first()
        if not existe:
            importe = exoneracion_pago.aplicar(plantilla.costo, pct)
            db.add(models.Pago(
                id_alumno=id_alumno,
                id_matricula=id_matricula,
                id_tipo_pago=plantilla.id_tipo_pago,
                concepto=plantilla.nombre,
                monto=importe,
                mora=0,
                monto_total=importe,
                estado="PENDIENTE",
                fecha_vencimiento=_reservar(ocupados, fecha_venc, bool(tarde)),
            ))
            creadas["modulos"] += 1

    return creadas


def _tipo_matricula_regular(db: Session, pago) -> Optional["models.TipoPago"]:
    """La plantilla del pago si es una MATRÍCULA del año regular; si no, None."""
    # getattr: a la conciliación también llegan cuotas externas, sin tipo.
    if not isinstance(pago, models.Pago) or not getattr(pago, "id_tipo_pago", None):
        return None
    tipo = db.query(models.TipoPago).filter(models.TipoPago.id_tipo_pago == pago.id_tipo_pago).first()
    if not tipo or tipo.categoria != 'MATRICULA' or _es_de_verano(db, pago, tipo):
        return None
    return tipo


CATEGORIAS_INGRESO = ("VACANTE", "MATRICULA")


def inscribir_si_falta(db: Session, pago) -> Optional[str]:
    """Inscribe, al pagar su matrícula, al alumno nuevo que no lo está.

    Desde diciembre de 2026 al postulante se le inscribe al admitirlo. Esto es
    para los admitidos antes: pagaban y no se les creaba ninguna pensión. Solo
    vale para quien nunca tuvo matrícula, y en el año con las inscripciones
    abiertas; si el concepto del pago nombra otro año, no se toca.
    Devuelve el año, o None si no tocaba. No hace commit.
    """
    if _tipo_matricula_regular(db, pago) is None or pago.estado != "PAGADO" or pago.id_matricula:
        return None
    from app.modules.enrollment import servicio_matricula
    from app.modules.users.alumno import estados
    from app.modules.users.alumno.models import Alumno

    alumno = db.query(Alumno).filter(Alumno.id_alumno == pago.id_alumno).first()
    if (alumno is None or not alumno.id_grado_ingreso
            or estados.normalizar(alumno.estado_ingreso) not in (estados.ADMITIDO, estados.ESTUDIANTE)):
        return None
    if db.query(enrollment_models.Matricula.id_matricula).filter(
            enrollment_models.Matricula.id_alumno == alumno.id_alumno).first():
        return None
    anio = servicio_matricula.anio_con_inscripcion_abierta(db)
    nombrados = re.findall(r"\b(20\d{2})\b", pago.concepto or "")
    if not anio or (nombrados and not any(_nombra(anio, t) for t in nombrados)):
        return None
    matricula = servicio_matricula.matricular_nuevo(db, alumno, anio)
    pago.id_matricula = matricula.id_matricula
    db.flush()
    logger.info("Alumno %s inscrito en %s al pagar su matrícula (pago %s)",
                alumno.id_alumno, anio.id_anio_escolar, getattr(pago, "id_pago", None))
    return anio.id_anio_escolar


def activar_sin_matricula(db: Session, pago) -> bool:
    """El alumno SIN MATRICULA vuelve a ESTUDIANTE al pagar la MATRÍCULA de un
    año regular vigente en el que está inscrito (su renovación, aprobada).

    Pagar tarde la de un año terminado, o pagar antes de que se apruebe la
    renovación, no lo cambia: en este último caso cambia al aprobarla
    (servicio_matricula.crear_cobro_renovacion). No hace commit.
    """
    if _tipo_matricula_regular(db, pago) is None or pago.estado != "PAGADO":
        return False
    from app.modules.users.alumno import estados
    from app.modules.users.alumno.models import Alumno

    alumno = db.query(Alumno).filter(Alumno.id_alumno == pago.id_alumno).first()
    if alumno is None or estados.normalizar(alumno.estado_ingreso) != estados.SIN_MATRICULA:
        return False
    anio, id_matricula = anio_para_cargos(db, pago)
    if not anio or not id_matricula:
        return False
    alumno.estado_ingreso = estados.ESTUDIANTE
    logger.info("Alumno %s pasa de SIN MATRICULA a ESTUDIANTE: pagó la matrícula de %s (pago %s)",
                alumno.id_alumno, anio.id_anio_escolar, getattr(pago, "id_pago", None))
    return True


def activar_alumno_admitido(db: Session, pago) -> bool:
    """Un alumno ADMITIDO pasa a ESTUDIANTE cuando tiene pagadas la VACANTE y
    la MATRÍCULA (las dos, en el orden que sea).

    Antes nadie hacía este paso para el año regular (solo el verano), así que
    el alumno dado de alta en el panel o aprobado en admisión se quedaba
    ADMITIDO para siempre aunque hubiera pagado vacante y matrícula.

    Se llama con cualquier pago; solo hace algo si es una vacante o matrícula
    del año regular. Solo toca a los ADMITIDO: a un RETIRADO no lo reincorpora
    un pago (eso tiene su propio botón) y al que ya es ESTUDIANTE no le cambia
    nada. Devuelve True si cambió el estado. No hace commit.
    """
    if not isinstance(pago, models.Pago) or not getattr(pago, "id_tipo_pago", None):
        return False
    tipo = db.query(models.TipoPago).filter(models.TipoPago.id_tipo_pago == pago.id_tipo_pago).first()
    if not tipo or tipo.categoria not in CATEGORIAS_INGRESO or _es_de_verano(db, pago, tipo):
        return False
    from app.modules.users.alumno import estados
    from app.modules.users.alumno.models import Alumno

    alumno = db.query(Alumno).filter(Alumno.id_alumno == pago.id_alumno).first()
    if alumno is None or estados.normalizar(alumno.estado_ingreso) != estados.ADMITIDO:
        return False

    # El pago que se está cobrando aún puede no estar guardado (la sesión no
    # hace autoflush): sin esto la consulta no lo vería como pagado.
    db.flush()
    pagadas = {
        categoria for id_pago, categoria in
        db.query(models.Pago.id_pago, models.TipoPago.categoria)
        .join(models.TipoPago, models.TipoPago.id_tipo_pago == models.Pago.id_tipo_pago)
        .filter(models.Pago.id_alumno == alumno.id_alumno,
                models.Pago.estado == "PAGADO",
                models.TipoPago.categoria.in_(CATEGORIAS_INGRESO),
                models.TipoPago.periodo_academico != models.PeriodoAcademico.VERANO)
        .all()
        if not _pago_de_solicitud_verano(db, id_pago)
    }
    if not set(CATEGORIAS_INGRESO) <= pagadas:
        # El exonerado del todo no paga matrícula: le basta con la vacante.
        return exoneracion_pago.activar_si_corresponde(db, alumno.id_alumno) is not None

    alumno.estado_ingreso = estados.ESTUDIANTE
    logger.info("Alumno %s pasa de ADMITIDO a ESTUDIANTE: vacante y matrícula pagadas (pago %s)",
                alumno.id_alumno, getattr(pago, "id_pago", None))
    return True


def _pago_de_solicitud_verano(db: Session, id_pago: int) -> bool:
    try:
        from app.modules.verano import models as vr_models
        return db.query(vr_models.SolicitudVerano.id).filter(
            vr_models.SolicitudVerano.id_pago == id_pago).first() is not None
    except Exception:
        return False


def generar_por_pago(db: Session, pago: "models.Pago") -> Optional[dict]:
    """Si `pago` es una MATRÍCULA (regular), genera los cargos de su año.

    Además pasa a ESTUDIANTE al ADMITIDO con vacante y matrícula pagadas
    (activar_alumno_admitido) y al SIN MATRICULA que paga la de su año nuevo
    (activar_sin_matricula).

    Devuelve None si el pago no es de matrícula; si lo es,
    {"anio": id o None, "pensiones": n, "modulos": n, "sin_plantilla": bool,
     "exoneracion": %, "motivo": por qué no hay año}.
    """
    inscribir_si_falta(db, pago)
    # Antes del filtro de matrícula: pagar la VACANTE también puede completar
    # el ingreso, si la matrícula se pagó primero.
    activar_alumno_admitido(db, pago)
    activar_sin_matricula(db, pago)

    if _tipo_matricula_regular(db, pago) is None:
        return None

    anio, id_matricula, motivo = _resolver_anio(db, pago)
    if not anio:
        return {"anio": None, "pensiones": 0, "modulos": 0, "sin_plantilla": False,
                "exoneracion": 0.0, "motivo": motivo}
    creadas = generar_cargos_del_anio(db, pago.id_alumno, anio, id_matricula)
    return {"anio": anio.id_anio_escolar, **creadas, "motivo": None}


def es_aviso(resultado: Optional[dict]) -> bool:
    """¿Hay algo que el administrador tenga que resolver?"""
    return bool(resultado) and (resultado.get("motivo") == NO_INSCRITO or bool(resultado.get("sin_plantilla")))


def describir(resultado: Optional[dict]) -> Optional[str]:
    """Una línea para pantallas y registros."""
    if resultado is None:
        return None
    if resultado.get("motivo") == ANIO_TERMINADO:
        return "Esa matrícula es de un año que ya terminó: no se generan pensiones."
    if not resultado.get("anio"):
        return ("ATENCIÓN: no se crearon pensiones ni módulos porque el alumno no está inscrito en "
                "un año regular vigente. Si ya era alumno, aprueba o registra su renovación: ahí se "
                "crearán solas. Si es nuevo, comprueba que tenga grado y que haya un año con "
                "las inscripciones abiertas, edita este pago, ponlo en PENDIENTE y vuelve a confirmarlo.")
    if exoneracion_pago.es_total(resultado.get("exoneracion")):
        return "Está exonerado al 100 %: no se le crean pensiones ni módulos."
    if resultado.get("sin_plantilla"):
        return (f"ATENCIÓN: no se crearon las pensiones del año {resultado['anio']} porque no hay "
                "ninguna pensión activa en Tipos de Pagos. Actívala, edita este pago, ponlo en "
                "PENDIENTE y vuelve a confirmarlo.")
    if not resultado["pensiones"] and not resultado["modulos"]:
        return f"Ya tenía creadas sus pensiones y módulos del año {resultado['anio']}."
    descuento = (f", con {exoneracion_pago.texto(resultado['exoneracion'])} de descuento"
                 if resultado.get("exoneracion") else "")
    desde = f" desde {resultado['desde']}, cuando se inscribió," if resultado.get("desde") else ""
    return (f"Pensiones del año {resultado['anio']}{desde} generadas "
            f"({resultado['pensiones']} nuevas, {resultado['modulos']} módulos{descuento}).")


def generar_por_pago_seguro(db: Session, pago: "models.Pago", origen: str) -> Optional[str]:
    """Igual que `generar_por_pago`, pero sin poder tumbar a quien llama.

    Para los pagos que llegan por el banco: ahí se aplican muchos cobros en una
    sola operación, y un fallo al generar las pensiones de uno no puede dejar
    sin registrar el dinero de todos. Se hace en un punto de guardado: si falla,
    se deshace solo lo generado, se deja constancia en el registro y se devuelve
    el aviso para enseñarlo junto al cobro.
    """
    # El cambio a ESTUDIANTE va fuera del punto de guardado: si luego fallan
    # las pensiones, el alumno pagó su matrícula igual y tiene que verse como
    # estudiante. También en su propio punto de guardado, por si acaso.
    for activar in (activar_alumno_admitido, activar_sin_matricula):
        try:
            with db.begin_nested():
                activar(db, pago)
        except SQLAlchemyError as e:
            logger.error("[%s] No se pudo pasar a ESTUDIANTE al alumno %s (pago %s): %s", origen,
                         getattr(pago, "id_alumno", None), getattr(pago, "id_pago", None),
                         str(e).splitlines()[0][:200])

    try:
        with db.begin_nested():
            resultado = generar_por_pago(db, pago)
    except (SQLAlchemyError, ValueError) as e:
        logger.error("[%s] No se pudieron generar las pensiones de la matrícula pagada "
                     "(pago %s, alumno %s): %s", origen, getattr(pago, "id_pago", None),
                     getattr(pago, "id_alumno", None), str(e).splitlines()[0][:200])
        return ("ATENCIÓN: la matrícula quedó pagada, pero no se pudieron generar sus "
                "pensiones por un error de la base de datos. Avisa a soporte para generarlas.")
    texto = describir(resultado)
    if texto:
        logger.info("[%s] Pago %s (alumno %s): %s", origen, pago.id_pago, pago.id_alumno, texto)
    return texto
