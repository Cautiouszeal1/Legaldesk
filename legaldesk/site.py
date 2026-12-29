"""Public pages, accounts, team and $-per-period billing (Paystack)."""
import hashlib
import hmac
import os
import secrets
import time

import requests
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .core import all_, audit, db, is_active, login_required, one, run, setting, throttle

bp = Blueprint("site", __name__)
DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


def _sign_in(user_id):
    session.clear()
    session["uid"] = user_id
    session.permanent = True


def _password():
    pw = request.form.get("password", "")
    if len(pw) < 10:
        raise ValueError("Use a password of at least 10 characters.")
    return generate_password_hash(pw)


@bp.get("/")
def home():
    return render_template("home.html", price=price_label(), days=setting("period_days"))


def price_label():
    amount = int(setting("price_minor")) / 100
    cur = setting("currency")
    symbol = {"USD": "$", "NGN": "₦", "GBP": "£"}.get(cur, cur + " ")
    return f"{symbol}{amount:,.2f}".replace(".00", "")


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        throttle(f"signup:{request.remote_addr}", 10)
        firm, name = request.form.get("firm", "").strip()[:100], request.form.get("name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:200]
        try:
            if not firm or not name or "@" not in email:
                raise ValueError("Fill in every field with a valid email.")
            pw = _password()
            if one("SELECT 1 FROM users WHERE email=?", email):
                raise ValueError("That email already has an account. Sign in instead.")
        except ValueError as e:
            flash(str(e))
        else:
            fid = run("INSERT INTO firms(name,created) VALUES(?,?) RETURNING id", firm, time.time()).lastrowid
            uid = run("INSERT INTO users(firm_id,name,email,pw,role) VALUES(?,?,?,?, 'owner') RETURNING id",
                      fid, name, email, pw).lastrowid
            _sign_in(uid)
            audit("signup", firm, firm_id=fid, actor=email)
            return redirect(url_for("site.billing"))
    return render_template("auth.html", mode="signup")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()[:200]
        throttle(f"login:{request.remote_addr}:{email}")
        user = one("SELECT * FROM users WHERE email=? AND disabled=0", email)
        ok = check_password_hash(user["pw"] if user else DUMMY_HASH, request.form.get("password", ""))
        if user and ok:
            run("DELETE FROM attempts WHERE key=?", f"login:{request.remote_addr}:{email}")
            _sign_in(user["id"])
            audit("login", firm_id=user["firm_id"], actor=email)
            return redirect(url_for("docs.dashboard"))
        flash("Email or password is incorrect.")
    return render_template("auth.html", mode="login")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("site.home"))


# ---------- team ----------
@bp.route("/team", methods=["GET", "POST"])
@login_required()
def team():
    link = None
    if request.method == "POST":
        if g.user["role"] != "owner":
            abort(403)
        action = request.form.get("action")
        if action == "invite":
            email = request.form.get("email", "").strip().lower()[:200]
            if "@" not in email or one("SELECT 1 FROM users WHERE email=?", email):
                flash("Enter an email address that does not already have an account.")
            else:
                token = secrets.token_urlsafe(32)
                run("INSERT INTO invites VALUES(?,?,?,?)", hashlib.sha256(token.encode()).hexdigest(),
                    g.firm["id"], email, time.time() + 3 * 86400)
                link = url_for("site.invite", token=token, _external=True)
                audit("invite", email)
        elif action == "toggle":
            run("UPDATE users SET disabled=1-disabled WHERE id=? AND firm_id=? AND role='member'",
                request.form.get("user_id"), g.firm["id"])
            audit("member access changed", request.form.get("user_id"))
        elif action == "ai":
            run("UPDATE firms SET ai_enabled=? WHERE id=?", int("enabled" in request.form), g.firm["id"])
            audit("AI setting changed", "on" if "enabled" in request.form else "off")
            return redirect(url_for("site.team"))
    members = all_("SELECT * FROM users WHERE firm_id=? ORDER BY id", g.firm["id"])
    log = all_("SELECT * FROM audit WHERE firm_id=? ORDER BY id DESC LIMIT 50", g.firm["id"])
    return render_template("team.html", members=members, log=log, link=link)


