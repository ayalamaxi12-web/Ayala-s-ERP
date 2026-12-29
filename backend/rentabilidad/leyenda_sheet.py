"""Leyenda de columnas del Sheet «Historial Automatizaciones»: pestaña NUEVA «Leyenda de columnas» y notas en las celdas de encabezado de la pestaña de ventas.

Solo notas y una pestaña nueva: NO se renombra, mueve ni escribe ningún encabezado ni valor de la pestaña de ventas (n8n y el ERP leen por nombre). Las notas empiezan con «[ERP]»; si un encabezado ya tiene una nota que no
es nuestra, no se pisa (queda en el informe). Idempotente: aplicar de nuevo actualiza la pestaña de leyenda y las notas «[ERP]`.

Cada columna del reporte (`export_ventas_ecom.COLUMNAS`) tiene su fila en `LEYENDA`: un test falla si se agrega una columna sin documentarla.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException

from .calculators import CORTE_CARGOS_SIN_IVA
from .export_ventas_ecom import COLUMNAS

router = APIRouter(prefix="/leyenda-sheet", tags=["leyenda-sheet"])
PESTANA = "Leyenda de columnas"
MARCA = "[ERP] "
CAB = ("Columna", "Letra", "Con o sin IVA", "Origen", "Entra al Neto", "Nota")

# título -> (con/sin IVA, origen, entra al Neto, nota)
LEYENDA: dict[str, tuple[str, str, str, str]] = {
    "Numero Orden": ("—", "Ecom (customOrderId)", "No", "Clave de la fila: el ERP y n8n buscan por este nombre."),
    "Sku's Vendidos": ("—", "Ecom (SKU de la variante; si no, del producto)", "No", "Puede traer varios SKU separados por coma."),
    "FechaCreacionVenta": ("—", "Ecom", "No", f"Define el criterio de cargos: desde {CORTE_CARGOS_SIN_IVA.strftime('%d/%m/%Y')} comisión y envío sin IVA (o por la marca del ERP si se reexpresó)."),
    "EstadoVenta": ("—", "Ecom", "No", "Informativa."),
    "FechaPago": ("—", "Ecom", "No", "Informativa."),
    "EstadoPago": ("—", "Ecom", "Sí, define si la orden cuenta", "Solo «Cobrado» y «Cobro Parcial» cuentan para facturación y rentabilidad; Reembolsado, En Mediación y Sin Cobro quedan excluidas."),
    "Costo Sin Iva": ("Sin IVA (USD)", "Ecom: costo de la variante × cantidad", "Sí, vía Costo Total", "Costo 0 = no se encontró el costo del SKU: la rentabilidad de esa fila no es confiable."),
    "IVA A Favor": ("—", "Sin dato", "No", "Vacía A PROPÓSITO (regla P-02: informativa, pendiente de definición). No es un error."),
    "Canal De Venta": ("—", "Ecom", "No", "«mp_external_reference» = pago de Mercado Pago sin venta de ML vinculada."),
    "Usuario Integracion": ("—", "Ecom", "No", "Define la cuenta ML: GLOBALELECTRONICSGROUP = IT, GLOBALELECTRONICSARG = MT (igualdad exacta); MERCADOECOMSA = sin vincular."),
    "Medio De Cobro": ("—", "Ecom", "No", "Informativa."),
    "Entrega/Envio": ("—", "Ecom", "No", "Informativa."),
    "Comision Venta": ("CON IVA", "Ecom (lo que informa ML / MP / Frávega)", "Solo en Mercado Libre IT / MT: dividida por 1,21", "SUPUESTO PENDIENTE DE CONFIRMAR (Maxx): que Ecom trae la comisión de ML con IVA incluido. Frávega NO se divide: su liquidación trae comisión y fee logístico netos. Web, Megatone, OnCity y el resto, sin dividir hasta verificar. Entra al Neto sin IVA (ver «Comision Venta SIN IVA»)."),
    "Comision Cobro": ("—", "Ecom", "No", "Siempre 0; no participa del cálculo."),
    "Costo Envio": ("CON IVA", "ERP: cargo de envío en MP / tarifa; Full y Flex (self_service) = 0", "Solo en Mercado Libre IT / MT: dividido por 1,21", "SUPUESTO PENDIENTE DE CONFIRMAR (Maxx): que Ecom trae el envío de ML con IVA. Frávega (fee logístico) y los demás canales no se dividen. Entra al Neto sin IVA (ver «Costo Envio SIN IVA»). Flex = 0 (ML no lo cobra)."),
    "Impuestos (retenciones)": ("Como viene", "Ecom (informado)", "No", "Se muestra pero NO se descuenta: el Neto descuenta IIBB 5 % calculado (columna IIBB), no estas retenciones."),
    "Precio SIN IVA": ("SIN IVA", "Ecom (subtotal sin impuestos); no se recalcula", "Sí, es la base", "El Neto parte de este precio. El % de rentabilidad es sobre este precio."),
    "Total Impuestos": ("IVA contenido", "Ecom, o Precio Final − Precio SIN IVA", "No", "Informativa: IVA incluido en el precio."),
    "Costo por Operacion Ecom": ("Tal cual (sin dividir)", "Parámetro del ERP: $149,12 por orden", "Sí", "Decisión de Maxx: queda tal cual, sin sacarle IVA, hasta confirmar si el monto lleva IVA. Muestra el valor vigente, no necesariamente el de la fecha de la orden."),
    "imp ch": ("Sobre precio CON IVA", "ERP: Precio Final × 1,2 %", "Sí", "Decisión de Maxx: 1,2 % sobre el precio con IVA y no se le saca IVA al impuesto. PENDIENTE: confirmación de Leandro sobre la base (con o sin IVA)."),
    "IIBB": ("Sobre precio SIN IVA", "ERP: Precio SIN IVA × 5 %", "Sí", "Percepciones/retenciones 5 % sobre el precio sin IVA; no lleva IVA."),
    "Precio Final": ("CON IVA", "Ecom", "No directo", "Es la base del impuesto al cheque y de la facturación."),
    "Dif IVA": ("—", "Sin dato", "No", "Vacía a propósito (P-02)."),
    "Cash": ("—", "Sin dato", "No", "Vacía a propósito (P-02)."),
    "Utilidad Venta": ("—", "Sin dato", "No", "Vacía a propósito (P-02)."),
    "Utilidad Costo": ("—", "Sin dato", "No", "Vacía a propósito (P-02)."),
    "Neto": ("SIN IVA", "ERP: Precio SIN IVA − comisión sin IVA − envío sin IVA − imp ch − IIBB − Costo por Operacion", "Es el resultado", "Neto = Q − Comision SIN IVA − Costo Envio SIN IVA − imp ch − IIBB − Costo por Operacion Ecom."),
    "Costo Total": ("SIN IVA (ARS)", "ERP: Costo Sin Iva × TC", "Se resta de la Rentabilidad", "Rentabilidad = Neto − Costo Total."),
    "Rentabilidad": ("SIN IVA", "ERP: Neto − Costo Total", "Es el resultado", "Resultado de la orden. Las órdenes excluidas no cuentan."),
    "PM": ("—", "Lookup por SKU", "No", "Clasificación."),
    "Subcategoria": ("—", "Lookup por SKU", "No", "Clasificación."),
    "Rentabilidad USD": ("SIN IVA", "ERP: Rentabilidad / TC", "No (derivada)", "Derivada."),
    "Facturacion USD": ("CON IVA", "ERP: Precio Final / TC", "No (derivada)", "Derivada."),
    "Responsable De Ventas": ("—", "Sin dato", "No", "Vacía en el período vigente."),
    "Categoria": ("—", "Lookup por SKU", "No", "Clasificación."),
    "Subcategoria2": ("—", "Lookup por SKU", "No", "Clasificación."),
    "Periodo": ("—", "Etiqueta manual", "No", "Etiqueta."),
    "Semana": ("—", "Etiqueta manual", "No", "Etiqueta."),
    "Sku Negativo": ("—", "Lista curada a mano", "No", "Bandera de gestión."),
    "TC": ("—", "Ecom (tipo de cambio de la orden)", "Sí, vía Costo Total", "Convierte el costo en USD a pesos."),
    "Vinculacion": ("—", "Lookup por número de orden", "No", "Por defecto «OK»."),
    "IVA": ("Factor del SKU", "Catálogo (1,21 / 1,105)", "No", "Solo se usa en «Facturacion +IVA»."),
    "Facturacion +IVA": ("CON IVA", "ERP: Precio Final × IVA del SKU", "No", "Informativa."),
    "Stock": ("—", "Lookup", "No", "Informativa."),
    "Ventas 30 Dias": ("—", "Lookup", "No", "Informativa."),
    "Dias de Stock": ("—", "Lookup", "No", "Informativa."),
    "Precio De Venta": ("—", "Columna rota de la planilla", "No", "Siempre 0 (O-04)."),
    "Rentabilidad Real": ("—", "Lookup del margen objetivo", "No", "Informativa."),
    "% Rentabilidad": ("Sobre precio SIN IVA", "ERP: Rentabilidad / Precio SIN IVA", "No (derivada)", "Margen sobre el precio sin IVA."),
    "Comision Venta SIN IVA": ("SIN IVA", "ERP: Comision Venta ÷ 1,21 en Mercado Libre IT / MT, Web (Woocommerce) y MERCADOECOMSA (desde el corte o si se reexpresó); en los demás canales y antes del corte, igual a Comision Venta", "Sí", "Es lo que realmente entra en el Neto. Mirá «Criterio de cargos» para saber si ya está sin IVA."),
    "Costo Envio SIN IVA": ("SIN IVA", "ERP: Costo Envio ÷ 1,21 en Mercado Libre IT / MT, Web (Woocommerce) y MERCADOECOMSA (desde el corte o si se reexpresó); en los demás canales y antes del corte, igual a Costo Envio", "Sí", "Es lo que realmente entra en el Neto."),
    "IVA de cargos recuperable": ("IVA", "ERP: (comisión + envío) − (comisión + envío) ÷ 1,21", "No", "IVA de los cargos de la plataforma (crédito fiscal). 0 si la fila tiene el criterio viejo."),
    "Criterio de cargos": ("—", "ERP", "No", "«sin IVA (÷ 1,21)», «como trae Ecom (anterior al 18/11/2026)» o «como trae Ecom (sin dividir: ÷ 1,21 en Mercado Libre IT y MT, Web y MERCADOECOMSA)»: dice con qué criterio se calculó esa fila."),
}
PENDIENTES = (
    "CRITERIO DE IVA (resumen)",
    "Precio sin IVA · comisión de ML y envío cobrado por ML sin IVA (÷ 1,21) · costo del producto sin IVA · impuesto al cheque 1,2 % sobre el precio CON IVA (sin sacarle IVA) · IIBB 5 % sobre el precio sin IVA · costo por operación de Ecom tal cual.",
    "PENDIENTE (Maxx): confirmar que Ecom trae comisión y envío con IVA incluido (todo el criterio descansa en eso).",
    "PENDIENTE (Leandro): confirmar si el impuesto al cheque se calcula sobre el precio con o sin IVA. Hoy: con IVA (decisión de Maxx).",
    "PENDIENTE: confirmar si los $149,12 de Costo por Operacion Ecom llevan IVA. Hoy: tal cual.",
    "«IVA A Favor» y otras columnas informativas están vacías a propósito (regla P-02).",
)


def letra(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def nota_de(titulo: str) -> str:
    iva, origen, entra, nota = LEYENDA[titulo]
    return f"{MARCA}{titulo}\nIVA: {iva}\nOrigen: {origen}\nEntra al Neto: {entra}\n{nota}\n(Detalle: pestaña «{PESTANA}»)"


def filas_leyenda(encabezados: list[str]) -> list[list[str]]:
    """Filas de la pestaña: una por cada columna de la hoja que conocemos (en el orden real de la hoja), después las columnas del reporte que la hoja no tiene, y los criterios/pendientes."""
    rows: list[list[str]] = [list(CAB)]
    for i, t in enumerate(encabezados, start=1):
        if t in LEYENDA:
            iva, origen, entra, nota = LEYENDA[t]
            rows.append([t, letra(i), iva, origen, entra, nota])
    rows.append([])
    rows += [[t] for t in PENDIENTES]
    return rows


def planear(hoja) -> dict:
    """SOLO LECTURA: qué se escribiría."""
    cab = list(hoja.encabezados)
    sin_leyenda = [t for t in cab if t and t not in LEYENDA]
    sin_columna = [t for t in LEYENDA if t not in cab]
    return {"pestana_ventas": hoja.titulo, "pestana_leyenda": PESTANA, "columnas_con_nota": [t for t in cab if t in LEYENDA], "columnas_sin_leyenda": sin_leyenda,
            "columnas_de_la_leyenda_que_la_hoja_no_tiene": sin_columna, "filas_de_la_leyenda": len(filas_leyenda(cab)) - 1, "nota": "Solo se crea/actualiza la pestaña de leyenda y se ponen notas en encabezados: no se escribe ningún valor ni encabezado."}


def _notas_existentes(hoja) -> dict[int, str]:
    """{columna (1..n): nota actual} de la fila 1."""
    sh = hoja.ws.spreadsheet
    r = sh.fetch_sheet_metadata({"includeGridData": True, "ranges": [f"'{hoja.ws.title}'!1:1"], "fields": "sheets(properties(sheetId),data(rowData(values(note))))"})
    out: dict[int, str] = {}
    for s in r.get("sheets", []):
        if s["properties"]["sheetId"] != hoja.ws.id:
            continue
        for d in s.get("data", []):
            for rd in d.get("rowData", []):
                for i, c in enumerate(rd.get("values", []), start=1):
                    if c.get("note"):
                        out[i] = c["note"]
    return out


def aplicar(hoja) -> dict:
    """Crea (si falta) y escribe la pestaña de leyenda y pone las notas «[ERP]» en los encabezados que conocemos. No toca valores ni encabezados."""
    cab = list(hoja.encabezados)
    sh = hoja.ws.spreadsheet
    try:
        wl = sh.worksheet(PESTANA)
        creada = False
    except Exception:  # noqa: BLE001 -- gspread.WorksheetNotFound
        wl = sh.add_worksheet(title=PESTANA, rows=100, cols=len(CAB))
        creada = True
    rows = filas_leyenda(cab)
    wl.clear()
    wl.update(values=rows, range_name="A1", value_input_option="RAW")
    existentes = _notas_existentes(hoja)
    pedidos, salteadas, puestas = [], [], 0
    for i, t in enumerate(cab, start=1):
        if t not in LEYENDA:
            continue
        previa = existentes.get(i)
        if previa and not previa.startswith(MARCA):
            salteadas.append(t)
            continue
        pedidos.append({"updateCells": {"rows": [{"values": [{"note": nota_de(t)}]}], "fields": "note", "range": {"sheetId": hoja.ws.id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": i - 1, "endColumnIndex": i}}})
        puestas += 1
    for k in range(0, len(pedidos), 50):
        sh.batch_update({"requests": pedidos[k:k + 50]})
    return {"pestana_creada": creada, "filas_escritas": len(rows), "notas_puestas": puestas, "notas_ajenas_no_pisadas": salteadas}


@router.get("/simular")
def ep_simular() -> dict:
    """Solo lectura: qué pestaña y qué notas se escribirían."""
    from . import correccion_costo_cero as CC
    return planear(CC._hoja())


@router.post("/aplicar")
def ep_aplicar() -> dict:
    from . import correccion_costo_cero as CC
    b = CC.bloqueos(CC._agregar_corriendo)
    if b:
        raise HTTPException(409, "No se puede aplicar ahora: " + "; ".join(b) + ".")
    return aplicar(CC._hoja())
