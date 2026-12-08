"""
KDM session hooks — applied via erpnext/hooks.py.

  auto_login_from_kdm_session  before_request hook
      Validates the user's KDM Django session cookie against the KDM API and
      auto-logs them into ERPNext.  No login page is ever shown; the user's
      existing k-client/Authentik session is the sole credential.

      If no KDM session cookie is present (or the cookie is invalid), issues a
      302 redirect to /login so the erpnext-proxy can intercept it and forward
      the browser to the Authentik OIDC flow.  Frappe v15 serves the login page
      as HTTP 200 OK at any unauthenticated URL, so proxy_redirect never fires;
      this hook is the only reliable place to issue the redirect.
      After OIDC login Frappe redirects to /desk (not /app — Frappe v15 moved
      the desk URL); the proxy_redirect rule catches /desk and rewrites it to
      the KDM sub-path.

  suppress_user_welcome_email  doc_events → User → before_insert
      Prevents Frappe sending "Welcome to ERPNext" emails.

  on_session_creation          on_session_creation hook
      On first login, ensures the user has at least one role so they can
      reach the desk.

  block_password_reset         override_whitelisted_methods
      Replaces frappe.core.doctype.user.user.reset_password so the endpoint
      returns a clear error instead of sending a reset email.
"""

import os

import frappe
from frappe import _

# Paths that never need auto-login (assets, API, sockets, etc.)
_SKIP_PREFIXES = ("/api/", "/assets/", "/files/", "/__/", "/socket.io", "/favicon", "/robots")


def _redirect_to_login():
    """Issue a Frappe-level 302 redirect to /login and stop request processing."""
    from frappe.exceptions import Redirect

    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = "/login"
    raise Redirect


def auto_login_from_kdm_session():
    """
    Frappe before_request hook: validate the browser's KDM session cookie
    against the KDM API and auto-login the user into ERPNext.

    Runs before every request; exits immediately when:
    - The user already has a valid ERPNext session (not Guest).
    - The request is for a non-HTML path (assets, API, etc.).

    If no valid KDM session is found, redirects to /login so the
    erpnext-proxy can forward the browser to Authentik OIDC.
    """
    # Already authenticated — nothing to do.
    if getattr(frappe.local, "session", None) and frappe.session.user not in ("", "Guest"):
        return

    # Avoid re-running within the same request lifecycle.
    if getattr(frappe.local, "_kdm_auto_login_attempted", False):
        return
    frappe.local._kdm_auto_login_attempted = True

    # Skip non-page requests (assets, API calls, WebSocket handshakes, etc.)
    path = getattr(frappe.request, "path", "")
    if any(path.startswith(p) for p in _SKIP_PREFIXES):
        return

    # Also skip /login itself to avoid a redirect loop in case the hook fires
    # for a request that somehow reaches Frappe on the /login path.
    if path == "/login" or path.startswith("/login?"):
        return

    session_key = frappe.request.cookies.get("sessionid", "")
    if not session_key:
        # No KDM session cookie — redirect to /login so the erpnext-proxy
        # intercepts it and starts the Authentik OIDC flow.
        _redirect_to_login()
        return

    kdm_url = os.environ.get("KDM_API_INTERNAL_URL", "http://django-api:8000").rstrip("/")
    try:
        import requests as _req
        resp = _req.get(
            f"{kdm_url}/api/marketplace/isv-session/",
            cookies={"sessionid": session_key},
            timeout=2,
        )
    except Exception:
        _redirect_to_login()
        return

    if resp.status_code != 200:
        _redirect_to_login()
        return

    data = resp.json()
    email = data.get("email", "")
    if not email:
        _redirect_to_login()
        return

    # Create the user in ERPNext if this is their first access.
    if not frappe.db.exists("User", email):
        _ensure_frappe_user(email, data.get("name", ""))

    # Grant System Manager role to workspace admins so they have full ERPNext
    # access matching their KDM admin status.
    if data.get("is_admin"):
        _ensure_admin_roles(email)

    # Login without password — sets the Frappe session cookie in the response
    # so subsequent requests come in already authenticated.
    frappe.local.login_manager.login_as(email)
    frappe.db.commit()


def _ensure_admin_roles(email: str) -> None:
    """Ensure a KDM workspace admin has System Manager role in ERPNext."""
    user = frappe.get_doc("User", email)
    if any(r.role == "System Manager" for r in user.roles):
        return
    user.append("roles", {"role": "System Manager"})
    user.save(ignore_permissions=True)
    frappe.db.commit()


def _ensure_frappe_user(email: str, full_name: str = "") -> None:
    """Create a minimal ERPNext User document for a first-time KDM login."""
    parts = full_name.strip().split(" ", 1) if full_name.strip() else []
    user = frappe.new_doc("User")
    user.email = email
    user.first_name = parts[0] if parts else email.split("@")[0]
    user.last_name = parts[1] if len(parts) > 1 else ""
    user.enabled = 1
    user.user_type = "System User"
    user.send_welcome_email = 0
    user.save(ignore_permissions=True)
    frappe.db.commit()


def suppress_user_welcome_email(doc, method=None):
    doc.send_welcome_email = 0


def on_session_creation(login_manager):
    user = frappe.get_cached_doc("User", login_manager.user)

    # Skip Administrator and Guest — they are not OIDC-provisioned users.
    if user.name in ("Administrator", "Guest"):
        return

    # Check KDM admin status so both the KDM session passthrough (Layer 1) and
    # the OIDC login path (Layer 2) promote workspace admins to System Manager.
    session_key = getattr(getattr(frappe, "request", None), "cookies", {}).get("sessionid", "")
    if session_key:
        try:
            import requests as _req
            kdm_url = os.environ.get("KDM_API_INTERNAL_URL", "http://django-api:8000").rstrip("/")
            resp = _req.get(
                f"{kdm_url}/api/marketplace/isv-session/",
                cookies={"sessionid": session_key},
                timeout=2,
            )
            if resp.status_code == 200 and resp.json().get("is_admin"):
                _ensure_admin_roles(user.name)
                return
        except Exception:
            pass

    # Non-admin users: if they have no roles yet, assign the default "All" role
    # so they can at least reach the desk.
    user = frappe.get_doc("User", login_manager.user)
    if user.roles:
        return

    if frappe.db.exists("Role Profile", "All"):
        user.role_profile_name = "All"
    else:
        user.append("roles", {"role": "All"})

    user.save(ignore_permissions=True)
    frappe.db.commit()


@frappe.whitelist(allow_guest=True)
def block_password_reset(**kwargs):
    frappe.throw(
        _("Password reset is disabled. Please sign in using your organisation's SSO."),
        frappe.PermissionError,
    )


@frappe.whitelist(allow_guest=True)
def block_signup(**kwargs):
    frappe.throw(
        _("Sign-up is disabled. Please contact your organisation administrator."),
        frappe.PermissionError,
    )


@frappe.whitelist(allow_guest=True)
def block_password_change(**kwargs):
    frappe.throw(
        _("Password change is disabled. Please sign in using your organisation's SSO."),
        frappe.PermissionError,
    )
