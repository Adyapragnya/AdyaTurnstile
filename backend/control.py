# control.py — Admin dashboard (superadmin-only). No analytics APIs here.
from flask import (
    Blueprint,
    render_template,
    current_app,
    session,
    redirect,
    url_for,
    abort,
)

ctrl_bp = Blueprint("ctrl", __name__)


def _require_super(fn):
    """Gate routes to the primary superadmin account."""
    from functools import wraps

    @wraps(fn)
    def wrap(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        if session.get("username", "").lower() != current_app.config.get(
            "PROTECTED_SUPERADMIN_LOWER", ""
        ):
            return abort(403)
        return fn(*args, **kwargs)

    return wrap


@ctrl_bp.get("/admin")
@_require_super
def admin_root():
    # convenience redirect
    return redirect(url_for("ctrl.super_dashboard"))


@ctrl_bp.get("/admin/dashboard")
@_require_super
def super_dashboard():
    # Renders templates/dashboard.html which uses admin_tabs.js.
    # Data comes from live_api.py endpoints (e.g., /api/analytics/today).
    return render_template("dashboard.html", title="Analytics Dashboard")
