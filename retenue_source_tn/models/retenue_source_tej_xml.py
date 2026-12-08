# -*- coding: utf-8 -*-
import base64
import logging
import os
import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from xml.etree import ElementTree as ET

from odoo import _, models
from odoo.exceptions import UserError
from odoo.modules.module import get_module_path

_logger = logging.getLogger(__name__)

# Official TEJ operation codes (TEJ-CCT-RS V2.0 / TEJRSCodesOperations).
_OFFICIAL_CODES = {
    "RS1_000001",
    "RS1_000002",
    "RS2_000001",
    "RS2_000002",
    "RS2_000003",
    "RS2_000004",
    "RS3_000001",
    "RS3_000003",
    "RS3_000004",
    "RS3_000005",
    "RS4_000001",
    "RS4_000002",
    "RS5_000001",
    "RS5_000002",
    "RS5_000003",
    "RS6_000001",
    "RS6_000002",
    "RS6_000003",
    "RS6_000005",
    "RS7_000001",
    "RS7_000002",
    "RS7_000003",
    "RS7_000004",
    "RS7_000005",
    "RS8_000001",
    "RS8_000002",
    "RS8_000003",
    "RS9_000001",
    "RS9_000002",
    "RS9_000003",
    "RS9_000004",
    "RS9_000005",
    "RS9_000006",
    "RS9_000007",
    "RS9_000008",
    "RS11_000001",
}


