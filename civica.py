"""Importación aislada de recargas Nequi → Cívica desde Gmail."""
import base64
import re
from html.parser import HTMLParser
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from ynab_api import _a_milliunits, _delete, _get, _post, _put

BOGOTA = ZoneInfo("America/Bogota")
CORTE_LOCAL = datetime(2026, 12, 14, 15, 0, 0, tzinfo=BOGOTA)
CORTE_EPOCH_MS = int(CORTE_LOCAL.timestamp() * 1000)
GMAIL_QUERY = "from:somos@nequi.com.co after:2026/12/14"


def _decode_body(data):
    if not data:
        return ""
    data += "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8", errors="replace")


class _HTMLTextExtractor(HTMLParser):
    BLOCK_TAGS = {
        "address", "article", "br", "div", "footer", "h1", "h2", "h3",
        "header", "li", "p", "section", "table", "tr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.casefold() in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.casefold() in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if data and data.strip():
            self.parts.append(data.strip())

    def get_text(self):
        return re.sub(r"\n[ \t]*\n+", "\n", "".join(self.parts)).strip()


def _plain_text(payload):
    plain_chunks = []
    html_chunks = []

    def walk(part):
        mime = part.get("mimeType", "").casefold()
        body = part.get("body", {}) or {}
        data = body.get("data")
        if data and mime == "text/plain":
            plain_chunks.append(_decode_body(data))
        elif data and mime == "text/html":
            html_chunks.append(_decode_body(data))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload or {})
    if plain_chunks:
        return "\n".join(plain_chunks)
    if html_chunks:
        extractor = _HTMLTextExtractor()
        for html in html_chunks:
            extractor.feed(html)
        return extractor.get_text()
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
    if not internal_date or int(internal_date) < CORTE_EPOCH_MS:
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


def transferencia_civica_existente(
    budget_id, source_id, destination_id, recarga, destination_transfer_payee_id=None
):
    # A stale mirror can hide a transfer that already exists in YNAB. Fail closed:
    # never offer a second transfer while the mirror is outside its freshness window.
    _assert_ynab_mirror_fresh(budget_id)
    data = _get(
        f"/budgets/{budget_id}/accounts/{source_id}/transactions",
        params={"since_date": recarga["date"]},
    )
    expected_amount = _a_milliunits(recarga["amount"])
    for transaction in data.get("transactions", []):
        if transaction.get("deleted", False):
            continue
        same_destination = (
            transaction.get("transfer_account_id") == destination_id
            or (
                destination_transfer_payee_id
                and transaction.get("payee_id") == destination_transfer_payee_id
            )
        )
        if (
            same_destination
            and transaction.get("date") == recarga["date"]
            and transaction.get("amount") == expected_amount
            and (transaction.get("memo") or "").strip() == recarga["memo"].strip()
        ):
            return transaction
    return None


def crear_transferencia_civica(budget_id, source_id, destination_id, transfer_payee_id, recarga):
    """Crea una transferencia vinculada; YNAB genera el movimiento espejo."""
    if not all((budget_id, source_id, destination_id, transfer_payee_id)):
        raise ValueError("Falta el presupuesto o alguna de las cuentas.")
    if source_id == destination_id:
        raise ValueError("La cuenta de origen y destino deben ser diferentes.")

    data = _post(
        f"/budgets/{budget_id}/transactions",
        {"transaction": {
            "account_id": source_id,
            "payee_id": transfer_payee_id,
            "date": recarga["date"],
            "amount": _a_milliunits(recarga["amount"]),
            "memo": recarga["memo"],
            "cleared": "cleared",
            "approved": True,
            "flag_color": "green",
        }},
    )
    return data.get("transaction")


def _assert_ynab_mirror_fresh(budget_id):
    from ynab_mirror import assert_mirror_fresh
    return assert_mirror_fresh(budget_id)