@bp.route("/invite/<token>", methods=["GET", "POST"])
def invite(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    inv = one("SELECT * FROM invites WHERE token_hash=? AND expires>?", digest, time.time())
    if not inv:
        abort(404, "This invitation has expired or was already used.")
    if request.method == "POST":
        try:
            name = request.form.get("name", "").strip()[:80]
            if not name:
                raise ValueError("Enter your name.")
            pw = _password()
            if one("SELECT 1 FROM users WHERE email=?", inv["email"]):
                raise ValueError("That email already has an account.")
        except ValueError as e:
            flash(str(e))
        else:
            uid = run("INSERT INTO users(firm_id,name,email,pw,role) VALUES(?,?,?,?, 'member') RETURNING id",
                      inv["firm_id"], name, inv["email"], pw).lastrowid
            run("DELETE FROM invites WHERE token_hash=?", digest)
            _sign_in(uid)
            return redirect(url_for("docs.dashboard"))
    return render_template("auth.html", mode="invite", email=inv["email"])


# ---------- billing ----------
def _paystack(method, path, **kw):
    key = os.environ.get("PAYSTACK_SECRET_KEY")
    r = requests.request(method, "https://api.paystack.co" + path, timeout=20,
                         headers={"Authorization": f"Bearer {key}"}, **kw)
    body = r.json()
    if not r.ok or not body.get("status"):
        raise RuntimeError(body.get("message", "Payment provider error"))
    return body["data"]


def extend(firm_id, days):
    now = time.time()
    run("UPDATE firms SET paid_until=(CASE WHEN paid_until>? THEN paid_until ELSE ? END)+? WHERE id=?",
        now, now, days * 86400, firm_id)


def activate(reference, amount, currency):
    """Mark a pending payment successful exactly once and extend the subscription."""
    con = db()
    con.execute("BEGIN")
    try:
        # A single conditional UPDATE claims the payment, so repeat notifications cannot credit twice.
        p = one("UPDATE payments SET status='success', paid_at=? WHERE reference=? AND status='pending'"
                " AND amount<=? AND currency=? RETURNING firm_id, days",
                time.time(), reference, int(amount), currency)
        if p:
            extend(p["firm_id"], p["days"])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    ok = bool(p)
    if ok:
        audit("payment received", reference, firm_id=p["firm_id"])
    return ok


@bp.route("/billing", methods=["GET", "POST"])
@login_required(paid=False)
def billing():
    configured = bool(os.environ.get("PAYSTACK_SECRET_KEY"))
    if request.method == "POST":
        if not configured:
            flash("Online payment is not set up yet. Contact us to activate your account.")
        else:
            ref = "ld_" + secrets.token_hex(12)
            amount, cur, days = int(setting("price_minor")), setting("currency"), int(setting("period_days"))
            run("INSERT INTO payments(firm_id,reference,amount,currency,days,status,method,created)"
                " VALUES(?,?,?,?,?,'pending','paystack',?)", g.firm["id"], ref, amount, cur, days, time.time())
            base = os.environ.get("PUBLIC_URL", request.host_url).rstrip("/")
            try:
                data = _paystack("POST", "/transaction/initialize", json={
                    "email": g.user["email"], "amount": amount, "currency": cur,
                    "reference": ref, "callback_url": base + url_for("site.callback")})
                return redirect(data["authorization_url"])
            except (requests.RequestException, RuntimeError, ValueError) as e:
                current_app.logger.warning("Paystack: %s", e)
                flash(f"Could not start payment: {e}")
    history = all_("SELECT * FROM payments WHERE firm_id=? ORDER BY id DESC LIMIT 20", g.firm["id"])
    return render_template("billing.html", price=price_label(), days=setting("period_days"),
                           active=is_active(g.firm), configured=configured, history=history)


@bp.get("/billing/callback")
@login_required(paid=False)
def callback():
    ref = request.args.get("reference", "")
    if one("SELECT 1 FROM payments WHERE reference=? AND firm_id=? AND status='pending'", ref, g.firm["id"]):
        try:
            d = _paystack("GET", f"/transaction/verify/{ref}")
            if d.get("status") == "success" and activate(ref, d["amount"], d["currency"]):
                flash("Payment received. Your workspace is active.")
        except (requests.RequestException, RuntimeError, ValueError):
            flash("We could not confirm the payment yet. It will activate automatically once confirmed.")
    return redirect(url_for("site.billing"))


@bp.post("/webhooks/paystack")
def webhook():
    key = os.environ.get("PAYSTACK_SECRET_KEY")
    raw = request.get_data()
    sig = request.headers.get("X-Paystack-Signature", "")
    if not key or not hmac.compare_digest(hmac.new(key.encode(), raw, hashlib.sha512).hexdigest(), sig):
        abort(401)
    event = request.get_json(force=True, silent=True) or {}
    data = event.get("data") or {}
    if event.get("event") == "charge.success":
        activate(data.get("reference"), data.get("amount", 0), data.get("currency"))
    return "", 200
