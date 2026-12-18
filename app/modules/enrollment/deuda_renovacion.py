"""
Qué le falta pagar a un alumno para poder renovar su matrícula.

REGLA (decidida por el colegio, diciembre de 2026)
    El alumno solo puede solicitar la renovación si tiene pagado TODO el año
    que cursa, hasta diciembre, aunque la cuota todavía no haya vencido.

    Es más estricta que «estar al día» (finance.router._deuda_vencida), que
    solo mira lo vencido y la siguen usando los trámites y la vista de notas.

    Solo cuentan los cargos que se le crearon: a quien se inscribió con las
    clases empezadas se le crean las pensiones desde ese mes
    (finance/cargos_anuales.py), así que no se le piden los meses anteriores.

QUÉ CUENTA
    * Todo lo vencido, sea de lo que sea, del año que cursa o de uno anterior.
    * Lo que aún no vence, si es un cargo del año que cursa: matrícula,
      vacante, módulos, pensiones y cobros manuales que venzan hasta el 31 de
      diciembre de ese año. Un cargo sin fecha de vencimiento también cuenta:
      no hay forma de saber que sea de otro año.

QUÉ NO CUENTA (mientras no haya vencido)
    * Los trámites.
    * La inscripción de verano: es independiente de la del año regular.
    * Los cargos de otro año (la matrícula del año siguiente, por ejemplo).

QUÉ NO CUENTA NUNCA
    * Los cargos del año AL QUE se inscribe, ni vencidos: quien renueva tarde
      para 2027 responde por 2026, no por lo que ya se le cobró de 2027.

Lo usan la página del alumno, el envío de la solicitud, la lista de solicitudes
del panel, su aprobación y la renovación manual, para que todos digan lo mismo.
Con deuda no se puede solicitar ni aprobar; solo renovar a mano, con el permiso
«Renovar con deuda».

No atrapa los errores de la base: los deja pasar para que quien llama NO dé por
pagado algo que no se pudo revisar.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.modules.academic import models as ac
from app.modules.enrollment import models as en
from app.modules.finance import exoneracion_pago
from app.modules.finance import models as fi

MESES = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _anio_calendario(anio: Optional[ac.AnioEscolar]) -> Optional[int]:
    if not anio:
        return None
    fecha = anio.fecha_inicio or anio.fecha_fin
    return fecha.year if fecha else None


def _limite(anio: Optional[ac.AnioEscolar]) -> Optional[date]:
    """Hasta qué vencimiento un cargo es «del año»: el 31 de diciembre, aunque
    las clases terminen antes (la pensión de diciembre vence a fin de mes)."""
    num = _anio_calendario(anio)
    if num is None:
        return None
    fin = date(num, 12, 31)
    return max(fin, anio.fecha_fin) if anio.fecha_fin else fin


def _es_de_otro_anio(concepto: Optional[str], id_anio_matricula: Optional[str],
                     anio: ac.AnioEscolar) -> bool:
    if id_anio_matricula and id_anio_matricula != anio.id_anio_escolar:
        return True
    nombrados = [int(x) for x in re.findall(r"\b(20\d{2})\b", concepto or "")]
    num = _anio_calendario(anio)
    return bool(nombrados) and num is not None and min(nombrados) > num


def _corte(anio: Optional[ac.AnioEscolar], destino: Optional[ac.AnioEscolar]) -> Optional[date]:
    """Desde qué día lo vencido ya es del año al que se inscribe (y no cuenta)."""
    num = _anio_calendario(destino)
    if num is not None:
        return date(num, 1, 1)
    limite = _limite(anio)
    return limite + timedelta(days=1) if limite else None


def _es_del_destino(concepto: Optional[str], inicio_matricula: Optional[date], vence: Optional[date],
                    corte: Optional[date]) -> bool:
    """¿Este cargo es del año al que se inscribe (o de uno posterior)?

    Se mira primero la matrícula a la que está atado, luego el año que nombra
    y al final su vencimiento: la matrícula de 2027 pudo vencer en diciembre
    de 2026, y una pensión de 2026 moverse a enero.
    """
    if corte is None:
        return False
    if inicio_matricula:
        return inicio_matricula >= corte
    nombrados = [int(x) for x in re.findall(r"\b(20\d{2})\b", concepto or "")]
    if nombrados:
        return min(nombrados) >= corte.year
    return vence is not None and vence >= corte


def revisar(db: Session, anios: dict[int, Optional[ac.AnioEscolar]],
            destinos: Optional[dict[int, Optional[ac.AnioEscolar]]] = None) -> dict[int, dict]:
    """Lo que le falta pagar a cada alumno. `anios` = {id_alumno: año que cursa}.
    `destinos` = {id_alumno: año al que se inscribe}; sin él, el siguiente.

    Sin año (o sin fechas) solo se cuenta lo vencido. Devuelve, por alumno:
      completo          no le falta nada
      cargos            [{id_pago, concepto, monto, fecha_vencimiento, vencido}]
      cantidad, total   de todos los cargos
      cantidad_vencida, total_vencido
      aviso_pension     texto si no tiene generada la pensión del último mes
      exoneracion       % de exoneración de pagos (0 si no tiene)
    """
    salida = {
        id_alumno: {"anio": a.id_anio_escolar if a else None, "completo": True, "cargos": [],
                    "cantidad": 0, "total": 0.0, "cantidad_vencida": 0, "total_vencido": 0.0,
                    "aviso_pension": None, "exoneracion": 0.0}
        for id_alumno, a in anios.items()
    }
    if not anios:
        return salida
    hoy = date.today()
    ids = list(anios)
    cortes = {i: _corte(a, (destinos or {}).get(i)) for i, a in anios.items()}

    filas = (db.query(fi.Pago.id_pago, fi.Pago.id_alumno, fi.Pago.concepto, fi.Pago.monto,
                      fi.Pago.monto_total, fi.Pago.estado, fi.Pago.fecha_vencimiento,
                      fi.Pago.id_solicitud_tramite, fi.TipoPago.periodo_academico,
                      en.Matricula.id_anio_escolar, ac.AnioEscolar.fecha_inicio)
             .outerjoin(fi.TipoPago, fi.TipoPago.id_tipo_pago == fi.Pago.id_tipo_pago)
             .outerjoin(en.Matricula, en.Matricula.id_matricula == fi.Pago.id_matricula)
             .outerjoin(ac.AnioEscolar, ac.AnioEscolar.id_anio_escolar == en.Matricula.id_anio_escolar)
             .filter(fi.Pago.id_alumno.in_(ids), fi.Pago.estado.in_(["PENDIENTE", "VENCIDO"]))
             .order_by(fi.Pago.fecha_vencimiento.asc(), fi.Pago.id_pago.asc())
             .all())

    de_verano: set[int] = set()
    if filas:
        from app.modules.verano import models as vr
        de_verano = {i for (i,) in db.query(vr.SolicitudVerano.id_pago).filter(
            vr.SolicitudVerano.id_pago.in_([f.id_pago for f in filas])).all()}

    sumas: dict[int, list[Decimal]] = {i: [Decimal(0), Decimal(0)] for i in ids}
    for f in filas:
        vence = f.fecha_vencimiento
        vencido = f.estado == "VENCIDO" or (vence is not None and vence < hoy)
        if vencido:
            if _es_del_destino(f.concepto, f.fecha_inicio, vence, cortes[f.id_alumno]):
                continue
        else:
            anio = anios[f.id_alumno]
            limite = _limite(anio)
            if limite is None or (vence is not None and vence > limite):
                continue
            if f.id_solicitud_tramite is not None or (f.concepto or "").upper().startswith("TRAMITE"):
                continue
            periodo = str(getattr(f.periodo_academico, "value", f.periodo_academico) or "").upper()
            if periodo == "VERANO" or f.id_pago in de_verano:
                continue
            if _es_de_otro_anio(f.concepto, f.id_anio_escolar, anio):
                continue

        # Igual que _deuda_vencida: el total ya trae la mora; si faltara, el monto.
        importe = Decimal(str((f.monto_total if f.monto_total is not None else f.monto) or 0))
        r = salida[f.id_alumno]
        r["completo"] = False
        r["cantidad"] += 1
        sumas[f.id_alumno][0] += importe
        if vencido:
            r["cantidad_vencida"] += 1
            sumas[f.id_alumno][1] += importe
        r["cargos"].append({
            "id_pago": f.id_pago, "concepto": f.concepto, "monto": float(importe),
            "fecha_vencimiento": vence.isoformat() if vence else None, "vencido": vencido,
        })
    for id_alumno, (total, vencido) in sumas.items():
        salida[id_alumno]["total"] = float(total)
        salida[id_alumno]["total_vencido"] = float(vencido)

    for id_alumno, pct in exoneracion_pago.porcentajes(db, ids).items():
        salida[id_alumno]["exoneracion"] = float(pct)
    # Al exonerado del todo no se le generan pensiones: no es que falten.
    _avisar_pension_que_falta(
        db, {i: a for i, a in anios.items() if not exoneracion_pago.es_total(salida[i]["exoneracion"])}, salida)
    return salida


def _avisar_pension_que_falta(db: Session, anios: dict, salida: dict) -> None:
    """A quien no le generaron la pensión del último mes parece que no le falta
    nada. No se le bloquea (puede tener beca o haber pagado el año completo),
    pero el administrador tiene que saberlo antes de aprobar."""
    por_anio: dict[str, tuple[ac.AnioEscolar, list[int]]] = {}
    for id_alumno, a in anios.items():
        if a and _anio_calendario(a) is not None:
            por_anio.setdefault(a.id_anio_escolar, (a, []))[1].append(id_alumno)

    for a, ids in por_anio.values():
        num, mes = (a.fecha_fin.year, a.fecha_fin.month) if a.fecha_fin else (_anio_calendario(a), 12)
        desde, hasta = date(num, mes, 1), date(num, mes, calendar.monthrange(num, mes)[1])
        con_pension = {i for (i,) in (
            db.query(fi.Pago.id_alumno)
            .outerjoin(fi.TipoPago, fi.TipoPago.id_tipo_pago == fi.Pago.id_tipo_pago)
            .filter(fi.Pago.id_alumno.in_(ids), fi.Pago.estado != "ANULADO",
                    fi.Pago.fecha_vencimiento.between(desde, hasta),
                    (fi.TipoPago.categoria == "PENSION") | fi.Pago.concepto.ilike("pensi%"))
            .distinct().all())}
        for i in ids:
            if i not in con_pension:
                salida[i]["aviso_pension"] = (
                    f"No tiene pensión de {MESES[mes]} de {num} generada. Si está exonerado de pagos, "
                    "regístralo antes de renovarlo (Estudiantes → Editar → Exoneración de pagos) o se "
                    "le cobrará la matrícula completa. Si no, comprueba que pagó el año completo.")


def revisar_uno(db: Session, id_alumno: int, anio: Optional[ac.AnioEscolar],
                destino: Optional[ac.AnioEscolar] = None) -> dict:
    return revisar(db, {id_alumno: anio}, {id_alumno: destino})[id_alumno]


def mensaje_alumno(r: dict) -> str:
    """Por qué no puede solicitar, con lo que le falta."""
    n = r["cantidad"]
    nombres = ", ".join(c["concepto"] for c in r["cargos"][:3])
    if n > 3:
        nombres += f" y {n - 3} más"
    # Con algo vencido puede haber deuda de otros años: ahí no se nombra uno.
    del_anio = f" del año {r['anio']}" if r["anio"] and not r["cantidad_vencida"] else ""
    return (f"Para renovar necesitas tener pagado todo el año. Te falta{'n' if n != 1 else ''} {n} "
            f"pago{'s' if n != 1 else ''}{del_anio} por S/ {r['total']:,.2f}: {nombres}.")


def resumen(r: dict) -> str:
    """«3 pagos sin cancelar por S/ 900.00 (2 vencidos)»."""
    n, v = r["cantidad"], r["cantidad_vencida"]
    return (f"{n} pago{'s' if n != 1 else ''} sin cancelar por S/ {r['total']:,.2f}"
            + (f" ({v} vencido{'s' if v != 1 else ''})" if v else ""))
