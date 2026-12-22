# -*- coding: utf-8 -*-
"""
Recuperación de las áreas desaprobadas y situación del alumno al renovar.

EL CIRCUITO
    1. El cierre del año (verano/service.py) deja en `curso_desaprobado` los
       cursos que se deben de cada área desaprobada y en `evaluacion_final` el
       resultado: con 1 a 3 áreas requiere nivelación; con 4 o más, repite.
    2. El padre va al colegio y elige. En Gestión de Estudiantes →
       Recuperación se marca «Examen» (se crea un cobro por curso) o «Verano».
    3. Pagado el examen, se registra su nota. Cuando están las de todos los
       cursos de un área se recalcula su promedio: si llega a la nota mínima,
       el área queda recuperada.
    4. La renovación mira la situación que sale de aquí (`situaciones`):
         PROMOVIDO / RECUPERADO   renueva como siempre
         EN_NIVELACION            todavía no puede
         NO_RECUPERADO            solo condicionada, con permiso
         REPITE                   solo el mismo grado, con permiso

AÑOS ANTERIORES
    En secundaria las áreas que quedaron sin recuperar se arrastran y se suman
    a las del año. En primaria no. Si repitió ese grado, ya no se deben: las
    volvió a llevar.

VERANO (pendiente de que el colegio diga qué cursos se dictan y cómo se
califica): por ahora solo se anota la elección. Si se cierra un año de verano,
los cursos aprobados en él cuentan como recuperados, como antes.

Ninguna función hace commit: lo hace la ruta, para que todo se guarde junto o
no se guarde nada.
"""
from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import inspect
from sqlalchemy.orm import Session, joinedload

from app.modules.academic.models import AnioEscolar, Area, Curso, Grado
from app.modules.enrollment import servicio_matricula as sm
from app.modules.enrollment.models import Matricula
from app.modules.enrollment.servicio_matricula import ErrorMatricula
from app.modules.finance import ajustes, vencimientos
from app.modules.finance.models import Pago, TipoPago
from app.modules.nivelacion import areas as calculo
from app.modules.nivelacion.models import Nivelacion, NivelacionExamen
from app.modules.users.alumno import estados
from app.modules.users.alumno.models import Alumno
from app.modules.verano.models import CursoDesaprobado, EvaluacionFinal
from app.modules.verano.service import get_nota_minima

logger = logging.getLogger("nivelacion")

# Resultado del cierre (evaluacion_final.resultado)
PROMOVIDO, REQUIERE_NIVELACION, REPITE = "PROMOVIDO", "REQUIERE_NIVELACION", "REPITE"
# Situación de hoy
RECUPERADO, EN_NIVELACION, NO_RECUPERADO = "RECUPERADO", "EN_NIVELACION", "NO_RECUPERADO"
SIN_EVALUACION = "SIN_EVALUACION"
# Con estas no se renueva por internet ni aprobando la solicitud.
SOLO_EN_EL_COLEGIO = (EN_NIVELACION, NO_RECUPERADO, REPITE)

EXAMEN, VERANO = "EXAMEN", "VERANO"
CATEGORIA = "RECUPERACION"
AREAS_PARA_REPETIR = 4

POR_COBRAR = ("PENDIENTE", "VENCIDO")
FALTA_SQL = ("Falta ejecutar el SQL 45 en la base de datos: sin él no se puede guardar nada de recuperación. "
             "No se cambió nada.")


# ---------------------------------------------------------------------------
# Tablas del SQL 45
# ---------------------------------------------------------------------------
_tablas_listas = False


def tablas_listas(db: Session) -> bool:
    """¿Ya se ejecutó el SQL 45? Solo se pregunta hasta que diga que sí."""
    global _tablas_listas
    if not _tablas_listas:
        mirar = inspect(db.connection())
        _tablas_listas = all(mirar.has_table(t.__tablename__) for t in (Nivelacion, NivelacionExamen))
    return _tablas_listas


def _exigir_tablas(db: Session) -> None:
    if not tablas_listas(db):
        raise ErrorMatricula(FALTA_SQL, status=409, codigo="FALTA_SQL")


# ---------------------------------------------------------------------------
# Regla del resultado
# ---------------------------------------------------------------------------
def resultado(nivel: str, orden: Optional[int], total: int, acumulado: int) -> str:
    """PROMOVIDO, REQUIERE_NIVELACION o REPITE según las ÁREAS desaprobadas.

    `total` son las del año y `acumulado`, además, las que arrastra (solo en
    secundaria). 1.° de primaria pasa siempre.
    """
    if nivel == "PRIMARIA" and orden == 1:
        return PROMOVIDO
    cuentan = acumulado if nivel == "SECUNDARIA" else total
    if cuentan >= AREAS_PARA_REPETIR:
        return REPITE
    return REQUIERE_NIVELACION if cuentan else PROMOVIDO


