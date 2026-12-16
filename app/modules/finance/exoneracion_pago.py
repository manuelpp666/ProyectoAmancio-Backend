"""
Exoneración de pagos de un alumno (beca total o parcial).

QUÉ HACE
    Guarda un porcentaje por alumno (`exoneracion_pago`, SQL 35). Se aplica a
    los cobros que el sistema crea solo: la MATRÍCULA de una renovación, las
    PENSIONES y los MÓDULOS del año.
      * 100 %  → esos cobros no se crean. Al aprobarle la renovación queda
                 inscrito y pasa a ESTUDIANTE sin pagar nada.
      * Parcial → se crean con el descuento ya hecho.

QUÉ NO TOCA
    Los cobros que ya existen (se avisa de cuántos hay), la vacante, los
    trámites, el verano y los cobros hechos a mano en Caja.

    No confundir con `exoneracion_curso`, que exonera de un CURSO (notas).

SI LA TABLA NO EXISTE (el SQL 35 aún no se ejecutó)
    Nadie puede estar exonerado, así que leer devuelve «sin exoneraciones» y
    todo sigue como siempre. Cualquier otro fallo de la base se deja pasar: no
    se cobra el precio completo a un becado por no haber podido leer su beca.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String, func, or_
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.db.database import Base

logger = logging.getLogger("exoneracion_pago")

TOTAL = Decimal(100)
CERO = Decimal(0)
CATEGORIAS = ("MATRICULA", "PENSION", "MODULO")
VIVOS = ("PENDIENTE", "VENCIDO")


class ExoneracionPago(Base):
    __tablename__ = "exoneracion_pago"

    id_alumno = Column(Integer, ForeignKey("alumno.id_alumno", ondelete="CASCADE"),
                       primary_key=True, autoincrement=False)
    porcentaje = Column(Numeric(5, 2), nullable=False)
    motivo = Column(String(300), nullable=True)
    registrado_por = Column(Integer, nullable=True)
    fecha_registro = Column(DateTime, nullable=False)


def _falta_la_tabla(e: Exception) -> bool:
    codigo = (getattr(getattr(e, "orig", None), "args", None) or [None])[0]
    return codigo == 1146 and "exoneracion_pago" in str(getattr(e, "orig", e))


def asegurar_tabla(db: Session) -> None:
    """Crea la tabla si falta. Llamar SOLO antes de empezar a cambiar nada: en
    MySQL crear una tabla confirma la transacción en curso."""
    try:
        db.query(ExoneracionPago.id_alumno).limit(1).all()
    except (ProgrammingError, OperationalError) as e:
        db.rollback()
        if not _falta_la_tabla(e):
            raise
        ExoneracionPago.__table__.create(bind=db.get_bind(), checkfirst=True)
        logger.warning("Se creó la tabla exoneracion_pago (falta ejecutar el SQL 35 en el servidor).")


# --- Lectura ----------------------------------------------------------------

def registros(db: Session, ids: Iterable[int]) -> dict[int, ExoneracionPago]:
    """{id_alumno: registro} de los que tienen exoneración."""
    ids = list(ids)
    salida: dict[int, ExoneracionPago] = {}
    try:
        for i in range(0, len(ids), 1000):
            for r in db.query(ExoneracionPago).filter(ExoneracionPago.id_alumno.in_(ids[i:i + 1000])).all():
                salida[r.id_alumno] = r
    except (ProgrammingError, OperationalError) as e:
        if not _falta_la_tabla(e):
            raise
        return {}
    return salida


def porcentajes(db: Session, ids: Iterable[int]) -> dict[int, Decimal]:
    return {i: Decimal(str(r.porcentaje)) for i, r in registros(db, ids).items()}


def porcentaje(db: Session, id_alumno: int) -> Decimal:
    return porcentajes(db, [id_alumno]).get(id_alumno, CERO)


def es_total(pct) -> bool:
    return pct is not None and Decimal(str(pct)) >= TOTAL


def aplicar(costo, pct) -> Decimal:
    """El importe con el descuento, al céntimo."""
    base = Decimal(str(costo or 0))
    if not pct:
        return base
    resto = max(TOTAL - Decimal(str(pct)), CERO)
    return (base * resto / TOTAL).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def texto(pct) -> str:
    """«50 %», «33.5 %»."""
    n = Decimal(str(pct or 0))
    return f"{n.normalize():f} %"


# --- Matrícula vigente y su cobro -------------------------------------------

def matriculas_vigentes(db: Session, ids: Iterable[int]) -> dict[int, tuple[int, str]]:
    """{id_alumno: (id_matricula, año)} en años REGULARES que no han terminado."""
    from app.modules.academic.models import AnioEscolar
    from app.modules.enrollment.models import Matricula

    ids = list(ids)
    if not ids:
        return {}
    filas = (
        db.query(Matricula.id_alumno, Matricula.id_matricula, Matricula.id_anio_escolar)
        .join(AnioEscolar, AnioEscolar.id_anio_escolar == Matricula.id_anio_escolar)
        .filter(Matricula.id_alumno.in_(ids), AnioEscolar.tipo == "REGULAR",
                Matricula.estado != "RETIRADO",
                or_(AnioEscolar.fecha_fin.is_(None), AnioEscolar.fecha_fin >= date.today()))
        .order_by(AnioEscolar.fecha_inicio.desc()).all()
    )
    return {a: (m, anio) for a, m, anio in filas}


def con_matricula_por_pagar(db: Session, ids_matricula: Iterable[int]) -> set[int]:
    """De esas matrículas, las que tienen su cobro de MATRÍCULA sin pagar."""
    from app.modules.finance.models import Pago, TipoPago

    ids_matricula = list(ids_matricula)
    if not ids_matricula:
        return set()
    return {m for (m,) in db.query(Pago.id_matricula)
            .join(TipoPago, TipoPago.id_tipo_pago == Pago.id_tipo_pago)
            .filter(Pago.id_matricula.in_(ids_matricula), TipoPago.categoria == "MATRICULA",
                    Pago.estado.in_(VIVOS)).all()}


def cubiertos(db: Session, ids: Iterable[int]) -> set[int]:
    """Los exonerados del todo que ya están inscritos en un año vigente y no
    deben su matrícula: para ellos, estar inscritos equivale a haberla pagado."""
    totales = [i for i, p in porcentajes(db, ids).items() if es_total(p)]
    vigentes = matriculas_vigentes(db, totales)
    deben = con_matricula_por_pagar(db, [m for m, _ in vigentes.values()])
    return {a for a, (m, _) in vigentes.items() if m not in deben}


def activar_si_corresponde(db: Session, id_alumno: int) -> Optional[str]:
    """Pasa a ESTUDIANTE al exonerado del todo que ya está inscrito.

    Al resto lo activa el pago de su matrícula (cargos_anuales); él no la paga
    nunca, así que se quedaría SIN MATRICULA todo el año. Si es nuevo
    (ADMITIDO) tampoco puede deber la vacante, que no entra en la exoneración.
    Devuelve el año, o None si no tocaba. No hace commit.
    """
    from app.modules.finance.models import Pago, PeriodoAcademico, TipoPago
    from app.modules.users.alumno import estados
    from app.modules.users.alumno.models import Alumno

    db.flush()
    alumno = db.query(Alumno).filter(Alumno.id_alumno == id_alumno).first()
    estado = estados.normalizar(alumno.estado_ingreso) if alumno else None
    if estado not in (estados.SIN_MATRICULA, estados.ADMITIDO):
        return None
    if id_alumno not in cubiertos(db, [id_alumno]):
        return None
    if estado == estados.ADMITIDO and db.query(Pago.id_pago).join(
            TipoPago, TipoPago.id_tipo_pago == Pago.id_tipo_pago).filter(
            Pago.id_alumno == id_alumno, Pago.estado.in_(VIVOS), TipoPago.categoria == "VACANTE",
            TipoPago.periodo_academico != PeriodoAcademico.VERANO).first():
        return None
    anio = matriculas_vigentes(db, [id_alumno])[id_alumno][1]
    alumno.estado_ingreso = estados.ESTUDIANTE
    logger.info("Alumno %s pasa de %s a ESTUDIANTE en %s: está exonerado del todo", id_alumno, estado, anio)
    return anio


# --- Consulta y cambio desde la ficha ---------------------------------------

def cobros_sin_pagar(db: Session, id_alumno: int) -> dict:
    """Los de matrícula, pensión y módulos que ya existen: la exoneración no
    los cambia, así que hay que avisar de ellos."""
    from app.modules.finance.models import Pago, PeriodoAcademico, TipoPago

    cantidad, total = (
        db.query(func.count(Pago.id_pago), func.coalesce(func.sum(Pago.monto_total), 0))
        .outerjoin(TipoPago, TipoPago.id_tipo_pago == Pago.id_tipo_pago)
        .filter(Pago.id_alumno == id_alumno, Pago.estado.in_(VIVOS),
                Pago.id_solicitud_tramite.is_(None),
                or_(TipoPago.categoria.in_(CATEGORIAS),
                    TipoPago.id_tipo_pago.is_(None) & Pago.concepto.ilike("pensi%")),
                or_(TipoPago.id_tipo_pago.is_(None),
                    TipoPago.periodo_academico != PeriodoAcademico.VERANO))
        .one())
    return {"cantidad": int(cantidad or 0), "total": float(total or 0)}


def ficha(db: Session, id_alumno: int) -> dict:
    r = registros(db, [id_alumno]).get(id_alumno)
    return {
        "porcentaje": float(r.porcentaje) if r else 0.0,
        "motivo": r.motivo if r else None,
        "fecha_registro": r.fecha_registro.isoformat() if r and r.fecha_registro else None,
        "cobros_sin_pagar": cobros_sin_pagar(db, id_alumno),
    }


def guardar(db: Session, id_alumno: int, pct: Decimal, motivo: Optional[str],
            id_usuario: Optional[int]) -> Optional[str]:
    """Pone, cambia o quita (0) la exoneración. Devuelve el año en el que el
    alumno pasó a ESTUDIANTE, si pasó. No hace commit."""
    r = db.query(ExoneracionPago).filter(ExoneracionPago.id_alumno == id_alumno).with_for_update().first()
    antes = r.porcentaje if r else 0
    if pct <= 0:
        if r:
            db.delete(r)
    else:
        if not r:
            r = ExoneracionPago(id_alumno=id_alumno)
            db.add(r)
        r.porcentaje = pct
        r.motivo = motivo
        r.registrado_por = id_usuario
        r.fecha_registro = datetime.now()
    logger.info("Exoneración de pagos del alumno %s: %s → %s, por el usuario %s",
                id_alumno, texto(antes), texto(pct), id_usuario)
    return activar_si_corresponde(db, id_alumno)
