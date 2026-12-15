import base64
import unittest
from datetime import datetime

from zoneinfo import ZoneInfo
from unittest.mock import patch

import civica


def gmail_message(received_at, amount="2.019", message_id="msg-1"):
    body = (
        "Recarga en Cívica - Metro de Medellín\n"
        f"Hiciste una recarga a tu Cívica por ${amount}\n"
        "Estado: Exitoso\n"
        "Valor: ${amount}\n"
        "Número de Cívica: 10280232"
    )
    encoded = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return {
        "id": message_id,
        "internalDate": str(int(received_at.timestamp() * 1000)),
        "payload": {
            "headers": [
                {"name": "From", "value": "Nequi <somos@nequi.com.co>"},
                {"name": "Subject", "value": ":) la recarga de tu Cívica con Nequi fue exitosa."},
            ],
            "mimeType": "text/plain",
            "body": {"data": encoded},
        },
    }


class CivicaEmailTests(unittest.TestCase):
    def test_parses_real_nequi_html_only_confirmation(self):
        received = datetime(2026, 12, 14, 15, 23, tzinfo=ZoneInfo("America/Bogota"))
        html = """
        <html><body>
          <table><tr><td>Recarga en Cívica - Metro de Medellín</td></tr>
          <tr><td>Hiciste una recarga a tu Cívica por $2.019</td></tr>
          <tr><td>Estado: Exitoso</td></tr>
          <tr><td>Valor: $2.019</td></tr></table>
        </body></html>
        """
        encoded = base64.urlsafe_b64encode(html.encode()).decode().rstrip("=")
        message = gmail_message(received)
        message["payload"] = {
            "headers": message["payload"]["headers"],
            "mimeType": "text/html",
            "body": {"data": encoded},
        }
        parsed = civica.parsear_correo_civica(message)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["amount"], 2019)
        self.assertEqual(parsed["received_time"], "15:23")
        self.assertEqual(parsed["memo"], "NEQUI A CÍVICA (15:23)")

    def test_ignores_messages_before_cutoff(self):
        received = datetime(2026, 12, 14, 14, 59, 59, tzinfo=ZoneInfo("America/Bogota"))
        self.assertIsNone(civica.parsear_correo_civica(gmail_message(received)))

    def test_accepts_message_exactly_at_cutoff(self):
        received = civica.CORTE_LOCAL
        parsed = civica.parsear_correo_civica(gmail_message(received))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["date"], "2026-12-14")
        self.assertEqual(parsed["received_time"], "15:00")
        self.assertEqual(parsed["memo"], "NEQUI A CÍVICA (15:00)")
        self.assertEqual(parsed["amount"], 2019)

    def test_uses_gmail_received_time_not_receipt_time(self):
        received = datetime(2026, 12, 14, 15, 36, tzinfo=ZoneInfo("America/Bogota"))
        parsed = civica.parsear_correo_civica(gmail_message(received, amount="2.019"))
        self.assertEqual(parsed["memo"], "NEQUI A CÍVICA (15:36)")

    def test_rejects_non_nequi_or_unsuccessful_message(self):
        received = datetime(2026, 12, 14, 16, 0, tzinfo=ZoneInfo("America/Bogota"))
        message = gmail_message(received)
        message["payload"]["headers"][0]["value"] = "other@example.com"
        self.assertIsNone(civica.parsear_correo_civica(message))


