"""
Matrículas creadas desde el panel: inscripción de un alumno nuevo en el año
que se elija, y renovación manual de un alumno al año siguiente (u otro).

Lo usan:
  * POST /alumnos/con-familiar           → inscribir al registrar (año, sección, cobros)
  * POST /alumnos/decidir-admision/{id}  → inscribir al postulante que se admite
  * GET  /enrollment/opciones-inscripcion → años, secciones con cupo y cobros
  * GET/POST /enrollment/renovacion-manual
  * PATCH /enrollment/renovacion-solicitudes/{id}/decidir → mismo cálculo de grado
  * GET/POST /enrollment/renovacion-solicitudes/{id}/deshacer

Ninguna función hace commit: lo hace la ruta, para que todo (alumno, matrícula,
cobros, solicitud) se guarde junto o no se guarde nada.

Los fallos de negocio se lanzan como `ErrorMatricula`, con el código HTTP y,
si hace falta, un `codigo` para que la pantalla actúe (p. ej. pedir que se
confirme la deuda).
"""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from app.modules.academic import models as ac
from app.modules.enrollment import deuda_renovacion
from app.modules.enrollment import models as en
from app.modules.finance import exoneracion_pago
from app.modules.finance import models as fi
from app.modules.finance import vencimientos
from app.modules.users.alumno import estados
from app.modules.users.alumno import models as al_models

# Días que se dan para pagar un cobro de inscripción cuya fecha de la plantilla
# ya pasó (p. ej. se inscribe a alguien en diciembre y la matrícula «vencía» en
# octubre). Sin esto nacería vencido: con mora y, si está activo, sin notas.
DIAS_GRACIA_COBRO = 7


class ErrorMatricula(Exception):
    def __init__(self, mensaje: str, status: int = 409, codigo: Optional[str] = None,
                 extra: Optional[dict] = None):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status
        self.codigo = codigo
        self.extra = extra or {}

    def detalle(self):
        if not self.codigo:
            return self.mensaje
        return {"codigo": self.codigo, "mensaje": self.mensaje, **self.extra}


# --- Años y secciones -------------------------------------------------------

def estado_inscripcion(anio: ac.AnioEscolar, hoy: Optional[date] = None) -> str:
    hoy = hoy or date.today()
    if not anio.inicio_inscripcion or not anio.fin_inscripcion:
        return "NO_CONFIGURADO"
    if hoy < anio.inicio_inscripcion:
        return "PROXIMAMENTE"
    if hoy > anio.fin_inscripcion:
        return "CERRADA"
    return "ABIERTA"


def anios_inscribibles(db: Session) -> list[ac.AnioEscolar]:
    """Años REGULARES que no han terminado, del más antiguo al más nuevo."""
    hoy = date.today()
    return [
        a for a in db.query(ac.AnioEscolar)
        .filter(ac.AnioEscolar.tipo == "REGULAR")
        .order_by(ac.AnioEscolar.fecha_inicio.asc()).all()
        if a.fecha_fin is None or a.fecha_fin >= hoy
    ]


def anio_sugerido(anios: list[ac.AnioEscolar]) -> Optional[str]:
    """El siguiente año si su inscripción ya está abierta; si no, el activo."""
    if not anios:
        return None
    hoy = date.today()
    for a in anios:
        if not a.activo and estado_inscripcion(a, hoy) == "ABIERTA":
            return a.id_anio_escolar
    activo = next((a for a in anios if a.activo), None)
    return (activo or anios[0]).id_anio_escolar


def anio_con_inscripcion_abierta(db: Session) -> Optional[ac.AnioEscolar]:
    """El año REGULAR en el que se inscribe a un postulante al admitirlo.

    Tiene que tener hoy las inscripciones abiertas. Si hay más de uno, el que
    todavía no es el activo, como en `anio_sugerido`. None si no hay ninguno.
    """
    abiertos = [a for a in anios_inscribibles(db)
                if a.fecha_inicio and a.fecha_fin and estado_inscripcion(a) == "ABIERTA"]
    return next((a for a in abiertos if not a.activo), abiertos[0] if abiertos else None)


def serializar_anio(a: ac.AnioEscolar) -> dict:
    return {
        "id": a.id_anio_escolar,
        "activo": bool(a.activo),
        "fecha_inicio": a.fecha_inicio.isoformat() if a.fecha_inicio else None,
        "fecha_fin": a.fecha_fin.isoformat() if a.fecha_fin else None,
        "inscripcion": estado_inscripcion(a),
    }


def validar_anio(db: Session, id_anio: str) -> ac.AnioEscolar:
    anio = db.query(ac.AnioEscolar).filter(ac.AnioEscolar.id_anio_escolar == (id_anio or "").strip()).first()
    if not anio:
        raise ErrorMatricula(f"El año académico «{id_anio}» no existe.", status=400)
    if (anio.tipo or "REGULAR").upper() != "REGULAR":
        raise ErrorMatricula(f"El año {anio.id_anio_escolar} es de verano: aquí solo se "
                             "inscribe en años regulares.", status=400)
    if anio.fecha_fin and anio.fecha_fin < date.today():
        raise ErrorMatricula(f"El año {anio.id_anio_escolar} ya terminó "
                             f"({anio.fecha_fin:%d/%m/%Y}).", status=400)
    return anio


def validar_grado(db: Session, id_grado: Optional[int]) -> ac.Grado:
    if not id_grado:
        raise ErrorMatricula("Elige el grado al que se inscribe.", status=400)
    grado = db.query(ac.Grado).filter(ac.Grado.id_grado == id_grado).first()
    if not grado:
        raise ErrorMatricula("El grado seleccionado no existe.", status=400)
    return grado


def ocupadas(db: Session, id_seccion: int, id_anio: str) -> int:
    return db.query(en.Matricula).filter(
        en.Matricula.id_seccion == id_seccion,
        en.Matricula.id_anio_escolar == id_anio,
    ).count()


def secciones_del_grado(db: Session, id_anio: str, id_grado: int) -> list[dict]:
    salida = []
    for s in db.query(ac.Seccion).filter(
            ac.Seccion.id_anio_escolar == id_anio,
            ac.Seccion.id_grado == id_grado).order_by(ac.Seccion.nombre).all():
        usadas = ocupadas(db, s.id_seccion, id_anio)
        vacantes = s.vacantes or 0
        salida.append({"id_seccion": s.id_seccion, "nombre": s.nombre, "vacantes": vacantes,
                       "ocupadas": usadas, "libres": max(vacantes - usadas, 0)})
    return salida


def validar_seccion(db: Session, id_seccion: Optional[int], anio: ac.AnioEscolar,
                    id_grado: int) -> Optional[ac.Seccion]:
    """None si no se eligió sección. Si se eligió, que sea de ese año y grado y tenga cupo."""
    if not id_seccion:
        return None
    sec = db.query(ac.Seccion).filter(ac.Seccion.id_seccion == id_seccion).first()
    if not sec:
        raise ErrorMatricula("La sección elegida no existe.", status=400)
    if str(sec.id_anio_escolar).strip() != str(anio.id_anio_escolar).strip():
        raise ErrorMatricula(f"La sección «{sec.nombre}» no es del año {anio.id_anio_escolar}.", status=400)
    if sec.id_grado != id_grado:
        raise ErrorMatricula(f"La sección «{sec.nombre}» no es de ese grado.", status=400)
    if ocupadas(db, sec.id_seccion, anio.id_anio_escolar) >= (sec.vacantes or 0):
        raise ErrorMatricula(f"La sección «{sec.nombre}» ya no tiene vacantes. "
                             "Elige otra o déjala sin sección.", status=409)
    return sec


