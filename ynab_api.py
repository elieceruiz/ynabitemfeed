"""Cliente de la API de YNAB para Factura → YNAB.

La cuenta ya no se fija en el código: se resuelve por ID elegido en la
interfaz, por ACCOUNT_NAME (compatibilidad), por la preferencia Nu · savings
o automáticamente si solo hay una cuenta activa. Si no hay coincidencia,
exige selección explícita.
"""
from decimal import Decimal, InvalidOperation
import hashlib
import re
import time

import requests
import streamlit as st

BASE_URL = "https://api.ynab.com/v1"
NOMBRE_FRESH_START = "fresh start"
ACCOUNT_NAME = ""  # Optional; loaded lazily so unit tests need no Streamlit Secrets.


def ynab_headers():
    return {"Authorization": f"Bearer {st.secrets['YNAB_TOKEN']}", "Content-Type": "application/json"}


@st.cache_data(ttl=60, show_spinner=False)
def _get_cached(path, params, token_fingerprint):
    response = requests.get(
        f"{BASE_URL}{path}", headers=ynab_headers(), params=params, timeout=20
    )
    response.raise_for_status()
    return response.json()["data"]


def _clear_ynab_read_cache():
    _get_cached.clear()
    st.session_state.pop("_ynab_429_cooldown_until", None)


def _get(path, params=None, force_refresh=False):
    """Lee del espejo persistente de Atlas; usa YNAB solo para rutas no espejadas."""
    try:
        from ynab_mirror import assert_mirror_fresh, get_mirror_response
    except Exception as exc:
        raise RuntimeError(
            f"Atlas YNAB mirror is unavailable; refusing another YNAB read: {exc}"
        ) from exc
    try:
        mirrored = get_mirror_response(path, params)
    except Exception as exc:
        raise RuntimeError(
            f"Atlas YNAB mirror read failed; refusing another YNAB read: {exc}"
        ) from exc

    if mirrored is not None:
        if force_refresh:
            budget_match = re.match(r"/budgets/([^/]+)", path)
            if budget_match:
                assert_mirror_fresh(budget_match.group(1))
        return mirrored

    # Fallback con caché para endpoints que aún no están en el espejo.
    now = time.time()
    cooldown_until = st.session_state.get("_ynab_429_cooldown_until", 0)
    if now < cooldown_until:
        raise RuntimeError(
            "YNAB rate limit reached (HTTP 429). Automatic retries are paused "
            "for 60 seconds to avoid sending more requests."
        )

    if force_refresh:
        _get_cached.clear()
        response = requests.get(
            f"{BASE_URL}{path}", headers=ynab_headers(), params=params, timeout=20
        )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            if response.status_code == 429:
                st.session_state["_ynab_429_cooldown_until"] = now + 60
            raise
        return response.json()["data"]

    fingerprint = hashlib.sha256(
        str(st.secrets["YNAB_TOKEN"]).encode("utf-8")
    ).hexdigest()
    try:
        return _get_cached(path, params, fingerprint)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            st.session_state["_ynab_429_cooldown_until"] = now + 60
        raise


def _post(path, payload):
    response = requests.post(
        f"{BASE_URL}{path}", headers=ynab_headers(), json=payload, timeout=30
    )
    response.raise_for_status()
    data = response.json()["data"]
    _clear_ynab_read_cache()
    _write_through_transactions(path, data)
    return data


def _put(path, payload):
    """Actualiza un recurso existente de YNAB."""
    response = requests.put(
        f"{BASE_URL}{path}", headers=ynab_headers(), json=payload, timeout=30
    )
    response.raise_for_status()
    data = response.json()["data"]
    _clear_ynab_read_cache()
    _write_through_transactions(path, data)
    return data


def _delete(path):
    """Elimina una transacción huérfana de YNAB."""
    response = requests.delete(
        f"{BASE_URL}{path}", headers=ynab_headers(), timeout=30
    )
    response.raise_for_status()
    data = response.json()["data"]
    _clear_ynab_read_cache()
    import re
    match = re.match(r"/budgets/([^/]+)/transactions/([^/]+)", path)
    if match:
        from ynab_mirror import mark_transaction_deleted
        mark_transaction_deleted(match.group(1), match.group(2))
    return data


def _write_through_transactions(path, data):
    import re
    match = re.match(r"/budgets/([^/]+)/transactions", path)
    if not match:
        return
    transactions = []
    if isinstance(data, dict):
        if data.get("transaction"):
            transactions.append(data["transaction"])
        transactions.extend(data.get("transactions", []))
    if transactions:
        from ynab_mirror import upsert_transaction
        for transaction in transactions:
            try:
                upsert_transaction(match.group(1), transaction)
            except Exception as exc:
                raise RuntimeError(
                    f"YNAB confirmed transaction {transaction.get('id')}, "
                    f"but Atlas mirror write-through failed: {exc}. "
                    "Do not retry this transaction until checking YNAB."
                ) from exc


def obtener_presupuestos():
    return _get("/budgets").get("budgets", [])


