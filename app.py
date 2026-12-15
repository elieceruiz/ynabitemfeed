"""Factura → YNAB: interfaz minimalista para importar y clasificar facturas."""
import html
import io
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import streamlit as st

from db import productos
from gmail_fetch import conectar_gmail, obtener_adjuntos, extraer_xml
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


from ynab_api import obtener_contexto_ynab, traer_categorias, crear_transacciones
from ynab_mirror import assert_mirror_fresh
from civica import (
    buscar_recargas_civica,
    conciliar_recarga_civica,
    resolver_cuentas_transferencia,
)
from metro import (
    ESTACIONES,
    buscar_viajes_metro,
    viajes_ynab_existentes,
    crear_viaje_metro,
)


@st.cache_resource
def _gmail_executor():
    """Un único worker reutilizable: la consulta Gmail no bloquea el render."""
    return ThreadPoolExecutor(max_workers=1)


def _consultar_gmail_en_segundo_plano(dias):
    service = conectar_gmail()
    return obtener_adjuntos(service, int(dias))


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
    [data-testid="stAlert"],
    [data-testid="stAlert"] > div,
    [data-testid="stAlert"] > div > div,
    [data-testid="stAlert"] [role="alert"] {
        background-color: #1b2630 !important;
        color: #ffffff !important;
        border: 1px solid #2c3a47 !important;
        border-radius: 14px !important;
        outline: none !important;
        box-shadow: none !important;
    }

    /* Streamlit aplica fondos propios a los estados success/info/warning/error.
       Se fuerzan también sus capas internas para evitar paneles pastel claros. */
    [data-testid="stAlert"] [data-testid],
    [data-testid="stAlert"] [role="alert"],
    [data-testid="stAlert"] > div > div {
        background-color: var(--surface) !important;
        color: var(--ink) !important;
        border-color: var(--border) !important;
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
            padding: 3.75rem .8rem 2.25rem;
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

cuenta_ids = [account["id"] for account in cuentas]
cuenta_por_id = {account["id"]: account for account in cuentas}
cuenta_inicial = contexto["account"]["id"] if contexto["account"] else None
if cuenta_inicial not in cuenta_ids:
    cuenta_inicial = cuenta_ids[0] if len(cuentas) == 1 else None

# FLUJO INDEPENDIENTE — RECARGAS NEQUI → CÍVICA.
# Busca y concilia automáticamente al abrir; no exige seleccionar ni enviar cada recibo.
st.markdown('<div class="step-label">Nequi → Cívica · Transfers</div>', unsafe_allow_html=True)
with st.container(border=True):
    st.markdown("**Automatic Cívica reconciliation**")
    st.caption("Only Nequi confirmations received from 14 Dec 2026, 15:00 Colombia time are eligible.")

    # Reconciliar contra YNAB en cada ejecución: no reutilizar resultados
    # anteriores, porque el usuario puede borrar o editar movimientos en YNAB.
    try:
        recargas = buscar_recargas_civica(conectar_gmail())
        cuenta_nequi, cuenta_civica = resolver_cuentas_transferencia(cuentas)
        resultados = []
        for recarga in recargas:
            try:
                resultado = conciliar_recarga_civica(
                    budget_id, cuenta_nequi, cuenta_civica, recarga
                )
                resultados.append({
                    **recarga,
                    "status": resultado["status"],
                    "transaction_id": (resultado.get("transaction") or {}).get("id"),
                    "error": None,
                })
            except Exception as exc:
                resultados.append({
                    **recarga,
                    "status": "error",
                    "transaction_id": None,
                    "error": str(exc),
                })
        civica_error = None
    except Exception as exc:
        civica_error = str(exc)
        resultados = []

    if civica_error:
        st.error(f"Cívica reconciliation could not run: {civica_error}")

    resultados_civica = resultados
    if resultados_civica:
        item = resultados_civica[-1]
        st.markdown(
            f"**Última recarga · {item['date']} · {item['received_time']} · ${item['amount']:,.0f} COP**"
        )
        st.caption(f"Memo: {item['memo']}")
        if item["status"] == "converted_bank_import":
            st.success("Existing Nequi bank debit converted to a linked, approved Cívica transfer.")
        elif item["status"] == "created_transfer":
            st.success("Linked Nequi → Cívica transfer created and approved.")
        elif item["status"] == "already_linked":
            st.info("This Cívica receipt is already linked in YNAB. No duplicate created.")
        else:
            st.error(f"Not changed: {item['error']}")
        if item.get("transaction_id"):
            st.caption(f"YNAB transaction ID: {item['transaction_id']}")
    elif not civica_error:
        st.info("No eligible successful Cívica top-up emails were found after the cutoff.")

# FLUJO INDEPENDIENTE — VIAJES METRO DESDE LOS CORREOS DE CÍVICA.
# Solo lee filas "Pago de viaje"; las recargas y actualizaciones no se consideran gastos.
st.markdown('<div class="step-label">Metro · Trips</div>', unsafe_allow_html=True)
with st.container(border=True):
    st.markdown("**Trips pending classification**")
    st.caption("From December 14, 2026, 8:00 PM · Only Cívica travel-payment records.")
    try:
        try:
            assert_mirror_fresh(budget_id)
            atlas_mirror_ready = True
        except Exception as mirror_exc:
            atlas_mirror_ready = False
            st.warning(
                f"Atlas mirror is temporarily read-only: {mirror_exc}"
            )
        viajes_metro = buscar_viajes_metro(conectar_gmail())
        _, cuenta_civica_metro = resolver_cuentas_transferencia(cuentas)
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
        if len(categorias_transporte) == 1:
            categoria_transporte_id = categorias_transporte[0]["id"]
        else:
            categoria_transporte_id = None

        if not viajes_metro:
            st.info("No new travel payments found since the cutoff.")
        else:
            for viaje in viajes_metro:
                st.divider()
                st.markdown(
                    f"**{viaje['date']} · {viaje['time']} · ${viaje['amount']:,.0f} COP**"
                )
                st.caption(f"Cívica record: {viaje['local']}")
                existentes = viajes_ynab_existentes(
                    budget_id, cuenta_civica_metro["id"], viaje
                )
                if len(existentes) == 1:
                    st.success(
                        f"Already recorded in YNAB: {existentes[0].get('memo') or 'no memo'}"
                    )
                    st.caption(f"YNAB transaction ID: {existentes[0]['id']}")
                    continue
                if len(existentes) > 1:
                    st.error(
                        "Multiple transactions match this trip. "
                        "No additional transaction will be created."
                    )
                    continue
                if not categoria_transporte_id:
                    st.error(
                        "Could not identify exactly one Transportation category "
                        "in YNAB. Trip creation is disabled."
                    )
                    continue

                col_origen, col_destino = st.columns(2)
                key = viaje["event_id"]
                with col_origen:
                    origen = st.selectbox(
                        "Origin", options=ESTACIONES, index=None,
                        format_func=lambda station: station.upper(),
                        placeholder="Select origin station",
                        key=f"metro_origin_{key}",
                    )
                with col_destino:
                    destino = st.selectbox(
                        "Destination", options=ESTACIONES, index=None,
                        format_func=lambda station: station.upper(),
                        placeholder="Select destination station",
                        key=f"metro_destination_{key}",
                    )
                if st.button(
                    "Record trip in YNAB",
                    type="primary",
                    use_container_width=True,
                    disabled=(not atlas_mirror_ready or not origen or not destino or origen == destino),
                    key=f"metro_submit_{key}",
                ):
                    try:
                        # Segunda comprobación justo antes del POST para evitar
                        # duplicar un registro creado mientras el formulario estaba abierto.
                        recheck = viajes_ynab_existentes(
                            budget_id, cuenta_civica_metro["id"], viaje,
                            force_refresh=True,
                        )
                        if recheck:
                            st.warning("This trip is already in YNAB. No duplicate was created.")
                        else:
                            transaction = crear_viaje_metro(
                                budget_id, cuenta_civica_metro["id"],
                                categoria_transporte_id, viaje, origen, destino,
                            )
                            st.success(
                                f"Trip recorded: {origen.upper()} → {destino.upper()}."
                            )
                            st.caption(f"YNAB transaction ID: {transaction['id']}")
                    except Exception as exc:
                        st.error(f"Could not record trip: {exc}")
    except Exception as exc:
        st.error(f"Could not load Cívica/YNAB trips: {exc}")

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
            st.session_state["gmail_archivos"] = future.result()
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
                "items": items, "date": date, "supplier": supplier, "total": total,
            })
    except Exception:
        continue

