"""Owner back office. Separate login with two-factor code. Never exposes client documents."""
import secrets
import time

import base64
import hmac
import os

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .core import all_, audit, one, run, setting, throttle, totp_step
from .site import DUMMY_HASH, extend

bp = Blueprint("admin", __name__)


def _admin():
    if time.time() - session.get("admin_at", 0) > 3600:
        return None
    return one("SELECT * FROM admins WHERE id=?", session.get("aid"))


def _first_setup(email, password):
    """Before any admin exists, ADMIN_EMAIL + ADMIN_PASSWORD from the host settings start enrolment."""
    want_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    want_password = os.environ.get("ADMIN_PASSWORD", "")
    if not want_email or len(want_password) < 12 or one("SELECT 1 FROM admins"):
        return False
    return (hmac.compare_digest(email.encode(), want_email.encode())
            & hmac.compare_digest(password.encode(), want_password.encode()))


@bp.route("/enrol", methods=["GET", "POST"])
def enrol():
    pending = session.get("enrol")
    if not pending or time.time() - pending[2] > 600 or one("SELECT 1 FROM admins"):
        return redirect(url_for("admin.login"))
    email, secret, _ = pending
    if request.method == "POST":
        throttle(f"enrol:{request.remote_addr}", 6)
        step = totp_step(secret, request.form.get("code", ""), 0)
        if step:
            run("INSERT INTO admins(email,pw,totp,last_step) VALUES(?,?,?,?)", email,
                generate_password_hash(os.environ["ADMIN_PASSWORD"]), secret, step)
            session.clear()
            audit("admin enrolled", actor=email)
            flash("Back office set up. Wait for a new code, then sign in. You can now remove ADMIN_PASSWORD.")
            return redirect(url_for("admin.login"))
        flash("That code did not match. Try the current one.")
    return render_template("enrol.html", secret=secret)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        throttle(f"admin:{request.remote_addr}", 6)
        email, password = request.form.get("email", "").strip().lower(), request.form.get("password", "")
        if _first_setup(email, password):
            session.clear()
            session["enrol"] = [email, base64.b32encode(secrets.token_bytes(20)).decode(), time.time()]
            return redirect(url_for("admin.enrol"))
        a = one("SELECT * FROM admins WHERE lower(email)=?", email)
        ok = check_password_hash(a["pw"] if a else DUMMY_HASH, password)
        step = totp_step(a["totp"], request.form.get("code", ""), a["last_step"]) if a and ok else None
        if step:
            run("UPDATE admins SET last_step=? WHERE id=?", step, a["id"])
            session.clear()
            session["aid"], session["admin_at"] = a["id"], time.time()
            audit("admin login", actor=a["email"])
            return redirect(url_for("admin.index"))
        audit("admin login failed", actor="unknown")
        flash("Sign-in failed. Check your email, password and 6-digit code.")
    return render_template("auth.html", mode="admin")


@bp.route("/", methods=["GET", "POST"])
def index():
    admin = _admin()
    if not admin:
        return redirect(url_for("admin.login"))
    if request.method == "POST":
        action, fid = request.form.get("action"), request.form.get("firm_id", type=int)
        if action == "price":
            try:
                minor = round(float(request.form["price"]) * 100)
                days = int(request.form["days"])
                currency = request.form["currency"]
                if not (100 <= minor <= 10**9 and 1 <= days <= 3660 and currency in ("USD", "NGN", "GHS", "KES", "ZAR")):
                    raise ValueError
            except (ValueError, KeyError, OverflowError):
                flash("Enter a valid price, currency and number of days.")
            else:
                for k, v in (("price_minor", minor), ("currency", currency), ("period_days", days)):
                    run("UPDATE settings SET value=? WHERE key=?", str(v), k)
                audit("price changed", f"{currency} {minor / 100} / {days} days", actor=admin["email"])
        elif fid and one("SELECT 1 FROM firms WHERE id=?", fid):
            if action == "suspend":
                run("UPDATE firms SET suspended=1-suspended WHERE id=?", fid)
                audit("suspension toggled", fid, firm_id=fid, actor=admin["email"])
            elif action == "activate":
                days = int(setting("period_days"))
                amount = int(setting("price_minor")) if "paid" in request.form else 0
                run("INSERT INTO payments(firm_id,reference,amount,currency,days,status,method,created,paid_at)"
                    " VALUES(?,?,?,?,?,'success',?,?,?)", fid, "man_" + secrets.token_hex(10), amount,
                    setting("currency"), days, "manual" if amount else "complimentary", time.time(), time.time())
                extend(fid, days)
                audit("activated by admin", "paid offline" if amount else "free", firm_id=fid, actor=admin["email"])
        else:
            abort(400)
        return redirect(url_for("admin.index"))
    firms = all_("""SELECT f.*, u.email owner,
        (SELECT COUNT(*) FROM users WHERE firm_id=f.id) users,
        (SELECT COUNT(*) FROM documents WHERE firm_id=f.id AND deleted=0) docs
        FROM firms f LEFT JOIN users u ON u.firm_id=f.id AND u.role='owner' ORDER BY f.id DESC""")
    now = time.time()
    stats = {
        "Businesses": len(firms),
        "Active": sum(1 for f in firms if f["paid_until"] > now and not f["suspended"]),
        "Documents": sum(f["docs"] for f in firms),
    }
    revenue = all_("SELECT currency, SUM(amount)/100.0 total, COUNT(*) n FROM payments"
                   " WHERE status='success' AND amount>0 GROUP BY currency")
    payments = all_("SELECT p.*, f.name firm FROM payments p JOIN firms f ON f.id=p.firm_id"
                    " ORDER BY p.id DESC LIMIT 30")
    log = all_("SELECT * FROM audit WHERE actor=? OR action LIKE 'admin%' OR action IN ('signup','payment received')"
               " ORDER BY id DESC LIMIT 30", admin["email"])
    return render_template("admin.html", admin=admin, firms=firms, stats=stats, revenue=revenue,
                           payments=payments, log=log, now=now, price=int(setting("price_minor")) / 100,
                           currency=setting("currency"), days=setting("period_days"))


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin.login"))
