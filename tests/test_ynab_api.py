import unittest
from unittest.mock import Mock, patch

import ynab_api



class AtlasMirrorReadTests(unittest.TestCase):
    def test_supported_get_uses_atlas_without_calling_ynab(self):
        from types import SimpleNamespace
        mirror = SimpleNamespace(
            get_mirror_response=lambda path, params: {"accounts": [{"id": "civica"}]},
            assert_mirror_fresh=lambda plan_id: None,
        )
        with patch.dict("sys.modules", {"ynab_mirror": mirror}), \
             patch.object(ynab_api.requests, "get") as get:
            result = ynab_api._get("/budgets/budget-1/accounts")
        self.assertEqual(result["accounts"][0]["id"], "civica")
        get.assert_not_called()

    def test_mirror_read_error_does_not_fall_back_to_ynab(self):
        from types import SimpleNamespace
        def fail_read(path, params):
            raise RuntimeError("Atlas permission denied")
        mirror = SimpleNamespace(
            get_mirror_response=fail_read,
            assert_mirror_fresh=lambda plan_id: None,
        )
        with patch.dict("sys.modules", {"ynab_mirror": mirror}), \
             patch.object(ynab_api.requests, "get") as get:
            with self.assertRaisesRegex(RuntimeError, "refusing another YNAB read"):
                ynab_api._get("/budgets/budget-1/accounts")
        get.assert_not_called()

    def test_forced_mirror_read_requires_fresh_sync(self):
        from types import SimpleNamespace
        checked = []
        mirror = SimpleNamespace(
            get_mirror_response=lambda path, params: {"transactions": []},
            assert_mirror_fresh=lambda plan_id: checked.append(plan_id),
        )
        with patch.dict("sys.modules", {"ynab_mirror": mirror}), \
             patch.object(ynab_api.requests, "get") as get:
            result = ynab_api._get(
                "/budgets/budget-1/accounts/civica/transactions",
                params={"since_date": "2026-12-14"},
                force_refresh=True,
            )
        self.assertEqual(result, {"transactions": []})
        self.assertEqual(checked, ["budget-1"])
        get.assert_not_called()


class AtlasWriteThroughTests(unittest.TestCase):
    def test_confirmed_post_is_written_to_atlas_like_invoice_flow(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"transaction": {"id": "tx-1"}}}
        with patch.object(ynab_api.requests, "post", return_value=response):
            with patch.object(ynab_api, "ynab_headers", return_value={"Authorization": "Bearer test"}):
                with patch.object(ynab_api, "_clear_ynab_read_cache"):
                    with patch.object(ynab_api, "_write_through_transactions") as write_through:
                        result = ynab_api._post(
                            "/budgets/budget-1/transactions",
                            {"transaction": {"account_id": "civica"}},
                        )
        self.assertEqual(result["transaction"]["id"], "tx-1")
        write_through.assert_called_once_with(
            "/budgets/budget-1/transactions", {"transaction": {"id": "tx-1"}}
        )


class AccountResolutionTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            {"id": "acct-1", "name": "Bancolombia", "deleted": False},
            {"id": "acct-2", "name": "Efectivo", "deleted": False},
        ]

    def test_explicit_account_id_wins(self):
        selected = ynab_api.resolver_cuenta(self.accounts, account_id="acct-2")
        self.assertEqual(selected["name"], "Efectivo")

    def test_removed_account_does_not_silently_fallback(self):
        with patch.object(ynab_api, "ACCOUNT_NAME", "Pockets"):
            self.assertIsNone(ynab_api.resolver_cuenta(self.accounts))

    def test_single_active_account_is_selected(self):
        self.assertEqual(
            ynab_api.resolver_cuenta([self.accounts[0]])["id"], "acct-1"
        )

    def test_nu_savings_is_default_without_reordering_accounts(self):
        accounts = [
            {"id": "acct-bank", "name": "Bancolombia", "type": "checking", "deleted": False},
            {"id": "acct-nu", "name": "Nu", "type": "savings", "deleted": False},
            {"id": "acct-cash", "name": "Efectivo", "type": "cash", "deleted": False},
        ]

        selected = ynab_api.resolver_cuenta(accounts)

        self.assertEqual(selected["id"], "acct-nu")
        self.assertEqual(
            [account["id"] for account in accounts],
            ["acct-bank", "acct-nu", "acct-cash"],
        )

    def test_nu_checking_is_not_used_as_savings_default(self):
        accounts = [
            {"id": "acct-nu-checking", "name": "Nu", "type": "checking", "deleted": False},
            {"id": "acct-bank", "name": "Bancolombia", "type": "checking", "deleted": False},
        ]

        self.assertIsNone(ynab_api.resolver_cuenta(accounts))

    def test_configured_account_preference_still_wins(self):
        accounts = [
            {"id": "acct-nu", "name": "Nu", "type": "savings", "deleted": False},
            {"id": "acct-bank", "name": "Bancolombia", "type": "checking", "deleted": False},
        ]
        with patch.object(ynab_api, "ACCOUNT_NAME", "Bancolombia"):
            selected = ynab_api.resolver_cuenta(accounts)

        self.assertEqual(selected["id"], "acct-bank")


    def test_unknown_explicit_id_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "ya no está activa"):
            ynab_api.resolver_cuenta(self.accounts, account_id="deleted-id")