# --- Cobros de inscripción (vacante y matrícula) ----------------------------

def _vigente_hoy(tipo: fi.TipoPago, hoy: date) -> bool:
    """Mismo criterio que Admisión: la ventana MM-DD de la plantilla."""
    hoy_md = hoy.strftime("%m-%d")
    ini, fin = tipo.fecha_inicio or "", tipo.fecha_vencimiento or ""
    if not ini or not fin:
        return False
    if ini <= fin:
        return ini <= hoy_md <= fin
    return hoy_md >= ini or hoy_md <= fin


def plantillas_inscripcion(db: Session,
                           categorias: tuple[str, ...] = ("VACANTE", "MATRICULA")) -> dict[str, fi.TipoPago]:
    """La plantilla de VACANTE y la de MATRÍCULA a usar (la renovación pide
    solo la de MATRÍCULA).

    La vigente hoy, como en Admisión; si ninguna lo está (inscripción fuera de
    temporada), cualquier plantilla activa de esa categoría. Solo falla si el
    colegio no tiene ninguna activa.
    """
    hoy = date.today()
    activas = db.query(fi.TipoPago).filter(fi.TipoPago.activo == True).all()  # noqa: E712
    elegidas = {}
    for categoria in categorias:
        de_la_categoria = [t for t in activas if t.categoria == categoria]
        vigente = next((t for t in de_la_categoria if _vigente_hoy(t, hoy)), None)
        elegidas[categoria] = vigente or (de_la_categoria[0] if de_la_categoria else None)
    faltan = [("Vacante" if c == "VACANTE" else "Matrícula") for c, t in elegidas.items() if t is None]
    if faltan:
        raise ErrorMatricula(
            "No hay ninguna plantilla activa de " + " ni de ".join(faltan)
            + " en Trámites y Finanzas → Tipos de Pagos. Créala o actívala antes de inscribir: "
              "sin ella no se pueden generar los cobros.", status=409, codigo="SIN_PLANTILLA")
    return elegidas


def _mes_dia_plantilla(tipo: fi.TipoPago) -> tuple[int, int]:
    """El MM-DD de la plantilla. Mal escrito, no se inventa una fecha: se avisa."""
    texto = str(tipo.fecha_vencimiento or "").strip()
    try:
        mes, dia = map(int, texto.split("-"))
        if not (1 <= mes <= 12 and 1 <= dia <= 31):
            raise ValueError
    except (ValueError, TypeError):
        raise ErrorMatricula(
            f"La plantilla «{tipo.nombre}» tiene una fecha de vencimiento inválida ({texto or 'vacía'}). "
            "Corrígela en Trámites y Finanzas → Tipos de Pagos (mes-día, por ejemplo 10-10) y vuelve a intentarlo. "
            "No se guardó nada.", codigo="PLANTILLA_FECHA")
    return mes, dia


def _anio_calendario(anio: ac.AnioEscolar) -> int:
    """El año del calendario del año académico: el de su inicio de clases o,
    si no lo tiene, el que lleva en el nombre (2027)."""
    if anio.fecha_inicio:
        return anio.fecha_inicio.year
    hallado = re.match(r"\s*(\d{4})", str(anio.id_anio_escolar or ""))
    if hallado:
        return int(hallado.group(1))
    raise ErrorMatricula(
        f"El año académico «{anio.id_anio_escolar}» no tiene fecha de inicio, así que no se sabe en qué año "
        "vencen la vacante y la matrícula. Complétala en Estructura Escolar y vuelve a intentarlo. "
        "No se guardó nada.", codigo="ANIO_SIN_FECHA")


def fecha_vencimiento_cobro(tipo: fi.TipoPago, anio: ac.AnioEscolar,
                            hoy: Optional[date] = None) -> date:
    """La fecha MM-DD de la plantilla en el año de la matrícula: la de 2027
    vence el 10/10/2027 si la plantilla dice 10-10.

    Solo si esa fecha ya pasó (se inscribe a alguien tarde en el año en curso)
    se dan DIAS_GRACIA_COBRO días desde hoy, para que no nazca vencida y con mora.
    """
    hoy = hoy or date.today()
    mes, dia = _mes_dia_plantilla(tipo)
    base = _anio_calendario(anio)
    candidata = date(base, mes, min(dia, calendar.monthrange(base, mes)[1]))
    return candidata if candidata >= hoy else hoy + timedelta(days=DIAS_GRACIA_COBRO)


def fechas_cobros(db: Session, id_alumno: Optional[int], dni, plantillas: dict,
                  anio: ac.AnioEscolar) -> dict:
    """El vencimiento de cada cobro de `plantillas` ({categoría: plantilla}).

    El BCP no admite dos cuotas del mismo alumno que vencen el mismo día (ver
    finance/vencimientos.py). La fecha de la plantilla es un límite, así que la
    que choca se adelanta un día en vez de pasarse: la matrícula se queda con
    la suya (10/10) y la vacante va el día libre anterior (09/10).
    """
    hoy = date.today()
    ocupados = vencimientos.dias_ocupados(db, id_alumno, dni) if id_alumno else set()
    salida = {}
    for categoria in sorted(plantillas, key=lambda c: 0 if c == "MATRICULA" else 1):
        fecha = vencimientos.anterior_libre(fecha_vencimiento_cobro(plantillas[categoria], anio, hoy),
                                            ocupados, no_antes_de=hoy)
        ocupados.add(fecha)
        salida[categoria] = fecha
    return salida


def vista_cobros(db: Session, anio: ac.AnioEscolar) -> list[dict]:
    plantillas = plantillas_inscripcion(db)
    fechas = fechas_cobros(db, None, None, plantillas, anio)
    return [{"categoria": c, "nombre": t.nombre, "monto": float(t.costo or 0),
             "vence": fechas[c].isoformat()}
            for c, t in plantillas.items()]


def crear_cobros_inscripcion(db: Session, alumno: al_models.Alumno, matricula: en.Matricula,
                             anio: ac.AnioEscolar, con_matricula: bool = True) -> list[fi.Pago]:
    """Vacante y matrícula del alumno, atadas a su matrícula (así, al pagar la
    matrícula, las pensiones salen del año correcto).

    La matrícula lleva su exoneración, si la tiene; la vacante se cobra igual. `con_matricula=False` si
    ese cobro ya lo tiene.
    """
    nuevos = []
    pct = exoneracion_pago.porcentaje(db, alumno.id_alumno)
    plantillas = {c: t for c, t in plantillas_inscripcion(db).items()
                  if c != "MATRICULA" or (con_matricula and not exoneracion_pago.es_total(pct))}
    fechas = fechas_cobros(db, alumno.id_alumno, alumno.dni, plantillas, anio)
    for categoria, tipo in plantillas.items():
        exonera = categoria == "MATRICULA"
        importe = exoneracion_pago.aplicar(tipo.costo, pct if exonera else 0)
        pago = fi.Pago(
            id_alumno=alumno.id_alumno,
            id_usuario=alumno.id_usuario,
            id_matricula=matricula.id_matricula,
            id_tipo_pago=tipo.id_tipo_pago,
            concepto=f"{tipo.nombre} {anio.id_anio_escolar} - {alumno.nombres} {alumno.apellidos}"[:150],
            monto=importe,
            mora=0,
            monto_total=importe,
            estado="PENDIENTE",
            fecha_vencimiento=fechas[categoria],
        )
        db.add(pago)
        nuevos.append(pago)
    return nuevos


