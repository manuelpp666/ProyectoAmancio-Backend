from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from decimal import Decimal
from typing import Optional, Literal
from datetime import date, datetime, timedelta
from enum import Enum as PyEnum
# =======================
# 1. TIPOS DE TRÁMITE (Configuración - Admin)
# =======================
class PeriodoAcademicoSchema(str, PyEnum):
    REGULAR = "REGULAR"
    VERANO = "VERANO"
    AMBOS = "AMBOS"


class TipoTramiteBase(BaseModel):
    nombre: str
    costo: Decimal
    requisitos: Optional[str] = None
    alcance: Literal["TODOS", "GRADOS"] = "TODOS"
    grados_permitidos: Optional[str] = None
    activo: bool = True
    periodo_academico: PeriodoAcademicoSchema = PeriodoAcademicoSchema.REGULAR
    # Días que tiene el alumno para pagar el trámite desde que lo solicita
    dias_vencimiento: int = Field(default=15, ge=1, le=365)
    # Impide solicitarlo a quien tenga cuotas vencidas. Por defecto en falso:
    # un trámite que no diga nada se comporta como hasta ahora.
    requiere_pagos_al_dia: bool = False

class TipoTramiteCreate(TipoTramiteBase):
    pass

class TipoTramiteResponse(TipoTramiteBase):
    id_tipo_tramite: int
    model_config = ConfigDict(from_attributes=True)


# =======================
# 2. SOLICITUDES (Uso - Alumno)
# =======================
class SolicitudTramiteBase(BaseModel):
    id_alumno: int
    id_tipo_tramite: int
    comentario_usuario: Optional[str] = None

class SolicitudTramiteCreate(SolicitudTramiteBase):
    pass

class AlumnoSimpleResponse(BaseModel):
    id_alumno: int
    nombres: str
    apellidos: str
    dni: str
    model_config = ConfigDict(from_attributes=True)

class SolicitudTramiteResponse(SolicitudTramiteBase):
    id_solicitud_tramite: int
    fecha_solicitud: datetime
    estado: str
    archivo_adjunto: Optional[str] = None
    respuesta_administrativa: Optional[str] = None
    
    # Opcional: Para mostrar detalles del tipo de trámite en la respuesta
    tipo: Optional[TipoTramiteResponse] = None
    alumno: Optional[AlumnoSimpleResponse]
    model_config = ConfigDict(from_attributes=True)

# --- PAGO ---
class PagoBase(BaseModel):
    id_alumno: int
    id_matricula: Optional[int] = None
    concepto: str = Field(..., min_length=3, max_length=150)
    monto: Decimal = Field(..., ge=0, decimal_places=2)
    mora: Decimal = Field(default=Decimal(0), ge=0, decimal_places=2)
    monto_total: Decimal = Field(..., ge=0, decimal_places=2)

    @model_validator(mode='after')
    def verificar_suma_total(self) -> 'PagoBase':
        if self.monto_total != (self.monto + self.mora):
            raise ValueError("El monto total debe ser la suma del monto y la mora")
        return self

class PagoCreate(PagoBase):
    id_usuario: int # Quien registra (cajero)
    id_solicitud_tramite: Optional[int] = None


# Topes del cobro creado a mano. El importe de una cuota del colegio no pasa de
# unos cientos de soles; un tope alto pero finito frena un cero de más antes de
# que llegue al archivo del banco.
COBRO_MONTO_MAX = Decimal("100000")
COBRO_DIAS_ATRAS = 366       # un vencimiento o un pago de hace más de un año es un error de tecleo
COBRO_DIAS_ADELANTE = 731    # y uno a más de dos años, también


class PagoManualCreate(BaseModel):
    """Cobro creado a mano desde Caja y Recaudación.

    Sirve para dos cosas:
      · una deuda nueva que el apoderado pagará en el banco (ya_pagado=False);
      · un pago que ya se recibió en efectivo (ya_pagado=True), que nace
        cobrado y nunca llega a viajar al BCP.

    Quién lo registra NO viene aquí: sale de la sesión. Antes el formulario
    mandaba `id_usuario` y cualquiera podía firmar el cobro con el de otro.
    El total tampoco: lo calcula el servidor como monto + mora.
    """
    id_alumno: int = Field(..., gt=0)
    id_tipo_pago: Optional[int] = Field(default=None, gt=0)
    concepto: str
    monto: Decimal = Field(..., gt=0, le=COBRO_MONTO_MAX, decimal_places=2)
    mora: Decimal = Field(default=Decimal("0"), ge=0, le=COBRO_MONTO_MAX, decimal_places=2)
    fecha_vencimiento: Optional[date] = None
    ya_pagado: bool = False
    fecha_pago: Optional[date] = None

    @field_validator("concepto", mode="before")
    @classmethod
    def limpiar_concepto(cls, v):
        if not isinstance(v, str):
            raise ValueError("Escribe el concepto del cobro")
        # Un solo espacio entre palabras y en mayúsculas, como el resto de
        # cuotas del sistema: así «pension marzo» y «PENSION  MARZO» son el
        # mismo concepto al buscar duplicados.
        limpio = " ".join(v.split()).upper()
        if any(ord(c) < 32 for c in limpio):
            raise ValueError("El concepto tiene caracteres no válidos")
        if len(limpio) < 3:
            raise ValueError("El concepto debe tener al menos 3 caracteres")
        if len(limpio) > 150:
            raise ValueError("El concepto no puede pasar de 150 caracteres")
        return limpio

    @model_validator(mode="after")
    def revisar_fechas(self) -> "PagoManualCreate":
        hoy = date.today()
        minimo = hoy - timedelta(days=COBRO_DIAS_ATRAS)
        maximo = hoy + timedelta(days=COBRO_DIAS_ADELANTE)

        if not self.ya_pagado:
            # Sin vencimiento la cuota nunca entraría al archivo del banco: el
            # apoderado no la vería y nadie sabría por qué.
            if self.fecha_vencimiento is None:
                raise ValueError("Indica la fecha de vencimiento: sin ella el banco no puede cobrarla")
            # Una fecha de pago en una deuda que aún no se pagó no significa nada.
            self.fecha_pago = None
        else:
            if self.fecha_pago is not None:
                if self.fecha_pago > hoy:
                    raise ValueError("La fecha de pago no puede ser posterior a hoy")
                if self.fecha_pago < minimo:
                    raise ValueError("La fecha de pago es de hace más de un año; revísala")

        if self.fecha_vencimiento is not None and not (minimo <= self.fecha_vencimiento <= maximo):
            raise ValueError("La fecha de vencimiento está fuera de rango (más de un año atrás o más de dos adelante)")
        return self