class AmountConversionTests(unittest.TestCase):
    def test_cop_amount_is_converted_to_negative_milliunits(self):
        self.assertEqual(ynab_api._a_milliunits("1234.56"), -1234560)

    def test_zero_and_negative_amounts_are_rejected(self):
        for amount in ("0", "-10"):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    ynab_api._a_milliunits(amount)

    def test_more_than_three_decimals_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "más de tres decimales"):
            ynab_api._a_milliunits("1.0001")


class TransactionBatchTests(unittest.TestCase):
    @patch.object(ynab_api, "_post")
    @patch.object(ynab_api, "obtener_cuentas")
    def test_batch_uses_current_account_and_one_request(self, get_accounts, post):
        get_accounts.return_value = [{"id": "acct-1", "deleted": False}]
        post.return_value = {"transactions": [{"id": "tx-1"}, {"id": "tx-2"}]}
        rows = [
            {"category_id": "cat-1", "proveedor": "Tienda", "precio": 1000,
             "fecha": "2026-11-22", "producto": "Producto A"},
            {"category_id": "cat-2", "proveedor": "Tienda", "precio": 2500,
             "fecha": "2026-11-22", "producto": "Producto B"},
        ]

        created = ynab_api.crear_transacciones("budget-1", "acct-1", rows)

        self.assertEqual(len(created), 2)
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "/budgets/budget-1/transactions")
        self.assertEqual(len(args[1]["transactions"]), 2)
        self.assertEqual(args[1]["transactions"][0]["amount"], -1000000)
        self.assertEqual(args[1]["transactions"][1]["amount"], -2500000)

    @patch.object(ynab_api, "_post")
    @patch.object(ynab_api, "obtener_cuentas")
    def test_invalid_account_prevents_write(self, get_accounts, post):
        get_accounts.return_value = [{"id": "other-account"}]
        with self.assertRaisesRegex(RuntimeError, "ya no pertenece"):
            ynab_api.crear_transacciones("budget-1", "acct-1", [{
                "category_id": "cat-1", "proveedor": "Tienda", "precio": 1000,
                "fecha": "2026-11-22", "producto": "Producto A",
            }])
        post.assert_not_called()

    @patch.object(ynab_api, "_post")
    @patch.object(ynab_api, "obtener_cuentas")
    def test_missing_category_prevents_write(self, get_accounts, post):
        get_accounts.return_value = [{"id": "acct-1"}]
        with self.assertRaisesRegex(ValueError, "no tiene categoría"):
            ynab_api.crear_transacciones("budget-1", "acct-1", [{
                "category_id": None, "proveedor": "Tienda", "precio": 1000,
                "fecha": "2026-11-22", "producto": "Producto A",
            }])
        post.assert_not_called()


