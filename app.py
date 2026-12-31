"""Factura → YNAB: interfaz minimalista para importar y clasificar facturas."""
import html
import io
import math
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import streamlit as st

from db import productos
from gmail_fetch import conectar_gmail, obtener_adjuntos, extraer_xml, buscar_pagos_whoosh
from parser_xml import leer_factura

# La app puede arrancar aunque Streamlit Cloud conserve temporalmente una
# copia anterior de parser_xml.py durante la sincronización del despliegue.
# La limpieza principal sigue en el parser; este fallback evita que una
# función auxiliar nueva impida cargar toda la interfaz.
try:
    from parser_xml import limpiar_descripcion_producto
except ImportError:
    import re

    def limpiar_descripcion_producto(descripcion):
        """Quita únicamente una frase final repetida, sin alterar el resto."""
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

            normalizado = " ".join(prefijo.split()).casefold()
            repetido = " ".join(repeticion.split()).casefold()

            if repetido and normalizado.endswith(repetido):
                texto = prefijo
            else:
                break

        return texto


from ynab_api import obtener_contexto_ynab, traer_categorias, crear_transacciones, _get, _a_milliunits
from civica import (
    buscar_recargas_civica,
    crear_transferencia_civica,
    resolver_cuentas_transferencia,
    transferencia_civica_existente,
)
from metro import (
    ESTACIONES,
    buscar_viajes_metro,
    crear_viaje_metro,
    viajes_ynab_existentes,
)


@st.cache_resource
def _gmail_executor():
    """Un único worker reutilizable: la consulta Gmail no bloquea el render."""
    return ThreadPoolExecutor(max_workers=1)


def _consultar_gmail_en_segundo_plano(dias):
    service = conectar_gmail()
    return {"adjuntos": obtener_adjuntos(service, int(dias)), "pagos_whoosh": buscar_pagos_whoosh(service, int(dias))}


def _consultar_movimientos_civica_en_segundo_plano():
    """Consulta recargas y viajes en un único worker, sin bloquear el render."""
    service = conectar_gmail()
    return {
        "recargas": buscar_recargas_civica(service),
        "viajes": buscar_viajes_metro(service),
    }


MONITOR_URL = "https://ynab-monitor.eliecer-ruiz.workers.dev"


def _render_transaction_status(message, transaction_id=None):
    """Compact, consistent status for YNAB transactions already synced to Atlas."""
    transaction_ids = (
        transaction_id
        if isinstance(transaction_id, (list, tuple))
        else [transaction_id]
    )
    transaction_ids = [value for value in transaction_ids if value]
    transaction = ""
    if transaction_ids:
        label = "YNAB transaction ID" if len(transaction_ids) == 1 else "YNAB transaction IDs"
        identifiers = ", ".join(
            f"<code>{html.escape(str(value))}</code>"
            for value in transaction_ids
        )
        transaction = (
            f'<div class="inline-status-id">{label}: {identifiers}</div>'
        )
    st.markdown(
        f'<div class="inline-status"><span class="inline-status-mark">✓</span>'
        f'<div><strong>{html.escape(str(message))}</strong>{transaction}</div></div>',
        unsafe_allow_html=True,
    )


def _render_monitor_error(error):
    """Explain mirror failures and point to the monitor without exposing internals."""
    message = str(error)
    if "Atlas YNAB mirror" in message or "mirror" in message.casefold():
        st.markdown(
            '<div class="inline-note inline-note-warning">'
            '<strong>YNAB mirror unavailable or out of date.</strong> '
            'This app relies on ynab-monitor to keep Atlas synchronized with YNAB. '
            'Transaction checks are paused until the mirror is healthy. '
            f'<a href="{MONITOR_URL}" target="_blank" rel="noopener noreferrer">'
            'Open ynab-monitor ↗</a></div>',
            unsafe_allow_html=True,
        )
    else:
        st.error(f"Could not prepare the transaction: {html.escape(message)}")


def _buscar_transaccion_whoosh_existente(budget_id, account_id, pago):
    """Comprueba el espejo fresco de YNAB antes de ofrecer un segundo registro."""
    from ynab_mirror import assert_mirror_fresh

    assert_mirror_fresh(budget_id)
    data = _get(
        f"/budgets/{budget_id}/accounts/{account_id}/transactions",
        params={"since_date": pago["date"]},
    )
    expected_amount = _a_milliunits(pago["amount"])
    hora = str(pago.get("time") or "").strip()
    if hora:
        partes_hora = hora.split(":")
        hora = ":".join(partes_hora[:3]) if len(partes_hora) >= 3 else f"{hora}:00"
    memo = "SERVICIO DE ALQUILER DE PATINETA ELÉCTRICA" + (f" ({hora})" if hora else "")
    return [
        tx for tx in data.get("transactions", [])
        if not tx.get("deleted", False)
        and tx.get("date") == pago["date"]
        and tx.get("amount") == expected_amount
        and (tx.get("payee_name") or "").strip().casefold() == "whoosh co"
        and (tx.get("memo") or "").strip() == memo
    ]