def filas_anteriores(db: Session, anio: AnioEscolar, ids_alumno: Iterable[int],
                     ids_examinados: Iterable[int] = ()) -> Dict[int, List[CursoDesaprobado]]:
    """{id_alumno: cursos de secundaria que arrastra de años anteriores a `anio`}.

    No cuentan los de un grado que luego repitió (lo volvió a llevar) ni los de
    Religión si ese año está exonerado. `ids_examinados` son cursos ya
    recuperados que igual se devuelven, porque su examen es de este proceso.
    """
    ids_alumno = list(ids_alumno)
    if not ids_alumno or anio.fecha_inicio is None:
        return {}
    inicios = {a.id_anio_escolar: a.fecha_inicio for a in db.query(AnioEscolar).filter(
        AnioEscolar.tipo == "REGULAR", AnioEscolar.fecha_inicio < anio.fecha_inicio).all()}
    if not inicios:
        return {}
    cd = CursoDesaprobado
    filas = (db.query(cd).filter(cd.id_alumno.in_(ids_alumno), cd.id_anio_escolar.in_(list(inicios)),
                                 cd.nivel == "SECUNDARIA",
                                 (cd.recuperado.is_(False)) | (cd.recuperado.is_(None))
                                 | (cd.id.in_(list(ids_examinados)))).all())
    if not filas:
        return {}

    inicios[anio.id_anio_escolar] = anio.fecha_inicio
    matriculas = (db.query(Matricula.id_matricula, Matricula.id_alumno, Matricula.id_anio_escolar,
                           Matricula.id_grado)
                  .filter(Matricula.id_alumno.in_({f.id_alumno for f in filas}),
                          Matricula.id_anio_escolar.in_(list(inicios))).all())
    llevadas: Dict[int, list] = {}
    for m in matriculas:
        llevadas.setdefault(m.id_alumno, []).append(m)
    exonerados = calculo.cursos_exonerados(db, ids_matricula=[m.id_matricula for m in matriculas])

    salida: Dict[int, List[CursoDesaprobado]] = {}
    for f in filas:
        suyas = llevadas.get(f.id_alumno, [])
        de_ese_anio = [m for m in suyas if m.id_anio_escolar == f.id_anio_escolar]
        if any(f.id_curso in exonerados.get(m.id_matricula, ()) for m in de_ese_anio):
            continue
        grados = {m.id_grado for m in de_ese_anio if m.id_grado}
        if any(m.id_grado in grados and inicios[m.id_anio_escolar] > inicios[f.id_anio_escolar]
               for m in suyas):
            continue
        salida.setdefault(f.id_alumno, []).append(f)
    return salida


def contar_areas(filas: Iterable[CursoDesaprobado], areas_de_curso: Dict[int, Optional[int]]) -> int:
    """Cuántas áreas distintas (por año) hay en esos cursos."""
    return len({(f.id_anio_escolar, areas_de_curso.get(f.id_curso)) for f in filas})


# ---------------------------------------------------------------------------
# Situación
# ---------------------------------------------------------------------------
def _examenes(db: Session, id_anio: str, ids_alumno: List[int]) -> Tuple[Dict[int, Nivelacion], Dict[int, dict]]:
    """({id_alumno: elección}, {id_curso_desaprobado: examen con su cobro})."""
    if not ids_alumno or not tablas_listas(db):
        return {}, {}
    elegidas = {n.id_alumno: n for n in db.query(Nivelacion).filter(
        Nivelacion.id_anio_escolar == id_anio, Nivelacion.id_alumno.in_(ids_alumno)).all()}
    if not elegidas:
        return {}, {}
    examenes = {}
    for x, p in (db.query(NivelacionExamen, Pago)
                 .outerjoin(Pago, Pago.id_pago == NivelacionExamen.id_pago)
                 .filter(NivelacionExamen.id_nivelacion.in_([n.id_nivelacion for n in elegidas.values()]))
                 .all()):
        # Un cobro anulado es como si no lo hubiera: hay que crear otro.
        vivo = p is not None and p.estado != "ANULADO"
        examenes[x.id_curso_desaprobado] = {
            "examen": x,
            "nota": float(x.nota) if x.nota is not None else None,
            "pago": None if not vivo else {
                "id_pago": p.id_pago, "concepto": p.concepto, "estado": p.estado,
                "monto": float(p.monto_total or 0),
                "vence": p.fecha_vencimiento.isoformat() if p.fecha_vencimiento else None,
                "vencido": p.estado == "VENCIDO" or bool(
                    p.estado == "PENDIENTE" and p.fecha_vencimiento and p.fecha_vencimiento < date.today()),
            },
        }
    return elegidas, examenes


def _terminaron_verano(db: Session, anio: AnioEscolar, ids_alumno: List[int]) -> set:
    """Quiénes llevaron un verano posterior a `anio` que ya se terminó."""
    if not ids_alumno or anio.fecha_inicio is None:
        return set()
    return {i for (i,) in db.query(Matricula.id_alumno)
            .join(AnioEscolar, AnioEscolar.id_anio_escolar == Matricula.id_anio_escolar)
            .filter(Matricula.id_alumno.in_(ids_alumno), AnioEscolar.tipo == "VERANO",
                    AnioEscolar.fecha_inicio > anio.fecha_inicio,
                    AnioEscolar.fecha_fin < date.today()).all()}


