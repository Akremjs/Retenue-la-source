# -*- coding: utf-8 -*-
import base64
import logging
import os
import re
from xml.etree import ElementTree as ET

from odoo import _, models
from odoo.exceptions import UserError
from odoo.modules.module import get_module_path

_logger = logging.getLogger(__name__)


class RetenueSourceTejXml(models.AbstractModel):
    _name = "retenue.source.tej.xml"
    _description = "Générateur XML TEJ DeclarationsRS"

    def _clean_matricule(self, value):
        """Normalize Tunisian tax ID: 7 digits + letter (pad digits)."""
        raw = (value or "").replace(" ", "").replace("/", "").upper()
        match = re.match(r"^(\d{1,7})([A-Z])$", raw)
        if match:
            return match.group(1).zfill(7) + match.group(2)
        return raw

    def _category_code(self, category):
        return "PM" if category == "pm" else "PP"

    def _tej_date(self, value):
        """TEJ expects DD/MM/YYYY."""
        if not value:
            return ""
        return value.strftime("%d/%m/%Y")

    def _tej_amount_millimes(self, amount):
        """TEJ amounts are integers in millimes (1 TND = 1000 millimes)."""
        return int(round((amount or 0.0) * 1000.0))

    def _add_declarant(self, parent, company):
        declarant = ET.SubElement(parent, "Declarant")
        ET.SubElement(declarant, "TypeIdentifiant").text = company.rs_tej_id_type or "1"
        ET.SubElement(declarant, "Identifiant").text = self._clean_matricule(company.vat)
        ET.SubElement(declarant, "CategorieContribuable").text = self._category_code(
            company.rs_tej_category or "pm"
        )

    def _add_reference(self, parent, declaration):
        ref = ET.SubElement(parent, "ReferenceDeclaration")
        ET.SubElement(ref, "ActeDepot").text = declaration.acte_depot or "0"
        ET.SubElement(ref, "AnneeDepot").text = str(declaration.year)
        ET.SubElement(ref, "MoisDepot").text = declaration.month

    def _add_beneficiary(self, parent, partner):
        benef = ET.SubElement(parent, "Beneficiaire")
        id_taxpayer = ET.SubElement(benef, "IdTaxpayer")
        id_type = partner.rs_tej_id_type or "1"
        if id_type == "1":
            node = ET.SubElement(id_taxpayer, "MatriculeFiscal")
            ET.SubElement(node, "TypeIdentifiant").text = "1"
            ET.SubElement(node, "Identifiant").text = self._clean_matricule(partner.vat)
            ET.SubElement(node, "CategorieContribuable").text = self._category_code(
                partner.rs_tej_category or "pm"
            )
        elif id_type == "2":
            node = ET.SubElement(id_taxpayer, "CIN")
            ET.SubElement(node, "TypeIdentifiant").text = "2"
            ET.SubElement(node, "Identifiant").text = self._clean_matricule(partner.vat or partner.ref)
            if partner.rs_tej_birth_date:
                ET.SubElement(node, "DateNaissance").text = self._tej_date(partner.rs_tej_birth_date)
            ET.SubElement(node, "CategorieContribuable").text = self._category_code(
                partner.rs_tej_category or "pp"
            )
        elif id_type == "3":
            node = ET.SubElement(id_taxpayer, "Passeport")
            ET.SubElement(node, "TypeIdentifiant").text = "3"
            ET.SubElement(node, "Identifiant").text = self._clean_matricule(partner.vat or partner.ref)
            if partner.rs_tej_birth_date:
                ET.SubElement(node, "DateNaissance").text = self._tej_date(partner.rs_tej_birth_date)
            ET.SubElement(node, "Pays").text = partner.rs_tej_id_country_id.code or "TN"
            ET.SubElement(node, "CategorieContribuable").text = self._category_code(
                partner.rs_tej_category or "pp"
            )
        else:
            node = ET.SubElement(id_taxpayer, "AutreIdentifiantFiscal")
            ET.SubElement(node, "TypeIdentifiant").text = id_type
            ET.SubElement(node, "Identifiant").text = self._clean_matricule(partner.vat or partner.ref)
            ET.SubElement(node, "Pays").text = partner.rs_tej_id_country_id.code or "TN"
            ET.SubElement(node, "CategorieContribuable").text = self._category_code(
                partner.rs_tej_category or "pm"
            )

        # TEJ XSD expects 1/0, not true/false
        ET.SubElement(benef, "Resident").text = "1" if partner.rs_tej_resident else "0"
        # Official TEJ element name (historical typo in schema)
        ET.SubElement(benef, "NometprenonOuRaisonsociale").text = partner.name or ""
        address_parts = [
            partner.street or "",
            partner.street2 or "",
            " ".join(x for x in [partner.zip or "", partner.city or ""] if x),
            partner.country_id.name if partner.country_id else "",
        ]
        ET.SubElement(benef, "Adresse").text = ", ".join(p for p in address_parts if p).strip()
        if partner.rs_tej_activity:
            ET.SubElement(benef, "Activite").text = partner.rs_tej_activity
        if partner.email or partner.phone or partner.mobile:
            contact = ET.SubElement(benef, "InfosContact")
            if partner.email:
                ET.SubElement(contact, "AdresseMail").text = partner.email
            if partner.phone or partner.mobile:
                ET.SubElement(contact, "NumTel").text = partner.phone or partner.mobile

    def _tej_vat_rate(self, amount_untaxed, amount_tax):
        """Return TEJ VAT rate. Snap to official TN rates to avoid Odoo rounding noise."""
        if not amount_untaxed:
            return 0.0
        raw_rate = (amount_tax or 0.0) * 100.0 / amount_untaxed
        for standard in (0.0, 7.0, 13.0, 19.0):
            if abs(raw_rate - standard) <= 0.51:
                return standard
        return round(raw_rate, 3)

    def _tej_amounts(self, record):
        """
        Amounts for TEJ XML in millimes (integers).

        TEJ rule: MontantTVA must equal MontantHT * TauxTVA / 100.
        """
        montant_ht = round(record.amount_untaxed or 0.0, 3)
        vat_rate = self._tej_vat_rate(montant_ht, record.amount_tax or 0.0)
        vat_rate = float("%.2f" % vat_rate)
        montant_tva = round(montant_ht * vat_rate / 100.0, 3)
        montant_rs = round(record.withholding_tax_amount or 0.0, 3)
        montant_ttc = round(montant_ht + montant_tva, 3)
        montant_net = round(montant_ttc - montant_rs, 3)
        ht_m = self._tej_amount_millimes(montant_ht)
        # Keep TVA coherent with TEJ integer rule on millimes
        tva_m = int(round(ht_m * vat_rate / 100.0))
        ttc_m = ht_m + tva_m
        rs_m = self._tej_amount_millimes(montant_rs)
        net_m = ttc_m - rs_m
        return {
            "ht": ht_m,
            "vat_rate": vat_rate,
            "tva": tva_m,
            "ttc": ttc_m,
            "rs": rs_m,
            "net": net_m,
            "rs_rate": float("%.2f" % (record.tax_rate or 0.0)),
        }

    def _normalize_tej_operation_code(self, tej_code):
        """Map legacy placeholder codes to official TEJ IdTypeOperation values."""
        legacy = {
            "RS01": "RS7_000001",
            "RS02": "RS7_000002",
            "RS03": "RS7_000003",
            "RS04": "RS7_000004",
            "RS05": "RS7_000005",
            "RS06": "RS7_000006",
            "RS07": "RS7_000007",
        }
        code = (tej_code or "").strip()
        return legacy.get(code, code)

    def _add_operation(self, parent, record):
        op = ET.SubElement(parent, "Operation")
        tej_code = record.rs_type_id.tej_code if record.rs_type_id else ""
        op.set("IdTypeOperation", self._normalize_tej_operation_code(tej_code))
        amounts = self._tej_amounts(record)
        ET.SubElement(op, "AnneeFacturation").text = record.invoice_year or str(record.date_reglement.year)
        # Present in official TEJ samples
        ET.SubElement(op, "CNPC").text = "0"
        ET.SubElement(op, "P_Charge").text = "0"
        ET.SubElement(op, "MontantHT").text = str(amounts["ht"])
        ET.SubElement(op, "TauxRS").text = "%.2f" % amounts["rs_rate"]
        ET.SubElement(op, "TauxTVA").text = "%.2f" % amounts["vat_rate"]
        ET.SubElement(op, "MontantTVA").text = str(amounts["tva"])
        ET.SubElement(op, "MontantTTC").text = str(amounts["ttc"])
        ET.SubElement(op, "MontantRS").text = str(amounts["rs"])
        ET.SubElement(op, "MontantNetServi").text = str(amounts["net"])
        # No Devise block for TND: CodeDevise 'TND' is rejected by TEJ enum

    def _add_certificate(self, parent, record):
        cert = ET.SubElement(parent, "Certificat")
        partner = record.partner_id.commercial_partner_id
        self._add_beneficiary(cert, partner)
        ET.SubElement(cert, "DatePayement").text = self._tej_date(record.date_reglement)
        ET.SubElement(cert, "Ref_certif_chez_declarant").text = record.certificate_number or record.name
        ops = ET.SubElement(cert, "ListeOperations")
        self._add_operation(ops, record)
        amounts = self._tej_amounts(record)
        totals = ET.SubElement(cert, "TotalPayement")
        ET.SubElement(totals, "TotalMontantHT").text = str(amounts["ht"])
        ET.SubElement(totals, "TotalMontantTVA").text = str(amounts["tva"])
        ET.SubElement(totals, "TotalMontantTTC").text = str(amounts["ttc"])
        ET.SubElement(totals, "TotalMontantRS").text = str(amounts["rs"])
        # TotalTaxes is element-only in XSD — omit empty text node
        ET.SubElement(totals, "TotalMontantNetServi").text = str(amounts["net"])

    def _validate_required(self, declaration):
        company = declaration.company_id
        if not self._clean_matricule(company.vat):
            raise UserError(_("Renseignez le matricule fiscal (VAT) de la société déclarante."))
        for line in declaration.line_ids:
            rec = line.record_id
            partner = rec.partner_id.commercial_partner_id
            ident = self._clean_matricule(partner.vat or partner.ref)
            if not ident:
                raise UserError(
                    _("Identifiant fiscal manquant pour le bénéficiaire %s.") % partner.display_name
                )
            if (partner.rs_tej_id_type or "1") == "1" and not re.match(r"^\d{7}[A-Z]$", ident):
                raise UserError(
                    _(
                        "Matricule fiscal invalide pour %s (%s). "
                        "Format attendu TEJ : 7 chiffres + 1 lettre (ex. 0123456X)."
                    )
                    % (partner.display_name, ident)
                )
            if not rec.rs_type_id or not rec.rs_type_id.tej_code:
                raise UserError(_("Code TEJ manquant sur %s.") % rec.display_name)

    def _maybe_validate_xsd(self, xml_string):
        module_path = get_module_path("retenue_source_tn")
        xsd_path = os.path.join(module_path, "data", "tej", "TEJDeclarationRS_v1.0.xsd")
        if not os.path.isfile(xsd_path):
            return
        try:
            from lxml import etree
        except ImportError:
            _logger.info("lxml unavailable — skip XSD validation")
            return
        try:
            schema = etree.XMLSchema(etree.parse(xsd_path))
            doc = etree.fromstring(xml_string.encode("utf-8"))
            if not schema.validate(doc):
                raise UserError(
                    _("XML non conforme au XSD TEJ:\n%s") % schema.error_log.filter_from_errors()
                )
        except UserError:
            raise
        except Exception as exc:
            _logger.warning("XSD validation skipped: %s", exc)

    def generate_xml(self, declaration):
        self._validate_required(declaration)
        root = ET.Element("DeclarationsRS")
        root.set("VersionSchema", declaration.company_id.rs_tej_schema_version or "1.0")
        self._add_declarant(root, declaration.company_id)
        self._add_reference(root, declaration)

        if declaration.acte_depot == "1":
            block = ET.SubElement(root, "ModifierCertificats")
        else:
            block = ET.SubElement(root, "AjouterCertificats")

        for line in declaration.line_ids:
            self._add_certificate(block, line.record_id)

        xml_string = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
            root, encoding="unicode"
        )
        self._maybe_validate_xsd(xml_string)
        return base64.b64encode(xml_string.encode("utf-8"))
