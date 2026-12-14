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
                "budget", "nequi-id", "civica-id", self.recarga
            )
        payload = post.call_args.args[1]["transaction"]
        self.assertEqual(payload["account_id"], "nequi-id")
        self.assertEqual(payload["transfer_account_id"], "civica-id")
        self.assertEqual(payload["amount"], -2019000)
        self.assertEqual(payload["date"], "2026-12-14")
        self.assertEqual(payload["memo"], "NEQUI A CÍVICA (15:23)")
        self.assertEqual(payload["cleared"], "cleared")
        self.assertEqual(payload["flag_color"], "green")
        self.assertEqual(result["id"], "tx-1")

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