class CivicaTransferTests(unittest.TestCase):
    def setUp(self):
        self.fresh_mirror = patch.object(civica, "_assert_ynab_mirror_fresh")
        self.fresh_mirror.start()
        self.addCleanup(self.fresh_mirror.stop)
        self.recarga = {
            "amount": 2019,
            "date": "2026-12-14",
            "memo": "NEQUI A CÍVICA (15:23)",
        }

    def test_resolves_accounts_by_exact_names(self):
        accounts = [
            {"id": "civica-id", "name": "Cívica", "deleted": False},
            {"id": "other", "name": "Other", "deleted": False},
            {"id": "nequi-id", "name": "Nequi", "deleted": False},
        ]
        source, destination = civica.resolver_cuentas_transferencia(accounts)
        self.assertEqual(source["id"], "nequi-id")
        self.assertEqual(destination["id"], "civica-id")

    def test_transfer_payload_is_linked_cleared_and_green(self):
        with patch.object(civica, "_post", return_value={"transaction": {"id": "tx-1"}}) as post:
            result = civica.crear_transferencia_civica(
                "budget", "nequi-id", "civica-id", "transfer-payee-civica", self.recarga
            )
        payload = post.call_args.args[1]["transaction"]
        self.assertEqual(payload["account_id"], "nequi-id")
        self.assertEqual(payload["payee_id"], "transfer-payee-civica")
        self.assertNotIn("transfer_account_id", payload)
        self.assertEqual(payload["amount"], -2019000)
        self.assertEqual(payload["date"], "2026-12-14")
        self.assertEqual(payload["memo"], "NEQUI A CÍVICA (15:23)")
        self.assertEqual(payload["cleared"], "cleared")
        self.assertEqual(payload["flag_color"], "green")
        self.assertTrue(payload["approved"])
        self.assertEqual(result["id"], "tx-1")


    def test_converts_existing_bank_spending_to_linked_transfer(self):
        bank_tx = {
            "id": "bank-import-1",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "transfer_account_id": None,
            "deleted": False,
        }
        converted = {
            **bank_tx,
            "transfer_account_id": "civica-id",
            "transfer_transaction_id": "mirror-1",
            "approved": True,
            "cleared": "cleared",
            "flag_color": "green",
        }
        with patch.object(civica, "_get", return_value={"transactions": [bank_tx]}), \
             patch.object(civica, "_put", return_value={"transaction": converted}) as put, \
             patch.object(civica, "_post") as post:
            result = civica.conciliar_recarga_civica(
                "budget",
                {"id": "nequi-id"},
                {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                self.recarga,
            )
        payload = put.call_args.args[1]["transaction"]
        self.assertEqual(result["status"], "converted_bank_import")
        self.assertEqual(put.call_args.args[0], "/budgets/budget/transactions/bank-import-1")
        self.assertEqual(payload["payee_id"], "transfer-payee-civica")
        self.assertIsNone(payload["category_id"])
        self.assertEqual(payload["memo"], self.recarga["memo"])
        self.assertEqual(payload["cleared"], "cleared")
        self.assertTrue(payload["approved"])
        self.assertEqual(payload["flag_color"], "green")
        post.assert_not_called()

    def test_creates_transfer_only_when_no_bank_debit_exists(self):
        created = {
            "id": "new-transfer",
            "transfer_account_id": "civica-id",
            "approved": True,
            "cleared": "cleared",
            "flag_color": "green",
        }
        with patch.object(civica, "_get", return_value={"transactions": []}), \
             patch.object(civica, "_post", return_value={"transaction": created}) as post:
            result = civica.conciliar_recarga_civica(
                "budget",
                {"id": "nequi-id"},
                {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                self.recarga,
            )
        self.assertEqual(result["status"], "created_transfer")
        payload = post.call_args.args[1]["transaction"]
        self.assertTrue(payload["approved"])
        self.assertEqual(payload["payee_id"], "transfer-payee-civica")
        self.assertNotIn("transfer_account_id", payload)
        self.assertEqual(payload["flag_color"], "green")

    def test_recreates_transfer_when_previous_link_was_deleted(self):
        deleted_transfer = {
            "id": "deleted-transfer",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "transfer_account_id": "civica-id",
            "deleted": True,
        }
        created = {
            "id": "replacement-transfer",
            "transfer_account_id": "civica-id",
            "approved": True,
            "cleared": "cleared",
            "flag_color": "green",
        }
        with patch.object(civica, "_get", return_value={"transactions": [deleted_transfer]}), \
             patch.object(civica, "_post", return_value={"transaction": created}) as post, \
             patch.object(civica, "_put") as put:
            result = civica.conciliar_recarga_civica(
                "budget",
                {"id": "nequi-id"},
                {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                self.recarga,
            )
        self.assertEqual(result["status"], "created_transfer")
        self.assertEqual(result["transaction"]["id"], "replacement-transfer")
        post.assert_called_once()
        put.assert_not_called()

    def test_existing_transfer_requires_both_reciprocal_sides(self):
        source = {
            "id": "source-transfer",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "transfer_account_id": "civica-id",
            "transfer_transaction_id": "destination-transfer",
        }
        destination = {
            "id": "destination-transfer",
            "date": self.recarga["date"],
            "amount": 2019000,
            "memo": self.recarga["memo"],
            "transfer_account_id": "nequi-id",
            "transfer_transaction_id": "source-transfer",
        }
        with patch.object(civica, "_get", side_effect=[
            {"transactions": [source]}, {"transactions": [destination]}
        ]), patch.object(civica, "_delete") as delete, patch.object(civica, "_post") as post:
            result = civica.conciliar_recarga_civica(
                "budget", {"id": "nequi-id"},
                {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                self.recarga,
            )
        self.assertEqual(result["status"], "already_linked")
        delete.assert_not_called()
        post.assert_not_called()

    def test_repairs_source_side_when_destination_half_was_deleted(self):
        orphan = {
            "id": "orphan-source",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "transfer_account_id": "civica-id",
            "transfer_transaction_id": "missing-destination",
        }
        created = {"id": "repaired-transfer", "transfer_account_id": "civica-id"}
        with patch.object(civica, "_get", side_effect=[
            {"transactions": [orphan]}, {"transactions": []},
            {"transactions": []}, {"transactions": []},
            {"transactions": []}, {"transactions": []},
        ]), patch.object(civica, "_delete") as delete, \
             patch.object(civica, "_post", return_value={"transaction": created}) as post:
            result = civica.conciliar_recarga_civica(
                "budget", {"id": "nequi-id"},
                {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                self.recarga,
            )
        self.assertEqual(result["status"], "created_transfer")
        delete.assert_called_once_with("/budgets/budget/transactions/orphan-source")
        post.assert_called_once()

    def test_does_not_modify_ambiguous_bank_debits(self):
        candidate = {
            "id": "bank-import",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "deleted": False,
        }
        with patch.object(civica, "_get", return_value={"transactions": [candidate, candidate.copy()]}), \
             patch.object(civica, "_put") as put:
            with self.assertRaisesRegex(RuntimeError, "varios débitos"):
                civica.conciliar_recarga_civica(
                    "budget",
                    {"id": "nequi-id"},
                    {"id": "civica-id", "transfer_payee_id": "transfer-payee-civica"},
                    self.recarga,
                )
        put.assert_not_called()

    def test_stale_mirror_blocks_existing_transfer_check(self):
        with patch.object(
            civica, "_assert_ynab_mirror_fresh",
            side_effect=RuntimeError("Atlas YNAB mirror is stale"),
        ), patch.object(civica, "_get") as get:
            with self.assertRaisesRegex(RuntimeError, "mirror is stale"):
                civica.transferencia_civica_existente(
                    "budget", "nequi-id", "civica-id", self.recarga,
                    "transfer-payee-civica",
                )
        get.assert_not_called()

    def test_existing_transfer_is_detected_by_destination_transfer_payee(self):
        existing = {
            "id": "existing-payee-transfer",
            "payee_id": "transfer-payee-civica",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "deleted": False,
        }
        with patch.object(civica, "_get", return_value={"transactions": [existing]}):
            found = civica.transferencia_civica_existente(
                "budget",
                "nequi-id",
                "civica-id",
                self.recarga,
                "transfer-payee-civica",
            )
        self.assertEqual(found["id"], "existing-payee-transfer")

    def test_deleted_transfer_is_not_treated_as_existing(self):
        deleted = {
            "id": "deleted-transfer",
            "transfer_account_id": "civica-id",
            "date": self.recarga["date"],
            "amount": -2019000,
            "memo": self.recarga["memo"],
            "deleted": True,
        }
        with patch.object(civica, "_get", return_value={"transactions": [deleted]}):
            found = civica.transferencia_civica_existente(
                "budget", "nequi-id", "civica-id", self.recarga
            )
        self.assertIsNone(found)

    def test_duplicate_match_prevents_second_creation(self):
        with patch.object(civica, "_get", return_value={
            "transactions": [{
                "id": "existing",
                "transfer_account_id": "civica-id",
                "date": self.recarga["date"],
                "amount": -2019000,
                "memo": self.recarga["memo"],
            }]
        }):
            existing = civica.transferencia_civica_existente(
                "budget", "nequi-id", "civica-id", self.recarga
            )
        self.assertEqual(existing["id"], "existing")


if __name__ == "__main__":
    unittest.main()
