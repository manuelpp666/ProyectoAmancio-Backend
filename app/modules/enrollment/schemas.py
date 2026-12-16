from pydantic import BaseModel, ConfigDict
from typing import Optional, Literal
from decimal import Decimal
from datetime import datetime
from pydantic import Field, field_validator

# Importamos el esquema de alumno para anidarlo
from app.modules.users.alumno.schemas import AlumnoResponse
from app.modules.academic.schemas import GradoResponse, SeccionResponse

# --- Exoneracion ---
class ExoneracionBase(BaseModel):
    motivo: str = Field(..., min_length=5, max_length=255)
    concepto_exonerado: str = Field(..., min_length=3, max_length=100)
    porcentaje_descuento: Decimal = Field(
        default=Decimal("100.0"), 
        ge=Decimal("0.0"), 
        le=Decimal("100.0"),
        decimal_places=2
    )
    activo: bool = True

class ExoneracionCreate(ExoneracionBase):
    id_matricula: int

class ExoneracionResponse(ExoneracionBase):
    id_exoneracion: int
    fecha_aprobacion: datetime
    class Config: from_attributes = True

# --- Solicitud de renovación de matrícula ---
class SolicitudMatriculaCreate(BaseModel):
    id_usuario: int
    comentario: Optional[str] = None

class SolicitudMatriculaResponse(BaseModel):
    id_solicitud_matricula: int
    id_alumno: int
    id_anio_escolar_origen: Optional[str] = None
    anio_destino: str
    grado_destino: Optional[str] = None
    comentario: Optional[str] = None
    estado: str
    respuesta_admin: Optional[str] = None
    fecha_solicitud: datetime

    model_config = ConfigDict(from_attributes=True)

class DecisionRenovacion(BaseModel):
    aprobado: bool
    respuesta_admin: Optional[str] = None
    # Aprobar aunque al alumno le falten pagos del año (la pantalla lo pide)
    confirmar_deuda: bool = False


class MatriculaBase(BaseModel):
    id_anio_escolar: str
    id_alumno: int
    id_grado: int
    id_seccion: Optional[int] = None
    tipo_matricula: str = "REGULAR"

class MatriculaCreate(MatriculaBase):
    pass

class MatriculaResponse(MatriculaBase):
    id_matricula: int
    fecha_matricula: datetime
    estado: str = "MATRICULADO"
    condicion: Optional[str] = None  # NORMAL / CONDICIONADA / REPITE

    # --- IMPORTANTE: Estos campos anidados son los que faltaban ---
    alumno: Optional[AlumnoResponse] = None
    grado: Optional[GradoResponse] = None
    seccion: Optional[SeccionResponse] = None
    # --------------------------------------------------------------

    model_config = ConfigDict(from_attributes=True)