def conciliar_recarga_civica(budget_id, cuenta_nequi, cuenta_civica, recarga):
    """Convierte el débito bancario importado en transferencia o crea la transferencia si aún no llegó."""
    _assert_ynab_mirror_fresh(budget_id)
    source_id = cuenta_nequi["id"]
    destination_id = cuenta_civica["id"]
    transfer_payee_id = cuenta_civica.get("transfer_payee_id")
    if not transfer_payee_id:
        raise RuntimeError(
            "YNAB no devolvió transfer_payee_id para la cuenta Cívica; "
            "no se modificó ninguna transacción."
        )

    def account_transactions(account_id):
        response = _get(
            f"/budgets/{budget_id}/accounts/{account_id}/transactions",
            params={"since_date": recarga["date"]},
        )
        return [
            tx for tx in response.get("transactions", [])
            if not tx.get("deleted", False)
            and tx.get("date") == recarga["date"]
        ]

    source_transactions = account_transactions(source_id)
    destination_transactions = account_transactions(destination_id)
    expected_source_amount = _a_milliunits(recarga["amount"])
    expected_destination_amount = -expected_source_amount

    linked_source = [
        tx for tx in source_transactions
        if tx.get("amount") == expected_source_amount
        and tx.get("transfer_account_id") == destination_id
        and (tx.get("memo") or "").strip() == recarga["memo"]
    ]
    linked_destination = [
        tx for tx in destination_transactions
        if tx.get("amount") == expected_destination_amount
        and tx.get("transfer_account_id") == source_id
        and (tx.get("memo") or "").strip() == recarga["memo"]
    ]

    if len(linked_source) > 1 or len(linked_destination) > 1:
        raise RuntimeError(
            "Hay varias partes de transferencia para esta recarga. "
            "No se modificó ninguna."
        )

    if linked_source and linked_destination:
        source_tx = linked_source[0]
        destination_tx = linked_destination[0]
        if (
            source_tx.get("transfer_transaction_id") == destination_tx.get("id")
            and destination_tx.get("transfer_transaction_id") == source_tx.get("id")
        ):
            return {"status": "already_linked", "transaction": source_tx}
        raise RuntimeError(
            "YNAB muestra ambas partes de la transferencia, pero sus vínculos no coinciden. "
            "No se modificó ninguna para evitar duplicados."
        )

    # Si el ID de la contraparte todavía existe, no asumir que fue borrada:
    # pudo editarse su memo o importe. En ese caso, detenerse sin tocarla.
    if linked_source:
        counterpart_id = linked_source[0].get("transfer_transaction_id")
        if counterpart_id and any(tx.get("id") == counterpart_id for tx in destination_transactions):
            raise RuntimeError(
                "La contraparte de Cívica existe, pero sus datos no coinciden con el recibo. "
                "No se modificó ninguna transacción."
            )
    if linked_destination:
        counterpart_id = linked_destination[0].get("transfer_transaction_id")
        if counterpart_id and any(tx.get("id") == counterpart_id for tx in source_transactions):
            raise RuntimeError(
                "La contraparte de Nequi existe, pero sus datos no coinciden con el recibo. "
                "No se modificó ninguna transacción."
            )

    # Si solo queda una mitad, el enlace está roto. Eliminar únicamente esa
    # mitad exacta y comprobar que desapareció antes de reconstruir la pareja.
    orphan = linked_source[0] if linked_source else (
        linked_destination[0] if linked_destination else None
    )
    if orphan:
        orphan_account_id = source_id if linked_source else destination_id
        _delete(f"/budgets/{budget_id}/transactions/{orphan['id']}")
        remaining = account_transactions(orphan_account_id)
        if any(tx.get("id") == orphan["id"] for tx in remaining):
            raise RuntimeError(
                "YNAB no confirmó la eliminación de la mitad huérfana. "
                "No se creó otra transferencia."
            )
        source_transactions = account_transactions(source_id)
        destination_transactions = account_transactions(destination_id)

    transactions = [
        tx for tx in source_transactions
        if tx.get("amount") == expected_source_amount
    ]

    # YNAB ya importó el débito de la cuenta bancaria: convertirlo in situ.
    # El memo exacto y la cuenta de origen evitan tocar otros gastos del mismo valor.
    candidates = [
        tx for tx in transactions
        if not tx.get("transfer_account_id")
        and (tx.get("memo") or "").strip() == recarga["memo"]
    ]
    if any(tx.get("matched_transaction_id") for tx in candidates):
        raise RuntimeError(
            "El débito ya está emparejado con otro movimiento de YNAB. "
            "No se modificó para evitar romper esa conciliación."
        )
    if len(candidates) > 1:
        raise RuntimeError(
            "Hay varios débitos bancarios idénticos para esta recarga. "
            "No se modificó ninguno."
        )

    if len(candidates) == 1:
        existing = candidates[0]
        updated = _put(
            f"/budgets/{budget_id}/transactions/{existing['id']}",
            {"transaction": {
                "payee_id": transfer_payee_id,
                "category_id": None,
                "memo": recarga["memo"],
                "cleared": "cleared",
                "approved": True,
                "flag_color": "green",
            }},
        )
        transaction = updated.get("transaction")
        if not transaction or transaction.get("transfer_account_id") != destination_id:
            raise RuntimeError(
                "YNAB recibió la actualización, pero no confirmó la transferencia vinculada. "
                "Verifica el movimiento antes de reintentar."
            )
        return {"status": "converted_bank_import", "transaction": transaction}

    # Si la sincronización bancaria aún no importó el débito, crear una única
    # transferencia vinculada. Una futura importación bancaria podrá emparejarse.
    created = _post(
        f"/budgets/{budget_id}/transactions",
        {"transaction": {
            "account_id": source_id,
            "payee_id": transfer_payee_id,
            "date": recarga["date"],
            "amount": _a_milliunits(recarga["amount"]),
            "memo": recarga["memo"],
            "cleared": "cleared",
            "approved": True,
            "flag_color": "green",
        }},
    )
    transaction = created.get("transaction")
    if not transaction or transaction.get("transfer_account_id") != destination_id:
        raise RuntimeError(
            "YNAB no confirmó la transferencia a Cívica; revisa el movimiento antes de reintentar."
        )
    return {"status": "created_transfer", "transaction": transaction}