def situaciones(db: Session, id_anio: str, ids_alumno: Optional[Iterable[int]] = None,
                con_promedios: bool = False) -> Dict[int, dict]:
    """Cómo está cada alumno respecto a la evaluación de fin de ese año.

    Sin `ids_alumno`, todos los evaluados. Solo sale quien tiene evaluación de
    ese año. `con_promedios` añade el promedio de cada área (y el que queda con
    los exámenes); sin él se ahorra leer las notas.

    Por alumno: resultado (el del cierre), situacion (la de hoy), opcion y las
    `areas` que debe o debía, cada una con sus cursos, su cobro y su nota.
    """
    anio = db.query(AnioEscolar).filter(AnioEscolar.id_anio_escolar == id_anio).first()
    if anio is None:
        return {}
    q = db.query(EvaluacionFinal).filter(EvaluacionFinal.id_anio_escolar == id_anio)
    if ids_alumno is not None:
        ids_alumno = list(ids_alumno)
        if not ids_alumno:
            return {}
        q = q.filter(EvaluacionFinal.id_alumno.in_(ids_alumno))
    evaluaciones = {e.id_alumno: e for e in q.order_by(EvaluacionFinal.id).all()}
    salida = {i: {"id_alumno": i, "id_anio_escolar": id_anio, "id_matricula": e.id_matricula,
                  "resultado": e.resultado or PROMOVIDO, "situacion": e.resultado or PROMOVIDO,
                  "opcion": None, "fecha_opcion": None, "areas": []}
              for i, e in evaluaciones.items()}
    deben = [i for i, e in evaluaciones.items() if (e.resultado or PROMOVIDO) != PROMOVIDO]
    if not deben:
        return salida

    elegidas, examenes = _examenes(db, id_anio, deben)

    # Cursos del año y, en secundaria, los que arrastra.
    exonerados = calculo.cursos_exonerados(db, id_anio)
    filas: Dict[int, List[CursoDesaprobado]] = {}
    for f in db.query(CursoDesaprobado).filter(CursoDesaprobado.id_anio_escolar == id_anio,
                                               CursoDesaprobado.id_alumno.in_(deben)).all():
        if f.id_curso not in exonerados.get(evaluaciones[f.id_alumno].id_matricula, ()):
            filas.setdefault(f.id_alumno, []).append(f)
    en_secundaria = [i for i in deben if evaluaciones[i].nivel == "SECUNDARIA"]
    for i, anteriores in filas_anteriores(db, anio, en_secundaria, examenes).items():
        filas.setdefault(i, []).extend(anteriores)

    ids_curso = {f.id_curso for fs in filas.values() for f in fs}
    cursos = {c.id_curso: c for c in
              db.query(Curso.id_curso, Curso.nombre, Curso.id_area, Area.nombre.label("area"))
              .outerjoin(Area, Area.id_area == Curso.id_area)
              .filter(Curso.id_curso.in_(ids_curso)).all()} if ids_curso else {}
    promedios = _promedios(db, id_anio, evaluaciones, filas) if con_promedios else {}
    con_verano = _terminaron_verano(db, anio, [i for i, n in elegidas.items() if n.opcion == VERANO])

    for i in deben:
        s, elegida = salida[i], elegidas.get(i)
        if elegida:
            s["opcion"] = elegida.opcion
            s["fecha_opcion"] = elegida.fecha.isoformat() if elegida.fecha else None
        s["areas"] = _areas_del_alumno(filas.get(i, []), cursos, examenes, promedios.get(i, {}), id_anio)
        if s["resultado"] == REPITE:
            continue
        faltan = [c for a in s["areas"] for c in a["cursos"] if not c["recuperado"]]
        if not faltan:
            s["situacion"] = RECUPERADO
        elif (s["opcion"] == EXAMEN and all(c["nota"] is not None for c in faltan)) or i in con_verano:
            s["situacion"] = NO_RECUPERADO
        else:
            s["situacion"] = EN_NIVELACION
    return salida


def _promedios(db: Session, id_anio: str, evaluaciones: Dict[int, EvaluacionFinal],
               filas: Dict[int, List[CursoDesaprobado]]) -> Dict[int, dict]:
    """{id_alumno: {(año, id_area): AreaAnual}} de las áreas de `filas`."""
    de_matricula: Dict[int, Tuple[int, str]] = {}
    for i in filas:
        if evaluaciones[i].id_matricula:
            de_matricula[evaluaciones[i].id_matricula] = (i, id_anio)
    otros = {(i, f.id_anio_escolar) for i, fs in filas.items() for f in fs if f.id_anio_escolar != id_anio}
    if otros:
        for m in db.query(Matricula.id_matricula, Matricula.id_alumno, Matricula.id_anio_escolar).filter(
                Matricula.id_alumno.in_({i for i, _ in otros}),
                Matricula.id_anio_escolar.in_({a for _, a in otros})).all():
            if (m.id_alumno, m.id_anio_escolar) in otros:
                de_matricula[m.id_matricula] = (m.id_alumno, m.id_anio_escolar)
    salida: Dict[int, dict] = {}
    for id_matricula, areas in calculo.areas_por_matricula(db, ids_matricula=list(de_matricula)).items():
        id_alumno, id_a = de_matricula[id_matricula]
        for a in areas:
            salida.setdefault(id_alumno, {})[(id_a, a.id_area)] = a
    return salida


