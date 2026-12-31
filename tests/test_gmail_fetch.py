import io
import unittest
import zipfile

from gmail_fetch import extraer_xml, resolver_hora_factura
from parser_xml import leer_factura


def invoice_xml():
    return b"""<?xml version="1.0" encoding="UTF-8"?>
    <Invoice>
      <IssueDate>2026-12-22</IssueDate>
      <IssueTime>15:25:10-05:00</IssueTime>
      <AccountingSupplierParty>
        <Party><PartyLegalEntity><RegistrationName>BUSCALIBRE S.A.S.</RegistrationName></PartyLegalEntity></Party>
      </AccountingSupplierParty>
      <InvoiceLine>
        <InvoicedQuantity>1</InvoicedQuantity>
        <Item><Description>Producto A</Description></Item>
        <LineExtensionAmount>10000.00</LineExtensionAmount>
      </InvoiceLine>
      <InvoiceLine>
        <InvoicedQuantity>2</InvoicedQuantity>
        <Item><Description>Producto B</Description></Item>
        <LineExtensionAmount>20000.00</LineExtensionAmount>
      </InvoiceLine>
      <LegalMonetaryTotal><PayableAmount>30000.00</PayableAmount></LegalMonetaryTotal>
    </Invoice>"""




def attached_document_xml():
    invoice = invoice_xml().decode("utf-8")
    return (
        '<AttachedDocument><IssueTime>20:25:17-05:00</IssueTime>'
        '<Attachment><ExternalReference><Description><![CDATA['
        + invoice
        + ']]></Description></ExternalReference></Attachment></AttachedDocument>'
    ).encode("utf-8")


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


class ZipInvoiceSelectionTests(unittest.TestCase):
    def test_selects_valid_ubl_instead_of_alphabetically_first_auxiliary_xml(self):
        auxiliary = b"""<?xml version="1.0"?><ApplicationResponse>
          <IssueDate>2026-12-22</IssueDate>
        </ApplicationResponse>"""
        expected_invoice = attached_document_xml()
        archive = make_zip([
            ("00-ApplicationResponse.xml", auxiliary),
            ("01-AttachedDocument.xml", expected_invoice),
            ("readme.txt", b"not an invoice"),
        ])

        extracted = extraer_xml({"filename": "buscalibre.zip", "data": archive})

        self.assertEqual(extracted, expected_invoice)
        items, date, supplier, total = leer_factura(io.BytesIO(extracted))
        self.assertEqual(date, "2026-12-22")
        self.assertEqual(supplier, "BUSCALIBRE S.A.S.")
        self.assertEqual(total, 30000.0)
        self.assertEqual([item["producto"] for item in items], ["Producto A", "Producto B"])
        self.assertEqual([item["hora"] for item in items], ["15:25:10", "15:25:10"])

    def test_scans_nested_xml_entries_and_skips_invalid_candidates(self):
        expected_invoice = invoice_xml()
        archive = make_zip([
            ("metadata/response.xml", b"<ApplicationResponse/>"),
            ("documents/invoice.xml", expected_invoice),
        ])

        extracted = extraer_xml({"filename": "documentos.zip", "data": archive})

        self.assertEqual(extracted, expected_invoice)

    def test_returns_none_when_zip_has_no_valid_invoice(self):
        archive = make_zip([
            ("response.xml", b"<ApplicationResponse/>"),
            ("notes.txt", b"not XML"),
        ])

        self.assertIsNone(
            extraer_xml({"filename": "documentos.zip", "data": archive})
        )

    def test_invalid_zip_returns_none(self):
        self.assertIsNone(
            extraer_xml({"filename": "documentos.zip", "data": b"not a zip"})
        )

    def test_standalone_xml_keeps_existing_passthrough_behavior(self):
        xml = b"<Invoice><incomplete-but-original-data/></Invoice>"

        self.assertEqual(
            extraer_xml({"filename": "factura.xml", "data": xml}),
            xml,
        )

    def test_non_xml_attachment_is_ignored(self):
        self.assertIsNone(
            extraer_xml({"filename": "factura.pdf", "data": b"PDF"})
        )


class InvoiceTimeFallbackTests(unittest.TestCase):
    def test_keeps_valid_invoice_time(self):
        self.assertEqual(
            resolver_hora_factura("14:32:09", "21:55", "2026-12-30", "2026-12-30"),
            ("14:32:09", "factura"),
        )

    def test_uses_email_time_when_invoice_time_is_midnight_same_day(self):
        self.assertEqual(
            resolver_hora_factura("00:00:00", "21:55", "2026-12-30", "2026-12-30"),
            ("21:55", "correo"),
        )

    def test_uses_email_time_when_invoice_time_is_missing_same_day(self):
        self.assertEqual(
            resolver_hora_factura(None, "21:55", "2026-12-30", "2026-12-30"),
            ("21:55", "correo"),
        )

    def test_does_not_use_email_time_when_dates_differ(self):
        self.assertEqual(
            resolver_hora_factura("00:00:00", "21:55", "2026-12-31", "2026-12-30"),
            ("00:00:00", "factura"),
        )

    def test_does_not_invent_time_when_email_time_is_unavailable(self):
        self.assertEqual(
            resolver_hora_factura("00:00:00", None, "2026-12-30", "2026-12-30"),
            ("00:00:00", "factura"),
        )
        self.assertEqual(
            resolver_hora_factura(None, None, "2026-12-30", "2026-12-30"),
            (None, None),
        )


class EmailReceiptTimeFormattingTests(unittest.TestCase):
    def test_email_fallback_preserves_seconds(self):
        self.assertEqual(
            resolver_hora_factura("00:00:00", "21:55:39", "2026-12-30", "2026-12-30"),
            ("21:55:39", "correo"),
        )


if __name__ == "__main__":
    unittest.main()