def matricular_nuevo(db: Session, alumno: al_models.Alumno, anio: ac.AnioEscolar) -> en.Matricula:
    """Matrícula del admitido en ese año, en su grado de ingreso y sin sección
    (se asigna después en «Asignación de Estudiantes»).

    Si ya tenía una en ese año —un retirado que vuelve a postular— se reutiliza.
    """
    if not alumno.id_grado_ingreso:
        raise ErrorMatricula("El postulante no tiene grado de ingreso. Complétalo en «Editar» y "
                             "vuelve a admitirlo.", codigo="SIN_GRADO")
    grado = validar_grado(db, alumno.id_grado_ingreso)
    matricula = db.query(en.Matricula).filter(
        en.Matricula.id_alumno == alumno.id_alumno,
        en.Matricula.id_anio_escolar == anio.id_anio_escolar).first()
    if matricula:
        if matricula.id_grado != grado.id_grado:
            matricula.id_grado = grado.id_grado
            matricula.id_seccion = None
        matricula.estado = "MATRICULADO"
    else:
        matricula = en.Matricula(
            id_anio_escolar=anio.id_anio_escolar, id_alumno=alumno.id_alumno,
            id_grado=grado.id_grado, id_seccion=None,
            estado="MATRICULADO", tipo_matricula="REGULAR", condicion="NORMAL")
        db.add(matricula)
    db.flush()
    return matricula


def inscribir_admitido(db: Session, alumno: al_models.Alumno) -> dict:
    """Inscribe a quien se acaba de admitir en el año con las inscripciones
    abiertas, con sus cobros de vacante y matrícula. No hace commit.

    Sin año abierto, sin grado o sin plantillas de cobro lanza ErrorMatricula:
    el postulante no se admite, para que nadie quede admitido y sin año (al
    pagar no habría de dónde sacar sus pensiones).
    """
    anio = anio_con_inscripcion_abierta(db)
    if not anio:
        raise ErrorMatricula(
            "No hay ningún año académico regular con las inscripciones abiertas, así que no se puede "
            "admitir. Revisa las fechas de inscripción en Estructura Escolar y vuelve a intentarlo.",
            codigo="SIN_INSCRIPCION_ABIERTA")
    matricula = matricular_nuevo(db, alumno, anio)
    # Solo lo hay si ya estuvo inscrito en ese año (un retirado que vuelve).
    previo = cobro_matricula_existente(db, alumno.id_alumno, matricula, anio.id_anio_escolar)
    cobros = crear_cobros_inscripcion(db, alumno, matricula, anio, con_matricula=previo is None)
    if previo:
        previo.id_matricula = matricula.id_matricula
        if previo.estado == "PAGADO":
            # Ya la pagó: se le reponen las pensiones que se borraron al retirarlo.
            from app.modules.finance import cargos_anuales
            db.flush()
            cargos_anuales.generar_por_pago_seguro(db, previo, "ADMISION")
    return {"anio": anio.id_anio_escolar, "grado": nombre_grado(matricula.grado or validar_grado(db, matricula.id_grado)),
            "id_matricula": matricula.id_matricula, "cobros": len(cobros)}


def cobro_matricula_existente(db: Session, id_alumno: int, matricula: Optional[en.Matricula],
                              id_anio: str) -> Optional[fi.Pago]:
    """El cobro de matrícula que el alumno ya tenga para ese año, si lo hay.

    Cuenta el atado a esa matrícula, o uno suelto (sin matrícula, como los
    antiguos y los de caja) cuyo concepto nombre el año. No cuenta los anulados.
    """
    q = (db.query(fi.Pago)
         .join(fi.TipoPago, fi.TipoPago.id_tipo_pago == fi.Pago.id_tipo_pago)
         .filter(fi.Pago.id_alumno == id_alumno,
                 fi.TipoPago.categoria == "MATRICULA",
                 fi.Pago.estado != "ANULADO"))
    condiciones = [(fi.Pago.id_matricula.is_(None)) & (fi.Pago.concepto.like(f"%{id_anio}%"))]
    if matricula is not None and matricula.id_matricula:
        condiciones.append(fi.Pago.id_matricula == matricula.id_matricula)
    from sqlalchemy import or_
    return q.filter(or_(*condiciones)).first()


def crear_cobro_renovacion(db: Session, alumno: al_models.Alumno, matricula: en.Matricula,
                           anio: ac.AnioEscolar) -> tuple[Optional[fi.Pago], bool]:
    """El cobro de MATRÍCULA de quien renueva (la vacante solo la paga el nuevo).

    Atado a la matrícula nueva: al pagarlo se generan las pensiones de ESE año.
    Si ya tenía uno para ese año no se duplica. Devuelve (pago, creado).
    Exonerado en parte: nace con su descuento. Exonerado del todo: (None, False),
    y si estaba SIN MATRICULA pasa a ESTUDIANTE.
    Sin plantilla activa de matrícula → ErrorMatricula 409 SIN_PLANTILLA.
    """
    db.flush()  # la matrícula necesita su id
    existente = cobro_matricula_existente(db, alumno.id_alumno, matricula, anio.id_anio_escolar)
    if existente:
        if existente.id_matricula is None:
            existente.id_matricula = matricula.id_matricula
        if existente.estado == "PAGADO":
            # Pagó antes de que se aprobara: entonces no había año del que
            # sacar las pensiones ni se le pudo pasar a ESTUDIANTE. Ahora sí.
            from app.modules.finance import cargos_anuales
            cargos_anuales.generar_por_pago_seguro(db, existente, "RENOVACION")
        return existente, False

    pct = exoneracion_pago.porcentaje(db, alumno.id_alumno)
    if exoneracion_pago.es_total(pct):
        exoneracion_pago.activar_si_corresponde(db, alumno.id_alumno)
        return None, False
    tipo = plantillas_inscripcion(db, ("MATRICULA",))["MATRICULA"]
    importe = exoneracion_pago.aplicar(tipo.costo, pct)
    pago = fi.Pago(
        id_alumno=alumno.id_alumno,
        id_usuario=alumno.id_usuario,
        id_matricula=matricula.id_matricula,
        id_tipo_pago=tipo.id_tipo_pago,
        concepto=f"{tipo.nombre} {anio.id_anio_escolar} - {alumno.nombres} {alumno.apellidos}"[:150],
        monto=importe,
        mora=0,
        monto_total=importe,
        estado="PENDIENTE",
        fecha_vencimiento=fechas_cobros(db, alumno.id_alumno, alumno.dni,
                                        {"MATRICULA": tipo}, anio)["MATRICULA"],
    )
    db.add(pago)
    return pago, True


