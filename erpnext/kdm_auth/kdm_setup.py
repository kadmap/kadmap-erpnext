"""
KDM ERPNext first-run setup.

Called by kdm-entrypoint.sh after bench new-site / bench migrate to auto-complete
the ERPNext setup wizard so the desk is immediately usable without a manual wizard.

Required env vars (injected by KDM provisioner):
  KDM_COMPANY_NAME   Name of the organisation (e.g. "Acme Corp")

Optional env vars:
  KDM_COUNTRY              Country name as per ERPNext (default: "Nigeria")
  KDM_DEFAULT_CURRENCY     ISO currency code          (default: "NGN")
  KDM_COMPANY_ABBR         Company abbreviation       (default: first 2 uppercase letters)
"""

import os

import frappe


def complete_setup() -> None:
    """
    Idempotently complete the ERPNext setup wizard from env vars.

    If setup_complete is already 1 this is a no-op so it is safe to call on
    every container start.
    """
    if frappe.db.get_single_value("System Settings", "setup_complete"):
        frappe.logger().info("KDM: ERPNext setup already complete — skipping.")
        return

    company_name = os.environ.get("KDM_COMPANY_NAME", "").strip()
    if not company_name:
        frappe.logger().warning(
            "KDM: KDM_COMPANY_NAME not set — using 'My Company' as default."
        )
        company_name = "My Company"

    country  = os.environ.get("KDM_COUNTRY", "Nigeria").strip()
    currency = os.environ.get("KDM_DEFAULT_CURRENCY", "NGN").strip()
    abbr     = os.environ.get("KDM_COMPANY_ABBR", "").strip()
    if not abbr:
        # derive from first letters of each word, up to 4 chars
        abbr = "".join(w[0] for w in company_name.split() if w)[:4].upper() or "CO"

    frappe.logger().info(
        f"KDM: Completing ERPNext setup — company='{company_name}' "
        f"country='{country}' currency='{currency}' abbr='{abbr}'"
    )

    # Install country-specific fixtures (chart of accounts, etc.)
    try:
        from erpnext.setup.setup_wizard.operations.install_fixtures import install
        install(country=country)
    except Exception as exc:
        frappe.logger().warning(f"KDM: install_fixtures failed (non-fatal): {exc}")

    # Create the default company if it doesn't already exist
    if not frappe.db.exists("Company", company_name):
        company = frappe.new_doc("Company")
        company.company_name    = company_name
        company.abbr            = abbr
        company.country         = country
        company.default_currency = currency
        company.chart_of_accounts = _default_coa(country)
        company.insert(ignore_permissions=True)
        frappe.db.commit()
        frappe.logger().info(f"KDM: Company '{company_name}' created.")
    else:
        frappe.logger().info(f"KDM: Company '{company_name}' already exists.")

    # Mark setup as complete and set default company
    frappe.db.set_single_value("System Settings", "setup_complete", 1)
    frappe.db.set_single_value("System Settings", "default_company", company_name)
    frappe.db.commit()

    frappe.logger().info("KDM: ERPNext setup marked complete.")


def _default_coa(country: str) -> str:
    """Return the best-match chart of accounts template for the given country."""
    try:
        from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import (
            get_charts_for_country,
        )
        charts = get_charts_for_country(country)
        if charts:
            return charts[0]
    except Exception:
        pass
    return "Standard"
