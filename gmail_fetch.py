"""Lectura de adjuntos XML/ZIP desde Gmail (solo lectura)."""
import base64
import io
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def conectar_gmail():
    credentials = Credentials(
        None,
        refresh_token=st.secrets["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=st.secrets["GOOGLE_CLIENT_ID"],
        client_secret=st.secrets["GOOGLE_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


def _decodificar_adjunto(data):
    if not data:
        return b""
    data += "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data.encode("ascii"))


def _recorrer_partes(parts, msg_id, service, archivos):
    for part in parts or []:
        original_name = part.get("filename", "")
        filename = original_name.strip()
        body = part.get("body", {}) or {}

        if filename and filename.casefold().endswith((".xml", ".zip")):
            data = body.get("data")
            if data is None:
                attachment_id = body.get("attachmentId")
                if attachment_id:
                    attachment = (
                        service.users().messages().attachments()
                        .get(userId="me", messageId=msg_id, id=attachment_id)
                        .execute()
                    )
                    data = attachment.get("data")

            if data:
                archivos.append({
                    "filename": filename,
                    "data": _decodificar_adjunto(data),
                    "message_id": msg_id,
                })

        nested = part.get("parts")
        if nested:
            _recorrer_partes(nested, msg_id, service, archivos)


def obtener_adjuntos(service, dias):
    """Recorre todas las páginas de Gmail y descarga adjuntos XML/ZIP."""
    archivos = []
    page_token = None

    while True:
        response = service.users().messages().list(
            userId="me",
            q=f"has:attachment newer_than:{int(dias)}d",
            maxResults=100,
            pageToken=page_token,
        ).execute()

        for message in response.get("messages", []):
            detail = service.users().messages().get(
                userId="me", id=message["id"], format="full"
            ).execute()
            payload = detail.get("payload", {})
            parts = payload.get("parts") or [payload]

            # internalDate de Gmail es el instante de recepción del mensaje
            # (epoch en milisegundos). Se convierte a hora local de Colombia.
            internal_date = detail.get("internalDate")
            received_time = None
            received_date = None
            if internal_date:
                try:
                    received_at = datetime.fromtimestamp(
                        int(internal_date) / 1000,
                        tz=ZoneInfo("America/Bogota"),
                    )
                    received_time = received_at.strftime("%H:%M:%S")
                    received_date = received_at.strftime("%Y-%m-%d")
                except (TypeError, ValueError, OverflowError):
                    received_time = None

            start = len(archivos)
            _recorrer_partes(parts, message["id"], service, archivos)
            for archivo in archivos[start:]:
                archivo["received_time"] = received_time
                archivo["received_date"] = received_date

        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return archivos



def resolver_hora_factura(hora_factura, received_time, received_date, invoice_date):
    """Devuelve la hora a mostrar y su origen sin alterar el dato UBL original.

    La hora del correo solo sirve como referencia secundaria cuando la hora
    UBL falta o es medianoche y la recepción ocurrió en la misma fecha local.
    """
    hora = str(hora_factura or "").strip()
    hora_correo = str(received_time or "").strip()
    if hora in ("", "00:00:00") and hora_correo and received_date == invoice_date:
        return hora_correo, "correo"
    return (hora or None), ("factura" if hora else None)


def extraer_xml(archivo):
    filename = archivo.get("filename", "").casefold()
    data = archivo.get("data", b"")

    if filename.endswith(".xml"):
        return data

    if filename.endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                xml_names = sorted(
                    name for name in archive.namelist()
                    if name.casefold().endswith(".xml") and not name.endswith("/")
                )

                # Un ZIP puede incluir ApplicationResponse, AttachedDocument y
                # otros XML auxiliares. No basta con tomar el primer nombre:
                # validar cada candidato con el parser existente evita entregar
                # a la aplicación un XML que no contiene una factura UBL válida.
                from parser_xml import leer_factura

                for xml_name in xml_names:
                    try:
                        xml_bytes = archive.read(xml_name)
                        items, fecha, proveedor, _ = leer_factura(
                            io.BytesIO(xml_bytes)
                        )
                    except (zipfile.BadZipFile, KeyError, OSError, RuntimeError):
                        continue

                    if items and fecha and proveedor:
                        return xml_bytes

                return None
        except (zipfile.BadZipFile, OSError, KeyError):
            return None

    return None


def buscar_pagos_whoosh(service, dias):
    """Busca confirmaciones de Mercado Pago de WHOOSH sin exigir adjuntos."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    meses = {"enero":1,"febrero":2,"marzo":3,"abril":4,"mayo":5,"junio":6,"julio":7,"agosto":8,"septiembre":9,"octubre":10,"noviembre":11,"diciembre":12}
    def leer_partes(parts):
        textos = []
        for part in parts or []:
            data = (part.get("body") or {}).get("data")
            if data and part.get("mimeType") in ("text/plain", "text/html"):
                textos.append(_decodificar_adjunto(data).decode("utf-8", errors="replace"))
            textos.extend(leer_partes(part.get("parts", [])))
        return " ".join(textos)
    pagos, token = [], None
    while True:
        response = service.users().messages().list(userId="me", q=f"newer_than:{int(dias)}d from:info@mercadopago.com.co WHOOSH", maxResults=100, pageToken=token).execute()
        for message in response.get("messages", []):
            detail = service.users().messages().get(userId="me", id=message["id"], format="full").execute()
            payload = detail.get("payload", {})
            body = re.sub(r"<[^>]+>", " ", leer_partes(payload.get("parts") or [payload]))
            body = re.sub(r"\s+", " ", body)
            if "WHOOSH" not in body.upper() or "Pago aprobado" not in body:
                continue
            amount = re.search(r"Pagaste\s*\$\s*([\d.,]+)", body, re.I)
            operation = re.search(r"N\.?\s*°?\s*de operación\s*([0-9]+)", body, re.I)
            date_time = re.search(r"(\d{1,2}) de ([a-záéíóú]+) a las (\d{1,2}:\d{2})\s*hs", body, re.I)
            if not amount or not operation:
                continue
            try:
                value = float(amount.group(1).replace(".", "").replace(",", "."))
                received = datetime.fromtimestamp(int(detail.get("internalDate", "0"))/1000, tz=ZoneInfo("America/Bogota"))
            except (ValueError, TypeError, OverflowError):
                continue
            date, time = received.date().isoformat(), None
            if date_time and meses.get(date_time.group(2).casefold()):
                try:
                    date = received.replace(month=meses[date_time.group(2).casefold()], day=int(date_time.group(1))).date().isoformat()
                    time = date_time.group(3)
                except ValueError:
                    pass
            pagos.append({"merchant":"WHOOSH CO","amount":value,"date":date,"time":time,"operation_id":operation.group(1),"message_id":message["id"]})
        token = response.get("nextPageToken")
        if not token:
            break
    return pagos