def vista_cobro_renovacion(db: Session, id_alumno: int, anio: ac.AnioEscolar) -> dict:
    """Lo que la vista previa enseña del cobro: el que se creará o el que ya hay.
    Lanza ErrorMatricula SIN_PLANTILLA si no hay plantilla."""
    existente = cobro_matricula_existente(db, id_alumno, None, anio.id_anio_escolar)
    if existente:
        return {"nuevo": False, "nombre": existente.concepto, "monto": float(existente.monto_total or 0),
                "vence": existente.fecha_vencimiento.isoformat() if existente.fecha_vencimiento else None,
                "estado": existente.estado, "exoneracion": 0}
    pct = exoneracion_pago.porcentaje(db, id_alumno)
    if exoneracion_pago.es_total(pct):
        return {"nuevo": False, "nombre": f"Matrícula {anio.id_anio_escolar}", "monto": 0.0,
                "vence": None, "estado": "EXONERADO", "exoneracion": float(pct)}
    tipo = plantillas_inscripcion(db, ("MATRICULA",))["MATRICULA"]
    return {"nuevo": True, "nombre": f"{tipo.nombre} {anio.id_anio_escolar}",
            "monto": float(exoneracion_pago.aplicar(tipo.costo, pct)),
            "vence": fechas_cobros(db, id_alumno, None, {"MATRICULA": tipo}, anio)["MATRICULA"].isoformat(),
            "estado": "PENDIENTE",
            "exoneracion": float(pct)}


# --- Renovación -------------------------------------------------------------

def nombre_grado(grado: Optional[ac.Grado]) -> Optional[str]:
    """«1ero de Secundaria». El nombre solo no basta: primaria y secundaria
    tienen los dos un 1ero, un 2do…"""
    if not grado:
        return None
    nivel = (grado.nivel.nombre or "").strip() if grado.nivel else ""
    return f"{grado.nombre} de {nivel.capitalize()}" if nivel else grado.nombre


def grado_destino_de(db: Session, guardado: Optional[str], grado_origen: Optional[ac.Grado],
                     grado_matricula: Optional[ac.Grado] = None) -> Optional[str]:
    """El grado destino de una solicitud, con su nivel.

    Las solicitudes antiguas guardaron solo «2do». El nivel sale de la
    matrícula que se creó al aprobarla o, si aún no la hay, del grado de origen
    (el mismo si repite, o el siguiente). Si nada cuadra, lo guardado tal cual.
    """
    if not guardado or " de " in guardado:
        return guardado
    if grado_matricula is not None:
        return nombre_grado(grado_matricula)
    if grado_origen is not None:
        for g in (grado_origen, siguiente_grado(db, grado_origen)):
            if g is not None and g.nombre == guardado:
                return nombre_grado(g)
    return guardado


def siguiente_grado(db: Session, grado_actual: ac.Grado) -> Optional[ac.Grado]:
    """El grado al que pasaría el alumno (None si egresa)."""
    siguiente = db.query(ac.Grado).filter(
        ac.Grado.id_nivel == grado_actual.id_nivel,
        ac.Grado.orden == grado_actual.orden + 1,
    ).first()
    if siguiente:
        return siguiente
    nivel_actual = db.query(ac.Nivel).filter(ac.Nivel.id_nivel == grado_actual.id_nivel).first()
    if nivel_actual and "primaria" in (nivel_actual.nombre or "").lower():
        secundaria = db.query(ac.Nivel).filter(ac.Nivel.nombre.ilike("%secundaria%")).first()
        if secundaria:
            return db.query(ac.Grado).filter(ac.Grado.id_nivel == secundaria.id_nivel,
                                             ac.Grado.orden == 1).first()
    return None


def calcular_destino(db: Session, id_alumno: int, mat_origen: Optional[en.Matricula]) -> dict:
    """Grado y condición del año siguiente, según la evaluación de fin de año.

      * REPITE  → mismo grado, condición REPITE.
      * si no   → grado siguiente (o egresa), CONDICIONADA si aún tiene áreas
                  sin recuperar, NORMAL si no.

    Solo vale la evaluación del año de esa matrícula: la de uno anterior ya se
    aplicó al matricularlo en este. `situacion` dice si además puede renovar
    (nivelacion/service.py).
    """
    from app.modules.nivelacion import service as nivelacion

    salida = {"id_grado": None, "grado": None, "condicion": "NORMAL",
              "tipo_matricula": "REGULAR", "repite": False, "egresa": False,
              "evaluacion": None, "evaluacion_del_anio": False, "situacion": None}
    if not mat_origen:
        return salida
    salida["tipo_matricula"] = mat_origen.tipo_matricula or "REGULAR"

    situacion = nivelacion.situacion_de(db, id_alumno, mat_origen.id_anio_escolar)
    salida["situacion"] = situacion
    salida["evaluacion"] = situacion["resultado"]
    salida["evaluacion_del_anio"] = situacion["resultado"] is not None
    salida["repite"] = situacion["situacion"] == nivelacion.REPITE

    grado = mat_origen.grado or db.query(ac.Grado).filter(ac.Grado.id_grado == mat_origen.id_grado).first()
    if not grado:
        return salida
    if salida["repite"]:
        salida.update(id_grado=grado.id_grado, grado=nombre_grado(grado), condicion="REPITE")
        return salida
    siguiente = siguiente_grado(db, grado)
    if not siguiente:
        salida["egresa"] = True
        return salida
    salida.update(id_grado=siguiente.id_grado, grado=nombre_grado(siguiente))
    if situacion["situacion"] in (nivelacion.EN_NIVELACION, nivelacion.NO_RECUPERADO):
        salida["condicion"] = "CONDICIONADA"
    return salida


# Qué permiso de «Renovaciones de Matrícula» hace falta para cada condición.
def permiso_de_condicion(condicion: Optional[str]) -> Optional[str]:
    from app.core.util.permisos import CONDICIONADA, REPITENTES
    return {"REPITE": REPITENTES, "CONDICIONADA": CONDICIONADA}.get(condicion or "")


def _normalizar_nombre(nombre) -> str:
    return " ".join((nombre or "").split()).strip().lower()


def heredar_seccion(db: Session, mat_origen, id_anio_destino: str, id_grado_destino: int) -> Optional[int]:
    """El aula del mismo nombre en el grado nuevo, si existe y tiene cupo."""
    if not mat_origen or not mat_origen.id_seccion:
        return None
    anterior = db.query(ac.Seccion).filter(ac.Seccion.id_seccion == mat_origen.id_seccion).first()
    buscado = _normalizar_nombre(anterior.nombre if anterior else None)
    if not buscado:
        return None
    for sec in db.query(ac.Seccion).filter(ac.Seccion.id_anio_escolar == id_anio_destino,
                                           ac.Seccion.id_grado == id_grado_destino).all():
        if _normalizar_nombre(sec.nombre) != buscado:
            continue
        if ocupadas(db, sec.id_seccion, id_anio_destino) >= (sec.vacantes or 0):
            return None
        return sec.id_seccion
    return None