# Configuración global de Streamlit: se mantiene centrada y sin barra lateral.
st.set_page_config(
    page_title="Invoice → YNAB",
    page_icon="🧾",
    layout="centered",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
    :root {
        color-scheme: dark;
        --page: #121a21;
        --surface: #1b2630;
        --surface-raised: #202d38;
        --border: #2c3a47;
        --ink: #ffffff;
        --muted: #a2abb8;
        --accent: #00c381;
        --accent-hover: #00a970;
    }

    html, body, [data-testid="stAppViewContainer"], .stApp {
        background: var(--page) !important;
        color: var(--ink) !important;
    }

    [data-testid="stSidebar"],
    [data-testid="collapsedControl"],
    [data-testid="stHeader"],
    [data-testid="stToolbar"],
    [data-testid="stDecoration"],
    [data-testid="stAppDeployButton"],
    #MainMenu,
    footer {
        display: none !important;
    }

    .block-container {
        max-width: 900px;
        padding-top: 2.25rem;
        padding-bottom: 4rem;
    }

    h1, h2, h3, h4, p, label,
    [data-testid="stMarkdownContainer"],
    [data-testid="stMarkdownContainer"] p,
    [data-testid="stMarkdownContainer"] strong,
    [data-testid="stText"],
    [data-testid="stWidgetLabel"] p {
        color: var(--ink);
    }

    h1 {
        font-weight: 750;
        letter-spacing: -.045em;
    }

    h2, h3, h4 {
        letter-spacing: -.025em;
    }

    [data-testid="stCaptionContainer"] p,
    .stCaption, small,
    [data-testid="stMetricLabel"] p {
        color: var(--muted) !important;
    }

    [data-testid="stVerticalBlockBorderWrapper"],
    [data-testid="stMetric"],
    [data-testid="stExpander"],
    [data-testid="stAlert"] {
        background-color: var(--surface) !important;
        color: var(--ink) !important;
        border: 1px solid var(--border) !important;
        border-radius: 14px !important;
        outline: none !important;
        box-shadow: none !important;
    }

    /* Un único contenedor visual para los avisos de Streamlit.
       Las capas internas son transparentes y no dibujan bordes duplicados. */
    [data-testid="stAlert"] > div,
    [data-testid="stAlert"] > div > div,
    [data-testid="stAlert"] [role="alert"],
    [data-testid="stAlert"] [data-testid] {
        background: transparent !important;
        color: var(--ink) !important;
        border: 0 !important;
        border-radius: 0 !important;
        outline: none !important;
        box-shadow: none !important;
    }

    [data-testid="stAlert"] {
        padding: .65rem .85rem !important;
        margin: .55rem 0 !important;
    }

    [data-testid="stAlert"] p,
    [data-testid="stAlert"] span,
    [data-testid="stAlert"] div {
        color: var(--ink) !important;
    }

    [data-testid="stAlert"] svg {
        color: var(--accent) !important;
        fill: var(--accent) !important;
    }

    [data-testid="stVerticalBlockBorderWrapper"] {
        padding: .25rem;
    }

    [data-testid="stMetric"] {
        padding: 1rem 1.1rem;
    }

    [data-testid="stMetricValue"] {
        color: var(--ink) !important;
        font-weight: 750;
        letter-spacing: -.045em;
    }

    [data-testid="stMetricLabel"] {
        color: var(--muted) !important;
    }

    .dependency-note {
        display: flex;
        align-items: flex-start;
        gap: .65rem;
        margin: .8rem 0 1.15rem;
        padding: .8rem .95rem;
        background: rgba(0, 195, 129, .07);
        border: 1px solid rgba(0, 195, 129, .24);
        border-left: 3px solid var(--accent);
        border-radius: 10px;
        color: var(--ink);
        font-size: .9rem;
        line-height: 1.5;
    }

    .dependency-note strong { color: var(--ink); }
    .dependency-note a, .inline-note a {
        color: #35d9a1 !important;
        font-weight: 700;
        text-decoration: underline;
        text-underline-offset: 3px;
        white-space: nowrap;
    }

    .inline-status, .inline-note {
        display: flex;
        align-items: flex-start;
        gap: .7rem;
        margin: .55rem 0;
        padding: .8rem .9rem;
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 11px;
        color: var(--ink);
        font-size: .92rem;
        line-height: 1.5;
    }

    .inline-status-mark {
        display: inline-flex;
        flex: 0 0 1.35rem;
        width: 1.35rem;
        height: 1.35rem;
        align-items: center;
        justify-content: center;
        border-radius: 50%;
        background: rgba(0, 195, 129, .14);
        color: #35d9a1;
        font-weight: 800;
    }

    .inline-status-id {
        margin-top: .3rem;
        color: var(--muted);
        font-size: .78rem;
        overflow-wrap: anywhere;
    }

    .inline-status-id code {
        color: var(--muted);
        background: transparent;
        overflow-wrap: anywhere;
    }

    .inline-note {
        display: block;
        border-left: 3px solid var(--accent);
    }

    .inline-note-warning {
        border-left-color: #e7ad48;
        background: rgba(231, 173, 72, .07);
    }

    .invoice-date {
        display: flex;
        flex-direction: column;
        gap: .35rem;
        margin: .85rem 0 1rem;
    }

    .invoice-date span,
    .invoice-total span {
        color: var(--muted);
        font-size: .78rem;
        letter-spacing: .04em;
    }

    .invoice-date strong {
        color: var(--ink);
        font-size: .98rem;
        font-weight: 600;
    }

    .invoice-total {
        display: flex;
        flex-direction: column;
        gap: .45rem;
        background: var(--surface-raised);
        border: 1px solid var(--border);
        border-radius: 13px;
        padding: 1rem 1.1rem;
        margin: .25rem 0 .8rem;
    }

    .invoice-total strong {
        color: var(--ink);
        font-size: 2rem;
        font-weight: 750;
        line-height: 1.15;
        letter-spacing: -.04em;
    }

    /* Selectbox BaseWeb: el fondo visible está en el control interno,
       no necesariamente en el contenedor exterior de Streamlit. */
    /* BaseWeb genera clases internas variables entre versiones de Streamlit.
       Se aplica el fondo a las capas del control, no solo al wrapper externo. */
    [data-baseweb="select"] > div,
    [data-baseweb="select"] > div > div,
    [data-baseweb="select"] [role="combobox"],
    [data-baseweb="select"] [aria-expanded],
    [data-baseweb="select"] div,
    [data-testid="stNumberInput"] input,
    [data-testid="stTextInput"] input {
        background-color: #202d38 !important;
        color: #ffffff !important;
        border-color: #2c3a47 !important;
        border-radius: 10px !important;
        min-height: 2.8rem;
        box-shadow: none !important;
    }

    [data-baseweb="select"] span,
    [data-baseweb="select"] input,
    [data-baseweb="select"] svg,
    [data-testid="stNumberInput"] button,
    [data-testid="stNumberInput"] input::placeholder,
    [data-testid="stTextInput"] input::placeholder {
        color: #ffffff !important;
        fill: #a2abb8 !important;
    }

    /* Los desplegables son de selección, no campos de búsqueda:
       se oculta el input interno que BaseWeb usa para escribir/filtrar opciones. */
    [data-baseweb="select"] input {
        display: none !important;
        width: 0 !important;
        min-width: 0 !important;
        opacity: 0 !important;
        caret-color: transparent !important;
        pointer-events: none !important;
    }

    [data-baseweb="select"] svg {
        fill: var(--muted) !important;
        color: var(--muted) !important;
    }

    [data-baseweb="popover"] > div,
    [data-baseweb="popover"] ul,
    [data-baseweb="menu"] {
        background: var(--surface) !important;
        color: var(--ink) !important;
        border: 1px solid var(--border) !important;
    }

    [data-baseweb="popover"],
    [data-baseweb="menu"],
    [role="listbox"] {
        background: var(--surface) !important;
        border-color: var(--border) !important;
    }

    [role="option"] {
        color: var(--ink) !important;
        background: var(--surface) !important;
    }

    [role="option"]:hover,
    [aria-selected="true"] {
        background: var(--surface-raised) !important;
    }

    .stButton > button {
        min-height: 2.8rem;
        border-radius: 10px;
        font-weight: 650;
        color: var(--accent) !important;
        background: var(--surface) !important;
        border: 1px solid var(--border) !important;
    }

    .stButton > button:hover {
        color: var(--ink) !important;
        border-color: var(--accent) !important;
        background: var(--surface-raised) !important;
    }

    .stButton > button[kind="primary"],
    .stButton > button[kind="primary"] * {
        color: #ffffff !important;
        -webkit-text-fill-color: #ffffff;
        background: var(--accent) !important;
        border-color: var(--accent) !important;
    }

    .stButton > button[kind="primary"]:hover,
    .stButton > button[kind="primary"]:hover * {
        background: var(--accent-hover) !important;
        border-color: var(--accent-hover) !important;
    }

    [data-testid="stTabs"] [role="tab"] {
        color: var(--muted);
        font-weight: 650;
    }

    [data-testid="stTabs"] [aria-selected="true"] {
        color: var(--accent) !important;
    }

    .app-eyebrow,
    .step-label {
        color: var(--accent);
        font-size: .72rem;
        font-weight: 750;
        letter-spacing: .12em;
        text-transform: uppercase;
        margin-bottom: .4rem;
    }

    .app-subtitle {
        color: var(--muted);
        font-size: 1rem;
        margin-top: -.35rem;
    }

    .budget-label {
        color: var(--muted);
        font-size: .72rem;
        font-weight: 750;
        letter-spacing: .1em;
        text-transform: uppercase;
        margin-bottom: .4rem;
    }

    .budget-name, .product-name {
        color: var(--ink);
        font-weight: 650;
        overflow-wrap: anywhere;
    }

    .budget-card-content {
        display: flex;
        flex-direction: column;
        gap: .85rem;
        padding: .65rem .45rem .75rem;
    }

    .budget-card-content .budget-label {
        margin: 0;
    }

    .budget-name {
        font-size: 1.05rem;
        line-height: 1.65;
        overflow-wrap: anywhere;
        margin: 0;
    }

    .budget-status {
        color: var(--muted);
        font-size: .95rem;
        line-height: 1.6;
        margin: 0;
    }

    .confirmation-content {
        display: flex;
        flex-direction: column;
        gap: 1rem;
        padding: .65rem .45rem .8rem;
    }

    .confirmation-count {
        color: var(--ink);
        font-size: 1.08rem;
        font-weight: 750;
        line-height: 1.55;
        overflow-wrap: anywhere;
        margin: 0;
    }

    .confirmation-budget {
        color: var(--ink);
        font-size: 1rem;
        font-weight: 650;
        line-height: 1.65;
        overflow-wrap: anywhere;
        margin: 0;
    }

    .confirmation-account {
        color: var(--muted);
        font-size: 1rem;
        line-height: 1.65;
        overflow-wrap: anywhere;
        margin: 0;
    }

    .confirmation-help {
        color: var(--muted);
        font-size: .95rem;
        line-height: 1.65;
        margin: 0;
    }

    .product-price {
        color: var(--ink);
        font-weight: 700;
        text-align: right;
    }

    div[data-testid="stExpander"] {
        border: 1px solid var(--border);
        border-radius: 12px;
        background: var(--surface);
    }

    [data-testid="stFileUploader"] section {
        border: 1px dashed var(--border);
        border-radius: 12px;
        background: var(--surface-raised);
    }

    [data-testid="stFileUploader"] section *,
    [data-testid="stFileUploader"] small {
        color: var(--muted) !important;
    }

    hr {
        border-color: var(--border) !important;
    }

    @media (max-width: 640px) {
        body::before {
            content: "";
            position: fixed;
            top: 0;
            left: 0;
            right: 0;
            height: max(56px, calc(env(safe-area-inset-top, 0px) + 32px));
            background: var(--page);
            z-index: 999999;
            pointer-events: none;
        }

        .block-container {
            padding: 3.75rem .8rem calc(5rem + env(safe-area-inset-bottom, 0px));
        }

        [data-testid="stAlert"] {
            padding: .6rem .75rem !important;
            margin: .45rem 0 !important;
        }

        [data-testid="stAlert"] p {
            margin: 0 !important;
            line-height: 1.45 !important;
            overflow-wrap: anywhere;
        }

        h1 {
            font-size: 1.85rem;
            line-height: 1.15;
        }

        [data-testid="stVerticalBlockBorderWrapper"] {
            padding: .15rem;
            border-radius: 12px !important;
        }

        .budget-card-content {
            gap: 1rem;
            padding: .8rem .55rem .9rem;
        }

        .budget-name {
            font-size: 1rem;
            line-height: 1.7;
        }

        .budget-status {
            font-size: .95rem;
            line-height: 1.7;
        }

        .confirmation-content {
            gap: 1.2rem;
            padding: .75rem .55rem 1rem;
        }

        .confirmation-count {
            font-size: 1.08rem;
            line-height: 1.65;
        }

        .confirmation-budget,
        .confirmation-account,
        .confirmation-help {
            font-size: 1rem;
            line-height: 1.75;
        }

        [data-testid="stMarkdownContainer"] p {
            line-height: 1.5;
        }

        [data-testid="stMetric"] {
            padding: .8rem;
        }

        .stButton > button {
            width: 100%;
        }
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# CABECERA: identidad y descripción breve de la herramienta.
st.markdown('<div class="app-eyebrow">Expense tracking · Import</div>', unsafe_allow_html=True)
st.title("Invoice → YNAB")
st.markdown(
    '<p class="app-subtitle">From invoice to budget, without entering each item manually.</p>',
    unsafe_allow_html=True,
)

# CONEXIÓN YNAB: recupera el presupuesto, sus cuentas y la cuenta sugerida.
# La selección se valida contra las cuentas activas devueltas por la API.
try:
    contexto = obtener_contexto_ynab()
    budget_id = contexto["budget_id"]
    budget_name = contexto["budget"]["name"]
    cuentas = contexto["accounts"]
except Exception as exc:
    st.error(f"Could not connect to YNAB: {exc}")
    st.stop()

st.markdown(
    '<div class="dependency-note">'
    '<span aria-hidden="true">↻</span>'
    '<div><strong>Sync dependency:</strong> This app relies on '
    '<strong>ynab-monitor</strong> to keep its Atlas mirror synchronized with YNAB. '
    'Transaction checks and sends are paused whenever the mirror is stale or unavailable. '
    f'<a href="{MONITOR_URL}" target="_blank" rel="noopener noreferrer">'
    'Open monitor ↗</a></div></div>',
    unsafe_allow_html=True,
)

cuenta_ids = [account["id"] for account in cuentas]
cuenta_por_id = {account["id"]: account for account in cuentas}
cuenta_inicial = contexto["account"]["id"] if contexto["account"] else None
if cuenta_inicial not in cuenta_ids:
    cuenta_inicial = cuenta_ids[0] if len(cuentas) == 1 else None

# FLUJOS CÍVICA / METRO — CONSULTA ASÍNCRONA Y SELECCIÓN COMPACTA.
# El patrón replica el selector de facturas: una lista desplegable y un solo detalle activo.
st.markdown('<div class="step-label">Nequi → Cívica · Transfers</div>', unsafe_allow_html=True)
st.markdown('<div class="step-label">Metro · Trips</div>', unsafe_allow_html=True)

with st.container(border=True):
    st.markdown("**Records from Gmail**")
    st.caption(
        "Nequi top-ups since Dec 14, 2026 · 15:00 and Cívica trips since "
        "Dec 14, 2026 · 20:00 (Colombia time)."
    )

    if "civica_search_started" not in st.session_state:
        st.session_state["civica_search_started"] = True
        st.session_state["civica_future"] = _gmail_executor().submit(
            _consultar_movimientos_civica_en_segundo_plano
        )
        st.session_state["civica_search_error"] = None
        st.session_state["civica_movimientos"] = None

    refresh_civica = st.button(
        "Refresh records",
        use_container_width=True,
        disabled=(
            st.session_state.get("civica_future") is not None
            and not st.session_state["civica_future"].done()
        ),
        key="refresh_civica_records",
    )
    if refresh_civica:
        st.session_state["civica_future"] = _gmail_executor().submit(
            _consultar_movimientos_civica_en_segundo_plano
        )
        st.session_state["civica_search_error"] = None

    @st.fragment(run_every="1s")
    def _mostrar_estado_civica():
        future = st.session_state.get("civica_future")
        if future is not None:
            if future.done():
                try:
                    st.session_state["civica_movimientos"] = future.result()
                    st.session_state["civica_search_error"] = None
                except Exception as exc:
                    st.session_state["civica_search_error"] = str(exc)
                st.session_state["civica_future"] = None
                st.rerun()
            elif not future.cancelled():
                st.caption("Searching Gmail in the background…")
        elif st.session_state.get("civica_search_error"):
            st.error(f"Could not load Gmail records: {st.session_state['civica_search_error']}")

    # Monta el fragmento solo mientras la consulta está activa. Una vez termina,
    # desaparece por completo y no deja un bloque vacío en la interfaz.
    if st.session_state.get("civica_future") is not None:
        _mostrar_estado_civica()
    elif st.session_state.get("civica_search_error"):
        st.error(f"Could not load Gmail records: {st.session_state['civica_search_error']}")

    movimientos = st.session_state.get("civica_movimientos")
    if movimientos is not None:
        recargas = sorted(
            movimientos.get("recargas", []),
            key=lambda item: (item["date"], item["received_time"]),
            reverse=True,
        )
        viajes_metro = sorted(
            movimientos.get("viajes", []),
            key=lambda item: (item["date"], item["time"]),
            reverse=True,
        )

        st.divider()
        st.markdown("**Nequi → Cívica**")
        if recargas:
            recarga_labels = [
                f"{item['date']} · {item['received_time']} · ${item['amount']:,.0f} COP"
                for item in recargas
            ]
            selected_recarga = st.selectbox(
                "Available top-ups",
                range(len(recargas)),
                format_func=lambda index: recarga_labels[index],
                key="civica_recarga_choice",
                label_visibility="collapsed",
            )
            recarga = recargas[selected_recarga]
            st.caption(f"Memo: {recarga['memo']}")
            try:
                cuenta_nequi, cuenta_civica = resolver_cuentas_transferencia(cuentas)
                send_key = f"civica_sent_{recarga['message_id']}"
                sent = st.session_state.get(send_key)
                existing_transfer = transferencia_civica_existente(
                    budget_id,
                    cuenta_nequi["id"],
                    cuenta_civica["id"],
                    recarga,
                    cuenta_civica.get("transfer_payee_id"),
                )
                if existing_transfer:
                    sent = existing_transfer["id"]
                    st.session_state[send_key] = sent
                if sent:
                    _render_transaction_status("Transfer already exists in YNAB and Atlas.", sent)
                elif st.button(
                    "Send transfer to YNAB",
                    type="primary",
                    use_container_width=True,
                    key=f"civica_submit_{recarga['message_id']}",
                ):
                    try:
                        with st.spinner("Sending transfer…"):
                            transaction = crear_transferencia_civica(
                                budget_id,
                                cuenta_nequi["id"],
                                cuenta_civica["id"],
                                cuenta_civica.get("transfer_payee_id"),
                                recarga,
                            )
                        if not transaction or not transaction.get("id"):
                            raise RuntimeError("YNAB did not return a confirmed transaction.")
                        st.session_state[send_key] = transaction["id"]
                        _render_transaction_status("Transfer sent to YNAB and mirrored to Atlas.", transaction["id"])
                    except Exception as exc:
                        st.error(f"Could not send transfer: {exc}")
            except Exception as exc:
                _render_monitor_error(exc)
        else:
            st.info("No eligible top-ups were found after the cutoff.")

        st.divider()
        st.markdown("**Metro trips**")
        if viajes_metro:
            trip_labels = [
                f"{item['date']} · {item['time']} · ${item['amount']:,.0f} COP"
                for item in viajes_metro
            ]
            selected_trip = st.selectbox(
                "Available trips",
                range(len(viajes_metro)),
                format_func=lambda index: trip_labels[index],
                key="metro_trip_choice",
                label_visibility="collapsed",
            )
            viaje = viajes_metro[selected_trip]

            try:
                _, cuenta_civica_metro = resolver_cuentas_transferencia(cuentas)
                existing_trips = viajes_ynab_existentes(
                    budget_id, cuenta_civica_metro["id"], viaje
                )
                existing_trip = existing_trips[0] if existing_trips else None
                prefilled_origin = None
                prefilled_destination = None
                if existing_trip:
                    import re
                    memo_match = re.fullmatch(
                        r"(.+?) A (.+?) \((\d{2}:\d{2}:\d{2})\)",
                        (existing_trip.get("memo") or "").strip(),
                        flags=re.IGNORECASE,
                    )
                    if memo_match:
                        station_lookup = {station.casefold(): station for station in ESTACIONES}
                        prefilled_origin = station_lookup.get(memo_match.group(1).strip().casefold())
                        prefilled_destination = station_lookup.get(memo_match.group(2).strip().casefold())

                origin_key = f"metro_origin_{viaje['event_id']}"
                destination_key = f"metro_destination_{viaje['event_id']}"
                if existing_trip and prefilled_origin and prefilled_destination:
                    st.session_state[origin_key] = prefilled_origin
                    st.session_state[destination_key] = prefilled_destination

                col_origen, col_destino = st.columns(2)
                with col_origen:
                    origen = st.selectbox(
                        "Origin",
                        options=ESTACIONES,
                        index=ESTACIONES.index(prefilled_origin) if prefilled_origin else None,
                        format_func=lambda station: station.upper(),
                        placeholder="Select origin station",
                        key=origin_key,
                    )
                with col_destino:
                    destino = st.selectbox(
                        "Destination",
                        options=ESTACIONES,
                        index=ESTACIONES.index(prefilled_destination) if prefilled_destination else None,
                        format_func=lambda station: station.upper(),
                        placeholder="Select destination station",
                        key=destination_key,
                    )

                categorias_metro = traer_categorias(budget_id)
                categorias_transporte = [
                    item for item in categorias_metro
                    if "".join(
                        caracter for caracter in unicodedata.normalize(
                            "NFKC", item["nombre"].split(" → ")[-1]
                        )
                        if unicodedata.category(caracter)[0] in {"L", "M", "N"}
                    ).casefold() in {"transporte", "transportation"}
                ]
                categoria_transporte_id = (
                    categorias_transporte[0]["id"]
                    if len(categorias_transporte) == 1 else None
                )
                send_key = f"metro_sent_{viaje['event_id']}"
                sent = st.session_state.get(send_key)
                if existing_trip:
                    sent = existing_trip["id"]
                    st.session_state[send_key] = sent
                if sent:
                    _render_transaction_status(
                        f"Trip already exists in YNAB and Atlas: {origen.upper()} → {destino.upper()}.",
                        sent,
                    )
                elif not categoria_transporte_id:
                    st.error("Could not identify exactly one Transportation category in YNAB.")
                elif st.button(
                    "Record trip in YNAB",
                    type="primary",
                    use_container_width=True,
                    disabled=(not origen or not destino or origen == destino),
                    key=f"metro_submit_{viaje['event_id']}",
                ):
                    try:
                        with st.spinner("Recording trip…"):
                            transaction = crear_viaje_metro(
                                budget_id,
                                cuenta_civica_metro["id"],
                                categoria_transporte_id,
                                viaje,
                                origen,
                                destino,
                            )
                        st.session_state[send_key] = transaction["id"]
                        _render_transaction_status(
                            f"Trip sent to YNAB and mirrored to Atlas: {origen.upper()} → {destino.upper()}.",
                            transaction["id"],
                        )
                    except Exception as exc:
                        st.error(f"Could not record trip: {exc}")
            except Exception as exc:
                st.error(f"Could not prepare the trip: {exc}")
        else:
            st.info("No eligible trips were found after the cutoff.")
    else:
        st.caption("Gmail is checked in the background, so the interface stays responsive.")


with st.container(border=True):
    budget_name_display = str(budget_name).replace(" — ", " · ").replace(" – ", " · ")
    st.markdown(
        f'<div class="budget-card-content">'
        f'<div class="budget-label">Connected budget</div>'
        f'<div class="budget-name">{html.escape(budget_name_display)}</div>'
        f'<div class="budget-status">Connected to YNAB</div>'
        f'</div>',
        unsafe_allow_html=True,
    )

# PASO 1 — CUENTA: el usuario elige dónde registrar los gastos.
# Se conserva el ID real de la cuenta; el nombre solo se usa para mostrarla.
st.markdown('<div class="step-label">01 · Destination account</div>', unsafe_allow_html=True)
selected_id = st.selectbox(
    "Which account should receive these expenses?",
    options=cuenta_ids,
    index=cuenta_ids.index(cuenta_inicial) if cuenta_inicial in cuenta_ids else None,
    format_func=lambda account_id: (
        f"{cuenta_por_id[account_id]['name']} · "
        f"{cuenta_por_id[account_id].get('type', 'Account')}"
    ),
    placeholder="Select a YNAB account",
    key="ynab_account_id",
    label_visibility="collapsed",
)
if selected_id:
    st.caption(f"Expenses will be recorded in **{cuenta_por_id[selected_id]['name']}**.")
else:
    st.caption("Select an active account to continue.")

# PASO 2 — ORIGEN: Gmail se consulta automáticamente al abrir la página.
# La consulta corre en un worker para no bloquear el primer render de Streamlit.
st.markdown('<div class="step-label">02 · Find invoices in Gmail</div>', unsafe_allow_html=True)
invoice = None

with st.container(border=True):
    st.markdown("**Find invoices received by email**")
    left, right = st.columns([1, 1.35], vertical_alignment="bottom")
    with left:
        dias = st.number_input("Age (days)", min_value=1, max_value=365, value=2, step=1)
    with right:
        buscar = st.button("Search invoices", use_container_width=True)

    # Primera visita de esta sesión: equivale a pulsar Search invoices.
    if "gmail_search_started" not in st.session_state:
        st.session_state["gmail_search_started"] = True
        st.session_state["gmail_future"] = _gmail_executor().submit(
            _consultar_gmail_en_segundo_plano, int(dias)
        )
        st.session_state["gmail_search_error"] = None

    # La búsqueda manual sigue disponible para actualizar los resultados.
    if buscar:
        st.session_state["gmail_future"] = _gmail_executor().submit(
            _consultar_gmail_en_segundo_plano, int(dias)
        )
        st.session_state["gmail_search_error"] = None

@st.fragment(run_every="1s")
def _mostrar_estado_busqueda_gmail():
    future = st.session_state.get("gmail_future")
    if future is None:
        return
    if future.done():
        try:
            resultado_gmail = future.result()
            st.session_state["gmail_archivos"] = resultado_gmail["adjuntos"]
            st.session_state["gmail_pagos_whoosh"] = resultado_gmail["pagos_whoosh"]
            st.session_state["gmail_search_error"] = None
        except Exception as exc:
            st.session_state["gmail_search_error"] = str(exc)
        st.session_state["gmail_future"] = None
        st.rerun()
    elif not future.cancelled():
        st.caption("Searching Gmail in the background…")

_mostrar_estado_busqueda_gmail()

if st.session_state.get("gmail_search_error"):
    st.error(f"Could not search emails: {st.session_state['gmail_search_error']}")

gmail_files = st.session_state.get("gmail_archivos", [])
gmail_invoices = []
for attachment in gmail_files:
    xml_bytes = extraer_xml(attachment)
    if not xml_bytes:
        continue
    try:
        items, date, supplier, total = leer_factura(io.BytesIO(xml_bytes))
        if items and date and supplier:
            gmail_invoices.append({
                "label": f"{supplier} · ${total:,.0f}" if total is not None else f"{supplier} · {date}",
                "filename": attachment.get("filename", "factura.xml"),
                "received_time": attachment.get("received_time"),
                "received_date": attachment.get("received_date"),
                "items": items, "date": date, "supplier": supplier, "total": total,
            })
    except Exception:
        continue

# Un único selector reúne facturas XML y respaldos WHOOSH de Mercado Pago.
pagos_whoosh = st.session_state.get("gmail_pagos_whoosh", [])
pagos_sin_factura = [
    pago for pago in pagos_whoosh
    if not any(
        "whoosh" in str(factura.get("supplier") or "").casefold()
        and factura.get("date") == pago["date"]
        and factura.get("total") is not None
        and round(float(factura["total"])) == round(float(pago["amount"]))
        for factura in gmail_invoices
    )
]

opciones_documento = []
for indice, factura in enumerate(gmail_invoices):
    opciones_documento.append({
        "tipo": "factura",
        "indice": indice,
        "label": f"{factura['label']} · {factura['date']}",
    })
for indice, pago in enumerate(pagos_sin_factura):
    opciones_documento.append({
        "tipo": "whoosh",
        "indice": indice,
        "pago": pago,
        "label": f"WHOOSH CO · ${pago['amount']:,.0f} · {pago['date']} · INVOICE NOT FOUND",
    })

# Intercalar facturas y respaldos cronológicamente; no dejar WHOOSH al final.
opciones_documento.sort(
    key=lambda opcion: (
        opcion.get("pago", {}).get("date")
        if opcion["tipo"] == "whoosh"
        else gmail_invoices[opcion["indice"]].get("date")
    ) or "",
    reverse=True,
)

if opciones_documento:
    selected_document_index = st.selectbox(
        "Invoices found",
        range(len(opciones_documento)),
        format_func=lambda index: opciones_documento[index]["label"],
        key="gmail_invoice_choice",
    )
    documento_seleccionado = opciones_documento[selected_document_index]
    if documento_seleccionado["tipo"] == "factura":
        invoice = gmail_invoices[documento_seleccionado["indice"]]
    else:
        pago = documento_seleccionado["pago"]
        with st.container(border=True):
            st.markdown("**WHOOSH CO · Mercado Pago**")
            st.caption(
                f"Payment notice · {pago['date']} {pago.get('time') or ''} "
                f"· Operation {pago['operation_id']}"
            )
            st.markdown(f"### ${pago['amount']:,.0f} COP")
            st.warning(
                "No matching electronic invoice was detected in the Gmail search. "
                "This fallback uses the Mercado Pago payment notice."
            )
            hora_pago = str(pago.get("time") or "").strip()
            if hora_pago:
                partes_hora = hora_pago.split(":")
                hora_pago = ":".join(partes_hora[:3]) if len(partes_hora) >= 3 else f"{hora_pago}:00"
            memo_whoosh = "SERVICIO DE ALQUILER DE PATINETA ELÉCTRICA" + (
                f" ({hora_pago})" if hora_pago else ""
            )
            st.markdown("**Memo**")
            st.code(memo_whoosh)
            if selected_id:
                try:
                    categorias_whoosh = traer_categorias(budget_id)
                    nombres_whoosh = [item["nombre"] for item in categorias_whoosh]
                    ids_whoosh = {item["nombre"]: item["id"] for item in categorias_whoosh}
                    if not nombres_whoosh:
                        st.error("No active YNAB categories are available.")
                    else:
                        categoria_whoosh = st.selectbox(
                            "YNAB category",
                            nombres_whoosh,
                            key=f"whoosh_category_{pago['operation_id']}",
                        )
                        existentes = _buscar_transaccion_whoosh_existente(
                            budget_id, selected_id, pago
                        )
                        if len(existentes) == 1:
                            _render_transaction_status(
                                "This WHOOSH payment is already recorded in YNAB.",
                                existentes[0]["id"],
                            )
                        elif len(existentes) > 1:
                            st.error(
                                "More than one matching WHOOSH transaction already exists. "
                                "No additional transaction will be created."
                            )
                        elif st.button(
                            "Record WHOOSH payment in YNAB",
                            type="primary",
                            use_container_width=True,
                            key=f"whoosh_send_{pago['operation_id']}",
                        ):
                            fila = [{
                                "category_id": ids_whoosh[categoria_whoosh],
                                "proveedor": "WHOOSH CO",
                                "precio": pago["amount"],
                                "fecha": pago["date"],
                                "producto": memo_whoosh,
                            }]
                            with st.spinner("Recording WHOOSH payment in YNAB…"):
                                creadas = crear_transacciones(
                                    budget_id, selected_id, fila,
                                    single_item_green_flag=True,
                                )
                            if len(creadas) != 1 or not creadas[0].get("id"):
                                st.error(
                                    "YNAB did not return a confirmed transaction ID. "
                                    "Check YNAB before retrying."
                                )
                            else:
                                _render_transaction_status(
                                    "WHOOSH payment recorded in YNAB.",
                                    creadas[0]["id"],
                                )
                except Exception as exc:
                    _render_monitor_error(exc)
            else:
                st.warning("Select an active YNAB account before continuing.")
elif st.session_state.get("gmail_archivos") is not None:
    st.info("No valid invoice XML files or eligible WHOOSH payment notices were found.")
else:
    st.caption("This search uses read-only access to Gmail.")

if invoice and not invoice.get("items"):
    st.warning("The file was opened, but it contains no valid product lines.")

# PASO 3 — REVISIÓN: a partir de aquí ambos orígenes comparten el proceso.
# Se revisan los datos de cabecera, se clasifican productos y se confirma el envío.
if invoice and invoice.get("items"):
    items = invoice["items"]

    # La hora mostrada y guardada en el memo procede de IssueTime
    # de la factura UBL, con segundos; no de la recepción del correo.
    # Segunda barrera de normalización: los nombres se limpian justo antes
    # de mostrarlos, consultar la memoria de categorías y preparar el memo
    # de YNAB. Así también se corrigen facturas ya cargadas en el flujo de UI.
    for item in items:
        item["producto"] = limpiar_descripcion_producto(item.get("producto"))

    fecha = invoice["date"]
    proveedor = invoice["supplier"]
    total = invoice["total"]
    if total is None:
        total = sum(float(item.get("precio",0)) for item in items)

    st.markdown('<div class="step-label">03 · Review and categorize</div>', unsafe_allow_html=True)
    with st.container(border=True):
        st.markdown(f"**{proveedor or 'Unknown supplier'}**")
        st.markdown(
            f'<div class="invoice-date"><span>DATE</span><strong>{html.escape(str(fecha or "Not identified"))}</strong></div>'
            f'<div class="invoice-total"><span>Invoice total</span><strong>${total:,.0f}</strong></div>',
            unsafe_allow_html=True,
        )
        # Usa la forma gramatical correcta según la cantidad real de líneas.
        # Este contador describe las líneas extraídas, no productos agrupados.
        cantidad_productos = len(items)
        if cantidad_productos == 0:
            texto_productos = "No products detected"
        elif cantidad_productos == 1:
            texto_productos = "1 product detected"
        else:
            texto_productos = f"{cantidad_productos} products detected"
        st.caption(texto_productos)

    if not selected_id:
        st.warning("Select an active YNAB account before continuing.")
        st.stop()

    try:
        categorias = traer_categorias(budget_id)
    except Exception as exc:
        st.error(f"Could not load YNAB categories: {exc}")
        st.stop()
    if not categorias:
        st.error("The budget has no active categories available.")
        st.stop()

    category_names = [category["nombre"] for category in categorias]
    category_ids = {category["nombre"]:category["id"] for category in categorias}
    selections = []
    for index, item in enumerate(items):
        # Conservar el nombre original para la memoria de categorías, pero
        # normalizar el texto visible y el memo que se enviará a YNAB.
        product_original = str(
            item.get("producto") or "Product without a description"
        ).strip()
        product = product_original.upper()
        price = float(item.get("precio") or 0)
        try:
            memory = productos.find_one({"producto": product_original})
        except Exception:
            memory = None
            st.warning("Could not retrieve category memory from MongoDB.")
        remembered = memory.get("categoria") if memory else None
        default_index = category_names.index(remembered) if remembered in category_names else 0

        with st.container(border=True):
            row_left, row_right = st.columns([4,1.35], vertical_alignment="center")
            with row_left:
                hora = item.get("hora")
                hora_es_recepcion = (
                    hora in (None, "", "00:00:00")
                    and invoice.get("received_time")
                    and invoice.get("received_date") == fecha
                )
                if hora_es_recepcion:
                    hora = invoice["received_time"]
                nombre_mostrado = (
                    f"{product} ({hora} · correo)" if hora_es_recepcion
                    else f"{product} ({hora})" if hora
                    else product
                )
                st.markdown(f'<div class="product-name">{html.escape(nombre_mostrado)}</div>', unsafe_allow_html=True)
            with row_right:
                st.markdown(f'<div class="product-price">${price:,.0f}</div>', unsafe_allow_html=True)
            category = st.selectbox(
                "Category", category_names, index=default_index,
                key=f"category_{index}_{product_original}", label_visibility="collapsed",
            )
        selections.append({
            "producto": product_original, "precio": price, "categoria": category,
            "category_id": category_ids[category],
            "memo": (
                f"{product} ({hora} correo)" if hora_es_recepcion
                else f"{product} ({hora})" if hora
                else product
            ),
        })

    st.markdown('<div class="step-label">Confirmation</div>', unsafe_allow_html=True)

    # No anunciar ni permitir el envío de una factura con importes inválidos.
    importes_invalidos = [
        item for item in selections
        if not math.isfinite(item["precio"]) or item["precio"] <= 0
    ]
    cantidad_transacciones = len(selections)
    if importes_invalidos:
        mensaje_confirmacion = "No transactions will be created until all item amounts are valid"
    elif cantidad_transacciones == 0:
        mensaje_confirmacion = "No transactions will be created in"
    elif cantidad_transacciones == 1:
        mensaje_confirmacion = "**1 transaction** will be created in"
    else:
        mensaje_confirmacion = (
            f"**{cantidad_transacciones} transactions** will be created in"
        )

    with st.container(border=True):
        st.markdown(
            f'<div class="confirmation-content">'
            f'<div class="confirmation-count">{mensaje_confirmacion.replace("**", "").removesuffix(" in")}.</div>'
            f'<div class="confirmation-budget">{html.escape(str(budget_name).replace(" — ", " · ").replace(" – ", " · "))}</div>'
            f'<div class="confirmation-account">Destination account: <strong>{html.escape(str(cuenta_por_id[selected_id]["name"]))}</strong></div>'
            f'<div class="confirmation-help">Review items, amounts, and categories before submitting.</div>'
            f'</div>',
            unsafe_allow_html=True,
        )

    # En facturas de una sola línea, anticipa el recordatorio para que el usuario
    # tenga preparada la captura antes de crear la transacción en YNAB.
    if len(selections) == 1:
        st.markdown(
            '<div class="inline-note">'
            '<strong>Before sending:</strong> This single-product transaction will be created '
            'with a green flag in YNAB. Have the invoice screenshot ready; after creation, '
            'upload it to the transaction.</div>',
            unsafe_allow_html=True,
        )

    # ENVÍO: una única acción explícita del usuario crea las transacciones.
    # La memoria de categorías se actualiza después de la confirmación de YNAB.
    if importes_invalidos:
        st.warning(
            "At least one product has an invalid or zero amount. "
            "Check the invoice XML before sending it to YNAB."
        )

    if st.button(
        "Send invoice to YNAB",
        type="primary",
        use_container_width=True,
        disabled=(not selections or bool(importes_invalidos)),
    ):
        if not fecha:
            st.error("The invoice has no valid date and will not be submitted.")
            st.stop()
        if not proveedor:
            st.error("The supplier could not be identified and the invoice will not be submitted.")
            st.stop()
        # Una factura con una sola línea recibe el flag verde de YNAB.
        # Las facturas con varias líneas conservan exactamente el payload anterior.
        rows = [{
            "category_id":item["category_id"], "proveedor":proveedor,
            "precio":item["precio"], "fecha":fecha, "producto":item["memo"],
            **({"flag_color": "green"} if len(selections) == 1 else {}),
        } for item in selections]
        try:
            with st.spinner("Recording invoice in YNAB…"):
                created = crear_transacciones(
                    budget_id, selected_id, rows,
                    single_item_green_flag=True,
                )
            memory_errors = 0
            for item in selections:
                try:
                    productos.update_one(
                        {"producto":item["producto"]},
                        {"$set":{"categoria":item["categoria"], "categoria_id":item["category_id"]}},
                        upsert=True,
                    )
                except Exception:
                    memory_errors += 1
            transaction_ids = [
                transaction.get("id")
                for transaction in created
                if transaction.get("id")
            ]
            _render_transaction_status(
                f"Invoice recorded: {len(created)} transactions created in YNAB.",
                transaction_ids,
            )
            if len(selections) == 1:
                st.markdown(
                    '<div style="display:flex;align-items:center;gap:.55rem;'
                    'color:#22c55e;font-weight:700;margin:.5rem 0;">'
                    '<span aria-hidden="true">🟢</span> Green flag added in YNAB'
                    '</div>',
                    unsafe_allow_html=True,
                )
                if not transaction_ids:
                    st.warning("YNAB confirmed the request, but did not return a transaction ID.")
            if memory_errors:
                st.warning(
                    f"YNAB received the invoice, but could not update "
                    f"{memory_errors} category memories in MongoDB."
                )
        except Exception as exc:
            st.error(f"YNAB did not confirm the invoice was recorded: {exc}")
            st.caption("Category memory was not updated. Check YNAB before retrying to avoid duplicates.")
