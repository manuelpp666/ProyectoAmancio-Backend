# -*- coding: utf-8 -*-
"""
Reporte «Lista de deudores»: los datos y el documento de Word.

El Excel se dibuja en finance/router_crep.py (`deudores_excel`). Los dos salen
de `datos()`, para que nunca puedan decir cosas distintas del mismo alumno.
"""
from __future__ import annotations

import datetime as dt
import io
import re
from copy import deepcopy
from decimal import Decimal
from typing import Dict, List, Optional

from sqlalchemy.orm import Session, joinedload

from app.modules.academic.models import AnioEscolar, Grado, Nivel, Seccion
from app.modules.enrollment.models import Matricula
from app.modules.finance import models as fin
from app.modules.users.relacion_familiar.models import RelacionFamiliar

SIN_DEUDAS = "No hay ninguna deuda pendiente: no hay nada que exportar"


def datos(db: Session, anio: Optional[str] = None, limite: Optional[dt.date] = None) -> dict:
    """Quién debe cuotas vencidas a la fecha de corte (por defecto, hoy).

    `anio` solo decide en qué sección sale cada alumno: la deuda es toda la
    vencida, de cualquier año. Si nadie debe nada, las listas salen vacías.
    """
    limite = limite or dt.date.today()

    # 1. Determinar año escolar
    if not anio:
        activo = (db.query(AnioEscolar).filter(AnioEscolar.activo.is_(True))
                  .order_by(AnioEscolar.id_anio_escolar.desc()).first())
        anio = activo.id_anio_escolar if activo else "2026"

    # 2. Secciones del padrón
    filas_mat = (db.query(Matricula.id_alumno, Seccion.nombre.label("seccion"),
                          Grado.nombre.label("grado"), Grado.orden.label("orden_grado"),
                          Nivel.nombre.label("nivel"))
                 .join(Seccion, Seccion.id_seccion == Matricula.id_seccion)
                 .join(Grado, Grado.id_grado == Seccion.id_grado)
                 .join(Nivel, Nivel.id_nivel == Grado.id_nivel)
                 .filter(Matricula.id_anio_escolar == anio).all())

    def _normalizar_aula(grado_str: str, seccion_str: str, nivel_str: str) -> tuple[str, str]:
        if not grado_str or grado_str == "—" or not seccion_str:
            return "SIN AULA (no esta en el padron)", "—"
        m_grado = re.search(r'(\d+)', grado_str)
        num_grado = m_grado.group(1) if m_grado else grado_str
        nivel_clean = "Primaria" if "prim" in (nivel_str or "").lower() else "Secundaria" if "sec" in (nivel_str or "").lower() else (nivel_str or "").title()
        grado_texto = f"{num_grado}° {nivel_clean}"
        aula_nombre = f"{num_grado}° {seccion_str.strip()} {nivel_clean}"
        return aula_nombre, grado_texto

    ubicacion: Dict[int, dict] = {}
    for f in filas_mat:
        aula_nom, grado_txt = _normalizar_aula(f.grado, f.seccion, f.nivel)
        ubicacion[f.id_alumno] = {
            "nivel": f.nivel,
            "grado": grado_txt,
            "seccion": f.seccion,
            "aula": aula_nom,
            "orden_grado": f.orden_grado or 0
        }

    # 3. Apoderados y teléfonos
    relaciones = (
        db.query(RelacionFamiliar)
        .options(joinedload(RelacionFamiliar.familiar))
        .all()
    )
    info_apoderados: Dict[int, dict] = {}
    for rel in relaciones:
        f = rel.familiar
        if not f:
            continue
        id_al = rel.id_alumno
        tel = (f.telefono or "").strip()
        nom = (str(f.apellidos or "") + " " + str(f.nombres or "")).strip()
        if not nom:
            nom = (str(f.nombres or "") + " " + str(f.apellidos or "")).strip()
        if id_al in info_apoderados:
            # «—» es que aún no hay teléfono, no uno al que añadirle otro.
            if tel and info_apoderados[id_al]["telefono"] == "—":
                info_apoderados[id_al]["telefono"] = tel
                info_apoderados[id_al]["apoderado"] = nom
            elif tel and tel not in info_apoderados[id_al]["telefono"]:
                info_apoderados[id_al]["telefono"] += f" / {tel}"
        else:
            info_apoderados[id_al] = {
                "telefono": tel or "—",
                "apoderado": nom or "—"
            }

    # 4. Deuda total acumulada en el año
    todos_los_pagos = (db.query(fin.Pago)
                       .filter(fin.Pago.estado.in_(["PENDIENTE", "VENCIDO"]))
                       .all())
    deuda_total_por_alumno: Dict[int, Decimal] = {}
    for p in todos_los_pagos:
        if not p.id_alumno:
            continue
        m = Decimal(str(p.monto or 0)) + Decimal(str(p.mora or 0))
        deuda_total_por_alumno[p.id_alumno] = deuda_total_por_alumno.get(p.id_alumno, Decimal("0")) + m

    # 5. Cuotas exigibles a la fecha de corte
    q_pagos = (db.query(fin.Pago).options(joinedload(fin.Pago.alumno))
               .filter(fin.Pago.estado.in_(["PENDIENTE", "VENCIDO"]))
               .filter(fin.Pago.fecha_vencimiento <= limite)
               .order_by(fin.Pago.fecha_vencimiento.asc(), fin.Pago.id_pago.asc())
               .all())

    def _categorizar_concepto(concepto_raw: str) -> tuple[str, str]:
        c = (concepto_raw or "").strip()
        c_lower = c.lower()
        meses_map = [
            ("enero", "enero"), ("febrero", "febrero"), ("marzo", "marzo"),
            ("abril", "abril"), ("mayo", "mayo"), ("junio", "junio"),
            ("julio", "julio"), ("agosto", "agosto"), ("septiembre", "septiembre"),
            ("setiembre", "septiembre"), ("octubre", "octubre"), ("noviembre", "noviembre"),
            ("diciembre", "diciembre")
        ]
        for mes_key, mes_norm in meses_map:
            if mes_key in c_lower:
                m_year = re.search(r'\b(20\d\d)\b', c)
                year_str = f" {m_year.group(1)}" if m_year else f" {anio}"
                return f"{mes_norm}{year_str}", "Mes"
        if "módulo" in c_lower or "modulo" in c_lower or "material" in c_lower:
            return c, "Módulo"
        if "matrícula" in c_lower or "matricula" in c_lower:
            return c, "Matrícula"
        return c, "Otro"

    SIN_AULA = {"nivel": "—", "grado": "—", "seccion": "SIN SECCIÓN", "aula": "SIN AULA (no esta en el padron)", "orden_grado": 999}
    deudores_dict: Dict[int, dict] = {}
    detalle_cuotas: List[dict] = []

    for p in q_pagos:
        if not p.alumno:
            continue
        monto = Decimal(str(p.monto or 0))
        mora = Decimal(str(p.mora or 0))
        total = monto + mora
        if total <= Decimal("0"):
            continue

        id_al = p.alumno.id_alumno
        donde = ubicacion.get(id_al, SIN_AULA)
        fam = info_apoderados.get(id_al, {"telefono": "—", "apoderado": "—"})

        per_nombre, per_tipo = _categorizar_concepto(p.concepto)
        venc_str = p.fecha_vencimiento.strftime("%d/%m/%Y") if p.fecha_vencimiento else "—"

        cuota_info = {
            "aula": donde["aula"],
            "grado": donde["grado"],
            "dni": p.alumno.dni or "—",
            "alumno": f"{p.alumno.apellidos or ''} {p.alumno.nombres or ''}".strip(),
            "celular": fam["telefono"],
            "apoderado": fam["apoderado"],
            "periodo": per_nombre,
            "tipo": per_tipo,
            "vencimiento": venc_str,
            "vencimiento_date": p.fecha_vencimiento,
            "monto": float(monto),
            "mora": float(mora),
            "total": float(total),
            "id_pago": p.id_pago,
            "en_json": "SI"
        }
        detalle_cuotas.append(cuota_info)

        d = deudores_dict.setdefault(id_al, {
            "id_alumno": id_al,
            "dni": p.alumno.dni or "—",
            "alumno": f"{p.alumno.apellidos or ''} {p.alumno.nombres or ''}".strip(),
            "apoderado": fam["apoderado"],
            "telefono": fam["telefono"],
            "aula": donde["aula"],
            "grado": donde["grado"],
            "nivel": donde["nivel"],
            "orden_grado": donde["orden_grado"],
            "seccion": donde["seccion"],
            "cuotas": [],
            "meses": [],
            "modulos": []
        })
        d["cuotas"].append(cuota_info)
        if per_tipo == "Mes":
            if per_nombre not in d["meses"]:
                d["meses"].append(per_nombre)
        elif per_tipo in ("Módulo", "Otro"):
            if per_nombre not in d["modulos"]:
                d["modulos"].append(per_nombre)

    # Consolidar deudores
    deudores_lista: List[dict] = []
    for id_al, d in deudores_dict.items():
        if not d["cuotas"]:
            continue
        d["cuotas"].sort(key=lambda c: (c["vencimiento_date"] or dt.date.max, c["periodo"]))
        d["num_cuotas"] = len(d["cuotas"])
        d["deuda"] = sum(c["monto"] for c in d["cuotas"])
        d["mora"] = sum(c["mora"] for c in d["cuotas"])
        d["total"] = d["deuda"] + d["mora"]
        d["vencimiento_antiguo"] = d["cuotas"][0]["vencimiento"] if d["cuotas"] else "—"
        d["deuda_total_alumno"] = float(deuda_total_por_alumno.get(id_al, Decimal(str(d["total"]))))
        d["meses_str"] = ", ".join(d["meses"]) if d["meses"] else "—"
        d["modulos_str"] = ", ".join(d["modulos"]) if d["modulos"] else "—"
        deudores_lista.append(d)

    def _aula_sort_key(aula_name: str) -> tuple:
        a_lower = aula_name.lower()
        if "sin aula" in a_lower:
            return (3, 99, 99, aula_name)
        is_prim = "prim" in a_lower
        nivel_order = 1 if is_prim else 2
        m = re.search(r'(\d+)', aula_name)
        grado_num = int(m.group(1)) if m else 99
        secc_order = 1 if ("amarillo" in a_lower or " a " in a_lower or " a (" in a_lower or a_lower.endswith(" a")) else (2 if ("azul" in a_lower or " b " in a_lower or " b (" in a_lower or a_lower.endswith(" b")) else 3)
        return (nivel_order, grado_num, secc_order, aula_name)

    deudores_lista.sort(key=lambda d: (_aula_sort_key(d["aula"]), d["alumno"]))

    # Agrupar por aula en el orden correcto
    aulas_dict: Dict[str, dict] = {}
    for d in deudores_lista:
        a = aulas_dict.setdefault(d["aula"], {
            "aula": d["aula"],
            "grado": d["grado"],
            "alumnos": []
        })
        a["alumnos"].append(d)

    # Ordenar detalle
    detalle_cuotas.sort(key=lambda c: (_aula_sort_key(c["aula"]), c["alumno"], c["vencimiento_date"] or dt.date.max))

    return {"anio": str(anio).strip(), "deudores": deudores_lista,
            "aulas": aulas_dict, "detalle": detalle_cuotas}