class RetenueSourceTejXml(models.AbstractModel):
    _name = "retenue.source.tej.xml"
    _description = "Générateur XML TEJ DeclarationsRS"

    def _half_up(self, value):
        return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    def _tej_text(self, value):
        """Strip characters forbidden by TEJ-CCT-RS (accents, &, --, etc.)."""
        text = unicodedata.normalize("NFKD", value or "")
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        text = (
            text.replace("--", "-")
            .replace("/*", " ")
            .replace("&#", " ")
            .replace("'", " ")
            .replace("&", " ")
            .replace(";", " ")
            .replace("*", " ")
        )
        text = re.sub(r"[^0-9A-Za-z ,.\-+/()]", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    def _tej_phone(self, value):
        phone = (value or "").split("//")[0].split("/")[0]
        phone = re.sub(r"[^0-9+]", "", phone)
        return phone[:20]

    def _clean_matricule(self, value):
        """Normalize Tunisian tax ID: 7 digits + letter."""
        raw = re.sub(r"[^0-9A-Za-z]", "", value or "").upper()
        match = re.match(r"^(\d{1,7})([A-Z])$", raw)
        if match:
            return match.group(1).zfill(7) + match.group(2)
        return raw

    def _clean_cin(self, value):
        digits = re.sub(r"\D", "", value or "")
        return digits.zfill(8)[-8:] if digits else ""

    def _category_code(self, category):
        return "PM" if category == "pm" else "PP"

    def _tej_date(self, value):
        if not value:
            return ""
        return value.strftime("%d/%m/%Y")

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

    def _add_id_node(self, parent, tag, type_code, ident, category, birth=None, country=None):
        node = ET.SubElement(parent, tag)
        ET.SubElement(node, "TypeIdentifiant").text = type_code
        ET.SubElement(node, "Identifiant").text = ident
        if birth:
            ET.SubElement(node, "DateNaissance").text = self._tej_date(birth)
        if country:
            ET.SubElement(node, "Pays").text = country
        ET.SubElement(node, "CategorieContribuable").text = category
        return node

    def _add_beneficiary(self, parent, partner):
        benef = ET.SubElement(parent, "Beneficiaire")
        id_taxpayer = ET.SubElement(benef, "IdTaxpayer")
        id_type = partner.rs_tej_id_type or "1"
        category = self._category_code(partner.rs_tej_category or ("pp" if id_type in ("2", "3", "4") else "pm"))
        country = partner.rs_tej_id_country_id.code or "TN"
        if id_type == "1":
            self._add_id_node(id_taxpayer, "MatriculeFiscal", "1", self._clean_matricule(partner.vat), category)
        elif id_type == "2":
            self._add_id_node(
                id_taxpayer, "CIN", "2", self._clean_cin(partner.vat or partner.ref), category, partner.rs_tej_birth_date
            )
        elif id_type == "3":
            self._add_id_node(
                id_taxpayer,
                "Passeport",
                "3",
                self._tej_text(partner.vat or partner.ref),
                category,
                partner.rs_tej_birth_date,
                country,
            )
        elif id_type == "4":
            self._add_id_node(
                id_taxpayer,
                "CarteSejour",
                "4",
                self._tej_text(partner.vat or partner.ref),
                category,
                partner.rs_tej_birth_date,
                country,
            )
        else:
            self._add_id_node(
                id_taxpayer,
                "AutreIdentifiantFiscal",
                id_type,
                self._tej_text(partner.vat or partner.ref),
                category,
                country=country,
            )

        ET.SubElement(benef, "Resident").text = "1" if partner.rs_tej_resident else "0"
        ET.SubElement(benef, "NometprenonOuRaisonsociale").text = self._tej_text(partner.name)
        address_parts = [
            partner.street or "",
            partner.street2 or "",
            " ".join(x for x in [partner.zip or "", partner.city or ""] if x),
            partner.country_id.name if partner.country_id else "",
        ]
        ET.SubElement(benef, "Adresse").text = self._tej_text(", ".join(p for p in address_parts if p))
        activity = self._tej_text(partner.rs_tej_activity)
        if activity:
            ET.SubElement(benef, "Activite").text = activity
        phone = self._tej_phone(partner.phone or partner.mobile)
        email = (partner.email or "").strip()
        if email or phone:
            contact = ET.SubElement(benef, "InfosContact")
            if email:
                ET.SubElement(contact, "AdresseMail").text = email
            if phone:
                ET.SubElement(contact, "NumTel").text = phone

    def _tej_vat_rate(self, amount_untaxed, amount_tax):
        if not amount_untaxed:
            return 0.0
        raw_rate = (amount_tax or 0.0) * 100.0 / amount_untaxed
        for standard in (0.0, 7.0, 13.0, 19.0):
            if abs(raw_rate - standard) <= 0.51:
                return standard
        return round(raw_rate, 2)

    def _normalize_tej_operation_code(self, tej_code, rs_rate):
        """Map placeholder codes (RS01...) to official IdTypeOperation values."""
        code = (tej_code or "").strip().upper()
        rate = float("%.2f" % (rs_rate or 0.0))
        if code == "RS01":
            if abs(rate - 1.0) <= 0.05:
                return "RS7_000002"
            if abs(rate - 0.5) <= 0.05:
                return "RS7_000003"
            return "RS7_000001"
        legacy = {
            "RS02": "RS9_000004",
            "RS03": "RS2_000001",
            "RS04": "RS9_000002",
            "RS05": "RS2_000002",
            "RS06": "RS1_000002",
            "RS07": "RS5_000001",
        }
        return legacy.get(code, code)

    def _tej_amounts(self, record):
        """
        Amounts in millimes.

        MontantTVA = round(HT * TauxTVA / 100)
        MontantRS = round(TTC * TauxRS / 100)
        """
        ht_m = self._half_up(Decimal(str(record.amount_untaxed or 0.0)) * Decimal("1000"))
        vat_rate = Decimal(str(self._tej_vat_rate(record.amount_untaxed or 0.0, record.amount_tax or 0.0)))
        rs_rate = Decimal("%.2f" % (record.tax_rate or 0.0))
        tva_m = self._half_up(Decimal(ht_m) * vat_rate / Decimal("100"))
        ttc_m = ht_m + tva_m
        rs_m = self._half_up(Decimal(ttc_m) * rs_rate / Decimal("100"))
        net_m = ttc_m - rs_m
        return {
            "ht": ht_m,
            "vat_rate": float(vat_rate),
            "tva": tva_m,
            "ttc": ttc_m,
            "rs": rs_m,
            "net": net_m,
            "rs_rate": float(rs_rate),
        }

    def _add_operation(self, parent, record, partner):
        op = ET.SubElement(parent, "Operation")
        amounts = self._tej_amounts(record)
        code = self._normalize_tej_operation_code(
            record.rs_type_id.tej_code if record.rs_type_id else "",
            amounts["rs_rate"],
        )
        op.set("IdTypeOperation", code)
        ET.SubElement(op, "AnneeFacturation").text = record.invoice_year or str(record.date_reglement.year)
        ET.SubElement(op, "CNPC").text = "1" if partner.rs_tej_cnpc else "0"
        ET.SubElement(op, "P_Charge").text = "1" if partner.rs_tej_prise_en_charge else "0"
        ET.SubElement(op, "MontantHT").text = str(amounts["ht"])
        ET.SubElement(op, "TauxRS").text = "%.2f" % amounts["rs_rate"]
        ET.SubElement(op, "TauxTVA").text = "%.2f" % amounts["vat_rate"]
        ET.SubElement(op, "MontantTVA").text = str(amounts["tva"])
        ET.SubElement(op, "MontantTTC").text = str(amounts["ttc"])
        ET.SubElement(op, "MontantRS").text = str(amounts["rs"])
        ET.SubElement(op, "MontantNetServi").text = str(amounts["net"])
        currency = (record.currency_id.name or "TND").upper()
        if currency != "TND":
            devise = ET.SubElement(op, "Devise")
            ET.SubElement(devise, "CodeDevise").text = currency
            ET.SubElement(devise, "TauxChange").text = "1.000"
            ET.SubElement(devise, "MontantRSDevise").text = "%.3f" % ((record.withholding_tax_amount or 0.0))
            ET.SubElement(devise, "MontantTTCDevise").text = "%.3f" % ((record.amount_total or 0.0))
            ET.SubElement(devise, "MontantNetServiDevise").text = "%.3f" % (
                (record.amount_total or 0.0) - (record.withholding_tax_amount or 0.0)
            )
        return code

    def _add_certificate(self, parent, record, cancel=False):
        cert = ET.SubElement(parent, "Certificat")
        partner = record.partner_id.commercial_partner_id
        self._add_beneficiary(cert, partner)
        ET.SubElement(cert, "DatePayement").text = self._tej_date(record.date_reglement)
        ET.SubElement(cert, "Ref_certif_chez_declarant").text = self._tej_text(
            record.certificate_number or record.name
        )
        if cancel:
            return None
        ops = ET.SubElement(cert, "ListeOperations")
        code = self._add_operation(ops, record, partner)
        amounts = self._tej_amounts(record)
        totals = ET.SubElement(cert, "TotalPayement")
        ET.SubElement(totals, "TotalMontantHT").text = str(amounts["ht"])
        ET.SubElement(totals, "TotalMontantTVA").text = str(amounts["tva"])
        ET.SubElement(totals, "TotalMontantTTC").text = str(amounts["ttc"])
        ET.SubElement(totals, "TotalMontantRS").text = str(amounts["rs"])
        ET.SubElement(totals, "TotalMontantNetServi").text = str(amounts["net"])
        return code

    def _validate_required(self, declaration):
        company = declaration.company_id
        matricule = self._clean_matricule(company.vat)
        if not re.match(r"^\d{7}[A-Z]$", matricule or ""):
            raise UserError(_("Matricule fiscal société invalide (7 chiffres + 1 lettre)."))
        for line in declaration.line_ids:
            rec = line.record_id
            partner = rec.partner_id.commercial_partner_id
            id_type = partner.rs_tej_id_type or "1"
            if id_type == "1":
                ident = self._clean_matricule(partner.vat)
                if not re.match(r"^\d{7}[A-Z]$", ident or ""):
                    raise UserError(
                        _("Matricule fiscal invalide pour %s (%s). Format : 7 chiffres + 1 lettre.")
                        % (partner.display_name, partner.vat or "")
                    )
            elif id_type == "2":
                cin = self._clean_cin(partner.vat or partner.ref)
                if not re.match(r"^\d{8}$", cin or ""):
                    raise UserError(_("CIN invalide pour %s : 8 chiffres obligatoires.") % partner.display_name)
                if not partner.rs_tej_birth_date:
                    raise UserError(_("Date de naissance TEJ obligatoire pour %s (CIN).") % partner.display_name)
            elif id_type in ("3", "4") and not partner.rs_tej_birth_date:
                raise UserError(_("Date de naissance TEJ obligatoire pour %s.") % partner.display_name)
            elif not (partner.vat or partner.ref):
                raise UserError(_("Identifiant fiscal manquant pour %s.") % partner.display_name)
            if not rec.rs_type_id or not rec.rs_type_id.tej_code:
                raise UserError(_("Code TEJ manquant sur %s.") % rec.display_name)
            code = self._normalize_tej_operation_code(rec.rs_type_id.tej_code, rec.tax_rate)
            if code not in _OFFICIAL_CODES:
                raise UserError(
                    _("Code TEJ '%s' non reconnu pour %s. Utilisez un code officiel (ex. RS7_000001).")
                    % (code, rec.display_name)
                )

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
                raise UserError(_("XML non conforme au XSD TEJ:\n%s") % schema.error_log.filter_from_errors())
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

        if declaration.acte_depot == "1" and declaration.tej_block == "annuler":
            block_name = "AnnulerCertificats"
            cancel = True
        elif declaration.acte_depot == "1":
            block_name = "ModifierCertificats"
            cancel = False
        else:
            block_name = "AjouterCertificats"
            cancel = False
        block = ET.SubElement(root, block_name)
        for line in declaration.line_ids:
            self._add_certificate(block, line.record_id, cancel=cancel)

        xml_string = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
        self._maybe_validate_xsd(xml_string)
        return base64.b64encode(xml_string.encode("utf-8"))