if gmail_invoices:
    labels = [
        f"{entry['label']} · {entry['date']}"
        for entry in gmail_invoices
    ]
    selected_index = st.selectbox(
        "Invoices found", range(len(gmail_invoices)),
        format_func=lambda index: labels[index], key="gmail_invoice_choice",
    )
    invoice = gmail_invoices[selected_index]
elif st.session_state.get("gmail_archivos") is not None:
    st.info("No valid invoice XML files were found in those attachments.")
else:
    st.caption("This search uses read-only access to Gmail.")

if invoice and not invoice.get("items"):
    st.warning("The file was opened, but it contains no valid product lines.")

# PASO 3 — REVISIÓN: a partir de aquí ambos orígenes comparten el proceso.
# Se revisan los datos de cabecera, se clasifican productos y se confirma el envío.
if invoice and invoice.get("items"):
    items = invoice["items"]

    # La hora del item corresponde exclusivamente a la recepción del correo
    # en Gmail, no a IssueTime declarado por el emisor dentro del XML.
    hora_recepcion = invoice.get("received_time")
    for item in items:
        item["hora"] = hora_recepcion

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
                nombre_mostrado = f"{product} ({hora})" if hora else product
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
            "memo": f"{product} ({hora})" if hora else product,
        })

    st.markdown('<div class="step-label">Confirmation</div>', unsafe_allow_html=True)

    # Ajusta el verbo y el sustantivo según la cantidad real de transacciones.
    # El caso cero se expresa de forma explícita para no mostrar una promesa
    # de creación cuando todavía no hay productos seleccionados.
    cantidad_transacciones = len(selections)
    if cantidad_transacciones == 0:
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
        st.info("Before sending: this single-product transaction will be created with a green flag in YNAB. Have the invoice screenshot ready; once the transaction is created, upload the screenshot to it.")

    # ENVÍO: una única acción explícita del usuario crea las transacciones.
    # La memoria de categorías se actualiza después de la confirmación de YNAB.
    if st.button("Send invoice to YNAB", type="primary", use_container_width=True, disabled=not selections):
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
                created = crear_transacciones(budget_id, selected_id, rows)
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
            st.success(f"Invoice recorded: {len(created)} transactions created in YNAB.")
            if len(selections) == 1:
                st.markdown(
                    '<div style="display:flex;align-items:center;gap:.55rem;'
                    'color:#22c55e;font-weight:700;margin:.5rem 0;">'
                    '<span aria-hidden="true">🟢</span> Green flag added in YNAB'
                    '</div>',
                    unsafe_allow_html=True,
                )
                transaction_id = created[0].get("id") if created else None
                if transaction_id:
                    st.caption("YNAB transaction ID")
                    st.code(transaction_id, language=None)
                else:
                    st.warning("YNAB confirmed the request, but did not return a transaction ID.")
            if memory_errors:
                st.warning(
                    f"YNAB received the invoice, but could not update "
                    f"{memory_errors} category memories in MongoDB."
                )
        except Exception as exc:
            st.error(f"YNAB did not confirm the invoice was recorded: {exc}")
            st.caption("Category memory was not updated. Check YNAB before retrying to avoid duplicates.")
