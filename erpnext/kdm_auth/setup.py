"""
KDM ERPNext startup configuration.

Creates the Frappe Social Login Key for Authentik OIDC. Called once per
container start by kdm-entrypoint.sh after migrations complete.

Authentication flow — Layer 1 (KDM session passthrough, fastest path)
----------------------------------------------------------------------
Before any login page is shown, auto_login_from_kdm_session (session.py)
runs as a Frappe before_request hook:
1. Checks browser request for a 'sessionid' cookie (the Django KDM API session).
2. Calls GET http://django-api:8000/api/marketplace/isv-session/ with that cookie.
3. If valid, creates the ERPNext User if this is their first visit, then calls
   frappe.local.login_manager.login_as(email) — user reaches the desk with no
   login page and no OIDC redirect at all.

This covers k-client users (always have a KDM session) and any browser where
the user has already authenticated with the KDM Django API.

Authentication flow — Layer 2 (Authentik OIDC, browser without KDM session)
------------------------------------------------------------------------------
If Layer 1 finds no valid sessionid, Frappe falls back to its own auth check:
1. User visits ERPNext → Frappe → Guest → 302 to /login
2. erpnext-proxy nginx catches /login → server-side 302 to
   login_via_provider?provider=Authentik  (no login page HTML is served)
3. Frappe calls login_via_provider → looks up "Authentik" Social Login Key
   created by this module → builds authorization URL → redirects to Authentik
4. Authentik sees an existing KDM session → immediately approves (or prompts login)
5. Authentik redirects back with auth code to APP_PUBLIC_URL/api/method/...custom
6. Frappe exchanges code server-side (via nginx-gateway /oidc-internal/) for token
7. Frappe fetches userinfo → creates/updates User → logs in → 302 to /app
8. erpnext-proxy proxy_redirect rewrites /app → /apps/{ws}/{slug}/app

Required env vars (injected by KDM provisioner):
  OIDC_CLIENT_ID      Authentik OAuth2 client ID
  OIDC_CLIENT_SECRET  Authentik OAuth2 client secret
  OIDC_APP_SLUG       Authentik application slug (e.g. erpnext-from-kadmap-ws-general)
  AUTHENTIK_URL       Browser-facing KDM URL (e.g. https://kdm-serial.local)
  APP_PUBLIC_URL      Public URL of this ERPNext instance

Networking note
---------------
Token exchange and userinfo calls are made server-side by Frappe from inside the
erpnext-web container. We route these through nginx-gateway's /oidc-internal/
HTTP proxy rather than directly to authentik-server:9000, because nginx sets
"Host: KDM_HOSTNAME" which Authentik requires to build correct issuer URLs.
"""
import os
import sys

import frappe


def seed_authentik_provider() -> None:
    """
    Create (or update) the "Authentik" Social Login Key from env vars.

    Calls sys.exit(1) when OIDC env vars are missing so the entrypoint can
    detect the failure and keep password login enabled rather than locking
    the administrator out.
    """
    client_id      = os.environ.get("OIDC_CLIENT_ID", "")
    client_secret  = os.environ.get("OIDC_CLIENT_SECRET", "")
    authentik_url  = os.environ.get("AUTHENTIK_URL", "").rstrip("/")
    oidc_app_slug  = os.environ.get("OIDC_APP_SLUG", "")
    app_public_url = os.environ.get("APP_PUBLIC_URL", "").rstrip("/")

    if not all([client_id, client_secret, authentik_url, oidc_app_slug, app_public_url]):
        frappe.logger().warning(
            "KDM: OIDC env vars missing — Social Login Key NOT configured. "
            "Password login will remain enabled. "
            f"(client_id={bool(client_id)} client_secret={bool(client_secret)} "
            f"authentik_url={bool(authentik_url)} oidc_app_slug={bool(oidc_app_slug)} "
            f"app_public_url={bool(app_public_url)})"
        )
        sys.exit(1)

    # Authorization URL — browser-facing; the user's browser is redirected here.
    # Authentik's shared authorize endpoint is /application/o/authorize/ — the
    # app-slug-scoped URL (/application/o/{slug}/authorize/) does not exist.
    authorize_url = f"{authentik_url}/application/o/authorize/"

    # Token + userinfo — server-side calls made by Frappe from inside erpnext-web.
    # nginx-gateway's /oidc-internal/ rewrites /oidc-internal/<path> →
    # /application/o/<path> on authentik-server:9000, so the slug must NOT be
    # included here — the shared /application/o/token/ endpoint accepts any
    # client_id; similarly /application/o/userinfo/ is global.
    access_token_url = "http://nginx-gateway/oidc-internal/token/"
    userinfo_url     = "http://nginx-gateway/oidc-internal/userinfo/"

    redirect_url = f"{app_public_url}/api/method/frappe.integrations.oauth2_logins.custom"

    if frappe.db.exists("Social Login Key", "Authentik"):
        doc = frappe.get_doc("Social Login Key", "Authentik")
    else:
        doc = frappe.new_doc("Social Login Key")
        doc.name = "Authentik"

    doc.social_login_provider             = "Custom"
    doc.provider_name                     = "Authentik"
    doc.enable_social_login               = 1
    doc.sign_ups                          = "Allow"
    doc.client_id                         = client_id
    doc.client_secret                     = client_secret
    doc.base_url                          = f"{authentik_url}/application/o/{oidc_app_slug}/"
    doc.authorize_url                     = authorize_url
    doc.access_token_url                  = access_token_url
    doc.redirect_url                      = redirect_url
    doc.api_endpoint                      = userinfo_url
    doc.user_id_property                  = "email"
    doc.trust_email_without_verified_claim = 1
    doc.auth_url_data                     = '{"scope": "openid profile email"}'
    doc.save(ignore_permissions=True)
    frappe.db.commit()

    # Frappe v14 uses System Settings.enable_social_login; v15 removed this
    # field (social login is enabled per-Social Login Key). Guard with hasattr
    # so the seed works on both versions.
    system_settings = frappe.get_single("System Settings")
    if hasattr(system_settings, "enable_social_login") and not system_settings.enable_social_login:
        system_settings.enable_social_login = 1
        system_settings.save(ignore_permissions=True)
        frappe.db.commit()

    frappe.logger().info(f"KDM: Authentik OIDC configured — provider slug: {oidc_app_slug}")
