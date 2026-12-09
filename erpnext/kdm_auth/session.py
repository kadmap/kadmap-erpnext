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


def _redirect_to_desk():
    """Issue a Frappe-level 302 redirect to /app (the ERPNext desk)."""
    from frappe.exceptions import Redirect

    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = "/app"
    raise Redirect


def _get_user_name_by_email(email: str) -> str | None:
    """Return the Frappe User document name for the given email, or None.

    In Frappe v15 the User autoname is a hash, so tabUser.name != email.
    Always look up by the email field rather than by name.
    """
    return frappe.db.get_value("User", {"email": email}, "name")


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
    # Already authenticated — but verify user_type and roles are correct.
    # Frappe OIDC Social Login creates users as "Website User" with no roles;
    # this branch fixes that for existing sessions without requiring a re-login.
    if getattr(frappe.local, "session", None) and frappe.session.user not in ("", "Guest"):
        try:
            user_doc = frappe.get_cached_doc("User", frappe.session.user)
            needs_type_fix = user_doc.user_type != "System User"
            needs_role_fix = not user_doc.roles  # no roles at all yet
            if needs_type_fix or needs_role_fix:
                email = user_doc.email or ""
                if email:
                    _ensure_frappe_user(email)  # upgrades user_type, idempotent
                    if needs_role_fix:
                        # Call KDM API to determine admin status so we assign
                        # the right role level. Only happens once per user (until
                        # roles are set).
                        session_key = frappe.request.cookies.get("sessionid", "")
                        if session_key:
                            try:
                                import requests as _req
                                kdm_url = os.environ.get(
                                    "KDM_API_INTERNAL_URL", "http://django-api:8000"
                                ).rstrip("/")
                                resp = _req.get(
                                    f"{kdm_url}/api/marketplace/isv-session/",
                                    cookies={"sessionid": session_key},
                                    timeout=2,
                                )
                                if resp.status_code == 200:
                                    data = resp.json()
                                    if data.get("is_admin"):
                                        _ensure_admin_roles(email)
                            except Exception:
                                pass
        except Exception:
            pass
        # Logged-in user at website root → send to the desk.
        # Frappe v15 serves the website homepage at "/" (shows just the logo);
        # the desk lives at "/app".
        if getattr(frappe.request, "path", "") == "/":
            _redirect_to_desk()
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

    # Create or upgrade the user in ERPNext.
    # _ensure_frappe_user is idempotent: creates if absent, upgrades user_type
    # to "System User" if Frappe OIDC Social Login created them as "Website User".
    _ensure_frappe_user(email, data.get("name", ""))

    # Grant System Manager role to workspace admins.
    if data.get("is_admin"):
        _ensure_admin_roles(email)

    # Frappe v15 uses hash-based User names (name != email). Resolve the actual
    # name before calling login_as, which looks up User by name internally.
    user_name = _get_user_name_by_email(email) or email

    # Login without password — sets the Frappe session cookie in the response
    # so subsequent requests come in already authenticated.
    frappe.local.login_manager.login_as(user_name)
    frappe.db.commit()

    # After logging in, redirect to the desk so the user doesn't land on the
    # Frappe website homepage ("/") which shows only the ERPNext logo.
    # The nginx proxy_redirect rule rewrites "/app" → the KDM sub-path.
    if path == "/":
        _redirect_to_desk()


def _ensure_admin_roles(email: str) -> None:
    """Ensure a KDM workspace admin has System Manager role in ERPNext."""
    # In Frappe v15 User.name is an auto-generated hash, not the email.
    user_name = _get_user_name_by_email(email) or email
    user = frappe.get_doc("User", user_name)

    if user.user_type != "System User":
        user.user_type = "System User"
        user.save(ignore_permissions=True)
        frappe.db.commit()

    # In Frappe v15, user.save() does not reliably persist child table rows
    # (User Role) in before_request or bench execute contexts. Use a direct
    # SQL upsert so the role is always written even when the doc save path fails.
    if not any(r.role == "System Manager" for r in user.roles):
        already_exists = frappe.db.sql(
            "SELECT name FROM `tabUser Role` WHERE parent=%s AND role=%s LIMIT 1",
            (user_name, "System Manager"),
        )
        if not already_exists:
            frappe.db.sql(
                """INSERT INTO `tabUser Role`
                   (name, creation, modified, modified_by, owner,
                    docstatus, idx, role, parent, parentfield, parenttype)
                   VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator',
                           0, 1, 'System Manager', %s, 'roles', 'User')""",
                (frappe.generate_hash("User Role", 10), user_name),
            )
            frappe.db.commit()


def _ensure_frappe_user(email: str, full_name: str = "") -> None:
    """Create or upgrade an ERPNext User document for a KDM login.

    Idempotent: if a User with this email already exists (e.g. created by
    Frappe OIDC Social Login as "Website User"), it is upgraded to
    "System User" so the user can access the desk.
    """
    # In Frappe v15, User.name is an auto-generated hash, not the email.
    # Always query by the email field.
    existing_name = _get_user_name_by_email(email)

    if existing_name:
        # User already exists — upgrade user_type if needed.
        user = frappe.get_doc("User", existing_name)
        if user.user_type != "System User":
            user.user_type = "System User"
            user.send_welcome_email = 0
            user.save(ignore_permissions=True)
            frappe.db.commit()
        return

    # First KDM login for this email — create the user.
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

    # Ensure the user is a System User. Frappe OIDC Social Login creates users
    # as "Website User" by default; without this they cannot access the desk.
    if user.user_type != "System User":
        user = frappe.get_doc("User", login_manager.user)
        user.user_type = "System User"
        user.save(ignore_permissions=True)
        frappe.db.commit()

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
                _ensure_admin_roles(user.email)
                return
        except Exception:
            pass

    # Non-admin users: if they have no roles yet, assign "All" via direct SQL
    # (user.save() does not reliably persist child table rows in Frappe v15).
    user = frappe.get_doc("User", login_manager.user)
    if user.roles:
        return

    has_role = frappe.db.sql(
        "SELECT name FROM `tabUser Role` WHERE parent=%s LIMIT 1",
        (login_manager.user,),
    )
    if has_role:
        return

    frappe.db.sql(
        """INSERT INTO `tabUser Role`
           (name, creation, modified, modified_by, owner,
            docstatus, idx, role, parent, parentfield, parenttype)
           VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator',
                   0, 1, 'All', %s, 'roles', 'User')""",
        (frappe.generate_hash("User Role", 10), login_manager.user),
    )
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
