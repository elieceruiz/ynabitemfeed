"""Importación revisable de viajes Metro desde resúmenes de Cívica."""
import re
import hashlib

import streamlit as st
import base64
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from ynab_api import _a_milliunits, _get, _post

BOGOTA = ZoneInfo("America/Bogota")
CORTE = datetime(2026, 12, 14, 20, 0, tzinfo=BOGOTA)
CORTE_EPOCH_MS = int(CORTE.timestamp() * 1000)
GMAIL_QUERY = 'from:servicioalcliente@civica.com.co subject:"Resumen de movimientos recientes de tu tarjeta" after:2026/12/13'

# Estaciones de las líneas A y B y paradas del Tranvía. Sin cables ni Metroplús.
ESTACIONES = tuple(sorted({
    "Acevedo", "Aguacatala", "Alpujarra", "Ayurá", "Bello", "Caribe", "Cisneros",
    "Estadio", "Exposiciones", "Floresta", "Hospital", "Industriales",
    "Itagüí", "La Estrella", "Madera", "Niquía", "Parque Berrío",
    "Poblado", "Prado", "Sabaneta", "San Antonio", "San Javier",
    "Santa Lucía", "Suramericana", "Tricentenario", "Universidad",
    "San José", "Pabellón del Agua EPM", "Bicentenario", "Buenos Aires",
    "Miraflores", "Loyola", "Alejandro Echavarría", "Oriente",
}, key=str.casefold))


class _Rows(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None


def _amount(text):
    digits = re.sub(r"[^0-9]", "", text or "")
    if not digits:
        raise ValueError("El movimiento no contiene un importe válido.")
    return Decimal(digits)


def _event_datetime(value):
    value = " ".join((value or "").replace("\xa0", " ").split()).lower()
    match = re.fullmatch(
        r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2}):(\d{2})\s*([ap])\.?\s*m\.?",
        value,
    )
    if not match:
        raise ValueError(f"Fecha de viaje no reconocida: {value}")
    day, month, year, hour, minute, second = map(int, match.groups()[:6])
    period = match.group(7)
    hour = hour % 12 + (12 if period == "p" else 0)
    return datetime(year, month, day, hour, minute, second, tzinfo=BOGOTA)


def parsear_movimientos_civica(message):
    """Extrae exclusivamente filas cuyo tipo sea Pago de viaje."""
    internal_date = int(message.get("internalDate") or 0)
    if internal_date < CORTE_EPOCH_MS:
        return []
    payload = message.get("payload", {}) or {}
    headers = {h.get("name", "").casefold(): h.get("value", "")
               for h in payload.get("headers", [])}
    sender = (message.get("sender") or headers.get("from", "")).casefold()
    subject = message.get("subject") or headers.get("subject", "")
    if "servicioalcliente@civica.com.co" not in sender:
        return []
    if "resumen de movimientos recientes de tu tarjeta" not in subject.casefold():
        return []

    html = message.get("htmlBody") or message.get("body") or ""

    def collect_html(part):
        body = part.get("body", {}) or {}
        data = body.get("data")
        chunks = []
        if data and part.get("mimeType", "").casefold() == "text/html":
            data += "=" * (-len(data) % 4)
            chunks.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="replace"))
        for child in part.get("parts", []) or []:
            chunks.extend(collect_html(child))
        return chunks

    if not html:
        html = "\\n".join(collect_html(payload))
    parser = _Rows()
    parser.feed(html)
    results = []
    for cells in parser.rows:
        if len(cells) < 4 or cells[2].strip().casefold() != "pago de viaje":
            continue
        when = _event_datetime(cells[0])
        if when < CORTE:
            continue
        amount = _amount(cells[3])
        results.append({
            "message_id": message.get("id"),
            "event_id": f"{message.get('id')}:{when.isoformat()}:{amount}",
            "date": when.date().isoformat(),
            "time": when.strftime("%H:%M:%S"),
            "received_at": when.isoformat(),
            "local": cells[1],
            "amount": amount,
        })
    return results


def buscar_viajes_metro(service):
    trips, page_token = [], None
    while True:
        response = service.users().messages().list(
            userId="me", q=GMAIL_QUERY, maxResults=100, pageToken=page_token
        ).execute()
        for item in response.get("messages", []):
            detail = service.users().messages().get(
                userId="me", id=item["id"], format="full"
            ).execute()
            trips.extend(parsear_movimientos_civica(detail))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    unique = {trip["event_id"]: trip for trip in trips}
    return sorted(unique.values(), key=lambda x: (x["received_at"], x["event_id"]))


@st.cache_data(ttl=60, show_spinner=False)
def _transacciones_civica_cacheadas(budget_id, account_id, since_date, token_fingerprint):
    """Reduce consultas repetidas a YNAB durante los reruns de Streamlit."""
    return _get(
        f"/budgets/{budget_id}/accounts/{account_id}/transactions",
        params={"since_date": since_date},
    )


def viajes_ynab_existentes(budget_id, account_id, trip, force_refresh=False):
    """Busca en Cívica por fecha, importe y hora; nunca crea ni modifica."""
    if force_refresh:
        data = _get(
            f"/budgets/{budget_id}/accounts/{account_id}/transactions",
            params={"since_date": trip["date"]},
        )
    else:
        token_fingerprint = hashlib.sha256(
            str(st.secrets["YNAB_TOKEN"]).encode("utf-8")
        ).hexdigest()
        data = _transacciones_civica_cacheadas(
            budget_id, account_id, trip["date"], token_fingerprint
        )
    expected = _a_milliunits(trip["amount"])
    time_pattern = re.compile(rf"\({re.escape(trip['time'])}\)\s*$")
    return [
        tx for tx in data.get("transactions", [])
        if not tx.get("deleted", False)
        and tx.get("date") == trip["date"]
        and tx.get("amount") == expected
        and time_pattern.search((tx.get("memo") or "").strip())
    ]


def crear_viaje_metro(budget_id, account_id, category_id, trip, origin, destination):
    if origin not in ESTACIONES or destination not in ESTACIONES:
        raise ValueError("Selecciona estaciones válidas del Metro o Tranvía.")
    if origin == destination:
        raise ValueError("El origen y el destino deben ser diferentes.")
    memo = f"{origin.upper()} A {destination.upper()} ({trip['time']})"
    created = _post(
        f"/budgets/{budget_id}/transactions",
        {"transaction": {
            "account_id": account_id,
            "date": trip["date"],
            "amount": _a_milliunits(trip["amount"]),
            "payee_name": "Metro de Medellín",
            "category_id": category_id,
            "memo": memo,
            "cleared": "cleared",
            "approved": True,
            "flag_color": "green",
        }},
    )
    transaction = created.get("transaction")
    if not transaction:
        raise RuntimeError("YNAB no confirmó la creación del viaje.")
    return transaction