# ---------------------------------------------------------------------------
# Documento de Word
# ---------------------------------------------------------------------------
# Reproduce el que se llevaba a mano en secretaría: una página por sección y una
# tabla sencilla, para imprimirla o seguir anotando encima. MONTO va SIN mora,
# como en ese documento; la mora está en el Excel.
_LETRA = "Times New Roman"
_COLUMNAS = [  # título y ancho, en veinteavos de punto
    ("NOMBRES Y APELLIDOS", 2750), ("DNI", 1060), ("APODERADO", 2320),
    ("NUMERO DE CELULAR", 1500), ("MES QUE DEBE", 2400), ("MONTO", 1000),
]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]
_ORDINAL = {1: "1RO", 2: "2DO", 3: "3ERO", 4: "4TO", 5: "5TO", 6: "6TO"}


def _limpio(valor) -> str:
    """Una sola línea y sin caracteres de control, que Word no admite."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f\ufffe\uffff]", " ", str(valor or "")).split())


def _titulo_seccion(d: dict, anio: str) -> str:
    """«1RO AMARILLO PRIMARIA 2026» en primaria y «1ERO A:» en secundaria."""
    numero = re.search(r"\d+", d["grado"] or "")
    if not numero:
        return f"SIN SECCIÓN EN {anio}"
    n, seccion = int(numero.group(0)), _limpio(d["seccion"]).upper()
    if "sec" in (d["nivel"] or "").lower():
        return f"{'1ERO' if n == 1 else _ORDINAL.get(n, f'{n}°')} {seccion}:"
    return f"{_ORDINAL.get(n, f'{n}°')} {seccion} {_limpio(d['nivel']).upper()} {anio}"


def _que_debe(cuotas: List[dict], anio: str) -> str:
    """«JULIO, MODULOS II, AGOSTO Y SETIEMBRE», en orden y sin repetir.

    El año solo se escribe cuando no es el del reporte: así una deuda vieja no
    se confunde con la de este año.
    """
    def orden(c):
        vence = c["vencimiento_date"] or dt.date.max
        # Los módulos vencen a mitad de mes; van después de la pensión de ese mes.
        return vence.year, vence.month, c["tipo"] != "Mes", c["periodo"]

    partes: List[str] = []
    for c in sorted(cuotas, key=orden):
        texto = re.sub(r"^tr[aá]mite\s*:\s*", "", _limpio(c["periodo"]), flags=re.I)
        texto = " ".join(re.sub(rf"\b{re.escape(anio)}\b", "", texto).split()) or texto
        texto = (texto.upper().replace("SEPTIEMBRE", "SETIEMBRE")
                 .replace("MÓDULO", "MODULO").strip(" -"))
        if texto and texto not in partes:
            partes.append(texto)
    if len(partes) < 2:
        return "".join(partes)
    return f"{', '.join(partes[:-1])} Y {partes[-1]}"


def _soles(monto: float) -> str:
    return f"S/{monto:.0f}" if float(monto).is_integer() else f"S/{monto:.2f}"


def word(rep: dict, hoy: Optional[dt.date] = None) -> io.BytesIO:
    """El reporte en Word, a partir de lo que devuelve `datos()`."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, Twips

    hoy = hoy or dt.date.today()
    anio = rep["anio"]
    doc = Document()
    doc.core_properties.title = f"Lista de deudores {anio}"
    doc.core_properties.author = doc.core_properties.last_modified_by = "I.E.P. Amancio Varona"
    doc.core_properties.comments = ""
    # La plantilla de python-docx es de Word 2007: sin esto abre en «Modo de compatibilidad».
    compat = OxmlElement("w:compat")
    ajuste = OxmlElement("w:compatSetting")
    for clave, valor in (("name", "compatibilityMode"),
                         ("uri", "http://schemas.microsoft.com/office/word"), ("val", "15")):
        ajuste.set(qn(f"w:{clave}"), valor)
    compat.append(ajuste)
    ajustes = doc.settings.element
    previo = ajustes.find(qn("w:compat"))
    if previo is not None:
        ajustes.replace(previo, compat)
    else:
        ajustes.append(compat)

    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = _LETRA, Pt(10)
    normal.element.rPr.rFonts.set(qn("w:cs"), _LETRA)
    normal.paragraph_format.space_after = Pt(0)
    normal.paragraph_format.line_spacing = 1

    hoja = doc.sections[0]  # Carta, como el original
    hoja.page_width, hoja.page_height = Twips(12240), Twips(15840)
    hoja.left_margin = hoja.right_margin = Twips(1701)
    hoja.top_margin, hoja.bottom_margin = Twips(567), Twips(567)

    titulo = doc.add_paragraph()
    titulo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    titulo.paragraph_format.space_after = Pt(8)
    letra = titulo.add_run(f"REPORTE – {hoy.strftime('%d/%m/%Y')}")
    letra.bold = letra.underline = True
    letra.font.size = Pt(20)

    def marca(padre, nombre, **atributos):
        e = OxmlElement(f"w:{nombre}")
        for clave, valor in atributos.items():
            e.set(qn(f"w:{clave}"), str(valor))
        padre.append(e)

    def escribir(fila, textos, negritas):
        propiedades = fila._tr.get_or_add_trPr()
        marca(propiedades, "cantSplit")  # un alumno no se parte entre dos páginas
        for i, (celda, texto) in enumerate(zip(fila._tr.tc_lst, textos)):
            celda.width = Twips(_COLUMNAS[i][1])
            marca(celda.get_or_add_tcPr(), "vAlign", val="center")
            corrida = celda.p_lst[0].add_r()
            corrida.text = texto
            if negritas[i]:
                corrida.get_or_add_rPr().get_or_add_b()

    # Un respiro de 1 pt para que la letra no toque la línea de arriba ni la de abajo.
    margenes = OxmlElement("w:tblCellMar")
    for lado in ("top", "bottom"):
        marca(margenes, lado, w=20, type="dxa")

    for n, aula in enumerate(rep["aulas"].values()):
        alumnos = aula["alumnos"]
        p = doc.add_paragraph()
        p.paragraph_format.page_break_before = n > 0
        p.paragraph_format.keep_with_next = True
        p.paragraph_format.left_indent = Twips(720)
        p.paragraph_format.first_line_indent = Twips(-360)
        p.paragraph_format.tab_stops.add_tab_stop(Twips(720))
        p.paragraph_format.space_after = Pt(6)
        marca(p._p.get_or_add_pPr(), "outlineLvl", val=0)  # para el panel de navegación
        p.add_run(f"-\t{_titulo_seccion(alumnos[0], anio)}").bold = True

        tabla = doc.add_table(rows=len(alumnos) + 1, cols=len(_COLUMNAS))
        tabla.style = "Table Grid"
        tabla.alignment = WD_TABLE_ALIGNMENT.CENTER
        tabla.autofit = False
        tabla._tbl.tblPr.append(deepcopy(margenes))
        for columna, (_, ancho) in zip(tabla.columns, _COLUMNAS):
            columna.width = Twips(ancho)
        filas = list(tabla.rows)
        escribir(filas[0], [c[0] for c in _COLUMNAS], [True] * 6)
        marca(filas[0]._tr.get_or_add_trPr(), "tblHeader")  # se repite si la tabla pasa de página
        for fila, d in zip(filas[1:], alumnos):
            escribir(fila, [
                _limpio(d["alumno"]).upper(), _limpio(d["dni"]), _limpio(d["apoderado"]).upper(),
                _limpio(d["telefono"]), _que_debe(d["cuotas"], anio), _soles(d["deuda"]),
            ], [False] * 5 + [True])

    archivo = io.BytesIO()
    doc.save(archivo)
    archivo.seek(0)
    return archivo
