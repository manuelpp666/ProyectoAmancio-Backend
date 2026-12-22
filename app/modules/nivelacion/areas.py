# -*- coding: utf-8 -*-
"""
Promedio de cada ÁREA, igual que en la libreta, y qué cursos se deben.

REGLA (decidida por el colegio, diciembre de 2026, según la norma del Minedu)
    Para pasar de año cuentan las áreas, no los cursos. Un curso desaprobado
    dentro de un área aprobada no se recupera.

CÓMO SE CALCULA (la misma cuenta que academic/router_libreta.py)
    1. En cada bimestre, el promedio de los cursos del área que tienen nota,
       redondeado al entero (10.50 cuenta como 11).
    2. El promedio de esos bimestres, otra vez redondeado.

QUÉ SE DEBE DE UN ÁREA DESAPROBADA
    Los cursos con promedio por debajo de la nota mínima, también redondeado:
    con mínima 11, los que tienen menos de 10.50.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, Iterable, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.modules.academic.models import Area, Curso, Grado, Nivel
from app.modules.enrollment.models import Matricula
from app.modules.management.models import ExoneracionCurso, Nota

BIMESTRES = (1, 2, 3, 4)

# El único curso del que se exonera de verdad. Los docentes han marcado como
# exonerados a alumnos de Inglés, Historia o Gramática: esos cursos siguen
# contando para saber quién desaprueba (decisión del colegio, dic. 2026).
CURSO_EXONERABLE = "Religión"


def redondear(valor) -> int:
    """Al entero más cercano, con el medio punto hacia arriba (10.50 → 11)."""
    return int(Decimal(str(valor)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _media(valores: List[Decimal]) -> Decimal:
    return sum(valores, Decimal(0)) / len(valores)


@dataclass
class CursoDelArea:
    id_curso: int
    nombre: str
    notas: Dict[int, Decimal]  # {bimestre: nota}, solo los que tienen nota

    @property
    def promedio(self) -> Decimal:
        return _media(list(self.notas.values())).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class AreaAnual:
    id_area: Optional[int]
    nombre: str
    orden: int
    cursos: List[CursoDelArea] = field(default_factory=list)

    def promedio_con(self, examenes: Dict[int, Decimal]) -> int:
        """El promedio del área si esos cursos ({id_curso: nota}) tuvieran la
        nota de su examen de recuperación.

        La nota del examen reemplaza a la del curso en sus bimestres, salvo que
        sea más baja que su promedio: el examen no puede perjudicar.
        """
        por_bimestre: Dict[int, List[Decimal]] = {}
        for c in self.cursos:
            nota = examenes.get(c.id_curso)
            reemplaza = nota is not None and Decimal(str(nota)) > c.promedio
            for b, valor in c.notas.items():
                por_bimestre.setdefault(b, []).append(Decimal(str(nota)) if reemplaza else valor)
        return redondear(_media([Decimal(redondear(_media(v))) for v in por_bimestre.values()]))

    @property
    def promedio(self) -> int:
        return self.promedio_con({})

    def desaprobada(self, minima) -> bool:
        return self.promedio < Decimal(str(minima))

    def por_recuperar(self, minima) -> List[CursoDelArea]:
        """Los cursos que se deben si el área está desaprobada."""
        minima = Decimal(str(minima))
        if self.promedio >= minima:
            return []
        debe = [c for c in self.cursos if redondear(c.promedio) < minima]
        # Por los redondeos el área puede quedar en 10 con todos sus cursos
        # entre 10.50 y 10.99: entonces se deben esos.
        return debe or [c for c in self.cursos if c.promedio < minima]


def cursos_exonerados(db: Session, id_anio: Optional[str] = None,
                      ids_matricula: Optional[Iterable[int]] = None) -> Dict[int, set]:
    """{id_matricula: {id_curso}} de los exonerados de Religión."""
    q = (db.query(ExoneracionCurso.id_matricula, ExoneracionCurso.id_curso)
         .join(Curso, Curso.id_curso == ExoneracionCurso.id_curso)
         .filter(Curso.nombre == CURSO_EXONERABLE))
    if id_anio is not None:
        q = (q.join(Matricula, Matricula.id_matricula == ExoneracionCurso.id_matricula)
             .filter(Matricula.id_anio_escolar == id_anio))
    if ids_matricula is not None:
        q = q.filter(ExoneracionCurso.id_matricula.in_(list(ids_matricula)))
    salida: Dict[int, set] = {}
    for id_matricula, id_curso in q.all():
        salida.setdefault(id_matricula, set()).add(id_curso)
    return salida


def areas_por_matricula(db: Session, id_anio: Optional[str] = None,
                        ids_matricula: Optional[Iterable[int]] = None,
                        por_curso: bool = False) -> Dict[int, List[AreaAnual]]:
    """Las áreas de cada matrícula del año (o de las matrículas indicadas).

    `por_curso` hace de cada curso su propia área: en el verano se llevan
    cursos sueltos y no hay área que promediar.
    """
    if id_anio is None and ids_matricula is None:
        raise ValueError("Falta decir de qué año o de qué matrículas.")
    if ids_matricula is not None:
        ids_matricula = list(ids_matricula)
        if not ids_matricula:
            return {}

    # Una fila por curso, con sus cuatro bimestres en columnas: son cuatro
    # veces menos filas que traer las notas sueltas.
    columnas = [func.max(case((Nota.bimestre == b, Nota.valor))).label(f"b{b}") for b in BIMESTRES]
    q = (db.query(Nota.id_matricula, Nota.id_curso, *columnas)
         .filter(Nota.bimestre.in_(BIMESTRES), Nota.valor.isnot(None)))
    qm = (db.query(Matricula.id_matricula, Nivel.nombre)
          .outerjoin(Grado, Grado.id_grado == Matricula.id_grado)
          .outerjoin(Nivel, Nivel.id_nivel == Grado.id_nivel))
    if ids_matricula is not None:
        q = q.filter(Nota.id_matricula.in_(ids_matricula))
        qm = qm.filter(Matricula.id_matricula.in_(ids_matricula))
    if id_anio is not None:
        q = (q.join(Matricula, Matricula.id_matricula == Nota.id_matricula)
             .filter(Matricula.id_anio_escolar == id_anio))
        qm = qm.filter(Matricula.id_anio_escolar == id_anio)

    en_primaria = {i: "primaria" in (nivel or "").lower() for i, nivel in qm.all()}
    cursos = {c.id_curso: c for c in
              db.query(Curso.id_curso, Curso.nombre, Curso.id_area, Area.nombre.label("area"),
                       Area.orden_primaria, Area.orden_secundaria)
              .outerjoin(Area, Area.id_area == Curso.id_area).all()}
    exonerados = cursos_exonerados(db, id_anio, ids_matricula)

    salida: Dict[int, Dict] = {}
    for fila in q.group_by(Nota.id_matricula, Nota.id_curso).all():
        if fila.id_curso in exonerados.get(fila.id_matricula, ()):
            continue
        c = cursos.get(fila.id_curso)
        notas = {b: Decimal(str(v)) for b, v in zip(BIMESTRES, fila[2:]) if v is not None}
        if c is None or not notas:
            continue
        nombre = " ".join((c.nombre or "").split()) or f"Curso {fila.id_curso}"
        suyas = salida.setdefault(fila.id_matricula, {})
        clave = ("curso", c.id_curso) if por_curso else ("area", c.id_area)
        area = suyas.get(clave)
        if area is None:
            orden = c.orden_primaria if en_primaria.get(fila.id_matricula, True) else c.orden_secundaria
            area = suyas[clave] = AreaAnual(
                id_area=None if por_curso else c.id_area,
                nombre=nombre if por_curso else (" ".join((c.area or "").split()) or "Sin área"),
                orden=orden if orden is not None else 9999)
        area.cursos.append(CursoDelArea(fila.id_curso, nombre, notas))

    for id_matricula, suyas in salida.items():
        lista = sorted(suyas.values(), key=lambda a: (a.orden, a.nombre))
        for a in lista:
            a.cursos.sort(key=lambda c: c.nombre)
        salida[id_matricula] = lista
    return salida