def matricula_origen(db: Session, id_alumno: int, destino: ac.AnioEscolar) -> Optional[en.Matricula]:
    """La última matrícula del alumno en un año regular anterior al de destino."""
    return (db.query(en.Matricula)
            .options(joinedload(en.Matricula.grado), joinedload(en.Matricula.seccion))
            .join(ac.AnioEscolar, ac.AnioEscolar.id_anio_escolar == en.Matricula.id_anio_escolar)
            .filter(en.Matricula.id_alumno == id_alumno,
                    ac.AnioEscolar.tipo == "REGULAR",
                    ac.AnioEscolar.fecha_inicio < destino.fecha_inicio)
            .order_by(ac.AnioEscolar.fecha_inicio.desc(), en.Matricula.id_matricula.desc())
            .first())


def proximo_anio_regular(db: Session, despues_de: ac.AnioEscolar) -> Optional[ac.AnioEscolar]:
    """El año REGULAR que sigue a `despues_de`, buscado por fechas y tipo.

    No se usa el número del año («2026» + 1): el código es libre y el siguiente
    puede llamarse «2027-1» o compartir número con el verano. Se toma el
    primero que empieza después y que todavía no terminó.
    """
    if not despues_de or not despues_de.fecha_inicio:
        return None
    hoy = date.today()
    return (db.query(ac.AnioEscolar)
            .filter(ac.AnioEscolar.tipo == "REGULAR",
                    ac.AnioEscolar.fecha_inicio > despues_de.fecha_inicio,
                    (ac.AnioEscolar.fecha_fin.is_(None)) | (ac.AnioEscolar.fecha_fin >= hoy))
            .order_by(ac.AnioEscolar.fecha_inicio.asc())
            .first())


def situacion_regular(db: Session, alumno: al_models.Alumno) -> dict:
    """De qué matrícula regular parte el alumno y a qué año regular renovaría.

    * origen: su última matrícula en un año regular que ya empezó (aunque haya
      terminado: en diciembre ya no hay año «activo» y aun así se renueva).
    * destino: el siguiente año regular (proximo_anio_regular).
    * Si solo tiene una matrícula en un año que aún no empieza (alumno nuevo
      inscrito para el año que viene, o ya renovado), ese es su destino y ya
      está matriculado.
    * reincorporacion: retirado, sin ninguna matrícula regular, o con un año
      regular ya empezado en el que no se matriculó (se saltó un año).
    """
    hoy = date.today()
    filas = (db.query(en.Matricula, ac.AnioEscolar)
             .options(joinedload(en.Matricula.grado), joinedload(en.Matricula.seccion))
             .join(ac.AnioEscolar, ac.AnioEscolar.id_anio_escolar == en.Matricula.id_anio_escolar)
             .filter(en.Matricula.id_alumno == alumno.id_alumno,
                     ac.AnioEscolar.tipo == "REGULAR",
                     ac.AnioEscolar.fecha_inicio.isnot(None))
             .order_by(ac.AnioEscolar.fecha_inicio.asc(), en.Matricula.id_matricula.asc())
             .all())
    empezadas = [(m, a) for m, a in filas if a.fecha_inicio <= hoy]
    futuras = [(m, a) for m, a in filas if a.fecha_inicio > hoy]

    origen, anio_origen = (empezadas[-1] if empezadas else (None, None))
    destino = proximo_anio_regular(db, anio_origen) if anio_origen else (futuras[0][1] if futuras else None)
    mat_destino = None
    if destino:
        mat_destino = next((m for m, a in filas if a.id_anio_escolar == destino.id_anio_escolar), None)

    motivo = None
    if estados.normalizar(alumno.estado_ingreso) == estados.RETIRADO:
        motivo = ("Tu cuenta se encuentra en condición de RETIRADO. Para ingresar al nuevo año lectivo, "
                  "debes realizar tu proceso de Reincorporación directamente con la Administración del colegio.")
    elif not filas:
        motivo = ("No tienes ninguna matrícula regular registrada. Acércate a Secretaría / Dirección "
                  "para formalizar tu matrícula.")
    elif anio_origen:
        salto = (db.query(ac.AnioEscolar)
                 .filter(ac.AnioEscolar.tipo == "REGULAR",
                         ac.AnioEscolar.fecha_inicio > anio_origen.fecha_inicio,
                         ac.AnioEscolar.fecha_inicio <= hoy)
                 .order_by(ac.AnioEscolar.fecha_inicio.asc()).first())
        if salto:
            motivo = (f"Tu última matrícula regular registrada corresponde al año {anio_origen.id_anio_escolar} "
                      f"y no tienes matrícula en {salto.id_anio_escolar}. Al haber una interrupción en tus "
                      "periodos lectivos, tu grado de ingreso debe ser verificado por la Administración con tu "
                      "Certificado Oficial de Estudios. Por favor acércate a Secretaría / Dirección para tu "
                      "Reincorporación.")

    return {
        "origen": origen,
        "anio_origen": anio_origen,
        "destino": destino,
        "matricula_destino": mat_destino,
        # La que se enseña como «matrícula actual»
        "matricula_actual": origen or (futuras[-1][0] if futuras else None),
        "requiere_reincorporacion": motivo is not None,
        "motivo_reincorporacion": motivo,
    }


ESTADOS_SIN_RENOVACION = {
    estados.RETIRADO: "está RETIRADO: usa «Reincorporar» en la pestaña Estudiantes",
    estados.RECHAZADO: "tiene la admisión RECHAZADA",
    estados.POSTULANTE: "todavía es POSTULANTE: primero hay que decidir su admisión",
}