def _areas_del_alumno(filas: List[CursoDesaprobado], cursos: dict, examenes: Dict[int, dict],
                      promedios: dict, id_anio: str) -> List[dict]:
    areas: Dict[tuple, dict] = {}
    for f in filas:
        c = cursos.get(f.id_curso)
        clave = (f.id_anio_escolar, c.id_area if c else None)
        a = areas.setdefault(clave, {
            "id_area": clave[1], "anio": f.id_anio_escolar, "anterior": f.id_anio_escolar != id_anio,
            "nombre": " ".join(((c.area if c else None) or "Sin área").split()),
            "promedio": None, "promedio_final": None, "recuperada": False, "cursos": []})
        x = examenes.get(f.id) or {}
        a["cursos"].append({
            "id_curso_desaprobado": f.id, "id_curso": f.id_curso,
            "nombre": " ".join(((c.nombre if c else None) or f"Curso {f.id_curso}").split()),
            "promedio": float(f.promedio) if f.promedio is not None else None,
            "recuperado": bool(f.recuperado), "nota": x.get("nota"), "pago": x.get("pago"),
        })
    for clave, a in areas.items():
        a["cursos"].sort(key=lambda c: c["nombre"])
        a["recuperada"] = all(c["recuperado"] for c in a["cursos"])
        anual = promedios.get(clave)
        if anual:
            a["promedio"] = anual.promedio
            notas = {c["id_curso"]: Decimal(str(c["nota"])) for c in a["cursos"] if c["nota"] is not None}
            if len(notas) == len(a["cursos"]):
                a["promedio_final"] = anual.promedio_con(notas)
    return sorted(areas.values(), key=lambda a: (not a["anterior"], a["anio"], a["nombre"]))


def situacion_de(db: Session, id_alumno: int, id_anio: Optional[str],
                 con_promedios: bool = False) -> dict:
    """La de un alumno. Sin evaluación de ese año: SIN_EVALUACION."""
    s = situaciones(db, id_anio, [id_alumno], con_promedios).get(id_alumno) if id_anio else None
    return s or {"id_alumno": id_alumno, "id_anio_escolar": id_anio, "id_matricula": None,
                 "resultado": None, "situacion": SIN_EVALUACION, "opcion": None,
                 "fecha_opcion": None, "areas": []}


def situacion_actual(db: Session, id_alumno: int, con_promedios: bool = False) -> dict:
    """La del último año regular en el que se le evaluó."""
    ultimo = (db.query(EvaluacionFinal.id_anio_escolar, AnioEscolar.fecha_inicio)
              .join(AnioEscolar, AnioEscolar.id_anio_escolar == EvaluacionFinal.id_anio_escolar)
              .filter(EvaluacionFinal.id_alumno == id_alumno)
              .order_by(AnioEscolar.fecha_inicio.desc(), EvaluacionFinal.id.desc()).first())
    return situacion_de(db, id_alumno, ultimo[0] if ultimo else None, con_promedios)


def areas_pendientes(s: dict) -> List[dict]:
    return [a for a in s["areas"] if not a["recuperada"]]


def texto_areas(s: dict) -> str:
    """«COMUNICACION (Gramática, Plan Lector) y MATEMATICA (Álgebra)»."""
    partes = [f"{a['nombre']}{' de ' + a['anio'] if a['anterior'] else ''} "
              f"({', '.join(c['nombre'] for c in a['cursos'] if not c['recuperado'])})"
              for a in areas_pendientes(s)]
    return " y ".join([", ".join(partes[:-1]), partes[-1]] if len(partes) > 1 else partes)


# Lo que se le dice a quien renueva desde el panel (por qué no se puede aún).
def motivo_en_nivelacion(s: dict) -> str:
    base = f"Está en nivelación: le falta recuperar {texto_areas(s)}. "
    if s["opcion"] == EXAMEN:
        return base + ("Podrá renovar cuando estén registradas las notas de sus exámenes en la pestaña "
                       "«Recuperación».")
    if s["opcion"] == VERANO:
        return base + "Eligió llevar verano: podrá renovar cuando lo termine y se cierre."
    return base + "Primero hay que registrar en la pestaña «Recuperación» si dará examen o llevará verano."


def aviso_alumno(s: dict) -> Optional[str]:
    """Lo que lee el propio alumno en su campanita y en Matrícula (None: nada)."""
    if s["situacion"] == REPITE:
        return (f"Repetirás el año académico por desaprobar {AREAS_PARA_REPETIR} o más áreas. Tu apoderado "
                "debe acercarse al colegio para renovar la matrícula.")
    n = len(areas_pendientes(s))
    lista = f"{n} área{'s' if n != 1 else ''} por recuperar: {texto_areas(s)}"
    if s["situacion"] == NO_RECUPERADO:
        return f"Te quedó {lista}. Tu apoderado debe acercarse al colegio para ver tu matrícula."
    if s["situacion"] != EN_NIVELACION:
        return None
    if s["opcion"] == EXAMEN:
        return f"Tienes {lista}. Vas a dar examen de recuperación: revisa los pagos en tu estado de cuenta."
    if s["opcion"] == VERANO:
        return f"Tienes {lista}. Vas a llevar verano para recuperar."
    return (f"Tienes {lista}. Tu apoderado debe acercarse al colegio para elegir entre examen de "
            "recuperación y verano.")


