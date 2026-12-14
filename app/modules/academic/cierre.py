"""
Cierre automático del año académico, con registro para poder deshacerlo.

QUÉ HACE EL CIERRE (cuando pasa la fecha de fin del año)
  1. Inhabilita a los docentes con carga ese año que estaban activos, salvo a
     los que también dictan en otro año que sigue activo (p. ej. el verano).
  2. Ejecuta la evaluación de fin de año (verano/service.py): estado de cada
     curso, cursos desaprobados, resultado por alumno y correos a los padres.
     En un año de verano, marca como recuperados los cursos aprobados.

POR QUÉ HAY UN REGISTRO (tabla `cierre_anio`, SQL 33)
  Si la fecha de fin estaba mal puesta, el año se cierra antes de tiempo y la
  evaluación sale con las notas a medias. Antes no quedaba constancia de qué
  se había tocado, así que al aplazar la fecha los docentes seguían
  inhabilitados y la evaluación errónea se quedaba. Ahora cada cierre guarda
  qué cambió y `revertir` lo deja como estaba.

  Todo el cierre (docentes + evaluación + registro) va en UNA transacción: o
  queda hecho y anotado, o no queda nada.

  Lo único que no se puede deshacer son los correos ya enviados.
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

    detalle = {
        "docentes": docentes,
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
    logger.info("Año %s cerrado: %d docentes inhabilitados, %d evaluaciones, %d correos.",
                anio_id, len(docentes), len(eval_despues), len(correos))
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
    _, Matricula, *_resto = _modelos()
    from app.modules.verano.models import SolicitudVerano

    d = _leer_detalle(registro)
    avisos = []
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
        "evaluaciones": len(d.get("evaluaciones_creadas", [])) + len(d.get("evaluaciones_previas", [])),
        "desaprobados": len(d.get("desaprobados_creados", [])),
        "recuperados": len(d.get("recuperados", [])),
        "cursos": sum(len(v) for v in d.get("resumen_previo", {}).values()),
        "correos": registro.correos or 0,
        "avisos": avisos,
    }


def revertir(db: Session, registro: CierreAnio, id_usuario: Optional[int]) -> dict:
    """Deshace el cierre. NO confirma: el que llama hace commit o rollback."""
    (_, _, _, ResumenNota, _, RolEnum, Usuario, CursoDesaprobado, EvaluacionFinal) = _modelos()
    d = _leer_detalle(registro)
    anio_id = registro.id_anio_escolar
    hecho = {"docentes": 0, "evaluaciones": 0, "desaprobados": 0, "recuperados": 0, "cursos": 0}

    # Docentes: solo los que inhabilitó este cierre y siguen inhabilitados.
    ids = d.get("docentes") or []
    if ids:
        hecho["docentes"] = db.query(Usuario).filter(
            Usuario.id_usuario.in_(ids), Usuario.rol == RolEnum.DOCENTE, Usuario.activo.is_(False)
        ).update({Usuario.activo: True}, synchronize_session=False)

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
