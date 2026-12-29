import os
from datetime import datetime, timedelta, timezone

from flask import Flask, g, jsonify, render_template, request, session
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .core import check_csrf, csrf_token, init_storage, is_active, one


def create_app(data_dir=None):
    app = Flask(__name__)
    production = os.environ.get("PRODUCTION") == "1"
    app.config.update(
        DATA_DIR=data_dir or os.environ.get("DATA_DIR") or os.path.abspath("data"),
        DATABASE_URL=os.environ.get("DATABASE_URL", ""),
        MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "30")) * 1024 * 1024, MAX_FORM_MEMORY_SIZE=10 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=production,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    if production:  # behind one HTTPS reverse proxy
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    init_storage(app)

    from . import admin, docs, site
    app.register_blueprint(site.bp)
    app.register_blueprint(docs.bp)
    app.register_blueprint(admin.bp, url_prefix="/" + os.environ.get("ADMIN_PATH", "backoffice").strip("/"))

    @app.before_request
    def load_user():
        g.user = g.firm = None
        if request.endpoint == "static":
            return
        if session.get("uid"):
            g.user = one("SELECT * FROM users WHERE id=? AND disabled=0", session["uid"])
            if g.user:
                g.firm = one("SELECT * FROM firms WHERE id=?", g.user["firm_id"])
        check_csrf()

    @app.teardown_appcontext
    def close(_):
        con = g.pop("db", None)
        if con:
            con.close()

    @app.after_request
    def headers(r):
        r.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; frame-ancestors 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "same-origin"
        if request.endpoint != "static":
            r.headers["Cache-Control"] = "no-store"
        return r

    @app.errorhandler(HTTPException)
    def error(e):
        message = f"That file is too large ({app.config['MAX_CONTENT_LENGTH'] // 1048576} MB maximum)." if e.code == 413 else e.description
        if request.is_json:
            return jsonify(error=message), e.code
        g.setdefault("user", None)
        g.setdefault("firm", None)
        return render_template("error.html", code=e.code, message=message), e.code

    app.jinja_env.globals.update(csrf_token=csrf_token, is_active=is_active)
    app.jinja_env.filters["when"] = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%d %b %Y %H:%M UTC") if t else "—"
    return app


def setup_needed():
    """On hosts without a lasting disk, list required settings that are absent or too short."""
    if os.environ.get("REQUIRE_DATABASE") != "1":
        return []
    needed = {"DATABASE_URL": 1, "SECRET_KEY": 32, "FILE_KEY": 32}
    return [name for name, length in needed.items() if len(os.environ.get(name, "")) < length]


def _setup_page(missing):
    """A stand-in site that stores nothing, so no sign-up or document can be lost."""
    app = Flask(__name__, static_folder=None)

    @app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
    @app.route("/<path:path>", methods=["GET", "POST"])
    def waiting(path):
        return ("LegalDesk is deployed but setup is not finished.\n\nAdd or lengthen these settings, then redeploy: "
                + ", ".join(missing) + "\nSee README.md, section 'Deploy on Vercel'.\n",
                503, {"Content-Type": "text/plain; charset=utf-8"})
    return app


setup_needed.page = _setup_page
