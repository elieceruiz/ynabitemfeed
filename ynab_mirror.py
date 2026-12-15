"""Lecturas locales del espejo de YNAB mantenido por ynab-monitor."""
from datetime import datetime, timezone
import re

from db import ynab_mirror_db


def _plan(plan_id):
    plan = ynab_mirror_db.sync_state.find_one({"_id": "plan", "plan_id": plan_id})
    if not plan:
        raise RuntimeError("No existe un espejo de YNAB para este presupuesto en Atlas.")
    return plan


def mirror_sync_status(plan_id):
    return ynab_mirror_db.sync_state.find_one(
        {"_id": "last_sync", "plan_id": plan_id}
    ) or {}


def assert_mirror_fresh(plan_id, max_age_seconds=900):
    """Evita escrituras automáticas si el último ciclo del espejo falló o está viejo."""
    status = mirror_sync_status(plan_id)
    if status.get("status") not in {"ok", "success"}:
        detail = status.get("error") or status.get("status") or "unknown"
        raise RuntimeError(
            f"Atlas YNAB mirror is not synchronized ({detail}). "
            "No automatic transaction was changed or created."
        )
    completed = status.get("completed_at")
    if not isinstance(completed, datetime):
        raise RuntimeError("Atlas YNAB mirror has no successful sync timestamp.")
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - completed).total_seconds()
    if age > max_age_seconds:
        raise RuntimeError(
            f"Atlas YNAB mirror is stale ({int(age)} seconds). "
            "No automatic transaction was changed or created."
        )
    return status


def _active_payloads(collection, plan_id, extra_filter=None):
    query = {"plan_id": plan_id, "deleted": {"$ne": True}}
    if extra_filter:
        query.update(extra_filter)
    return [
        doc.get("payload", {})
        for doc in ynab_mirror_db[collection].find(query, {"payload": 1})
        if not doc.get("payload", {}).get("deleted", False)
    ]


def get_mirror_response(path, params=None):
    """Adapta las colecciones webhook de Atlas a las respuestas de YNAB GET."""
    params = params or {}
    if path == "/budgets":
        plan = ynab_mirror_db.sync_state.find_one({"_id": "plan"})
        if not plan:
            return None
        return {"budgets": [{"id": plan["plan_id"], "name": plan.get("plan_name", "")}]}

    match = re.fullmatch(r"/budgets/([^/]+)/(accounts|categories|transactions)", path)
    if match:
        plan_id, resource = match.groups()
        _plan(plan_id)
        if resource == "accounts":
            return {"accounts": _active_payloads("accounts", plan_id)}
        if resource == "categories":
            categories = _active_payloads("categories", plan_id)
            groups = {}
            for category in categories:
                group_id = category.get("category_group_id")
                group = groups.setdefault(group_id, {
                    "id": group_id,
                    "name": category.get("category_group_name", ""),
                    "categories": [],
                })
                group["categories"].append(category)
            return {"category_groups": list(groups.values())}
        transactions = _active_payloads("transactions", plan_id)
        since_date = params.get("since_date")
        if since_date:
            transactions = [tx for tx in transactions if tx.get("date", "") >= since_date]
        return {"transactions": transactions}

    match = re.fullmatch(r"/budgets/([^/]+)/accounts/([^/]+)/transactions", path)
    if match:
        plan_id, account_id = match.groups()
        _plan(plan_id)
        query = {"payload.account_id": account_id}
        since_date = params.get("since_date")
        if since_date:
            query["payload.date"] = {"$gte": since_date}
        return {"transactions": _active_payloads("transactions", plan_id, query)}

    return None


def upsert_transaction(plan_id, transaction):
    """Escribe-through de una respuesta confirmada por YNAB al espejo local."""
    if not transaction or not transaction.get("id"):
        return
    now = datetime.now(timezone.utc)
    ynab_mirror_db.transactions.update_one(
        {"plan_id": plan_id, "ynab_id": transaction["id"]},
        {"$set": {
            "plan_id": plan_id,
            "ynab_id": transaction["id"],
            "deleted": bool(transaction.get("deleted", False)),
            "payload": transaction,
            "updated_at": now,
        }},
        upsert=True,
    )

    counterpart_id = transaction.get("transfer_transaction_id")
    destination_id = transaction.get("transfer_account_id")
    if not counterpart_id or not destination_id:
        return
    source_account = ynab_mirror_db.accounts.find_one(
        {"plan_id": plan_id, "ynab_id": transaction.get("account_id")}
    ) or {}
    destination_account = ynab_mirror_db.accounts.find_one(
        {"plan_id": plan_id, "ynab_id": destination_id}
    ) or {}
    source_payload = source_account.get("payload", {})
    destination_payload = destination_account.get("payload", {})
    counterpart = {
        "id": counterpart_id,
        "date": transaction.get("date"),
        "amount": -transaction.get("amount", 0),
        "memo": transaction.get("memo"),
        "cleared": transaction.get("cleared", "uncleared"),
        "approved": transaction.get("approved", False),
        "flag_color": transaction.get("flag_color"),
        "account_id": destination_id,
        "account_name": destination_payload.get("name", ""),
        "payee_id": source_payload.get("transfer_payee_id"),
        "payee_name": f"Transfer : {source_payload.get('name', '')}",
        "category_id": None,
        "category_name": "Uncategorized",
        "transfer_account_id": transaction.get("account_id"),
        "transfer_transaction_id": transaction["id"],
        "matched_transaction_id": None,
        "import_id": None,
        "import_payee_name": None,
        "import_payee_name_original": None,
        "debt_transaction_type": None,
        "deleted": False,
        "subtransactions": [],
    }
    ynab_mirror_db.transactions.update_one(
        {"plan_id": plan_id, "ynab_id": counterpart_id},
        {"$set": {
            "plan_id": plan_id,
            "ynab_id": counterpart_id,
            "deleted": False,
            "payload": counterpart,
            "updated_at": now,
        }},
        upsert=True,
    )


def mark_transaction_deleted(plan_id, transaction_id):
    now = datetime.now(timezone.utc)
    ynab_mirror_db.transactions.update_one(
        {"plan_id": plan_id, "ynab_id": transaction_id},
        {"$set": {
            "deleted": True,
            "payload.deleted": True,
            "updated_at": now,
        }},
    )