def analizar_renovacion(db: Session, id_alumno: int, id_anio_destino: str,
                        id_grado: Optional[int] = None, id_seccion: Optional[int] = None,
                        bloquear: bool = False) -> dict:
    """Todo lo que hace falta para renovar (o enseñar la vista previa).

    Los datos que no existen o no valen (año, grado, sección) lanzan
    ErrorMatricula 400/404. Lo que impide renovar a ESTE alumno va en
    `bloqueo` (texto), para que la vista previa lo enseñe sin ser un error; la
    ruta que renueva lo convierte en 409.
    """
    q = db.query(al_models.Alumno).filter(al_models.Alumno.id_alumno == id_alumno)
    alumno = (q.with_for_update() if bloquear else q).first()
    if not alumno:
        raise ErrorMatricula("Alumno no encontrado.", status=404)

    destino = validar_anio(db, id_anio_destino)
    avisos: list[str] = []
    bloqueo: Optional[str] = None

    estado = estados.normalizar(alumno.estado_ingreso)
    if estado in ESTADOS_SIN_RENOVACION:
        bloqueo = f"El alumno {ESTADOS_SIN_RENOVACION[estado]}."

    ya = db.query(en.Matricula).filter(en.Matricula.id_alumno == id_alumno,
                                       en.Matricula.id_anio_escolar == destino.id_anio_escolar).first()
    if ya and not bloqueo:
        bloqueo = f"Ya tiene matrícula en {destino.id_anio_escolar}."

    origen = matricula_origen(db, id_alumno, destino)
    if not origen and not bloqueo:
        bloqueo = (f"No tiene ninguna matrícula en un año anterior a {destino.id_anio_escolar}: "
                   "no hay nada que renovar. Si es nuevo, regístralo; si estuvo retirado, reincorpóralo.")

    calc = calcular_destino(db, id_alumno, origen)
    if origen and not calc["evaluacion_del_anio"]:
        avisos.append(f"El año {origen.id_anio_escolar} aún no tiene evaluación de fin de año: no se sabe si "
                      "pasa, así que el grado se calculó como si pasara.")

    from app.modules.nivelacion import service as nivelacion
    situacion = calc["situacion"]
    if situacion and situacion["situacion"] == nivelacion.EN_NIVELACION and not bloqueo:
        bloqueo = nivelacion.motivo_en_nivelacion(situacion)

    # Grado final: el calculado o el que elija el administrador
    grado_final = None
    condicion = calc["condicion"]
    if id_grado:
        grado_final = validar_grado(db, id_grado)
        if origen and grado_final.id_grado == origen.id_grado:
            condicion = "REPITE"
        elif calc["repite"]:
            if not bloqueo:
                bloqueo = ("Repite de año por desaprobar 4 o más áreas: solo se puede matricular otra vez en "
                           f"{calc['grado']}.")
        elif grado_final.id_grado != calc["id_grado"]:
            condicion = ("CONDICIONADA" if situacion and situacion["situacion"] == nivelacion.NO_RECUPERADO
                         else "NORMAL")
        if grado_final.id_grado != calc["id_grado"]:
            avisos.append(f"Elegiste {nombre_grado(grado_final)}, distinto del grado calculado "
                          f"({calc['grado'] or ('egresa' if calc['egresa'] else 'sin calcular')}).")
    elif calc["id_grado"]:
        grado_final = db.query(ac.Grado).filter(ac.Grado.id_grado == calc["id_grado"]).first()
    elif calc["egresa"] and not bloqueo:
        bloqueo = ("Según su evaluación, terminó el último grado y egresa. Si debe repetir u "
                   "otro caso especial, elige el grado a mano.")

    if condicion == "REPITE":
        avisos.append("Repite el grado.")
    elif condicion == "CONDICIONADA" and not bloqueo:
        avisos.append("Pasa con matrícula CONDICIONADA: le quedó sin recuperar "
                      + (nivelacion.texto_areas(situacion) or "algún área") + ".")

    # Sección: la elegida, o la heredada por continuidad
    seccion = None
    heredada = False
    if grado_final:
        if id_seccion:
            seccion = validar_seccion(db, id_seccion, destino, grado_final.id_grado)
        else:
            id_her = heredar_seccion(db, origen, destino.id_anio_escolar, grado_final.id_grado)
            if id_her:
                seccion = db.query(ac.Seccion).filter(ac.Seccion.id_seccion == id_her).first()
                heredada = True
        if not seccion:
            avisos.append("Quedará sin sección: asígnala después en «Asignación de Estudiantes».")

    # Lo que le falta pagar hasta el año de origen: la misma regla que las
    # solicitudes. Con deuda solo renueva quien tiene el permiso.
    deuda = deuda_renovacion.revisar_uno(db, id_alumno, origen.anio_escolar if origen else None, destino)
    if deuda["aviso_pension"] and not bloqueo:
        avisos.append(deuda["aviso_pension"])
    if destino.fecha_inicio and destino.fecha_inicio.replace(day=1) < date.today().replace(day=1):
        avisos.append(f"Las clases de {destino.id_anio_escolar} ya empezaron: al pagar la matrícula se le crearán "
                      f"las pensiones desde {deuda_renovacion.MESES[date.today().month]} y sus módulos.")

    estado_insc = estado_inscripcion(destino)
    if estado_insc != "ABIERTA":
        avisos.append(f"La inscripción de {destino.id_anio_escolar} no está abierta "
                      f"({estado_insc.replace('_', ' ').lower()}); la renovación manual no depende de eso.")

    # Cobro de matrícula del año destino: sin plantilla no se puede renovar.
    cobro = None
    try:
        cobro = vista_cobro_renovacion(db, id_alumno, destino)
    except ErrorMatricula as e:
        if not bloqueo:
            bloqueo = e.mensaje

    pendiente = db.query(en.SolicitudMatricula).filter(
        en.SolicitudMatricula.id_alumno == id_alumno,
        en.SolicitudMatricula.anio_destino == destino.id_anio_escolar,
        en.SolicitudMatricula.estado == "PENDIENTE",
    ).order_by(en.SolicitudMatricula.fecha_solicitud.desc()).first()
    if pendiente:
        avisos.append("Tiene una solicitud de renovación pendiente: quedará aprobada.")

    return {
        "alumno": alumno, "destino": destino, "origen": origen, "calculo": calc,
        "grado": grado_final, "condicion": condicion, "seccion": seccion,
        "seccion_heredada": heredada, "deuda": deuda, "avisos": avisos,
        "bloqueo": bloqueo, "solicitud_pendiente": pendiente, "cobro": cobro,
        # «Aprobar matrícula condicionada» o «Renovar a quien repite» (None: ninguno)
        "permiso_condicion": permiso_de_condicion(condicion),
    }


def serializar_analisis(a: dict) -> dict:
    alumno, origen, grado, seccion = a["alumno"], a["origen"], a["grado"], a["seccion"]
    calc = a["calculo"]
    return {
        "alumno": {"id_alumno": alumno.id_alumno, "nombres": alumno.nombres,
                   "apellidos": alumno.apellidos, "dni": alumno.dni,
                   "estado": alumno.estado_ingreso},
        "origen": None if not origen else {
            "id_matricula": origen.id_matricula, "anio": origen.id_anio_escolar,
            "grado": nombre_grado(origen.grado),
            "id_grado": origen.id_grado,
            "seccion": origen.seccion.nombre if origen.seccion else None,
            "condicion": origen.condicion,
        },
        "anio_destino": a["destino"].id_anio_escolar,
        "grado_calculado": {"id_grado": calc["id_grado"], "nombre": calc["grado"],
                            "egresa": calc["egresa"], "evaluacion": calc["evaluacion"]},
        "situacion": (calc["situacion"] or {}).get("situacion"),
        "permiso_condicion": a["permiso_condicion"],
        "grado": None if not grado else {"id_grado": grado.id_grado, "nombre": nombre_grado(grado)},
        "condicion": a["condicion"],
        "seccion": None if not seccion else {"id_seccion": seccion.id_seccion, "nombre": seccion.nombre,
                                             "heredada": a["seccion_heredada"]},
        "deuda": {k: a["deuda"][k] for k in ("completo", "cantidad", "total", "cantidad_vencida", "cargos")},
        "avisos": a["avisos"],
        "cobro": a.get("cobro"),
        "bloqueo": a["bloqueo"],
        "puede_renovar": a["bloqueo"] is None and grado is not None,
    }


