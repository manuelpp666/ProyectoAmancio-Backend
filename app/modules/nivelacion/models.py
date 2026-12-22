# -*- coding: utf-8 -*-
"""Lo que decide cada padre para recuperar las áreas desaprobadas (SQL 45).

Van en tablas propias y no en columnas nuevas de `curso_desaprobado`: así, si
el SQL todavía no se ejecutó en el servidor, el resto del sistema (cierre,
renovaciones, reportes) sigue leyendo esa tabla sin fallar.
"""
from sqlalchemy import DECIMAL, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.sql import func

from app.db.database import Base


class Nivelacion(Base):
    """Examen o verano: una fila por alumno y año evaluado."""
    __tablename__ = "nivelacion"
    __table_args__ = (UniqueConstraint("id_alumno", "id_anio_escolar", name="uq_nivelacion_alumno_anio"),)

    id_nivelacion = Column(Integer, primary_key=True, autoincrement=True)
    id_alumno = Column(Integer, ForeignKey("alumno.id_alumno"), nullable=False)
    id_anio_escolar = Column(String(6), ForeignKey("anio_escolar.id_anio_escolar"), nullable=False)
    opcion = Column(String(10), nullable=False)  # EXAMEN / VERANO
    id_usuario = Column(Integer, nullable=True)  # quién la registró
    fecha = Column(DateTime, server_default=func.now())


class NivelacionExamen(Base):
    """El examen de recuperación de un curso, con su cobro y su nota."""
    __tablename__ = "nivelacion_examen"
    __table_args__ = (UniqueConstraint("id_nivelacion", "id_curso_desaprobado", name="uq_nivelacion_curso"),)

    id_examen = Column(Integer, primary_key=True, autoincrement=True)
    id_nivelacion = Column(Integer, ForeignKey("nivelacion.id_nivelacion", ondelete="CASCADE"), nullable=False)
    id_curso_desaprobado = Column(Integer, ForeignKey("curso_desaprobado.id", ondelete="CASCADE"), nullable=False)
    # SET NULL: si se borra el cobro, el examen queda «sin cobro» y se le puede
    # crear otro volviendo a elegir «Examen».
    id_pago = Column(Integer, ForeignKey("pago.id_pago", ondelete="SET NULL"), nullable=True)
    nota = Column(DECIMAL(5, 2), nullable=True)
    fecha_nota = Column(DateTime, nullable=True)
    id_usuario_nota = Column(Integer, nullable=True)