def obtener_budget_actual():
    coincidencias = [
        budget for budget in obtener_presupuestos()
        if NOMBRE_FRESH_START in budget.get("name", "").casefold()
    ]
    if not coincidencias:
        raise RuntimeError(
            "No se encontró un presupuesto cuyo nombre contenga "
            "'Fresh Start'. Revisa el nombre del presupuesto en YNAB."
        )
    coincidencias.sort(
        key=lambda item: item.get("last_modified_on") or "", reverse=True
    )
    return coincidencias[0]


def obtener_cuentas(budget_id):
    cuentas = _get(f"/budgets/{budget_id}/accounts").get("accounts", [])
    return [account for account in cuentas if not account.get("deleted", False)]


def resolver_cuenta(cuentas, account_id=None):
    """Resuelve una cuenta sin elegir silenciosamente entre varias."""
    if account_id:
        selected = next((a for a in cuentas if a["id"] == account_id), None)
        if selected is None:
            raise RuntimeError(
                "La cuenta seleccionada ya no está activa en este presupuesto. "
                "Selecciona una cuenta vigente."
            )
        return selected

    configured_name = ACCOUNT_NAME
    if not configured_name:
        try:
            configured_name = str(st.secrets.get("ACCOUNT_NAME", "") or "").strip()
        except Exception:
            configured_name = ""

    if configured_name:
        selected = next(
            (a for a in cuentas
             if a.get("name", "").strip().casefold() == configured_name.casefold()),
            None,
        )
        if selected:
            return selected
        # El nombre antiguo (por ejemplo, Pockets) ya no existe:
        # no bloqueamos la app; dejamos que el usuario elija otra cuenta.

    # Preferencia inicial: Nu · savings. Se busca por identidad y tipo,
    # nunca por posición, para conservar intacto el orden que devuelve YNAB.
    cuenta_preferida = next(
        (
            account for account in cuentas
            if account.get("name", "").strip().casefold() == "nu"
            and account.get("type", "").strip().casefold() == "savings"
        ),
        None,
    )
    if cuenta_preferida:
        return cuenta_preferida

    if len(cuentas) == 1:
        return cuentas[0]
    return None


def obtener_contexto_ynab(account_id=None):
    budget = obtener_budget_actual()
    accounts = obtener_cuentas(budget["id"])
    if not accounts:
        raise RuntimeError("El presupuesto Fresh Start no tiene cuentas activas.")
    account = resolver_cuenta(accounts, account_id=account_id)
    return {
        "budget": budget,
        "budget_id": budget["id"],
        "accounts": accounts,
        "account": account,
        "account_id": account["id"] if account else None,
    }


def traer_categorias(budget_id=None):
    if not budget_id:
        budget_id = obtener_budget_actual()["id"]
    groups = _get(f"/budgets/{budget_id}/categories").get("category_groups", [])
    result = []
    for group in groups:
        for category in group.get("categories", []):
            if not category.get("deleted", False) and not category.get("hidden", False):
                result.append({
                    "nombre": f"{group['name']} → {category['name']}",
                    "id": category["id"],
                })
    return result


def _a_milliunits(amount):
    try:
        value = Decimal(str(amount)) * Decimal("1000")
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Importe no válido: {amount!r}") from exc
    if value <= 0:
        raise ValueError("El importe de cada producto debe ser mayor que cero.")
    if value != value.to_integral_value():
        raise ValueError(f"El importe {amount!r} tiene más de tres decimales.")
    return -int(value)


def crear_transacciones(budget_id, account_id, rows, *, single_item_green_flag=False):
    """Crea transacciones; los flujos de factura pueden activar la bandera verde para un único ítem."""
    if not budget_id or not account_id:
        raise ValueError("Falta seleccionar el presupuesto o la cuenta de YNAB.")
    if not rows:
        raise ValueError("La factura no contiene items para registrar.")

    accounts = obtener_cuentas(budget_id)
    if not any(a["id"] == account_id for a in accounts):
        raise RuntimeError("La cuenta seleccionada ya no pertenece al presupuesto.")

    payload_rows = []
    for row in rows:
        if not row.get("category_id"):
            raise ValueError(f"El producto {row.get('producto', '')} no tiene categoría.")
        transaction = {
            "account_id": account_id,
            "date": row["fecha"],
            "amount": _a_milliunits(row["precio"]),
            "payee_name": row["proveedor"],
            "memo": row["producto"],
            "category_id": row["category_id"],
            "cleared": "cleared",
        }
        # Regla compartida de facturas: un único ítem lleva bandera verde.
        # Es opt-in para no cambiar recargas, viajes u otros flujos ajenos a facturas.
        flag_color = row.get("flag_color")
        if not flag_color and single_item_green_flag and len(rows) == 1:
            flag_color = "green"
        if flag_color:
            transaction["flag_color"] = flag_color
        payload_rows.append(transaction)

    data = _post(
        f"/budgets/{budget_id}/transactions",
        {"transactions": payload_rows},
    )
    return data.get("transactions", [])


def crear_transaccion(account_id, categoria_id, payee, amount, fecha, memo):
    """Compatibilidad con la interfaz anterior."""
    context = obtener_contexto_ynab(account_id=account_id)
    created = crear_transacciones(
        context["budget_id"],
        account_id,
        [{
            "category_id": categoria_id,
            "proveedor": payee,
            "precio": amount,
            "fecha": fecha,
            "producto": memo,
        }],
    )
    return {"data": {"transaction": created[0] if created else None}}
