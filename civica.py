"""Importación aislada de recargas Nequi → Cívica desde Gmail."""
import base64
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from ynab_api import _a_milliunits, _get, _post

BOGOTA = ZoneInfo("America/Bogota")
CORTE_LOCAL = datetime(2026, 12, 14, 15, 0, 0, tzinfo=BOGOTA)
CORTE_EPOCH_MS = int(CORTE_LOCAL.timestamp() * 1000)
GMAIL_QUERY = "from:somos@nequi.com.co after:2026/12/14"


def _decode_body(data):
    if not data:
        return ""
    data += "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8", errors="replace")


def _plain_text(payload):
    chunks = []

    def walk(part):
        mime = part.get("mimeType", "")
        body = part.get("body", {}) or {}
        if mime == "text/plain" and body.get("data"):
            chunks.append(_decode_body(body["data"]))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload or {})
    if chunks:
        return "\n".join(chunks)
    return _decode_body((payload or {}).get("body", {}).get("data", ""))


def _parse_cop(value):
    raw = str(value or "").strip().replace("$", "").replace(" ", "")
    if not raw:
        raise ValueError("El correo no contiene un importe.")
    # Los correos Nequi expresan COP con punto de miles y coma decimal.
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    else:
        raw = raw.replace(".", "")
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("El importe del correo no es válido.") from exc
    if amount <= 0 or amount != amount.to_integral_value():
        raise ValueError("El importe de la recarga debe ser un COP entero positivo.")
    return amount


def parsear_correo_civica(message):
    """Devuelve una recarga validada o None; la hora/fecha salen de internalDate."""
    internal_date = message.get("internalDate")
    if not internal_date or int(internal_date) <= CORTE_EPOCH_MS:
        return None

    payload = message.get("payload", {}) or {}
    headers = {
        item.get("name", "").casefold(): item.get("value", "")
        for item in payload.get("headers", []) or []
    }
    subject = message.get("subject") or headers.get("subject", "")
    sender = message.get("sender") or headers.get("from", "")
    body = _plain_text(payload)
    text = f"{subject}\n{body}".casefold()

    if "somos@nequi.com.co" not in sender.casefold():
        return None
    if "recarga" not in text or "cívica" not in text and "civica" not in text:
        return None
    if "exitoso" not in text:
        return None

    amount_match = re.search(
        r"(?:valor|recarga[^\n]{0,100}?por)\s*:?\s*\$?\s*([\d.,]+)",
        body,
        flags=re.IGNORECASE,
    )
    if not amount_match:
        raise ValueError("No se pudo extraer el importe de la recarga Cívica.")
    amount = _parse_cop(amount_match.group(1))

    received = datetime.fromtimestamp(int(internal_date) / 1000, tz=timezone.utc).astimezone(BOGOTA)
    return {
        "message_id": message.get("id"),
        "amount": amount,
        "date": received.date().isoformat(),
        "received_time": received.strftime("%H:%M"),
        "memo": f"NEQUI A CÍVICA ({received.strftime('%H:%M')})",
        "received_at": received.isoformat(),
        "subject": subject,
        "body": body,
    }


def buscar_recargas_civica(service):
    """Busca solo mensajes posteriores al corte; el filtro exacto usa internalDate."""
    messages = []
    page_token = None
    while True:
        response = service.users().messages().list(
            userId="me", q=GMAIL_QUERY, maxResults=100, pageToken=page_token
        ).execute()
        for item in response.get("messages", []):
            detail = service.users().messages().get(
                userId="me", id=item["id"], format="full"
            ).execute()
            parsed = parsear_correo_civica(detail)
            if parsed:
                messages.append(parsed)
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return sorted(messages, key=lambda item: (item["received_at"], item["message_id"] or ""))


def resolver_cuentas_transferencia(accounts):
    """Resuelve las dos cuentas por nombre exacto, sin asumir posiciones."""
    def find(name):
        matches = [
            account for account in accounts
            if not account.get("deleted", False)
            and account.get("name", "").strip().casefold() == name.casefold()
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"Se necesita exactamente una cuenta activa llamada {name!r} en YNAB."
            )
        return matches[0]

    source = find("Nequi")
    destination = find("Cívica")
    if source["id"] == destination["id"]:
        raise RuntimeError("Nequi y Cívica no pueden ser la misma cuenta.")
    return source, destination


def transferencia_civica_existente(budget_id, source_id, destination_id, recarga):
    data = _get(
        f"/budgets/{budget_id}/accounts/{source_id}/transactions",
        params={"since_date": recarga["date"]},
    )
    expected_amount = _a_milliunits(recarga["amount"])
    for transaction in data.get("transactions", []):
        if (
            transaction.get("transfer_account_id") == destination_id
            and transaction.get("date") == recarga["date"]
            and transaction.get("amount") == expected_amount
            and transaction.get("memo") == recarga["memo"]
        ):
            return transaction
    return None


def crear_transferencia_civica(budget_id, source_id, destination_id, recarga):
    """Crea una transferencia vinculada; YNAB genera el movimiento espejo."""
    if not all((budget_id, source_id, destination_id)):
        raise ValueError("Falta el presupuesto o alguna de las cuentas.")
    if source_id == destination_id:
        raise ValueError("La cuenta de origen y destino deben ser diferentes.")

    data = _post(
        f"/budgets/{budget_id}/transactions",
        {"transaction": {
            "account_id": source_id,
            "transfer_account_id": destination_id,
            "date": recarga["date"],
            "amount": _a_milliunits(recarga["amount"]),
            "memo": recarga["memo"],
            "cleared": "cleared",
            "flag_color": "green",
        }},
    )
    return data.get("transaction")
