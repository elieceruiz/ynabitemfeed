import base64
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

import metro


class MetroTripTests(unittest.TestCase):
    def message(self, rows, received=None):
        html = (
            "<table><tr><th>Fecha</th><th>Local</th><th>Tipo</th><th>Valor</th></tr>"
            + "".join(
                f"<tr><td>{date}</td><td>{local}</td><td>{kind}</td><td>{amount}</td></tr>"
                for date, local, kind, amount in rows
            )
            + "</table>"
        )
        encoded = base64.urlsafe_b64encode(html.encode()).decode().rstrip("=")
        return {
            "id": "civica-summary-1",
            "internalDate": str(int((received or datetime(2026, 12, 14, 21, tzinfo=ZoneInfo("America/Bogota"))).timestamp() * 1000)),
            "payload": {
                "headers": [
                    {"name": "From", "value": "Cívica <servicioalcliente@civica.com.co>"},
                    {"name": "Subject", "value": "Cívica: Resumen de movimientos recientes de tu tarjeta"},
                ],
                "mimeType": "text/html",
                "body": {"data": encoded},
            },
        }

    def test_only_pago_de_viaje_after_cutoff_is_extracted(self):
        message = self.message([
            ("14/12/2026 8:23:33 p. m.", "Nequi", "Recarga virtual", "(C) $3.820"),
            ("14/12/2026 8:19:10 p. m.", "metro(a;b;j;k;p) - est oc tq3e", "Pago de viaje", "(D) $3.820"),
            ("14/12/2026 7:31:39 p. m.", "App Lectora", "Actualización de saldo en la tarjeta", "(C) $3.820"),
        ])
        trips = metro.parsear_movimientos_civica(message)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["time"], "20:19")
        self.assertEqual(trips[0]["amount"], 3820)
        self.assertEqual(trips[0]["date"], "2026-12-14")

    def test_cutoff_is_strictly_2000_colombia(self):
        message = self.message([
            ("14/12/2026 7:59:59 p. m.", "Metro", "Pago de viaje", "$3.820"),
            ("14/12/2026 8:00:00 p. m.", "Metro", "Pago de viaje", "$3.820"),
        ])
        trips = metro.parsear_movimientos_civica(message)
        self.assertEqual([trip["time"] for trip in trips], ["20:00"])

    def test_station_catalog_excludes_cables_and_metroplus(self):
        self.assertIn("Estadio", metro.ESTACIONES)
        self.assertIn("Oriente", metro.ESTACIONES)
        self.assertNotIn("Santo Domingo", metro.ESTACIONES)
        self.assertNotIn("Universidad de Medellín", metro.ESTACIONES)
        self.assertEqual(list(metro.ESTACIONES), sorted(metro.ESTACIONES, key=str.casefold))

    def test_existing_trip_lookup_requires_date_amount_and_time_in_memo(self):
        trip = {"date": "2026-12-14", "amount": 3820, "time": "20:19"}
        transactions = [
            {"id": "wrong-time", "date": trip["date"], "amount": -3820000, "memo": "Poblado A Madera (19:19)"},
            {"id": "match", "date": trip["date"], "amount": -3820000, "memo": "Estadio A Madera (20:19)"},
        ]
        with patch.object(metro, "_get", return_value={"transactions": transactions}):
            found = metro.viajes_ynab_existentes("budget", "civica-account", trip)
        self.assertEqual([tx["id"] for tx in found], ["match"])

    def test_creation_uses_civica_account_and_green_flag(self):
        trip = {"date": "2026-12-14", "amount": 3820, "time": "20:19"}
        created = {"id": "new-trip"}
        with patch.object(metro, "_post", return_value={"transaction": created}) as post:
            result = metro.crear_viaje_metro(
                "budget", "civica-account", "transport-category", trip, "Estadio", "Madera"
            )
        payload = post.call_args.args[1]["transaction"]
        self.assertEqual(payload["account_id"], "civica-account")
        self.assertEqual(payload["amount"], -3820000)  # Outflow: Spending
        self.assertEqual(payload["payee_name"], "Metro de Medellín")
        self.assertEqual(payload["category_id"], "transport-category")
        self.assertEqual(payload["memo"], "ESTADIO A MADERA (20:19)")
        self.assertEqual(payload["flag_color"], "green")
        self.assertEqual(payload["cleared"], "cleared")
        self.assertTrue(payload["approved"])
        self.assertEqual(result["id"], "new-trip")


if __name__ == "__main__":
    unittest.main()
