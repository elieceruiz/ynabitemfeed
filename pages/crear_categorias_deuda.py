"""Operación puntual e idempotente: crea dos categorías en YNAB."""
import requests
import streamlit as st

from ynab_api import obtener_budget_actual

st.set_page_config(page_title="Crear categorías de deuda", page_icon="🧾")
st.title("Crear categorías en YNAB")
st.caption("Presupuesto Fresh Start · Grupo 🧯 Deudas")

CATEGORIAS = ["💰 Préstamo", "💵 Intereses"]
GRUPO = "🧯 Deudas"
BASE_URL = "https://api.ynab.com/v1"


def ynab_request(method, path, **kwargs):
    response = requests.request(
        method,
        f"{BASE_URL}{path}",
        headers={
            "Authorization": f"Bearer {st.secrets['YNAB_TOKEN']}",
            "Content-Type": "application/json",
        },
        timeout=30,
        **kwargs,
    )
    response.raise_for_status()
    return response.json()["data"]


def crear_categorias():
    budget = obtener_budget_actual()
    budget_id = budget["id"]

    # Leer directamente de YNAB para no decidir con un espejo potencialmente atrasado.
    data = ynab_request("GET", f"/budgets/{budget_id}/categories")
    groups = data.get("category_groups", [])
    group = next((g for g in groups if g.get("name") == GRUPO and not g.get("deleted")), None)
    if not group:
        raise RuntimeError(f"No existe el grupo exacto {GRUPO!r}; no se creó nada.")

    existentes = {
        c.get("name")
        for c in group.get("categories", [])
        if not c.get("deleted") and not c.get("hidden")
    }
    resultados = []
    for nombre in CATEGORIAS:
        if nombre in existentes:
            resultados.append((nombre, "Ya existía; sin cambios"))
            continue

        created = ynab_request(
            "POST",
            f"/budgets/{budget_id}/categories",
            json={"category": {"name": nombre, "category_group_id": group["id"]}},
        )
        categoria = created.get("category", {})
        if categoria.get("name") != nombre or categoria.get("category_group_id") != group["id"]:
            raise RuntimeError(
                f"YNAB respondió a la creación de {nombre!r}, pero la verificación "
                "de nombre/grupo no coincidió. Revisa YNAB antes de reintentar."
            )
        resultados.append((nombre, "Creada y confirmada por YNAB"))
        existentes.add(nombre)

    return budget.get("name", "Fresh Start"), resultados


st.write("Se crearán, si todavía no existen:")
for nombre in CATEGORIAS:
    st.write(f"- {nombre}")

st.warning("La operación solo afecta estas dos categorías dentro del grupo existente. No modifica transacciones ni saldos.")
if st.button("Crear categorías en YNAB", type="primary"):
    try:
        with st.spinner("Consultando y actualizando YNAB…"):
            budget_name, resultados = crear_categorias()
        st.success(f"Operación terminada en: {budget_name}")
        for nombre, estado in resultados:
            st.write(f"**{nombre}** — {estado}")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "desconocido"
        st.error(f"YNAB rechazó la operación (HTTP {status}). No reintentes sin revisar las categorías en YNAB.")
    except Exception as exc:
        st.error(f"No se pudo completar: {exc}")
