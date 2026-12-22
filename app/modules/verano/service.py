"""
Lógica de negocio del año académico de verano:
- Evaluación de fin de año (áreas desaprobadas, promoción / nivelación / repitencia).
- Generación del pago fijo de verano y admisión al pagar.

Reglas (por ÁREAS desde diciembre de 2026; antes se contaban cursos):
- El promedio de cada área es el de la libreta (nivelacion/areas.py): 10.50 cuenta como 11.
- Nota mínima aprobatoria configurable (default 11).
- Primaria (2do-6to): se evalúa por año (sin acumular). 1ro de primaria nunca repite.
- Secundaria (1ro-5to): las áreas sin recuperar de años anteriores se suman.
- 1 a 3 áreas => REQUIERE_NIVELACION ; >=4 => REPITE ; 0 => PROMOVIDO.
- Se deben los cursos desaprobados de cada área desaprobada: se recuperan con
  examen o en verano (nivelacion/service.py).
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session, joinedload

from app.modules.academic import models as ac_models
from app.modules.enrollment import models as en_models
from app.modules.management import models as mn_models
from app.modules.finance import models as fi_models
from app.modules.finance import vencimientos
from app.modules.pagina_principal import models as cfg_models
from app.modules.users.alumno import models as al_models
from app.modules.users.alumno import estados as estados_alumno
from app.modules.users.relacion_familiar import models as rel_models
from app.modules.users import models as usuario_models
from app.core.util.password import get_password_hash
from app.core.util.usuarios import generar_username


NOTA_MINIMA_DEFAULT = Decimal("11")


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
def get_nota_minima(db: Session) -> Decimal:
    fila = db.query(cfg_models.PaginaConfiguracion).filter(
        cfg_models.PaginaConfiguracion.clave == "nota_minima_aprobatoria"
    ).first()
    if fila and fila.valor:
        try:
            return Decimal(str(fila.valor).strip())
        except Exception:
            return NOTA_MINIMA_DEFAULT
    return NOTA_MINIMA_DEFAULT


def nivel_de_grado(grado: ac_models.Grado) -> str:
    """Devuelve PRIMARIA / SECUNDARIA / OTRO a partir del nivel del grado."""
    if grado is None or grado.nivel is None:
        return "OTRO"
    nombre = (grado.nivel.nombre or "").lower()
    if "primaria" in nombre:
        return "PRIMARIA"
    if "secundaria" in nombre:
        return "SECUNDARIA"
    return "OTRO"


# ---------------------------------------------------------------------------
# Grupos / aulas de verano
# ---------------------------------------------------------------------------
GRUPOS_VERANO = {
    "PRIM_1_2": "1ro y 2do de Primaria",
    "PRIM_3_4": "3ro y 4to de Primaria",
    "PRIM_5_6": "5to y 6to de Primaria",
    "SEC_1": "1ro de Secundaria",
    "SEC_2": "2do de Secundaria",
    "SEC_3": "3ro de Secundaria",
    "PRE_ACADEMIA": "Pre Academia",
}


def _siguiente_grado(db: Session, grado: ac_models.Grado):
    """Siguiente grado (destino) — misma lógica que enrollment._calcular_siguiente_grado."""
    if grado is None:
        return None
    siguiente = db.query(ac_models.Grado).filter(
        ac_models.Grado.id_nivel == grado.id_nivel,
        ac_models.Grado.orden == grado.orden + 1,
    ).first()
    if siguiente:
        return siguiente
    nivel = db.query(ac_models.Nivel).filter(ac_models.Nivel.id_nivel == grado.id_nivel).first()
    if nivel and "primaria" in (nivel.nombre or "").lower():
        nivel_sec = db.query(ac_models.Nivel).filter(ac_models.Nivel.nombre.ilike("%secundaria%")).first()
        if nivel_sec:
            return db.query(ac_models.Grado).filter(
                ac_models.Grado.id_nivel == nivel_sec.id_nivel,
                ac_models.Grado.orden == 1,
            ).first()
    return None


def aula_grado(db: Session, grado_actual: ac_models.Grado):
    """Grado del aula de verano = grado al que pasa el alumno (destino).
    Si no hay destino (p. ej. 5º de secundaria egresa), usa el grado actual."""
    if grado_actual is None:
        return None
    return _siguiente_grado(db, grado_actual) or grado_actual


def grupo_por_grado(grado: ac_models.Grado):
    """Clave y etiqueta del grupo/aula de verano a partir del grado-aula (destino)."""
    if grado is None:
        return None, None
    nivel = nivel_de_grado(grado)
    o = grado.orden
    if nivel == "PRIMARIA":
        if o <= 2:
            clave = "PRIM_1_2"
        elif o <= 4:
            clave = "PRIM_3_4"
        else:
            clave = "PRIM_5_6"
    elif nivel == "SECUNDARIA":
        if o <= 3:
            clave = f"SEC_{o}"
        else:
            clave = "PRE_ACADEMIA"
    else:
        return None, None
    return clave, GRUPOS_VERANO.get(clave)


def grupo_de_alumno(db: Session, grado_actual: ac_models.Grado):
    """Devuelve (grado_aula, clave, etiqueta) para el grado actual de un alumno."""
    aula = aula_grado(db, grado_actual)
    clave, etiqueta = grupo_por_grado(aula)
    return aula, clave, etiqueta


def cursos_de_verano_del_alumno(db: Session, id_alumno: int, id_anio: str):
    """Los cursos que el alumno lleva en un año de verano, en orden.

    En verano no hay plan de estudio por grado: el alumno elige cursos fijos y
    talleres al inscribirse y quedan en `solicitud_verano_curso`. Por eso las
    pantallas que arman la lista desde `plan_estudio` (que es lo correcto en un
    año regular) no sirven aquí y hay que preguntar por la inscripción.
    """
    from . import models as vr_models

    filas = (db.query(vr_models.SolicitudVeranoCurso.id_curso,
                      vr_models.SolicitudVeranoCurso.es_taller,
                      ac_models.Curso.nombre)
             .join(vr_models.SolicitudVerano,
                   vr_models.SolicitudVerano.id == vr_models.SolicitudVeranoCurso.id_solicitud_verano)
             .join(ac_models.Curso,
                   ac_models.Curso.id_curso == vr_models.SolicitudVeranoCurso.id_curso)
             .filter(vr_models.SolicitudVerano.id_alumno == id_alumno,
                     vr_models.SolicitudVerano.id_anio_escolar == id_anio,
                     vr_models.SolicitudVerano.estado != "RECHAZADA")
             .order_by(vr_models.SolicitudVeranoCurso.es_taller.asc(),
                       ac_models.Curso.nombre.asc())
             .all())

    # Un alumno puede tener más de una solicitud (una anulada y otra buena):
    # se quita el duplicado por curso conservando el primero.
    vistos, cursos = set(), []
    for f in filas:
        if f.id_curso in vistos:
            continue
        vistos.add(f.id_curso)
        cursos.append({"id_curso": f.id_curso, "nombre": f.nombre,
                       "es_taller": bool(f.es_taller)})
    return cursos


# ---------------------------------------------------------------------------
# Evaluación de fin de año
# ---------------------------------------------------------------------------
def _correos_apoderados(db: Session, id_alumno: int):
    """Emails de los apoderados de un alumno."""
    rels = db.query(rel_models.RelacionFamiliar).options(
        joinedload(rel_models.RelacionFamiliar.familiar)
    ).filter(rel_models.RelacionFamiliar.id_alumno == id_alumno).all()
    correos = []
    for r in rels:
        if r.familiar and r.familiar.email and "@" in r.familiar.email:
            correos.append(r.familiar.email)
    return list(dict.fromkeys(correos))  # sin duplicados


def _html_correo_desaprobados(alumno, areas, resultado, nota_minima):
    """`areas`: [(nombre, promedio o None, [cursos por recuperar])]."""
    from html import escape

    lista = "".join(
        f"<li><strong>{escape(nombre)}</strong>{f' (promedio {promedio:02d})' if promedio is not None else ''}: "
        f"{escape(', '.join(cursos))}</li>" for nombre, promedio, cursos in areas)
    if resultado == "REPITE":
        detalle = (
            "<p>Al haber desaprobado <strong>4 o más áreas</strong>, según el reglamento su hijo(a) "
            "<strong>repetirá el año académico</strong>. Acérquese al colegio para renovar su matrícula "
            "en el mismo grado.</p>"
        )
    else:
        detalle = (
            "<p>Para pasar de año, su hijo(a) tiene que <strong>recuperar los cursos indicados</strong> de cada "
            "área. Por favor <strong>acérquese al colegio</strong> para elegir entre el "
            "<strong>examen de recuperación</strong> de cada curso y el <strong>verano</strong>.</p>"
            "<p>Hasta que los recupere no podrá renovar su matrícula.</p>"
        )
    return f"""
    <div style="font-family:Arial,sans-serif;color:#333;max-width:600px;margin:auto">
      <h2 style="color:#701C32">Colegio Amancio Varona</h2>
      <p>Estimado apoderado de <strong>{escape(alumno.nombres or '')} {escape(alumno.apellidos or '')}</strong>,</p>
      <p>Le informamos que su hijo(a) ha desaprobado las siguientes áreas
      (nota mínima aprobatoria: {nota_minima}):</p>
      <ul>{lista}</ul>
      {detalle}
      <p style="margin-top:20px;color:#777;font-size:13px">Este es un mensaje automático, por favor no responda a este correo.</p>
    </div>
    """


def evaluar_cierre_anio(db: Session, id_anio: str, con_correos: bool = True,
                        commit: bool = True) -> dict:
    """
    Evalúa el cierre de un año escolar.
    - Si el año es REGULAR: calcula las áreas desaprobadas de cada alumno, clasifica el
      resultado, registra curso_desaprobado + evaluacion_final y prepara correos a los padres.
    - Si el año es VERANO: marca como recuperados los cursos que el alumno aprobó
      en verano (nivelación).
    Devuelve un resumen y la lista de correos a enviar (para BackgroundTask).

    Con `con_correos=False` (aviso apagado en Panel → Notificaciones) no se
    prepara ningún correo NI se marca `correo_enviado`: si luego se vuelve a
    encender y se repite la evaluación, los apoderados sí reciben el suyo.

    Con `commit=False` deja los cambios sin confirmar: el cierre automático
    (academic/cierre.py) los guarda junto con su registro en una sola
    transacción, para poder deshacerlos si el año se aplaza.
    """
    anio = db.query(ac_models.AnioEscolar).filter(
        ac_models.AnioEscolar.id_anio_escolar == id_anio
    ).first()
    if not anio:
        return {"error": "Año no encontrado", "correos": []}

    nota_minima = get_nota_minima(db)

    if (anio.tipo or "REGULAR").upper() == "VERANO":
        return _evaluar_cierre_verano(db, anio, nota_minima, commit)

    return _evaluar_cierre_regular(db, anio, nota_minima, con_correos, commit)


def _evaluar_cierre_regular(db: Session, anio, nota_minima: Decimal, con_correos: bool = True,
                            commit: bool = True) -> dict:
    """Decide quién pasa, quién requiere nivelación y quién repite, por ÁREAS.

    El promedio de cada área es el de la libreta (nivelacion/areas.py). Un curso
    desaprobado dentro de un área aprobada no cuenta ni se recupera.
    """
    from . import models as vr_models
    # Aquí y no arriba: nivelacion.service usa este módulo.
    from app.modules.nivelacion import areas as calculo
    from app.modules.nivelacion import service as nivelacion

    matriculas = db.query(en_models.Matricula).options(
        joinedload(en_models.Matricula.grado).joinedload(ac_models.Grado.nivel),
        joinedload(en_models.Matricula.alumno),
    ).filter(
        en_models.Matricula.id_anio_escolar == anio.id_anio_escolar,
        en_models.Matricula.estado == "MATRICULADO",
    ).all()

    resumen = {"promovidos": 0, "requieren_nivelacion": 0, "repiten": 0, "evaluados": 0}
    correos = []

    # Todo de una vez: antes eran varias consultas por alumno.
    areas = calculo.areas_por_matricula(db, id_anio=anio.id_anio_escolar)
    exonerados = calculo.cursos_exonerados(db, id_anio=anio.id_anio_escolar)
    areas_de_curso = dict(db.query(ac_models.Curso.id_curso, ac_models.Curso.id_area).all())
    boletas = {}
    for rn in (db.query(mn_models.ResumenNota)
               .join(en_models.Matricula,
                     en_models.Matricula.id_matricula == mn_models.ResumenNota.id_matricula)
               .filter(en_models.Matricula.id_anio_escolar == anio.id_anio_escolar).all()):
        boletas.setdefault(rn.id_matricula, []).append(rn)
    ya_anotados = {}
    for cd in db.query(vr_models.CursoDesaprobado).filter(
            vr_models.CursoDesaprobado.id_anio_escolar == anio.id_anio_escolar).all():
        ya_anotados.setdefault(cd.id_alumno, {})[cd.id_curso] = cd
    evaluaciones = {e.id_alumno: e for e in db.query(vr_models.EvaluacionFinal).filter(
        vr_models.EvaluacionFinal.id_anio_escolar == anio.id_anio_escolar)
        .order_by(vr_models.EvaluacionFinal.id).all()}
    anteriores = nivelacion.filas_anteriores(
        db, anio, [m.id_alumno for m in matriculas if nivel_de_grado(m.grado) == "SECUNDARIA"])

    for mat in matriculas:
        grado = mat.grado
        nivel = nivel_de_grado(grado)
        orden = grado.orden if grado else None

        # Estado de cada curso en su boleta. El exonerado de Religión no la
        # aprueba ni la desaprueba.
        for rn in boletas.get(mat.id_matricula, []):
            if rn.promedio_final is None or rn.id_curso in exonerados.get(mat.id_matricula, ()):
                continue
            rn.estado_curso = ("APROBADO" if calculo.redondear(rn.promedio_final) >= nota_minima
                               else "DESAPROBADO")

        desaprobadas = [a for a in areas.get(mat.id_matricula, []) if a.desaprobada(nota_minima)]
        suyas_antes = anteriores.get(mat.id_alumno, [])
        total_anio = len(desaprobadas)
        acumulado = total_anio + nivelacion.contar_areas(suyas_antes, areas_de_curso)
        resultado = nivelacion.resultado(nivel, orden, total_anio, acumulado)

        # Cursos que debe: los desaprobados de cada área desaprobada. En 1.° de
        # primaria se pasa siempre, así que no debe nada.
        debe = {} if resultado == nivelacion.PROMOVIDO else {
            c.id_curso: c for a in desaprobadas for c in a.por_recuperar(nota_minima)}
        anotados = ya_anotados.get(mat.id_alumno, {})
        for id_curso, c in debe.items():
            if id_curso not in anotados:
                db.add(vr_models.CursoDesaprobado(
                    id_alumno=mat.id_alumno,
                    id_curso=id_curso,
                    id_anio_escolar=anio.id_anio_escolar,
                    nivel=nivel,
                    promedio=c.promedio,
                    recuperado=False,
                ))
        # Los de una evaluación anterior de este mismo año que ya no se deben.
        for id_curso, cd in anotados.items():
            if id_curso not in debe and not cd.recuperado:
                db.delete(cd)

        # Guardar / actualizar evaluación final (se cuentan ÁREAS)
        eval_row = evaluaciones.get(mat.id_alumno)
        if not eval_row:
            eval_row = vr_models.EvaluacionFinal(
                id_alumno=mat.id_alumno,
                id_anio_escolar=anio.id_anio_escolar,
            )
            db.add(eval_row)
            evaluaciones[mat.id_alumno] = eval_row
        eval_row.id_matricula = mat.id_matricula
        eval_row.nivel = nivel
        eval_row.id_grado = mat.id_grado
        eval_row.total_desaprobados = total_anio
        eval_row.acumulado_desaprobados = acumulado
        eval_row.resultado = resultado

        resumen["evaluados"] += 1
        if resultado == nivelacion.PROMOVIDO:
            resumen["promovidos"] += 1
        elif resultado == nivelacion.REQUIERE_NIVELACION:
            resumen["requieren_nivelacion"] += 1
        else:
            resumen["repiten"] += 1

        # Preparar correo si tiene que recuperar o repite
        if con_correos and resultado != nivelacion.PROMOVIDO and not eval_row.correo_enviado:
            detalle_areas = [(a.nombre, a.promedio, [c.nombre for c in a.por_recuperar(nota_minima)])
                             for a in desaprobadas]
            if suyas_antes:
                detalle_areas += _areas_de_antes(db, suyas_antes)
            for email in _correos_apoderados(db, mat.id_alumno):
                correos.append({
                    "destinatario": email,
                    "asunto": f"Situación académica de {mat.alumno.nombres} {mat.alumno.apellidos}",
                    "html": _html_correo_desaprobados(mat.alumno, detalle_areas, resultado, nota_minima),
                })
            eval_row.correo_enviado = True

    if commit:
        db.commit()
    else:
        db.flush()
    resumen["correos_encolados"] = len(correos)
    return {"resumen": resumen, "correos": correos}


def _areas_de_antes(db: Session, filas) -> list:
    """[(«ÁREA de 2025», None, [cursos])] de lo que arrastra de otros años."""
    nombres = {c.id_curso: c for c in
               db.query(ac_models.Curso.id_curso, ac_models.Curso.nombre, ac_models.Area.nombre.label("area"))
               .outerjoin(ac_models.Area, ac_models.Area.id_area == ac_models.Curso.id_area)
               .filter(ac_models.Curso.id_curso.in_({f.id_curso for f in filas})).all()}
    por_area = {}
    for f in filas:
        c = nombres.get(f.id_curso)
        clave = f"{(c.area if c else None) or 'Sin área'} de {f.id_anio_escolar}"
        por_area.setdefault(clave, []).append(c.nombre if c else f"Curso {f.id_curso}")
    return [(area, None, sorted(cursos)) for area, cursos in sorted(por_area.items())]


def _evaluar_cierre_verano(db: Session, anio, nota_minima: Decimal, commit: bool = True) -> dict:
    """Al cerrar el verano, marca como recuperados los cursos aprobados en verano."""
    from . import models as vr_models
    recuperados = 0

    matriculas = db.query(en_models.Matricula).filter(
        en_models.Matricula.id_anio_escolar == anio.id_anio_escolar,
        en_models.Matricula.estado == "MATRICULADO",
    ).all()

    for mat in matriculas:
        resumenes = db.query(mn_models.ResumenNota).filter(
            mn_models.ResumenNota.id_matricula == mat.id_matricula
        ).all()
        aprobados_ids = {
            rn.id_curso for rn in resumenes
            if rn.promedio_final is not None and rn.promedio_final >= nota_minima
        }
        if not aprobados_ids:
            continue
        pendientes = db.query(vr_models.CursoDesaprobado).filter(
            vr_models.CursoDesaprobado.id_alumno == mat.id_alumno,
            vr_models.CursoDesaprobado.recuperado == False,  # noqa: E712
            vr_models.CursoDesaprobado.id_curso.in_(aprobados_ids),
        ).all()
        for cd in pendientes:
            cd.recuperado = True
            cd.id_anio_recuperado = anio.id_anio_escolar
            recuperados += 1

    if commit:
        db.commit()
    else:
        db.flush()
    return {"resumen": {"cursos_recuperados": recuperados}, "correos": []}


# ---------------------------------------------------------------------------
# Pago fijo de verano y admisión al pagar
# ---------------------------------------------------------------------------
def seleccionar_tipo_pago_verano(db: Session):
    """Tipo de pago fijo del verano: un TipoPago activo marcado como VERANO
    (o AMBOS), que no sea VACANTE ni MATRÍCULA. El examen de recuperación nunca:
    se cobra aparte (nivelacion/service.py)."""
    tipos = db.query(fi_models.TipoPago).filter(
        fi_models.TipoPago.activo == True,  # noqa: E712
        fi_models.TipoPago.periodo_academico.in_([
            fi_models.PeriodoAcademico.VERANO, fi_models.PeriodoAcademico.AMBOS
        ]),
    ).all()
    tipos = [t for t in tipos if t.categoria != "RECUPERACION"]
    # Preferimos los que NO son vacante/matrícula (el pago de verano es único).
    preferidos = [t for t in tipos if t.categoria not in ("VACANTE", "MATRICULA")]
    if preferidos:
        return preferidos[0]
    return tipos[0] if tipos else None


def crear_pago_verano(db: Session, alumno, anio_verano):
    """Crea el pago fijo de verano (PENDIENTE) para un alumno. Devuelve el Pago."""
    tipo = seleccionar_tipo_pago_verano(db)
    if not tipo:
        raise ValueError(
            "No hay un tipo de pago de verano configurado. Cree un tipo de pago con periodo "
            "'Vacacional / Verano' en Trámites y Finanzas."
        )
    # Fecha de vencimiento: fin de inscripción del verano o +15 días
    if anio_verano.fin_inscripcion:
        fecha_venc = anio_verano.fin_inscripcion
    else:
        fecha_venc = date.today() + timedelta(days=15)

    pago = fi_models.Pago(
        id_usuario=alumno.id_usuario,
        id_alumno=alumno.id_alumno,
        id_tipo_pago=tipo.id_tipo_pago,
        concepto=f"{tipo.nombre} - {alumno.nombres} {alumno.apellidos}",
        monto=tipo.costo,
        mora=0,
        monto_total=tipo.costo,
        estado="PENDIENTE",
        fecha_vencimiento=vencimientos.dia_libre(db, alumno.id_alumno, fecha_venc, dni=alumno.dni),
    )
    db.add(pago)
    db.flush()
    return pago


def procesar_pago_verano(db: Session, pago) -> bool:
    """Si el pago corresponde a una inscripción de verano y quedó PAGADO,
    admite al alumno y crea su matrícula de verano. Devuelve True si actuó.
    (No hace commit; el caller comita.)"""
    from . import models as vr_models
    solicitud = db.query(vr_models.SolicitudVerano).filter(
        vr_models.SolicitudVerano.id_pago == pago.id_pago
    ).first()
    if not solicitud or solicitud.estado == "ADMITIDO":
        return False

    alumno = db.query(al_models.Alumno).filter(
        al_models.Alumno.id_alumno == solicitud.id_alumno
    ).first()
    if not alumno:
        return False

    # Crear usuario si no tiene o reactivarlo si estaba inactivo (login = dni)
    if alumno.id_usuario:
        usr = db.query(usuario_models.Usuario).filter(
            usuario_models.Usuario.id_usuario == alumno.id_usuario
        ).first()
        if usr:
            usr.activo = True
    else:
        username_alumno = generar_username(alumno.dni, "ALUMNO")
        user_existente = db.query(usuario_models.Usuario).filter(
            usuario_models.Usuario.username == username_alumno
        ).first()
        if user_existente:
            user_existente.activo = True
            alumno.id_usuario = user_existente.id_usuario
        else:
            nuevo = usuario_models.Usuario(
                username=username_alumno,
                password_hash=get_password_hash(alumno.dni),
                rol="ALUMNO",
                activo=True,
            )
            db.add(nuevo)
            db.flush()
            alumno.id_usuario = nuevo.id_usuario
    # El verano no es la matrícula del año: quien está SIN MATRICULA sigue así
    # hasta que pague la del año regular.
    if estados_alumno.normalizar(alumno.estado_ingreso) != estados_alumno.SIN_MATRICULA:
        alumno.estado_ingreso = estados_alumno.ESTUDIANTE

    # Crear matrícula de verano (si no existe)
    matricula = db.query(en_models.Matricula).filter(
        en_models.Matricula.id_alumno == alumno.id_alumno,
        en_models.Matricula.id_anio_escolar == solicitud.id_anio_escolar,
    ).first()
    if not matricula:
        matricula = en_models.Matricula(
            id_anio_escolar=solicitud.id_anio_escolar,
            id_alumno=alumno.id_alumno,
            id_seccion=None,  # El admin asigna la sección luego en 'Asignar Estudiante'
            id_grado=solicitud.id_grado,
            estado="MATRICULADO",
            tipo_matricula="VERANO",
            condicion="NORMAL",
        )
        db.add(matricula)
        db.flush()

    solicitud.estado = "ADMITIDO"
    solicitud.id_matricula = matricula.id_matricula
    return True