class PagoResponse(PagoBase):
    id_pago: int
    fecha_vencimiento: Optional[date] = None # <-- CRÍTICO para el cronograma 2025
    fecha_pago: Optional[datetime] = None
    estado: str
    # Datos del alumno para las tablas de caja y recaudación (propiedades del
    # modelo Pago; requieren joinedload(Pago.alumno) en consultas masivas)
    alumno_nombre: Optional[str] = None
    dni_alumno: Optional[str] = None
    codigo_operacion_bcp: Optional[str] = None
    # Incluir el log del banco solo para el Admin (puedes crear un PagoDetalleAdminResponse)
    json_respuesta_banco: Optional[str] = None 
    
    model_config = ConfigDict(from_attributes=True)

# =======================
# 3. INTEGRACIÓN BCP
# =======================
class BCPWebhookPayload(BaseModel):
    id_transaccion_banco: str = Field(..., min_length=5)
    dni_alumno: str = Field(..., pattern=r"^\d{8}$") # Fuerza que sean exactamente 8 dígitos
    monto_pagado: Decimal = Field(..., gt=0)
    fecha_operacion: datetime
    codigo_operacion: str = Field(..., min_length=1)
    canal: str 
    checksum: str = Field(..., min_length=32)

class BCPResponse(BaseModel):
    status: str = "SUCCESS"
    message: str = "Pago procesado correctamente"

class ConsultaDeudaAlumno(BaseModel):
    dni: str
    nombre_alumno: str
    total_pendiente: Decimal
    proximo_vencimiento: Optional[date]

class ActualizacionCostosMasiva(BaseModel):
    mes_inicio: int = Field(..., ge=1, le=12)
    nuevo_monto: Decimal = Field(..., gt=0)
    concepto_filtro: str = "PENSION"
    # Usamos un factory para que por defecto sea el año actual, 
    # pero permita que el Admin elija otro si es necesario.
    id_anio_escolar: str = str(datetime.now().year)

class DictamenSolicitud(BaseModel):
    estado: Literal["APROBADO", "RECHAZADO"]
    respuesta_administrativa: Optional[str] = None

class TipoPagoBase(BaseModel):
    categoria: str = 'OTRO' # Puede ser: 'VACANTE', 'MATRICULA', 'PENSION', 'MODULO', 'RECUPERACION', 'OTRO'
    nombre: str
    costo: Decimal
    fecha_inicio: str
    fecha_vencimiento: str
    mora: Decimal = Decimal('0.00')
    accion_vencimiento: str
    activo: bool = True
    periodo_academico: PeriodoAcademicoSchema = PeriodoAcademicoSchema.REGULAR

    @field_validator('fecha_vencimiento')
    @classmethod
    def validar_fechas(cls, v, info):
        # Para PENSION solo importa el día (DD) de fecha_vencimiento, el mes es irrelevante
        if info.data.get('categoria') == 'PENSION':
            return v
        if 'fecha_inicio' in info.data and v <= info.data['fecha_inicio']:
            raise ValueError('La fecha de vencimiento debe ser posterior a la fecha de inicio.')
        return v

class PagoUpdate(BaseModel):
    concepto: Optional[str] = None
    monto: Optional[Decimal] = None
    mora: Optional[Decimal] = None
    monto_total: Optional[Decimal] = None
    fecha_vencimiento: Optional[date] = None
    estado: Optional[str] = None

    @field_validator("estado")
    @classmethod
    def estado_conocido(cls, v):
        if v is None:
            return v
        limpio = v.strip().upper()
        if limpio not in ("PENDIENTE", "VENCIDO", "PAGADO", "ANULADO"):
            raise ValueError("El estado del pago no es válido")
        return limpio


class PagoGuardadoResponse(PagoResponse):
    """El pago creado o editado, con lo que arrastró cobrarlo (p. ej. las
    pensiones de una matrícula). `aviso`: hay algo que resolver a mano."""
    mensaje: Optional[str] = None
    aviso: bool = False
    anio_cargos: Optional[str] = None


class TipoPagoCreate(TipoPagoBase):
    pass

class TipoPagoResponse(TipoPagoBase):
    id_tipo_pago: int
    model_config = ConfigDict(from_attributes=True)