def renovar(db: Session, id_alumno: int, id_anio_destino: str, id_grado: Optional[int],
            id_seccion: Optional[int], confirmar_deuda: bool,
            comentario: Optional[str] = None, puede_con_deuda: bool = False,
            permisos_condicion: tuple = (), confirmar_condicion: bool = False) -> dict:
    """Crea la matrícula del año destino y deja la renovación como APROBADA.

    Si le faltan pagos hace falta el permiso (`puede_con_deuda`) y además
    confirmarlo. Igual si queda condicionada o repite: `permisos_condicion` son
    los que tiene quien renueva. Todo se revisa aquí otra vez: pudo cambiar
    desde la vista previa.

    Bloquea la fila del alumno: dos clics seguidos, o dos administradores a la
    vez, no pueden crear dos matrículas (la tabla no tiene índice único).
    """
    a = analizar_renovacion(db, id_alumno, id_anio_destino, id_grado, id_seccion, bloquear=True)
    if a["bloqueo"]:
        raise ErrorMatricula(a["bloqueo"], status=409)
    if not a["grado"]:
        raise ErrorMatricula("No se pudo determinar el grado: elígelo a mano.", status=409)
    permiso = a["permiso_condicion"]
    if permiso:
        que = "repite de grado" if a["condicion"] == "REPITE" else "pasaría con matrícula condicionada"
        if permiso not in permisos_condicion:
            casilla = ("Renovar a quien repite" if a["condicion"] == "REPITE"
                       else "Aprobar matrícula condicionada")
            raise ErrorMatricula(
                f"El alumno {que} y no tienes el permiso «{casilla}»: pídeselo a quien administra los "
                "permisos del panel. No se cambió nada.", status=403, codigo="CONDICION_SIN_PERMISO")
        if not confirmar_condicion:
            raise ErrorMatricula(f"El alumno {que}. Confirma si igual quieres renovarlo.",
                                 status=409, codigo="CONDICION_POR_CONFIRMAR")
    deuda = a["deuda"]
    if not deuda["completo"]:
        debe = f"Tiene {deuda_renovacion.resumen(deuda)}. "
        if not puede_con_deuda:
            raise ErrorMatricula(
                debe + "No tienes permiso para renovar alumnos con deuda: pídeselo a quien administra "
                "los permisos del panel. No se cambió nada.", status=403, codigo="DEUDA_SIN_PERMISO")
        if not confirmar_deuda:
            raise ErrorMatricula(debe + "Confirma si igual quieres renovarlo.",
                                 status=409, codigo="DEUDA_POR_CONFIRMAR")

    destino, origen, grado, seccion = a["destino"], a["origen"], a["grado"], a["seccion"]
    matricula = en.Matricula(
        id_anio_escolar=destino.id_anio_escolar,
        id_alumno=id_alumno,
        id_seccion=seccion.id_seccion if seccion else None,
        id_grado=grado.id_grado,
        estado="MATRICULADO",
        tipo_matricula=a["calculo"]["tipo_matricula"],
        condicion=a["condicion"],
    )
    db.add(matricula)
    cobro, cobro_nuevo = crear_cobro_renovacion(db, a["alumno"], matricula, destino)

    nota = (comentario or "").strip()[:500]
    respuesta = "Renovación registrada manualmente por la administración."
    if a["condicion"] == "CONDICIONADA":
        respuesta += " Matrícula condicionada aprobada."
    elif a["condicion"] == "REPITE":
        respuesta += " Repite el grado."
    if not deuda["completo"]:
        respuesta += f" Se renovó con {deuda_renovacion.resumen(deuda)}."
    solicitud = a["solicitud_pendiente"]
    if solicitud:
        solicitud.estado = "APROBADA"
        solicitud.grado_destino = nombre_grado(grado)
        solicitud.respuesta_admin = respuesta + (f" {nota}" if nota else "")
    else:
        solicitud = en.SolicitudMatricula(
            id_alumno=id_alumno,
            id_anio_escolar_origen=origen.id_anio_escolar if origen else None,
            anio_destino=destino.id_anio_escolar,
            grado_destino=nombre_grado(grado),
            comentario=nota or "Renovación manual desde el panel",
            estado="APROBADA",
            respuesta_admin=respuesta,
        )
        db.add(solicitud)
    db.flush()

    return {
        "id_matricula": matricula.id_matricula,
        "anio": destino.id_anio_escolar,
        "grado": nombre_grado(grado),
        "seccion": seccion.nombre if seccion else None,
        "condicion": a["condicion"],
        "id_solicitud": solicitud.id_solicitud_matricula,
        "deuda": {k: deuda[k] for k in ("completo", "cantidad", "total", "cantidad_vencida")},
        "alumno": f"{a['alumno'].nombres} {a['alumno'].apellidos}",
        # None: está exonerado del todo y no se le cobra.
        "cobro": None if cobro is None else {
            "id_pago": cobro.id_pago, "concepto": cobro.concepto,
            "monto": float(cobro.monto_total or 0), "nuevo": cobro_nuevo,
            "vence": cobro.fecha_vencimiento.isoformat() if cobro.fecha_vencimiento else None},
    }


# --- Deshacer una renovación ------------------------------------------------
# Para cuando se aprobó por error (p. ej. a quien debía pensiones). Deja todo
# como antes de aprobar: borra la matrícula del año destino y los cobros sin
# pagar que colgaban de ella, devuelve al alumno a SIN MATRICULA si es lo que
# era, y la solicitud queda rechazada o pendiente.
#
# No se deshace lo que ya tiene consecuencias de verdad: un pago cobrado o
# notas, asistencia o conducta en ese año. Eso se arregla antes a mano.

# Tablas que guardan algo del alumno en esa matrícula, y cómo nombrarlo.
REGISTROS_DE_MATRICULA = (
    ("nota", "notas"),
    ("evaluacion_final", "notas finales"),
    ("resumen_nota", "notas finales"),
    ("asistencia", "asistencia"),
    ("nota_conducta", "notas de conducta"),
    ("exoneracion_curso", "cursos exonerados"),
    ("exoneracion", "descuentos de matrícula"),
    ("solicitud_verano", "inscripciones de verano"),
)
PENDIENTES = ("PENDIENTE", "VENCIDO")


def _registros_en(db: Session, ids_matricula: list[int]) -> list[str]:
    """Qué hay ya guardado en esas matrículas (nombres sin repetir)."""
    from sqlalchemy import bindparam, text

    hay: list[str] = []
    for tabla, nombre in REGISTROS_DE_MATRICULA:
        consulta = text(f"SELECT 1 FROM {tabla} WHERE id_matricula IN :ids LIMIT 1").bindparams(
            bindparam("ids", expanding=True))
        if db.execute(consulta, {"ids": ids_matricula}).first() and nombre not in hay:
            hay.append(nombre)
    return hay


def _soles(monto) -> str:
    return f"S/ {float(monto or 0):,.2f}"


