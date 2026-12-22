"""
Cierre automático del año académico, con registro para poder deshacerlo.

QUÉ HACE EL CIERRE (cuando pasa la fecha de fin del año)
  1. Inhabilita a los docentes con carga ese año que estaban activos, salvo a
     los que también dictan en otro año que sigue activo (p. ej. el verano).
  2. Ejecuta la evaluación de fin de año (verano/service.py): estado de cada
     curso, cursos desaprobados, resultado por alumno y correos a los padres.
     En un año de verano, marca como recuperados los cursos aprobados.
  3. Pasa a SIN MATRICULA a los alumnos que cursaron ese año y aún no tienen
     pagada la matrícula de otro año regular. Vuelven a ESTUDIANTE al pagarla
     (finance/cargos_anuales.py).

POR QUÉ HAY UN REGISTRO (tabla `cierre_anio`, SQL 33)
  Si la fecha de fin estaba mal puesta, el año se cierra antes de tiempo y la
  evaluación sale con las notas a medias. Antes no quedaba constancia de qué
  se había tocado, así que al aplazar la fecha los docentes seguían
  inhabilitados y la evaluación errónea se quedaba. Ahora cada cierre guarda
  qué cambió y `revertir` lo deja como estaba.

  Todo el cierre (docentes + evaluación + registro) va en UNA transacción: o
  queda hecho y anotado, o no queda nada.

  Lo único que no se puede deshacer son los correos ya enviados. Y si ya hay
  exámenes de recuperación pagados o con nota (nivelacion/service.py), el
  cierre no se deshace: son de los cursos que se borrarían.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.db.database import Base

logger = logging.getLogger("cierre_anio")

CERRADO = "CERRADO"
REVERTIDO = "REVERTIDO"


class CierreAnio(Base):
    __tablename__ = "cierre_anio"

    id_cierre = Column(Integer, primary_key=True, autoincrement=True)
    id_anio_escolar = Column(String(6), nullable=False, index=True)
    tipo = Column(String(10), nullable=True)
    fecha_cierre = Column(DateTime, nullable=False)
    estado = Column(String(12), nullable=False, default=CERRADO)
    # JSON con lo que cambió (ver `_detalle`). En MySQL es MEDIUMTEXT: el
    # estado previo de cada curso de cada alumno pasa de los 64 KB de un TEXT.
    detalle = Column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False)
    correos = Column(Integer, nullable=False, default=0)
    fecha_reversion = Column(DateTime, nullable=True)
    revertido_por = Column(Integer, nullable=True)


def _modelos():
    # Imports aquí: verano y users importan academic, y al revés haría ciclo.
    from app.modules.academic.models import AnioEscolar
    from app.modules.enrollment.models import Matricula
    from app.modules.management.models import CargaAcademica, ResumenNota
    from app.modules.users.docente.models import Docente
    from app.modules.users.models import RolEnum, Usuario
    from app.modules.verano.models import CursoDesaprobado, EvaluacionFinal
    return (AnioEscolar, Matricula, CargaAcademica, ResumenNota, Docente,
            RolEnum, Usuario, CursoDesaprobado, EvaluacionFinal)


CAMPOS_EVALUACION = ("id_matricula", "nivel", "id_grado", "total_desaprobados",
                     "acumulado_desaprobados", "resultado", "correo_enviado")


def _foto_evaluacion(e) -> dict:
    foto = {"id": e.id}
    for campo in CAMPOS_EVALUACION:
        v = getattr(e, campo)
        foto[campo] = bool(v) if campo == "correo_enviado" else v
    return foto


def asegurar_tabla(db: Session) -> None:
    """Crea `cierre_anio` si el SQL 33 aún no se ejecutó.

    Se prueba con una consulta y solo se crea si falla: así no hay DDL (que en
    MySQL confirma la transacción en curso) cuando la tabla ya existe.
    Llamar SOLO antes de empezar a cambiar nada.
    """
    try:
        db.query(CierreAnio.id_cierre).limit(1).all()
    except (ProgrammingError, OperationalError):
        db.rollback()
        CierreAnio.__table__.create(bind=db.get_bind(), checkfirst=True)
        logger.warning("Se creó la tabla cierre_anio (falta ejecutar el SQL 33 en el servidor).")


# ---------------------------------------------------------------------------
# Alumnos sin matrícula del año siguiente
# ---------------------------------------------------------------------------
CLAVE_SIN_MATRICULA = "sin_matricula"


def alumnos_por_quedar_sin_matricula(db: Session, anio) -> list[int]:
    """ESTUDIANTES de `anio` que, al cerrarlo, no tienen matrícula vigente.

    Año regular: se quedan como ESTUDIANTE los que ya tienen PAGADA la
    matrícula de otro año regular que no ha terminado (renovaron antes del
    cierre) y los exonerados del todo que ya están inscritos en él. Los demás
    pasan, también quien renovó y aún no la paga.

    Verano: solo los que se inscribieron al verano y no están matriculados en
    ningún año regular vigente (los externos). Al resto ya lo decidió el
    cierre de su año regular.
    """
    from datetime import date

    from sqlalchemy import or_

    from app.modules.academic.models import AnioEscolar
    from app.modules.enrollment.models import Matricula
    from app.modules.finance.models import Pago, TipoPago
    from app.modules.users.alumno import estados
    from app.modules.users.alumno.models import Alumno

    candidatos = {i for (i,) in db.query(Alumno.id_alumno)
                  .join(Matricula, Matricula.id_alumno == Alumno.id_alumno)
                  .filter(Matricula.id_anio_escolar == anio.id_anio_escolar,
                          Alumno.estado_ingreso == estados.ESTUDIANTE).all()}
    if not candidatos:
        return []

    vigentes = (
        db.query(Matricula.id_matricula, Matricula.id_alumno, Matricula.id_anio_escolar)
        .join(AnioEscolar, AnioEscolar.id_anio_escolar == Matricula.id_anio_escolar)
        .filter(AnioEscolar.tipo == "REGULAR",
                AnioEscolar.id_anio_escolar != anio.id_anio_escolar,
                or_(AnioEscolar.fecha_fin.is_(None), AnioEscolar.fecha_fin >= date.today()),
                Matricula.estado != "RETIRADO")
        .all()
    )
    vigentes = [m for m in vigentes if m.id_alumno in candidatos]
    if not vigentes:
        return sorted(candidatos)
    if (anio.tipo or "REGULAR").strip().upper() == "VERANO":
        return sorted(candidatos - {m.id_alumno for m in vigentes})

    # Pagada: el cobro atado a esa matrícula, o uno suelto que nombre ese año.
    pagos = (
        db.query(Pago.id_alumno, Pago.id_matricula, Pago.concepto)
        .join(TipoPago, TipoPago.id_tipo_pago == Pago.id_tipo_pago)
        .filter(Pago.id_alumno.in_({m.id_alumno for m in vigentes}),
                Pago.estado == "PAGADO", TipoPago.categoria == "MATRICULA")
        .all()
    )
    atadas = {p.id_matricula for p in pagos if p.id_matricula}
    sueltas: dict[int, list[str]] = {}
    for p in pagos:
        if not p.id_matricula:
            sueltas.setdefault(p.id_alumno, []).append(p.concepto or "")
    ya_pagaron = {
        m.id_alumno for m in vigentes
        if m.id_matricula in atadas
        or any(str(m.id_anio_escolar).strip() in c for c in sueltas.get(m.id_alumno, []))
    }
    from app.modules.finance import exoneracion_pago
    exonerados = exoneracion_pago.cubiertos(db, {m.id_alumno for m in vigentes} - ya_pagaron)
    return sorted(candidatos - ya_pagaron - exonerados)


def _cambiar_estado(db: Session, ids: list[int], de: str, a: str) -> int:
    from app.modules.users.alumno.models import Alumno

    n = 0
    for i in range(0, len(ids), 1000):
        n += db.query(Alumno).filter(
            Alumno.id_alumno.in_(ids[i:i + 1000]), Alumno.estado_ingreso == de
        ).update({Alumno.estado_ingreso: a}, synchronize_session=False)
    return n


def pasar_a_sin_matricula(db: Session, anio) -> list[int]:
    """Cambia el estado y devuelve a quiénes. No confirma."""
    from app.modules.users.alumno import estados

    ids = alumnos_por_quedar_sin_matricula(db, anio)
    if ids:
        _cambiar_estado(db, ids, estados.ESTUDIANTE, estados.SIN_MATRICULA)
    return ids


# El cierre que ya estaba hecho cuando llegó esta regla solo se revisa una vez
# por proceso (no en cada listado de años).
_cierre_anterior_revisado = False


def completar_cierre_anterior(db: Session) -> int:
    """Aplica SIN MATRICULA al último año regular cerrado ANTES de esta regla.

    Solo si ese año sigue terminado y no hay otro año regular en curso. Se
    anota en el mismo registro del cierre, así que reabrir el año también lo
    deshace. No lanza: si falla, se reintenta en la siguiente llamada.
    """
    global _cierre_anterior_revisado
    if _cierre_anterior_revisado:
        return 0
    from datetime import date

    from app.modules.academic.models import AnioEscolar

    try:
        hoy = date.today()
        en_curso = db.query(AnioEscolar.id_anio_escolar).filter(
            AnioEscolar.tipo == "REGULAR", AnioEscolar.fecha_inicio <= hoy,
            AnioEscolar.fecha_fin >= hoy).first()
        registro = (db.query(CierreAnio)
                    .filter(CierreAnio.estado == CERRADO, CierreAnio.tipo == "REGULAR")
                    .order_by(CierreAnio.id_cierre.desc())
                    .with_for_update().first()) if not en_curso else None
        ids: list[int] = []
        if registro is not None:
            detalle = _leer_detalle(registro)
            anio = db.get(AnioEscolar, registro.id_anio_escolar)
            if CLAVE_SIN_MATRICULA not in detalle and anio and anio.fecha_fin and anio.fecha_fin < hoy:
                ids = pasar_a_sin_matricula(db, anio)
                detalle[CLAVE_SIN_MATRICULA] = ids
                registro.detalle = json.dumps(detalle, default=str)
                logger.info("Cierre de %s: %d alumno(s) pasan a SIN MATRICULA.",
                            registro.id_anio_escolar, len(ids))
        db.commit()
        _cierre_anterior_revisado = True
        return len(ids)
    except ProgrammingError:
        # Sin la tabla cierre_anio no hay ningún cierre anotado que completar.
        db.rollback()
        _cierre_anterior_revisado = True
        return 0
    except Exception:
        db.rollback()
        logger.exception("No se pudo pasar a SIN MATRICULA a los alumnos del último año cerrado.")
        return 0


# ---------------------------------------------------------------------------
# Cierre
# ---------------------------------------------------------------------------
def procesar_cierre(db: Session, anio_id: str, con_correos: bool = True) -> dict:
    """Cierra el año y lo anota. Devuelve {"registro", "correos", "docentes"}.

    No captura errores: el que llama hace rollback. Si algo falla no queda
    ningún cambio (ni docentes inhabilitados ni evaluación).
    """
    (AnioEscolar, Matricula, CargaAcademica, ResumenNota, Docente,
     RolEnum, Usuario, CursoDesaprobado, EvaluacionFinal) = _modelos()
    from app.modules.verano import service as verano_service

    anio = db.get(AnioEscolar, anio_id)
    if anio is None:
        raise ValueError(f"Año {anio_id} no encontrado")
    es_verano = (anio.tipo or "REGULAR").strip().upper() == "VERANO"

    asegurar_tabla(db)

    # --- 1. Docentes ----------------------------------------------------------
    # Los que dictan también en otro año que sigue activo (un verano que ya
    # empezó, por ejemplo) no se tocan: se quedarían sin poder entrar a ese.
    en_otro_activo = (
        db.query(CargaAcademica.id_docente)
        .join(AnioEscolar, AnioEscolar.id_anio_escolar == CargaAcademica.id_anio_escolar)
        .filter(AnioEscolar.activo.is_(True), AnioEscolar.id_anio_escolar != anio_id)
    )
    del_anio = db.query(CargaAcademica.id_docente).filter(CargaAcademica.id_anio_escolar == anio_id)
    usuarios = (
        db.query(Usuario)
        .join(Docente, Docente.id_usuario == Usuario.id_usuario)
        .filter(Docente.id_docente.in_(del_anio),
                ~Docente.id_docente.in_(en_otro_activo),
                Usuario.rol == RolEnum.DOCENTE,
                Usuario.activo.is_(True))
        .all()
    )
    docentes = sorted({u.id_usuario for u in usuarios})
    for u in usuarios:
        u.activo = False

    # --- 2. Foto de antes -----------------------------------------------------
    ids_matricula = db.query(Matricula.id_matricula).filter(Matricula.id_anio_escolar == anio_id)
    resumen_antes = dict(
        db.query(ResumenNota.id_resumen_notas, ResumenNota.estado_curso)
        .filter(ResumenNota.id_matricula.in_(ids_matricula)).all()
    )
    eval_antes = {e.id: _foto_evaluacion(e) for e in db.query(EvaluacionFinal)
                  .filter(EvaluacionFinal.id_anio_escolar == anio_id).all()}
    desap_antes = {i for (i,) in db.query(CursoDesaprobado.id)
                   .filter(CursoDesaprobado.id_anio_escolar == anio_id).all()}
    pendientes_antes = {i for (i,) in db.query(CursoDesaprobado.id)
                        .filter(CursoDesaprobado.recuperado.is_(False)).all()} if es_verano else set()

    # --- 3. Evaluación (sin confirmar) ----------------------------------------
    resultado = verano_service.evaluar_cierre_anio(db, anio_id, con_correos=con_correos, commit=False)
    if resultado.get("error"):
        raise ValueError(resultado["error"])
    correos = resultado.get("correos", [])

    # --- 4. Qué cambió --------------------------------------------------------
    resumen_despues = dict(
        db.query(ResumenNota.id_resumen_notas, ResumenNota.estado_curso)
        .filter(ResumenNota.id_matricula.in_(ids_matricula)).all()
    )
    resumen_previo: dict[str, list[int]] = {}
    for id_rn, previo in resumen_antes.items():
        if resumen_despues.get(id_rn) != previo:
            resumen_previo.setdefault("" if previo is None else previo, []).append(id_rn)

    eval_despues = {e.id: e for e in db.query(EvaluacionFinal)
                    .filter(EvaluacionFinal.id_anio_escolar == anio_id).all()}
    evaluaciones_creadas = sorted(set(eval_despues) - set(eval_antes))
    evaluaciones_previas = [foto for i, foto in eval_antes.items()
                            if i in eval_despues and _foto_evaluacion(eval_despues[i]) != foto]

    desap_despues = {i for (i,) in db.query(CursoDesaprobado.id)
                     .filter(CursoDesaprobado.id_anio_escolar == anio_id).all()}
    recuperados = []
    if es_verano and pendientes_antes:
        recuperados = sorted(i for (i,) in db.query(CursoDesaprobado.id).filter(
            CursoDesaprobado.id.in_(pendientes_antes),
            CursoDesaprobado.recuperado.is_(True),
            CursoDesaprobado.id_anio_recuperado == anio_id).all())

    # --- 5. Alumnos sin matrícula del año siguiente ---------------------------
    sin_matricula = pasar_a_sin_matricula(db, anio)

    detalle = {
        "docentes": docentes,
        CLAVE_SIN_MATRICULA: sin_matricula,
        "evaluaciones_creadas": evaluaciones_creadas,
        "evaluaciones_previas": evaluaciones_previas,
        "desaprobados_creados": sorted(desap_despues - desap_antes),
        "recuperados": recuperados,
        "resumen_previo": resumen_previo,
    }
    registro = CierreAnio(
        id_anio_escolar=anio_id,
        tipo="VERANO" if es_verano else "REGULAR",
        fecha_cierre=datetime.now(),
        estado=CERRADO,
        detalle=json.dumps(detalle, default=str),
        correos=len(correos),
    )
    db.add(registro)
    db.commit()
    logger.info("Año %s cerrado: %d docentes inhabilitados, %d evaluaciones, %d alumnos sin matrícula, %d correos.",
                anio_id, len(docentes), len(eval_despues), len(sin_matricula), len(correos))
    return {"registro": registro, "correos": correos, "docentes": len(docentes)}


# ---------------------------------------------------------------------------
# Reversión
# ---------------------------------------------------------------------------
def cierre_vigente(db: Session, anio_id: str, bloquear: bool = False) -> Optional[CierreAnio]:
    """El último cierre sin revertir de ese año, o None.

    Si la tabla aún no existe no hay nada que revertir: devuelve None sin
    romper la petición (hace rollback, así que llamar antes de cambiar nada).
    """
    try:
        q = db.query(CierreAnio).filter(CierreAnio.id_anio_escolar == anio_id,
                                        CierreAnio.estado == CERRADO)
        if bloquear:
            q = q.with_for_update()
        return q.order_by(CierreAnio.id_cierre.desc()).first()
    except (ProgrammingError, OperationalError) as e:
        db.rollback()
        if "cierre_anio" in str(e):
            return None
        raise


def _leer_detalle(registro: CierreAnio) -> dict:
    try:
        d = json.loads(registro.detalle or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        logger.error("El detalle del cierre %s no es JSON válido.", registro.id_cierre)
        raise ValueError("El registro de ese cierre está dañado: no se puede revertir automáticamente.")


def resumen(db: Session, registro: CierreAnio) -> dict:
    """Lo que haría `revertir`, para pedir confirmación antes."""
    _, Matricula, *_resto, CursoDesaprobado, _evaluacion = _modelos()
    from app.modules.nivelacion import service as nivelacion
    from app.modules.verano.models import SolicitudVerano

    d = _leer_detalle(registro)
    nivelacion.exigir_sin_examenes(db, registro.id_anio_escolar)
    avisos = []
    elegidas, cobros = nivelacion.resumen_del_cierre(db, registro.id_anio_escolar)
    if elegidas:
        avisos.append(f"{elegidas} alumno(s) ya tienen elegido examen o verano en «Recuperación»: se borrará esa "
                      f"elección y se anularán sus cobros sin pagar ({cobros}).")
    # Lo que se pudo construir ENCIMA de la evaluación errónea no se deshace
    # solo: se avisa para revisarlo a mano.
    try:
        siguiente = str(int(str(registro.id_anio_escolar)[:4]) + 1)
        condicionadas = db.query(Matricula).filter(
            Matricula.id_anio_escolar == siguiente,
            Matricula.condicion.in_(("REPITE", "CONDICIONADA")),
            Matricula.fecha_matricula >= registro.fecha_cierre,
        ).count()
        if condicionadas:
            avisos.append(f"{condicionadas} matrícula(s) de {siguiente} se renovaron después del cierre "
                          "como «repite» o «condicionada». Revísalas a mano.")
    except (ValueError, TypeError):
        pass
    try:
        niv = db.query(SolicitudVerano).filter(SolicitudVerano.origen == "NIVELACION",
                                               SolicitudVerano.fecha >= registro.fecha_cierre).count()
        if niv:
            avisos.append(f"{niv} inscripción(es) a verano por nivelación se hicieron después del cierre. "
                          "Revísalas a mano.")
    except (ProgrammingError, OperationalError):
        db.rollback()

    return {
        "id_anio_escolar": registro.id_anio_escolar,
        "fecha_cierre": registro.fecha_cierre.isoformat() if registro.fecha_cierre else None,
        "docentes": len(d.get("docentes", [])),
        "alumnos": len(d.get(CLAVE_SIN_MATRICULA, [])),
        "evaluaciones": len(d.get("evaluaciones_creadas", [])) + len(d.get("evaluaciones_previas", [])),
        # Los que siguen ahí: el SQL 45 quitó los de áreas aprobadas.
        "desaprobados": db.query(CursoDesaprobado).filter(
            CursoDesaprobado.id.in_(d.get("desaprobados_creados") or [])).count(),
        "recuperados": len(d.get("recuperados", [])),
        "cursos": sum(len(v) for v in d.get("resumen_previo", {}).values()),
        "correos": registro.correos or 0,
        "avisos": avisos,
    }


def revertir(db: Session, registro: CierreAnio, id_usuario: Optional[int],
             usuario: Optional[dict] = None, apuntes: Optional[list] = None) -> dict:
    """Deshace el cierre. NO confirma: el que llama hace commit o rollback.

    En `apuntes` deja lo que hay que anotar en el historial de ajustes (cobros
    de examen anulados) una vez guardado. ValueError si no se puede deshacer.
    """
    (_, _, _, ResumenNota, _, RolEnum, Usuario, CursoDesaprobado, EvaluacionFinal) = _modelos()
    d = _leer_detalle(registro)
    anio_id = registro.id_anio_escolar
    hecho = {"docentes": 0, "evaluaciones": 0, "desaprobados": 0, "recuperados": 0, "cursos": 0, "alumnos": 0}

    # Docentes: solo los que inhabilitó este cierre y siguen inhabilitados.
    ids = d.get("docentes") or []
    if ids:
        hecho["docentes"] = db.query(Usuario).filter(
            Usuario.id_usuario.in_(ids), Usuario.rol == RolEnum.DOCENTE, Usuario.activo.is_(False)
        ).update({Usuario.activo: True}, synchronize_session=False)

    # Alumnos: vuelven a ESTUDIANTE los que siguen SIN MATRICULA. Al que se
    # retiró después no se le toca.
    ids_alumnos = d.get(CLAVE_SIN_MATRICULA) or []
    if ids_alumnos:
        from app.modules.users.alumno import estados
        hecho["alumnos"] = _cambiar_estado(db, ids_alumnos, estados.SIN_MATRICULA, estados.ESTUDIANTE)

    # Evaluaciones: las nuevas se borran; las que ya existían vuelven a su foto.
    creadas = d.get("evaluaciones_creadas") or []
    if creadas:
        hecho["evaluaciones"] += db.query(EvaluacionFinal).filter(
            EvaluacionFinal.id.in_(creadas), EvaluacionFinal.id_anio_escolar == anio_id
        ).delete(synchronize_session=False)
    for foto in d.get("evaluaciones_previas") or []:
        valores = {getattr(EvaluacionFinal, c): foto.get(c) for c in CAMPOS_EVALUACION}
        hecho["evaluaciones"] += db.query(EvaluacionFinal).filter(
            EvaluacionFinal.id == foto.get("id")
        ).update(valores, synchronize_session=False)

    # Lo que cada padre eligió para recuperar: ya no hay nada que recuperar.
    from app.modules.nivelacion import service as nivelacion
    anulados = nivelacion.quitar_del_cierre(db, anio_id, usuario)
    if apuntes is not None:
        apuntes.extend(anulados)

    # Cursos desaprobados que creó el cierre (si alguno ya se recuperó en un
    # verano, se respeta: eso pasó de verdad).
    desap = d.get("desaprobados_creados") or []
    if desap:
        hecho["desaprobados"] = db.query(CursoDesaprobado).filter(
            CursoDesaprobado.id.in_(desap), CursoDesaprobado.recuperado.is_(False)
        ).delete(synchronize_session=False)

    # Verano: lo que el cierre dio por recuperado vuelve a pendiente.
    rec = d.get("recuperados") or []
    if rec:
        hecho["recuperados"] = db.query(CursoDesaprobado).filter(
            CursoDesaprobado.id.in_(rec), CursoDesaprobado.id_anio_recuperado == anio_id
        ).update({CursoDesaprobado.recuperado: False, CursoDesaprobado.id_anio_recuperado: None},
                 synchronize_session=False)

    # Estado de cada curso, por grupos del valor que tenía.
    for previo, ids_rn in (d.get("resumen_previo") or {}).items():
        for i in range(0, len(ids_rn), 1000):
            hecho["cursos"] += db.query(ResumenNota).filter(
                ResumenNota.id_resumen_notas.in_(ids_rn[i:i + 1000])
            ).update({ResumenNota.estado_curso: previo or None}, synchronize_session=False)

    registro.estado = REVERTIDO
    registro.fecha_reversion = datetime.now()
    registro.revertido_por = id_usuario
    db.flush()
    logger.info("Cierre %s del año %s revertido por el usuario %s: %s",
                registro.id_cierre, anio_id, id_usuario, hecho)
    return hecho