# ---------------------------------------------------------------------------
# Cobros de los exámenes
# ---------------------------------------------------------------------------
def plantilla_examen(db: Session, exigir: bool = True) -> Optional[TipoPago]:
    """La plantilla activa de examen de recuperación (la vigente hoy, si hay varias)."""
    activas = (db.query(TipoPago).filter(TipoPago.activo == True, TipoPago.categoria == CATEGORIA)  # noqa: E712
               .order_by(TipoPago.id_tipo_pago).all())
    hoy = date.today()
    elegida = next((t for t in activas if sm._vigente_hoy(t, hoy)), activas[0] if activas else None)
    if elegida is None and exigir:
        raise ErrorMatricula(
            "No hay ninguna plantilla activa de «Examen de recuperación» en Trámites y Finanzas → Tipos de "
            "Pagos. Créala o actívala y vuelve a intentarlo: sin ella no se sabe cuánto cobrar. "
            "No se cambió nada.", codigo="SIN_PLANTILLA")
    return elegida


def fecha_limite(tipo: TipoPago, anio: AnioEscolar, hoy: Optional[date] = None) -> date:
    """El MM-DD de la plantilla en el año evaluado. Si ya pasó, unos días de
    plazo desde hoy, para que el cobro no nazca vencido."""
    hoy = hoy or date.today()
    mes, dia = sm._mes_dia_plantilla(tipo)
    base = sm._anio_calendario(anio)
    limite = date(base, mes, min(dia, calendar.monthrange(base, mes)[1]))
    return limite if limite >= hoy else hoy + timedelta(days=sm.DIAS_GRACIA_COBRO)


def _crear_cobros(db: Session, alumno: Alumno, anio: AnioEscolar, id_matricula: Optional[int],
                  pendientes: List[Tuple[NivelacionExamen, dict]]) -> List[Pago]:
    """Un cobro por examen. Cada uno con su día: el BCP rechaza dos cuotas del
    mismo alumno que vencen el mismo día, así que van 31, 30, 29…"""
    if not pendientes:
        return []
    # Mismo criterio que el CREP: sin documento la cuota no sale en el archivo.
    if not str(alumno.dni or "").strip().lstrip("0"):
        raise ErrorMatricula("El alumno no tiene DNI registrado, así que el banco no podría cobrarle el "
                             "examen. Complétalo en su ficha y vuelve a intentarlo. No se cambió nada.",
                             codigo="SIN_DNI")
    tipo = plantilla_examen(db)
    hoy = date.today()
    limite = fecha_limite(tipo, anio, hoy)
    ocupados = vencimientos.dias_ocupados(db, alumno.id_alumno, alumno.dni)
    nuevos = []
    for examen, curso in pendientes:
        vence = vencimientos.anterior_libre(limite, ocupados, no_antes_de=hoy)
        ocupados.add(vence)
        de_antes = f" ({curso['anio']})" if curso["anio"] != anio.id_anio_escolar else ""
        pago = Pago(
            id_alumno=alumno.id_alumno, id_usuario=alumno.id_usuario, id_matricula=id_matricula,
            id_tipo_pago=tipo.id_tipo_pago,
            concepto=f"{tipo.nombre} {anio.id_anio_escolar} - {curso['nombre']}{de_antes}"[:150],
            monto=tipo.costo, mora=0, monto_total=tipo.costo, estado="PENDIENTE",
            fecha_vencimiento=vence)
        db.add(pago)
        db.flush()  # necesita su id para atarlo al examen
        examen.id_pago = pago.id_pago
        nuevos.append(pago)
    return nuevos


def _anular_cobros(db: Session, ids_nivelacion: List[int], usuario: Optional[dict],
                   motivo: str) -> List[dict]:
    """Anula los cobros sin pagar de esos exámenes. Devuelve los apuntes para el
    historial de ajustes, que se guardan después del commit."""
    apuntes = []
    if not ids_nivelacion:
        return apuntes
    for p in (db.query(Pago).join(NivelacionExamen, NivelacionExamen.id_pago == Pago.id_pago)
              .filter(NivelacionExamen.id_nivelacion.in_(ids_nivelacion),
                      Pago.estado.in_(POR_COBRAR)).all()):
        antes = ajustes.instantanea(p)
        p.estado = "ANULADO"
        apuntes.append(ajustes.apunte("ESTADO", antes, ajustes.instantanea(p), usuario=usuario, detalle=motivo))
    return apuntes