class ProductDescriptionCleaningTests(unittest.TestCase):
    def test_removes_repeated_trailing_phrase_and_keeps_policy_number(self):
        from parser_xml import limpiar_descripcion_producto

        original = (
            "Poliza 5146000029501 OFERTAS DE PROTECCION PERSONAS"
            " - OFERTAS DE PROTECCION PERSONAS"
        )
        self.assertEqual(
            limpiar_descripcion_producto(original),
            "Poliza 5146000029501 OFERTAS DE PROTECCION PERSONAS",
        )

    def test_removes_repeated_phrase_case_insensitively(self):
        from parser_xml import limpiar_descripcion_producto

        self.assertEqual(
            limpiar_descripcion_producto("Servicio ABC - servicio abc"),
            "Servicio ABC",
        )

    def test_removes_multiple_trailing_repetitions(self):
        from parser_xml import limpiar_descripcion_producto

        self.assertEqual(
            limpiar_descripcion_producto("Producto XYZ - Producto XYZ - Producto XYZ"),
            "Producto XYZ",
        )

    def test_keeps_distinct_description_segments(self):
        from parser_xml import limpiar_descripcion_producto

        original = "Plan básico - Protección adicional"
        self.assertEqual(limpiar_descripcion_producto(original), original)

    def test_empty_description_is_safe(self):
        from parser_xml import limpiar_descripcion_producto

        self.assertEqual(limpiar_descripcion_producto(None), "")

    def test_invoice_parser_returns_cleaned_product_name(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <Invoice>
            <IssueDate>2026-11-12</IssueDate>
            <IssueTime>14:37:52-05:00</IssueTime>
            <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item>
                    <Description>Poliza 5146000029501 OFERTAS DE PROTECCION PERSONAS - OFERTAS DE PROTECCION PERSONAS</Description>
                </Item>
                <LineExtensionAmount>28325</LineExtensionAmount>
            </InvoiceLine>
            <LegalMonetaryTotal>
                <PayableAmount>28325</PayableAmount>
            </LegalMonetaryTotal>
        </Invoice>"""

        items, fecha, proveedor, total = leer_factura(io.BytesIO(xml))
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["producto"],
            "Poliza 5146000029501 OFERTAS DE PROTECCION PERSONAS",
        )
        self.assertEqual(items[0]["precio"], 28325.0)
        self.assertEqual(items[0]["cantidad"], 1.0)
        self.assertEqual(items[0]["hora"], "14:37:52")


class InvoiceLocaleAndTimeRegressionTests(unittest.TestCase):
    def test_parses_exito_localized_line_amount_and_invoice_seconds(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <Invoice>
            <IssueDate>2026-12-22</IssueDate>
            <IssueTime>15:25:10-05:00</IssueTime>
            <AccountingSupplierParty>
                <Party><PartyLegalEntity><RegistrationName>ALMACENES EXITO S.A</RegistrationName></PartyLegalEntity></Party>
            </AccountingSupplierParty>
            <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item><Description>Toallita Humeda co</Description></Item>
                <Note languageLocaleID="linea1">3.840,00</Note>
                <LineExtensionAmount>3226.89</LineExtensionAmount>
                <TaxTotal><TaxAmount>613.11</TaxAmount></TaxTotal>
            </InvoiceLine>
            <LegalMonetaryTotal><PayableAmount>3840.00</PayableAmount></LegalMonetaryTotal>
        </Invoice>"""

        items, date, supplier, total = leer_factura(io.BytesIO(xml))

        self.assertEqual(date, "2026-12-22")
        self.assertEqual(supplier, "ALMACENES EXITO S.A")
        self.assertEqual(items[0]["precio"], 3840.0)
        self.assertEqual(items[0]["hora"], "15:25:10")
        self.assertEqual(total, 3840.0)

    def test_parses_whole_peso_colombian_pos_amount_without_decimal_comma(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<Invoice>
            <IssueDate>2026-12-22</IssueDate>
            <IssueTime>15:25:10-05:00</IssueTime>
            <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item><Description>Producto</Description></Item>
                <Note languageLocaleID="linea1">3.840</Note>
            </InvoiceLine>
            <LegalMonetaryTotal><PayableAmount>3840.00</PayableAmount></LegalMonetaryTotal>
        </Invoice>"""

        items, _, _, _ = leer_factura(io.BytesIO(xml))
        self.assertEqual(items[0]["precio"], 3840.0)

    def test_invalid_pos_amount_falls_back_to_line_subtotal_plus_tax(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<Invoice>
            <IssueDate>2026-12-22</IssueDate>
            <IssueTime>15:25:10-05:00</IssueTime>
            <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item><Description>Producto</Description></Item>
                <Note languageLocaleID="linea1">importe-no-valido</Note>
                <LineExtensionAmount>3226.89</LineExtensionAmount>
                <TaxTotal><TaxAmount>613.11</TaxAmount></TaxTotal>
            </InvoiceLine>
            <LegalMonetaryTotal><PayableAmount>3840.00</PayableAmount></LegalMonetaryTotal>
        </Invoice>"""

        items, _, _, _ = leer_factura(io.BytesIO(xml))
        self.assertEqual(items[0]["precio"], 3840.0)

    def test_invoice_time_without_seconds_is_normalized_to_hh_mm_ss(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<Invoice>
            <IssueDate>2026-12-22</IssueDate>
            <IssueTime>09:07-05:00</IssueTime>
            <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item><Description>Producto</Description></Item>
                <LineExtensionAmount>1000.00</LineExtensionAmount>
            </InvoiceLine>
            <LegalMonetaryTotal><PayableAmount>1000.00</PayableAmount></LegalMonetaryTotal>
        </Invoice>"""

        items, _, _, _ = leer_factura(io.BytesIO(xml))
        self.assertEqual(items[0]["hora"], "09:07:00")

    def test_attached_document_uses_embedded_invoice_time_not_container_time(self):
        import io
        from parser_xml import leer_factura

        xml = b"""<AttachedDocument>
          <IssueTime>20:25:17-05:00</IssueTime>
          <Attachment><ExternalReference><Description><![CDATA[
            <Invoice>
              <IssueDate>2026-12-22</IssueDate>
              <IssueTime>15:25:10-05:00</IssueTime>
              <InvoiceLine>
                <InvoicedQuantity>1</InvoicedQuantity>
                <Item><Description>Producto</Description></Item>
                <Note languageLocaleID="linea1">3.840,00</Note>
              </InvoiceLine>
              <LegalMonetaryTotal><PayableAmount>3840.00</PayableAmount></LegalMonetaryTotal>
            </Invoice>
          ]]></Description></ExternalReference></Attachment>
        </AttachedDocument>"""

        items, _, _, total = leer_factura(io.BytesIO(xml))
        self.assertEqual(items[0]["hora"], "15:25:10")
        self.assertEqual(items[0]["precio"], 3840.0)
        self.assertEqual(total, 3840.0)


if __name__ == "__main__":
    unittest.main()