def analizar_deshacer(db: Session, id_solicitud: int, bloquear: bool = False) -> dict:
    """Qué pasaría al deshacer esa renovación. No cambia nada.

    Lo que impide deshacerla va en `bloqueo` (texto), para que la pantalla lo
    enseñe antes de intentarlo. Solicitud inexistente → ErrorMatricula 404.
    """
    q = db.query(en.SolicitudMatricula).filter(en.SolicitudMatricula.id_solicitud_matricula == id_solicitud)
    solicitud = (q.with_for_update() if bloquear else q).first()
    if not solicitud:
        raise ErrorMatricula("La solicitud de renovación no existe.", status=404)
    alumno = db.query(al_models.Alumno).filter(al_models.Alumno.id_alumno == solicitud.id_alumno).first()
    if not alumno:
        raise ErrorMatricula("El alumno de esta solicitud ya no existe.", status=404)

    salida = {
        "solicitud": solicitud, "alumno": alumno, "matriculas": [], "cobros": [],
        "anulados": [], "estado_actual": estados.normalizar(alumno.estado_ingreso),
        "estado_final": estados.normalizar(alumno.estado_ingreso), "bloqueo": None,
    }
    if solicitud.estado != "APROBADA":
        salida["bloqueo"] = (f"Esta solicitud está {(solicitud.estado or 'sin estado').lower()}: "
                             "solo se puede deshacer una renovación aprobada.")
        return salida

    anio = db.query(ac.AnioEscolar).filter(ac.AnioEscolar.id_anio_escolar == solicitud.anio_destino).first()
    if anio and anio.fecha_fin and anio.fecha_fin < date.today():
        salida["bloqueo"] = f"El año {solicitud.anio_destino} ya terminó: su matrícula ya no se puede deshacer."
        return salida

    qm = (db.query(en.Matricula).options(joinedload(en.Matricula.grado), joinedload(en.Matricula.seccion))
          .filter(en.Matricula.id_alumno == alumno.id_alumno,
                  en.Matricula.id_anio_escolar == solicitud.anio_destino))
    matriculas = (qm.with_for_update() if bloquear else qm).all()
    salida["matriculas"] = matriculas
    if not matriculas:
        return salida  # ya no tenía matrícula: solo queda cambiar la solicitud
    ids = [m.id_matricula for m in matriculas]

    pagos = db.query(fi.Pago).filter(fi.Pago.id_matricula.in_(ids)).order_by(fi.Pago.id_pago).all()
    pagados = [p for p in pagos if p.estado == "PAGADO"]
    salida["cobros"] = [p for p in pagos if p.estado in PENDIENTES]
    salida["anulados"] = [p for p in pagos if p.estado not in PENDIENTES and p.estado != "PAGADO"]
    if pagados:
        p = pagados[0]
        otros = f" y {len(pagados) - 1} pago(s) más" if len(pagados) > 1 else ""
        salida["bloqueo"] = (f"Ya pagó «{p.concepto}» ({_soles(p.monto_total)}){otros} de {solicitud.anio_destino}. "
                             "No se puede deshacer una renovación con pagos cobrados: si hay que devolver "
                             "ese dinero, resuélvelo primero en Caja y Recaudación.")
        return salida

    registros = _registros_en(db, ids)
    if salida["cobros"]:
        from sqlalchemy import bindparam, text
        verano = text("SELECT 1 FROM solicitud_verano WHERE id_pago IN :ids LIMIT 1").bindparams(
            bindparam("ids", expanding=True))
        if (db.execute(verano, {"ids": [p.id_pago for p in salida["cobros"]]}).first()
                and "inscripciones de verano" not in registros):
            registros.append("inscripciones de verano")
    if registros:
        salida["bloqueo"] = (f"Ya tiene {', '.join(registros)} en {solicitud.anio_destino}. "
                             "No se puede deshacer una matrícula que ya se está usando.")
        return salida

    # Vuelve a SIN MATRICULA quien lo era antes de aprobar: su año ya se cerró
    # y, sin esta matrícula, no le queda otra vigente. Si su año sigue en curso
    # (o nunca se cerró), sigue siendo ESTUDIANTE como hasta ahora.
    if salida["estado_actual"] == estados.ESTUDIANTE and solicitud.id_anio_escolar_origen:
        from app.modules.academic import cierre
        vigentes = [m for m in matriculas_vigentes_sin(db, alumno.id_alumno, ids)]
        if not vigentes and cierre.cierre_vigente(db, solicitud.id_anio_escolar_origen):
            salida["estado_final"] = estados.SIN_MATRICULA
    return salida


def matriculas_vigentes_sin(db: Session, id_alumno: int, sin: list[int]) -> list[int]:
    """Matrículas en años regulares que no han terminado, salvo las indicadas."""
    from sqlalchemy import or_

    filas = (db.query(en.Matricula.id_matricula)
             .join(ac.AnioEscolar, ac.AnioEscolar.id_anio_escolar == en.Matricula.id_anio_escolar)
             .filter(en.Matricula.id_alumno == id_alumno, ac.AnioEscolar.tipo == "REGULAR",
                     en.Matricula.estado != "RETIRADO", en.Matricula.id_matricula.notin_(sin),
                     or_(ac.AnioEscolar.fecha_fin.is_(None), ac.AnioEscolar.fecha_fin >= date.today()))
             .all())
    return [f[0] for f in filas]


def serializar_deshacer(a: dict) -> dict:
    s, al = a["solicitud"], a["alumno"]
    return {
        "id_solicitud": s.id_solicitud_matricula,
        "alumno": f"{al.nombres} {al.apellidos}",
        "dni": al.dni,
        "anio_destino": s.anio_destino,
        "matricula": [{
            "anio": m.id_anio_escolar,
            "grado": nombre_grado(m.grado),
            "seccion": m.seccion.nombre if m.seccion else None,
        } for m in a["matriculas"]],
        "cobros": [{
            "id_pago": p.id_pago, "concepto": p.concepto, "monto": float(p.monto_total or 0),
            "estado": p.estado,
            "vence": p.fecha_vencimiento.isoformat() if p.fecha_vencimiento else None,
        } for p in a["cobros"]],
        "estado_actual": a["estado_actual"],
        "estado_final": a["estado_final"],
        "bloqueo": a["bloqueo"],
        "puede_deshacer": not a["bloqueo"],
    }


MOTIVO_POR_DEFECTO = ("Tu renovación de matrícula fue anulada porque tienes pagos pendientes del año. "
                      "Ponte al día y vuelve a solicitarla.")


def deshacer_renovacion(db: Session, id_solicitud: int, rechazar: bool,
                        motivo: Optional[str] = None) -> dict:
    """Deshace una renovación aprobada. No hace commit.

    Devuelve lo que hizo y las instantáneas de los cobros borrados (para el
    registro de ajustes, que se escribe después del commit).
    """
    from app.modules.finance import ajustes

    a = analizar_deshacer(db, id_solicitud, bloquear=True)
    if a["bloqueo"]:
        raise ErrorMatricula(a["bloqueo"], status=409)
    solicitud, alumno = a["solicitud"], a["alumno"]

    borrados = []
    for p in a["cobros"]:
        borrados.append(ajustes.instantanea(p))
        db.delete(p)
    for p in a["anulados"]:
        p.id_matricula = None  # un cobro anulado se conserva, sin la matrícula
    db.flush()
    for m in a["matriculas"]:
        db.delete(m)
    if a["estado_final"] != a["estado_actual"]:
        alumno.estado_ingreso = a["estado_final"]

    texto = " ".join((motivo or "").split())[:500]
    if rechazar:
        solicitud.estado = "RECHAZADA"
        solicitud.respuesta_admin = texto or MOTIVO_POR_DEFECTO
    else:
        solicitud.estado = "PENDIENTE"
        solicitud.respuesta_admin = None
    db.flush()
    return {
        "alumno": f"{alumno.nombres} {alumno.apellidos}",
        "anio": solicitud.anio_destino,
        "estado_solicitud": solicitud.estado,
        "matriculas": len(a["matriculas"]),
        "cobros": borrados,
        "estado_alumno": a["estado_final"],
        "cambio_estado": a["estado_final"] != a["estado_actual"],
    }