# ---------------------------------------------------------------------------
# Elegir examen o verano
# ---------------------------------------------------------------------------
def _alumno_y_situacion(db: Session, id_alumno: int, id_anio: str) -> Tuple[Alumno, AnioEscolar, dict]:
    """Con la fila del alumno bloqueada: dos clics seguidos, o dos personas a la
    vez, no crean los cobros dos veces."""
    _exigir_tablas(db)
    alumno = db.query(Alumno).filter(Alumno.id_alumno == id_alumno).with_for_update().first()
    if not alumno:
        raise ErrorMatricula("Ese alumno ya no existe. Recarga la lista.", status=404)
    anio = db.query(AnioEscolar).filter(AnioEscolar.id_anio_escolar == id_anio).first()
    if not anio:
        raise ErrorMatricula(f"El año académico {id_anio} no existe. Recarga la página.", status=404)
    s = situacion_de(db, id_alumno, id_anio)
    if s["situacion"] == SIN_EVALUACION:
        raise ErrorMatricula(f"El año {id_anio} no tiene la evaluación de fin de año de este alumno "
                             "(¿se volvió a abrir?). No se cambió nada.")
    if s["situacion"] == REPITE:
        raise ErrorMatricula(f"El alumno repite de año: desaprobó {AREAS_PARA_REPETIR} o más áreas y no "
                             "le corresponde recuperación. No se cambió nada.")
    if s["situacion"] == PROMOVIDO or not s["areas"]:
        raise ErrorMatricula("El alumno no tiene áreas por recuperar. No se cambió nada.")
    if estados.normalizar(alumno.estado_ingreso) == estados.RETIRADO:
        raise ErrorMatricula("El alumno está retirado: reincorpóralo antes de registrar su recuperación. "
                             "No se cambió nada.")
    return alumno, anio, s


def elegir(db: Session, id_alumno: int, id_anio: str, opcion: Optional[str],
           usuario: Optional[dict] = None) -> dict:
    """Guarda lo que decidió el padre: EXAMEN, VERANO o None (quitar la elección).

    Con EXAMEN crea los cobros que falten, uno por curso; repetirlo no duplica
    ninguno. Se puede cambiar mientras no haya un examen pagado o con nota: los
    cobros sin pagar se anulan. Devuelve {creados, anulados, total, apuntes}.
    """
    alumno, anio, s = _alumno_y_situacion(db, id_alumno, id_anio)
    if s["situacion"] == RECUPERADO:
        raise ErrorMatricula("El alumno ya recuperó todas sus áreas. No se cambió nada.")
    actual = db.query(Nivelacion).filter(Nivelacion.id_alumno == id_alumno,
                                         Nivelacion.id_anio_escolar == id_anio).first()
    cursos = [{**c, "anio": a["anio"]} for a in s["areas"] for c in a["cursos"]]
    id_usuario = (usuario or {}).get("id")
    apuntes: List[dict] = []
    hecho = {"creados": 0, "anulados": 0, "total": 0.0, "apuntes": apuntes}

    if actual and actual.opcion != opcion and actual.opcion == EXAMEN:
        if any(c["nota"] is not None for c in cursos):
            raise ErrorMatricula("Ya tiene la nota de algún examen de recuperación: la elección ya no se puede "
                                 "cambiar. No se cambió nada.", codigo="EXAMEN_CALIFICADO")
        if any(c["pago"] and c["pago"]["estado"] == "PAGADO" for c in cursos):
            raise ErrorMatricula("Ya pagó algún examen de recuperación: la elección ya no se puede cambiar. "
                                 "No se cambió nada.", codigo="EXAMEN_PAGADO")
        apuntes += _anular_cobros(db, [actual.id_nivelacion], usuario,
                                  "Ya no dará examen de recuperación (cambio en Recuperación)")
        hecho["anulados"] = len(apuntes)
        db.query(NivelacionExamen).filter(
            NivelacionExamen.id_nivelacion == actual.id_nivelacion).delete(synchronize_session=False)

    if opcion is None:
        if actual:
            db.delete(actual)
        db.flush()
        return hecho

    if actual is None:
        actual = Nivelacion(id_alumno=id_alumno, id_anio_escolar=id_anio, opcion=opcion, id_usuario=id_usuario)
        db.add(actual)
    elif actual.opcion != opcion:
        actual.opcion, actual.id_usuario, actual.fecha = opcion, id_usuario, datetime.now()
    db.flush()
    if opcion != EXAMEN:
        return hecho

    hay = {x.id_curso_desaprobado: x for x in db.query(NivelacionExamen).filter(
        NivelacionExamen.id_nivelacion == actual.id_nivelacion).all()}
    sin_cobro = []
    for c in cursos:
        if c["recuperado"]:
            continue
        examen = hay.get(c["id_curso_desaprobado"])
        if examen is None:
            examen = NivelacionExamen(id_nivelacion=actual.id_nivelacion,
                                      id_curso_desaprobado=c["id_curso_desaprobado"])
            db.add(examen)
            sin_cobro.append((examen, c))
        elif c["pago"] is None and c["nota"] is None:
            sin_cobro.append((examen, c))
    nuevos = _crear_cobros(db, alumno, anio, s["id_matricula"], sin_cobro)
    apuntes += [ajustes.apunte("ALTA", {}, ajustes.instantanea(p), usuario=usuario,
                               detalle="Examen de recuperación (elegido en Recuperación)") for p in nuevos]
    hecho["creados"] = len(nuevos)
    hecho["total"] = float(sum((p.monto_total for p in nuevos), Decimal(0)))
    db.flush()
    return hecho


