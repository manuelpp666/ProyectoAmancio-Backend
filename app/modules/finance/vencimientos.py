"""Un vencimiento por día y por alumno.

El BCP identifica cada cuota del archivo de cobranza por código de
depositante + número de documento + fecha de vencimiento, y en nuestro
archivo los dos primeros son el DNI del alumno. Si un alumno tiene dos cuotas
por cobrar que vencen el mismo día, el banco devuelve el archivo con la
alerta «… y Fecha de Vencimiento se encuentran repetido».

Pasó el 17/12/2026: a un alumno inscrito ese día se le crearon la vacante y
la matrícula, las dos con vencimiento a 7 días.

Por eso todo lo que crea una cuota por cobrar pide aquí su fecha
(`dia_libre`): si ese día ya está ocupado, se corre al siguiente libre. Y al
descargar el archivo, `separar_repetidos` arregla lo que ya hubiera en la base.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Dict, Iterable, List, Optional, Set

from sqlalchemy.orm import Session

from app.modules.finance import models as fin
from app.modules.users.alumno.models import Alumno

logger = logging.getLogger(__name__)

POR_COBRAR = ("PENDIENTE", "VENCIDO")
# Tope de seguridad: nunca debería hacer falta correr más de unos días.
_MAX_DIAS = 366


def _doc(valor) -> str:
    """El documento como lo compara el CREP: sin espacios ni ceros delante."""
    return str(valor or "").strip().lstrip("0")


def dias_ocupados(db: Session, id_alumno: Optional[int], dni=None,
                  sin_pago: Optional[int] = None) -> Set[dt.date]:
    """Los días en que ya vence algo por cobrar de ese alumno: sus cuotas,
    las recién añadidas a la sesión (no hace autoflush) y la deuda histórica
    con su mismo DNI. `sin_pago` deja fuera una cuota (la que se está moviendo)."""
    dias: Set[dt.date] = set()
    if id_alumno:
        filas = (db.query(fin.Pago.id_pago, fin.Pago.fecha_vencimiento)
                 .filter(fin.Pago.id_alumno == id_alumno,
                         fin.Pago.estado.in_(POR_COBRAR),
                         fin.Pago.fecha_vencimiento.isnot(None)).all())
        dias.update(f for i, f in filas if i != sin_pago)
        for obj in db.new:
            if (isinstance(obj, fin.Pago) and obj.id_alumno == id_alumno
                    and obj.fecha_vencimiento and (obj.estado or "PENDIENTE") in POR_COBRAR):
                dias.add(obj.fecha_vencimiento)
        if dni is None:
            dni = db.query(Alumno.dni).filter(Alumno.id_alumno == id_alumno).scalar()
    doc = _doc(dni)
    if doc:
        externas = (db.query(fin.CuotaExterna.documento, fin.CuotaExterna.fecha_vencimiento)
                    .filter(fin.CuotaExterna.estado == "PENDIENTE",
                            fin.CuotaExterna.documento.like(f"%{doc}")).all())
        dias.update(f for d, f in externas if _doc(d) == doc and f)
    return dias


def siguiente_libre(fecha: Optional[dt.date], ocupados: Iterable[dt.date]) -> Optional[dt.date]:
    """`fecha` o, si está ocupada, el primer día libre después."""
    if fecha is None:
        return None
    ocupados = set(ocupados)
    for _ in range(_MAX_DIAS):
        if fecha not in ocupados:
            return fecha
        fecha += dt.timedelta(days=1)
    return fecha


def anterior_libre(fecha: Optional[dt.date], ocupados: Iterable[dt.date],
                   no_antes_de: dt.date) -> Optional[dt.date]:
    """Para fechas límite: `fecha` o el primer día libre antes, sin bajar de
    `no_antes_de`. Si no hay ninguno, el primero libre después."""
    if fecha is None:
        return None
    ocupados = set(ocupados)
    dia = fecha
    while dia >= no_antes_de:
        if dia not in ocupados:
            return dia
        dia -= dt.timedelta(days=1)
    return siguiente_libre(fecha, ocupados)


def dia_libre(db: Session, id_alumno: Optional[int], fecha: Optional[dt.date], *,
              dni=None, ademas: Iterable[dt.date] = (),
              sin_pago: Optional[int] = None) -> Optional[dt.date]:
    """El vencimiento que debe llevar una cuota nueva de ese alumno."""
    if fecha is None:
        return None
    ocupados = dias_ocupados(db, id_alumno, dni, sin_pago) | set(ademas)
    libre = siguiente_libre(fecha, ocupados)
    if libre != fecha:
        logger.info("Vencimiento corrido del %s al %s (alumno %s): ese día ya vencía otra cuota suya",
                    fecha, libre, id_alumno)
    return libre


def _fija(p: fin.Pago) -> int:
    """Al separar dos cuotas, las pensiones y módulos conservan su fecha
    (es la que conoce el apoderado); se corre la otra."""
    categoria = getattr(getattr(p, "tipo_pago", None), "categoria", None)
    concepto = (p.concepto or "").upper()
    return 0 if categoria in ("PENSION", "MODULO") or concepto.startswith("PENSION") else 1


def separar_repetidos(db: Session, usuario: Optional[dict] = None) -> List[Dict]:
    """Corre un día (o los que hagan falta) las cuotas de un mismo alumno que
    vencen el mismo día, para que el BCP acepte el archivo. Hace commit y lo
    anota en el historial de ajustes. Devuelve lo que movió."""
    from app.modules.finance import ajustes

    pagos = (db.query(fin.Pago).join(Alumno, Alumno.id_alumno == fin.Pago.id_alumno)
             .filter(fin.Pago.estado.in_(POR_COBRAR), fin.Pago.fecha_vencimiento.isnot(None)).all())
    externas = (db.query(fin.CuotaExterna)
                .filter(fin.CuotaExterna.estado == "PENDIENTE").all())

    por_doc: Dict[str, List] = {}
    for p in pagos:
        doc = _doc(p.alumno.dni if p.alumno else None)
        if doc:
            por_doc.setdefault(doc, []).append(p)
    for c in externas:
        doc = _doc(c.documento)
        if doc and c.fecha_vencimiento:
            por_doc.setdefault(doc, []).append(c)

    cambios = []
    for doc, cuotas in por_doc.items():
        fechas = [c.fecha_vencimiento for c in cuotas]
        if len(fechas) == len(set(fechas)):
            continue
        # Se queda con su fecha: la deuda histórica, luego pensiones y módulos,
        # luego la más antigua. Las demás buscan el siguiente día libre.
        orden = sorted(cuotas, key=lambda c: (
            0 if isinstance(c, fin.CuotaExterna) else 1 + _fija(c),
            getattr(c, "id_pago", 0) or 0))
        ocupados: Set[dt.date] = set()
        for c in orden:
            if c.fecha_vencimiento not in ocupados:
                ocupados.add(c.fecha_vencimiento)
                continue
            antes = ajustes.instantanea(c)
            anterior = c.fecha_vencimiento
            nueva = siguiente_libre(anterior, ocupados | set(fechas))
            c.fecha_vencimiento = nueva
            ocupados.add(nueva)
            cambios.append({"cuota": c, "antes": antes, "anterior": anterior, "nueva": nueva,
                            "documento": doc, "concepto": c.concepto})
    if not cambios:
        return []

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    apuntes = []
    for ch in cambios:
        apuntes.append(ajustes.apunte(
            "VENCIMIENTO", ch["antes"], ajustes.instantanea(ch["cuota"]), usuario=usuario,
            detalle=(f"Corrido del {ch['anterior']:%d/%m/%Y} al {ch['nueva']:%d/%m/%Y}: otra cuota del "
                     "alumno vencía el mismo día y el BCP rechaza el archivo")))
        logger.warning("CREP: «%s» (doc %s) pasó a vencer el %s; el %s ya vencía otra cuota del alumno",
                       ch["concepto"], ch["documento"], ch["nueva"], ch["anterior"])
    ajustes.anotar(*apuntes)
    return [{"documento": ch["documento"], "concepto": ch["concepto"],
             "antes": ch["anterior"].isoformat(), "despues": ch["nueva"].isoformat()} for ch in cambios]
