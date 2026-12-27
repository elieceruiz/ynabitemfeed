# parser_xml.py

import re
import xml.etree.ElementTree as ET


def _parsear_importe(valor, formato_local=False):
    """Interpreta importes UBL y formatos locales como 3.840,00."""
    if valor is None:
        return None

    texto = str(valor).strip().replace(" ", "")
    if not texto:
        return None

    # Si aparecen ambos separadores, el último es el separador decimal.
    if "," in texto and "." in texto:
        if texto.rfind(",") > texto.rfind("."):
            texto = texto.replace(".", "").replace(",", ".")
        else:
            texto = texto.replace(",", "")
    elif "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif formato_local and re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", texto):
        # En notas POS colombianas, 3.840 sin decimales representa 3840.
        texto = texto.replace(".", "")

    try:
        return float(texto)
    except (TypeError, ValueError):
        return None


def limpiar_descripcion_producto(descripcion):
    """
    Elimina una repetición literal consecutiva al final de una descripción.

    Algunos emisores DIAN repiten la descripción comercial después de un
    guion, por ejemplo:
    "Póliza 123 OFERTAS DE PROTECCIÓN - OFERTAS DE PROTECCIÓN".

    Se conserva el texto completo de la primera aparición (incluidos números
    de póliza y referencias) y solo se elimina el último segmento cuando
    coincide con el final del segmento anterior. La comparación ignora
    mayúsculas y espacios repetidos, pero no altera el texto conservado.
    """
    texto = str(descripcion or "").strip()

    while True:
        coincidencia = re.match(
            r"^(?P<prefijo>.*?)(?:\s*[-–—]\s*)(?P<repeticion>[^-–—]+)$",
            texto,
            flags=re.DOTALL,
        )
        if not coincidencia:
            break

        prefijo = coincidencia.group("prefijo").rstrip()
        repeticion = coincidencia.group("repeticion").strip()

        prefijo_normalizado = " ".join(prefijo.split()).casefold()
        repeticion_normalizada = " ".join(repeticion.split()).casefold()

        # Solo quitar el último segmento si ya aparece al final del prefijo.
        # Si no coincide exactamente, se conserva la descripción original.
        if repeticion_normalizada and prefijo_normalizado.endswith(
            repeticion_normalizada
        ):
            texto = prefijo
        else:
            break

    return texto


def leer_factura(xml_file):

    try:
        tree = ET.parse(xml_file)
        root = tree.getroot()
    except ET.ParseError:
        return [], None, None, None


    if "Invoice" in root.tag:
        invoice_root = root
    else:

        descripcion = None

        for node in root.findall(".//{*}Description"):
            texto = node.text
            if texto and "<Invoice" in texto:
                descripcion = texto
                break

        if not descripcion:
            return [], None, None, None

        descripcion = descripcion.strip()
        inicio = descripcion.find("<Invoice")

        if inicio == -1:
            return [], None, None, None

        descripcion = descripcion[inicio:]

        try:
            invoice_root = ET.fromstring(descripcion)
        except ET.ParseError:
            return [], None, None, None


    if invoice_root.find(".//{*}InvoiceLine") is None:
        return [], None, None, None


    fecha = None
    fecha_node = invoice_root.find(".//{*}IssueDate")

    if fecha_node is not None and fecha_node.text:
        fecha = fecha_node.text.strip()


    # IssueTime pertenece a la factura UBL embebida, no al contenedor
    # AttachedDocument ni a la hora de recepción del correo.
    # Se conserva HH:MM:SS y se acepta un sufijo de zona horaria.
    hora_emision = None
    hora_node = invoice_root.find(".//{*}IssueTime")
    if hora_node is not None and hora_node.text:
        coincidencia_hora = re.match(
            r"^(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?",
            hora_node.text.strip(),
        )
        if coincidencia_hora:
            hora, minuto, segundo = coincidencia_hora.groups()
            hora = int(hora)
            minuto = int(minuto)
            segundo = int(segundo or 0)
            if 0 <= hora <= 23 and 0 <= minuto <= 59 and 0 <= segundo <= 59:
                hora_emision = f"{hora:02d}:{minuto:02d}:{segundo:02d}"

    proveedor = "Proveedor desconocido"

    supplier_node = invoice_root.find(".//{*}AccountingSupplierParty//{*}RegistrationName")

    if supplier_node is None:
        supplier_node = invoice_root.find(".//{*}PartyName//{*}Name")

    if supplier_node is not None and supplier_node.text:
        proveedor = supplier_node.text.strip()


    items = []

    for line in invoice_root.findall(".//{*}InvoiceLine"):

        producto = line.find(".//{*}Description")
        cantidad = line.find(".//{*}InvoicedQuantity")

        nombre_producto = "UNKNOWN"

        if producto is not None and producto.text:
            nombre_producto = limpiar_descripcion_producto(producto.text)

        try:
            cantidad_valor = float(cantidad.text)
        except:
            cantidad_valor = 1


        # 1️⃣ POS supermercados (D1, Ara, Éxito): puede venir como 3.840,00.
        precio_node = line.find(".//{*}Note[@languageLocaleID='linea1']")
        precio_valor = (
            _parsear_importe(precio_node.text, formato_local=True)
            if precio_node is not None and precio_node.text
            else None
        )

        # 2️⃣ Si el valor POS falta o no se puede interpretar, usar subtotal DIAN
        # más impuestos de la línea. Un dato malformado no debe bloquear el fallback.
        if precio_valor is None:
            subtotal_node = line.find(".//{*}LineExtensionAmount")
            subtotal = (
                _parsear_importe(subtotal_node.text)
                if subtotal_node is not None and subtotal_node.text
                else None
            )
            tax_node = line.find(".//{*}TaxAmount")
            impuesto = (
                _parsear_importe(tax_node.text)
                if tax_node is not None and tax_node.text
                else 0.0
            )
            if subtotal is not None:
                precio_valor = subtotal + (impuesto or 0.0)

        # 3️⃣ Último fallback: precio unitario declarado por el emisor.
        if precio_valor is None:
            precio_node = line.find(".//{*}PriceAmount")
            precio_valor = (
                _parsear_importe(precio_node.text)
                if precio_node is not None and precio_node.text
                else None
            )

        if precio_valor is None:
            precio_valor = 0.0


        items.append({
            "producto": nombre_producto,
            "precio": precio_valor,
            "cantidad": cantidad_valor,
            "hora": hora_emision,
        })


    total_factura = None

    total_node = invoice_root.find(".//{*}PayableAmount")

    if total_node is not None and total_node.text:
        total_factura = _parsear_importe(total_node.text)


    return items, fecha, proveedor, total_factura