# ---------------------------------------------------------------------------
# Notas de los exámenes
# ---------------------------------------------------------------------------
def _validar_nota(valor) -> Optional[Decimal]:
    if valor is None:
        return None
    try:
        nota = Decimal(str(valor)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ErrorMatricula("Hay una nota que no es un número. No se guardó ninguna.", status=400)
    if not 0 <= nota <= 20:
        raise ErrorMatricula("Las notas van de 0 a 20. No se guardó ninguna.", status=400)
    return nota


def registrar_notas(db: Session, id_alumno: int, id_anio: str, notas: Dict[int, object],
                    usuario: Optional[dict] = None) -> dict:
    """Guarda las notas ({id_curso_desaprobado: nota, o None para quitarla}) y
    recalcula sus áreas. Un examen sin pagar no admite nota.

    Al completar las notas de un área se decide si queda recuperada, y si ya
    tiene la matrícula del año siguiente su condición se pone al día.
    """
    if not notas:
        raise ErrorMatricula("No hay ninguna nota que guardar.", status=400)
    _alumno, anio, s = _alumno_y_situacion(db, id_alumno, id_anio)
    if s["opcion"] != EXAMEN:
        raise ErrorMatricula("El alumno no tiene elegido «Examen». Márcalo primero. No se guardó ninguna nota.")
    cursos = {c["id_curso_desaprobado"]: c for a in s["areas"] for c in a["cursos"]}
    examenes = {x.id_curso_desaprobado: x for x in db.query(NivelacionExamen).join(
        Nivelacion, Nivelacion.id_nivelacion == NivelacionExamen.id_nivelacion).filter(
        Nivelacion.id_alumno == id_alumno, Nivelacion.id_anio_escolar == id_anio).all()}

    for id_cd, valor in notas.items():
        nota, curso, examen = _validar_nota(valor), cursos.get(id_cd), examenes.get(id_cd)
        if curso is None or examen is None:
            raise ErrorMatricula("Uno de los cursos ya no tiene examen de recuperación. Recarga la lista. "
                                 "No se guardó ninguna nota.")
        if examen.nota == nota:
            continue
        if nota is not None and not (curso["pago"] and curso["pago"]["estado"] == "PAGADO"):
            raise ErrorMatricula(f"El examen de {curso['nombre']} todavía no está pagado: no se puede registrar "
                                 "su nota. No se guardó ninguna.", codigo="EXAMEN_SIN_PAGAR")
        examen.nota = nota
        examen.fecha_nota = datetime.now() if nota is not None else None
        examen.id_usuario_nota = (usuario or {}).get("id") if nota is not None else None
    db.flush()

    # Con las notas ya puestas se decide cada área.
    s = situacion_de(db, id_alumno, id_anio, con_promedios=True)
    minima = get_nota_minima(db)
    recuperadas, cambiadas = {}, []
    for a in s["areas"]:
        propias = [c["id_curso_desaprobado"] for c in a["cursos"] if c["id_curso_desaprobado"] in examenes]
        if not propias or len(propias) != len(a["cursos"]):
            continue
        if a["promedio"] is None:
            raise ErrorMatricula(f"No se encontraron las notas de {a['nombre']} de {a['anio']}, así "
                                 "que no se puede recalcular su promedio. No se guardó ninguna nota.")
        ok = a["promedio_final"] is not None and a["promedio_final"] >= minima
        for f in db.query(CursoDesaprobado).filter(CursoDesaprobado.id.in_(propias)).all():
            if bool(f.recuperado) != ok:
                f.recuperado = ok
                f.id_anio_recuperado = id_anio if ok else None
                cambiadas.append(f.id)
        recuperadas[a["nombre"]] = ok
    db.flush()
    if cambiadas:
        s = situacion_de(db, id_alumno, id_anio)
    condicion = sincronizar_condicion(db, id_alumno, anio, bool(areas_pendientes(s)))
    db.flush()
    return {"situacion": s["situacion"], "areas_recuperadas": sorted(n for n, ok in recuperadas.items() if ok),
            "condicion_nueva": condicion}


def sincronizar_condicion(db: Session, id_alumno: int, anio: AnioEscolar, debe: bool) -> Optional[dict]:
    """Si ya tiene matrícula del siguiente año regular, su condición sigue a lo
    que pasa con los exámenes. No toca a quien repite. Devuelve el cambio."""
    if anio.fecha_inicio is None:
        return None
    m = (db.query(Matricula).join(AnioEscolar, AnioEscolar.id_anio_escolar == Matricula.id_anio_escolar)
         .filter(Matricula.id_alumno == id_alumno, AnioEscolar.tipo == "REGULAR",
                 AnioEscolar.fecha_inicio > anio.fecha_inicio)
         .order_by(AnioEscolar.fecha_inicio.asc()).first())
    nueva = "CONDICIONADA" if debe else "NORMAL"
    if m is None or m.condicion == REPITE or (m.condicion or "NORMAL") == nueva:
        return None
    m.condicion = nueva
    return {"anio": m.id_anio_escolar, "condicion": nueva}


# ---------------------------------------------------------------------------
# Lista de la pestaña «Recuperación»
# ---------------------------------------------------------------------------
def anios_evaluados(db: Session) -> List[str]:
    """Años regulares con alguien que requiere nivelación, del más nuevo al más antiguo."""
    return [i for (i, _) in db.query(AnioEscolar.id_anio_escolar, AnioEscolar.fecha_inicio)
            .join(EvaluacionFinal, EvaluacionFinal.id_anio_escolar == AnioEscolar.id_anio_escolar)
            .filter(AnioEscolar.tipo == "REGULAR", EvaluacionFinal.resultado == REQUIERE_NIVELACION)
            .distinct().order_by(AnioEscolar.fecha_inicio.desc()).all()]


def listar(db: Session, id_anio: str, ids_alumno: Optional[List[int]] = None) -> List[dict]:
    """Los alumnos en nivelación de ese año (sin los retirados), por grado."""
    suyas = {i: s for i, s in situaciones(db, id_anio, ids_alumno, con_promedios=True).items()
             if s["resultado"] == REQUIERE_NIVELACION}
    if not suyas:
        return []
    datos = {}
    for m, a, g in (db.query(Matricula, Alumno, Grado)
                    .join(Alumno, Alumno.id_alumno == Matricula.id_alumno)
                    .outerjoin(Grado, Grado.id_grado == Matricula.id_grado)
                    .options(joinedload(Matricula.seccion), joinedload(Grado.nivel))
                    .filter(Matricula.id_matricula.in_([s["id_matricula"] for s in suyas.values()
                                                        if s["id_matricula"]])).all()):
        datos[a.id_alumno] = (m, a, g)
    filas = []
    for i, s in suyas.items():
        if i not in datos:
            continue
        m, a, g = datos[i]
        if estados.normalizar(a.estado_ingreso) == estados.RETIRADO:
            continue
        filas.append({
            **s,
            "dni": a.dni, "alumno": f"{a.apellidos or ''}, {a.nombres or ''}".strip(", "),
            "grado": sm.nombre_grado(g), "seccion": m.seccion.nombre if m.seccion else None,
            "_orden": ((g.id_nivel or 99, g.orden or 99) if g else (99, 99)),
        })
    filas.sort(key=lambda f: (f["_orden"], (f["seccion"] or "~").lower(), f["alumno"].lower()))
    for f in filas:
        del f["_orden"]
    return filas


# ---------------------------------------------------------------------------
# Deshacer el cierre del año (academic/cierre.py)
# ---------------------------------------------------------------------------
def _de_ese_cierre(db: Session, id_anio: str) -> List[int]:
    if not tablas_listas(db):
        return []
    return [i for (i,) in db.query(Nivelacion.id_nivelacion).filter(Nivelacion.id_anio_escolar == id_anio).all()]


def exigir_sin_examenes(db: Session, id_anio: str) -> None:
    """ValueError si ya hay exámenes pagados o con nota: deshacer el cierre
    borraría los cursos a los que pertenecen."""
    ids = _de_ese_cierre(db, id_anio)
    if not ids:
        return
    alumnos = {i for (i,) in db.query(Nivelacion.id_alumno)
               .join(NivelacionExamen, NivelacionExamen.id_nivelacion == Nivelacion.id_nivelacion)
               .outerjoin(Pago, Pago.id_pago == NivelacionExamen.id_pago)
               .filter(Nivelacion.id_nivelacion.in_(ids),
                       (Pago.estado == "PAGADO") | (NivelacionExamen.nota.isnot(None))).all()}
    if alumnos:
        n = len(alumnos)
        raise ValueError(
            f"El cierre de {id_anio} ya no se puede deshacer: {n} alumno{'s' if n != 1 else ''} ya "
            f"{'tienen' if n != 1 else 'tiene'} exámenes de recuperación pagados o con nota. No se cambió nada.")


def resumen_del_cierre(db: Session, id_anio: str) -> Tuple[int, int]:
    """(elecciones registradas, cobros de examen sin pagar) de ese año."""
    ids = _de_ese_cierre(db, id_anio)
    if not ids:
        return 0, 0
    cobros = (db.query(Pago.id_pago).join(NivelacionExamen, NivelacionExamen.id_pago == Pago.id_pago)
              .filter(NivelacionExamen.id_nivelacion.in_(ids), Pago.estado.in_(POR_COBRAR)).count())
    return len(ids), cobros


def quitar_del_cierre(db: Session, id_anio: str, usuario: Optional[dict] = None) -> List[dict]:
    """Borra las elecciones de ese año y anula sus cobros sin pagar. Devuelve
    los apuntes para el historial de ajustes."""
    exigir_sin_examenes(db, id_anio)
    ids = _de_ese_cierre(db, id_anio)
    if not ids:
        return []
    apuntes = _anular_cobros(db, ids, usuario, f"Se deshizo el cierre de {id_anio}: ya no hay recuperación")
    db.flush()
    db.query(NivelacionExamen).filter(NivelacionExamen.id_nivelacion.in_(ids)).delete(synchronize_session=False)
    db.query(Nivelacion).filter(Nivelacion.id_nivelacion.in_(ids)).delete(synchronize_session=False)
    return apuntes
