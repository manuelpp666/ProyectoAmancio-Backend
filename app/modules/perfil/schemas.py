from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Optional

from app.modules.recuperacion.schemas import PASSWORD_MAX_BYTES, PASSWORD_MIN


class ChangePasswordSchema(BaseModel):
    username: str
    current_password: str
    new_password: str = Field(..., min_length=1)

    @field_validator("new_password")
    @classmethod
    def validar_nueva(cls, v: str) -> str:
        # Las mismas reglas que «¿Olvidaste tu contraseña?». Los espacios al
        # principio o al final son casi siempre un accidente del teclado del
        # celular, y luego nadie los vuelve a escribir al iniciar sesión.
        if not v.strip():
            raise ValueError("Escribe tu nueva contraseña.")
        if v != v.strip():
            raise ValueError("La contraseña no puede empezar ni terminar con espacios.")
        if len(v) < PASSWORD_MIN:
            raise ValueError(f"La nueva contraseña debe tener al menos {PASSWORD_MIN} caracteres.")
        if len(v.encode("utf-8")) > PASSWORD_MAX_BYTES:
            raise ValueError("La contraseña es demasiado larga (máximo 72 caracteres).")
        return v


class RegistrarCorreoSchema(BaseModel):
    email: EmailStr


class EstadoPrimerIngresoResponse(BaseModel):
    debe_cambiar_password: bool
    debe_registrar_correo: bool
    es_alumno: bool
    email_actual: Optional[str] = None


class ActualizarContactoSchema(BaseModel):
    telefono: Optional[str] = Field(None, max_length=15)
    email: Optional[str] = Field(None, max_length=150)


class ActualizarPerfilAdminSchema(BaseModel):
    telefono: Optional[str] = None
    email: Optional[str] = None
    url_perfil: Optional[str] = None

# --- Perfil del Alumno ---
class ActualizarDireccionSchema(BaseModel):
    direccion: str = Field(..., min_length=3, max_length=300)

class ActualizarMedicosSchema(BaseModel):
    enfermedad: Optional[str] = Field(None, max_length=150)

class FamiliarCreateSchema(BaseModel):
    nombres: str = Field(..., min_length=2, max_length=250)
    apellidos: str = Field(..., min_length=2, max_length=250)
    dni: str = Field(..., min_length=8, max_length=8)
    telefono: Optional[str] = Field(None, max_length=9)
    email: Optional[str] = Field(None, max_length=150)
    direccion: Optional[str] = Field(None, max_length=300)
    tipo_parentesco: str = Field(..., min_length=2, max_length=50)