"""HMO – уеб приложение за номиниране/гласуване.

Админ: въвежда кандидати, отбелязва до 9 от тях като кандидати за председател,
генерира QR код към страницата за гласуване и вижда резултатите.
Гласуващ: въвежда име, град и църква, избира председател (от предварително
зададените) и общо 9 кандидати (председателят е един от тях).
"""
import csv
import io
import os
import re
import secrets
import sqlite3
from datetime import datetime
from functools import wraps

import qrcode
import qrcode.image.svg
from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "hmo.db")

SEATS = int(os.environ.get("SEATS", "9"))                  # колко кандидати номинира всеки
CHAIR_OPTIONS = int(os.environ.get("CHAIR_OPTIONS", "9"))  # макс. брой кандидати за председател
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")  # празно = админ без парола
TITLE = os.environ.get("APP_TITLE", "Номинации")


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(DATA_DIR, "secret.key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret_key(),
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
)

# ---------------------------------------------------------------- база данни

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    chair_eligible INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ballots (
    id INTEGER PRIMARY KEY,
    voter_name TEXT NOT NULL,
    city TEXT NOT NULL,
    church TEXT NOT NULL,
    voter_key TEXT NOT NULL UNIQUE,
    chair_id INTEGER NOT NULL REFERENCES candidates(id),
    ip TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ballot_members (
    ballot_id INTEGER NOT NULL REFERENCES ballots(id) ON DELETE CASCADE,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id),
    PRIMARY KEY (ballot_id, candidate_id)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    conn = connect()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    defaults = {
        "vote_token": secrets.token_urlsafe(6),
        "voting_open": "1",
        "public_url": os.environ.get("PUBLIC_URL", ""),
    }
    for k, v in defaults.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


init_db()


def get_setting(key):
    row = db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def set_setting(key, value):
    db().execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    db().commit()


def chair_candidates():
    return db().execute("SELECT * FROM candidates WHERE chair_eligible = 1 ORDER BY name").fetchall()


def all_candidates():
    return db().execute("SELECT * FROM candidates ORDER BY name").fetchall()


# ---------------------------------------------------------------- помощни

def clean(text, limit=120):
    return re.sub(r"\s+", " ", (text or "")).strip()[:limit]


def voter_key(name, city, church):
    return "|".join(clean(x).casefold() for x in (name, city, church))


def vote_url():
    base = get_setting("public_url").strip() or request.host_url
    return base.rstrip("/") + url_for("vote", token=get_setting("vote_token"))


def qr_svg(data):
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage,
                      box_size=20, border=2,
                      error_correction=qrcode.constants.ERROR_CORRECT_M)
    svg = img.to_string(encoding="unicode")
    return svg if isinstance(svg, str) else svg.decode("utf-8")


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if ADMIN_PASSWORD and not session.get("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_globals():
    return {"app_title": TITLE, "SEATS": SEATS, "CHAIR_OPTIONS": CHAIR_OPTIONS,
            "admin_has_password": bool(ADMIN_PASSWORD)}


# ---------------------------------------------------------------- публична част

@app.route("/")
def index():
    return render_template("message.html", title=TITLE,
                           text="Сканирайте QR кода, за да отворите страницата за гласуване.",
                           admin_link=True)


@app.route("/v/<token>", methods=["GET", "POST"])
def vote(token):
    if not secrets.compare_digest(token, get_setting("vote_token")):
        return render_template("message.html", title="Невалидна връзка",
                               text="Тази връзка не е валидна. Сканирайте отново актуалния QR код."), 404
    if get_setting("voting_open") != "1":
        return render_template("message.html", title="Гласуването е затворено",
                               text="В момента не се приемат гласове.")

    chairs = chair_candidates()
    cands = all_candidates()
    if not chairs or len(cands) < SEATS:
        return render_template("message.html", title="Гласуването не е готово",
                               text="Списъкът с кандидати още не е въведен. Опитайте по-късно.")

    errors = []
    form = {"voter_name": "", "city": "", "church": "", "chair": None, "members": set()}

    if request.method == "POST":
        form["voter_name"] = clean(request.form.get("voter_name"))
        form["city"] = clean(request.form.get("city"))
        form["church"] = clean(request.form.get("church"))
        try:
            form["chair"] = int(request.form.get("chair", ""))
        except ValueError:
            form["chair"] = None
        try:
            form["members"] = {int(x) for x in request.form.getlist("members")}
        except ValueError:
            form["members"] = set()

        if not form["voter_name"]:
            errors.append("Въведете име и фамилия.")
        if not form["city"]:
            errors.append("Въведете град.")
        if not form["church"]:
            errors.append("Въведете църква.")

        chair_ids = {c["id"] for c in chairs}
        cand_ids = {c["id"] for c in cands}
        if form["chair"] not in chair_ids:
            errors.append("Изберете председател от списъка.")
        else:
            form["members"].add(form["chair"])
        if not form["members"] <= cand_ids:
            errors.append("Невалиден кандидат в списъка.")
        if len(form["members"]) != SEATS:
            errors.append(f"Трябва да изберете точно {SEATS} кандидати (включително председателя). "
                          f"Избрани: {len(form['members'])}.")

        if not errors:
            conn = db()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO ballots(voter_name, city, church, voter_key, chair_id, ip, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (form["voter_name"], form["city"], form["church"],
                         voter_key(form["voter_name"], form["city"], form["church"]),
                         form["chair"], request.headers.get("X-Forwarded-For", request.remote_addr),
                         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                    conn.executemany("INSERT INTO ballot_members(ballot_id, candidate_id) VALUES (?, ?)",
                                     [(cur.lastrowid, m) for m in form["members"]])
            except sqlite3.IntegrityError:
                errors.append("Вече има подаден глас с това име, град и църква.")
            else:
                return redirect(url_for("vote_done", token=token))

    return render_template("vote.html", chairs=chairs, cands=cands, form=form,
                           errors=errors, token=token)


@app.route("/v/<token>/ok")
def vote_done(token):
    return render_template("message.html", title="Благодарим!",
                           text="Вашият глас е записан успешно.",
                           again_url=url_for("vote", token=token))


# ---------------------------------------------------------------- админ

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if not ADMIN_PASSWORD:
        return redirect(url_for("admin"))
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session["admin"] = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin"))
        flash("Грешна парола.", "error")
    return render_template("admin_login.html")


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.route("/admin")
@admin_required
def admin():
    cands = db().execute(
        "SELECT c.*, (SELECT COUNT(*) FROM ballot_members m WHERE m.candidate_id = c.id) AS votes "
        "FROM candidates c ORDER BY c.name").fetchall()
    total = db().execute("SELECT COUNT(*) FROM ballots").fetchone()[0]
    return render_template("admin.html", cands=cands, total=total,
                           chair_count=sum(1 for c in cands if c["chair_eligible"]),
                           voting_open=get_setting("voting_open") == "1",
                           public_url=get_setting("public_url"),
                           vote_url=vote_url(),
                           weak_password=ADMIN_PASSWORD == "admin",
                           no_password=not ADMIN_PASSWORD)


@app.post("/admin/candidates/add")
@admin_required
def candidate_add():
    added = 0
    lines = (request.form.get("names") or "").splitlines()
    for line in lines:
        name, _, note = line.partition(";")
        name, note = clean(name), clean(note, 200)
        if name:
            db().execute("INSERT INTO candidates(name, note) VALUES (?, ?)", (name, note))
            added += 1
    db().commit()
    flash(f"Добавени кандидати: {added}." if added else "Не е въведено име.", "ok" if added else "error")
    return redirect(url_for("admin"))


@app.post("/admin/candidates/<int:cid>/chair")
@admin_required
def candidate_chair(cid):
    c = db().execute("SELECT * FROM candidates WHERE id = ?", (cid,)).fetchone() or abort(404)
    if not c["chair_eligible"]:
        n = db().execute("SELECT COUNT(*) FROM candidates WHERE chair_eligible = 1").fetchone()[0]
        if n >= CHAIR_OPTIONS:
            flash(f"Може да има най-много {CHAIR_OPTIONS} кандидати за председател.", "error")
            return redirect(url_for("admin"))
    else:
        used = db().execute("SELECT COUNT(*) FROM ballots WHERE chair_id = ?", (cid,)).fetchone()[0]
        if used:
            flash("Има подадени гласове за този човек като председател – не може да се премахне.", "error")
            return redirect(url_for("admin"))
    db().execute("UPDATE candidates SET chair_eligible = 1 - chair_eligible WHERE id = ?", (cid,))
    db().commit()
    return redirect(url_for("admin"))


@app.post("/admin/candidates/<int:cid>/edit")
@admin_required
def candidate_edit(cid):
    name = clean(request.form.get("name"))
    if name:
        db().execute("UPDATE candidates SET name = ?, note = ? WHERE id = ?",
                     (name, clean(request.form.get("note"), 200), cid))
        db().commit()
        flash("Промените са записани.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/candidates/<int:cid>/delete")
@admin_required
def candidate_delete(cid):
    used = db().execute("SELECT COUNT(*) FROM ballot_members WHERE candidate_id = ?", (cid,)).fetchone()[0]
    if used:
        flash("Кандидатът има получени гласове – не може да бъде изтрит.", "error")
    else:
        db().execute("DELETE FROM candidates WHERE id = ?", (cid,))
        db().commit()
        flash("Кандидатът е изтрит.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/settings")
@admin_required
def admin_settings():
    set_setting("voting_open", "1" if request.form.get("voting_open") else "0")
    url = clean(request.form.get("public_url"), 300)
    if url and not re.match(r"^https?://", url):
        url = "http://" + url
    set_setting("public_url", url)
    flash("Настройките са записани.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/token")
@admin_required
def admin_new_token():
    set_setting("vote_token", secrets.token_urlsafe(6))
    flash("Генерирана е нова връзка. Старият QR код вече не работи – отпечатайте новия.", "ok")
    return redirect(url_for("admin"))


@app.route("/admin/qr")
@admin_required
def admin_qr():
    url = vote_url()
    return render_template("admin_qr.html", url=url, svg=qr_svg(url))


@app.route("/admin/qr.svg")
@admin_required
def admin_qr_svg():
    return Response(qr_svg(vote_url()), mimetype="image/svg+xml",
                    headers={"Content-Disposition": "attachment; filename=hmo-qr.svg"})


def compute_results():
    chair = db().execute(
        "SELECT c.id, c.name, c.note, COUNT(b.id) AS votes FROM candidates c "
        "LEFT JOIN ballots b ON b.chair_id = c.id "
        "WHERE c.chair_eligible = 1 OR b.id IS NOT NULL "
        "GROUP BY c.id ORDER BY votes DESC, c.name").fetchall()
    members = db().execute(
        "SELECT c.id, c.name, c.note, COUNT(m.ballot_id) AS votes FROM candidates c "
        "LEFT JOIN ballot_members m ON m.candidate_id = c.id "
        "GROUP BY c.id ORDER BY votes DESC, c.name").fetchall()
    total = db().execute("SELECT COUNT(*) FROM ballots").fetchone()[0]
    return chair, members, total


def ballots_with_members():
    rows = db().execute(
        "SELECT b.*, c.name AS chair_name FROM ballots b JOIN candidates c ON c.id = b.chair_id "
        "ORDER BY b.id DESC").fetchall()
    names = {}
    for r in db().execute("SELECT m.ballot_id, c.name FROM ballot_members m "
                          "JOIN candidates c ON c.id = m.candidate_id ORDER BY c.name"):
        names.setdefault(r["ballot_id"], []).append(r["name"])
    return [(b, names.get(b["id"], [])) for b in rows]


@app.route("/admin/results")
@admin_required
def admin_results():
    chair, members, total = compute_results()
    return render_template("admin_results.html", chair=chair, members=members, total=total,
                           ballots=ballots_with_members())


def csv_response(rows, filename):
    buf = io.StringIO()
    csv.writer(buf, delimiter=";").writerows(rows)
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/admin/export/results.csv")
@admin_required
def export_results():
    chair, members, total = compute_results()
    rows = [["Общо подадени гласове", total], [],
            ["ПРЕДСЕДАТЕЛ"], ["Място", "Име", "Бележка", "Гласове"]]
    rows += [[i, r["name"], r["note"], r["votes"]] for i, r in enumerate(chair, 1)]
    rows += [[], ["НОМИНАЦИИ (вкл. като председател)"], ["Място", "Име", "Бележка", "Гласове"]]
    rows += [[i, r["name"], r["note"], r["votes"]] for i, r in enumerate(members, 1)]
    return csv_response(rows, "rezultati.csv")


@app.route("/admin/export/ballots.csv")
@admin_required
def export_ballots():
    rows = [["№", "Дата", "Име", "Град", "Църква", "Председател", "Номинирани"]]
    rows += [[b["id"], b["created_at"], b["voter_name"], b["city"], b["church"],
              b["chair_name"], ", ".join(m)] for b, m in ballots_with_members()]
    return csv_response(rows, "glasove.csv")


@app.post("/admin/ballots/<int:bid>/delete")
@admin_required
def ballot_delete(bid):
    db().execute("DELETE FROM ballots WHERE id = ?", (bid,))
    db().commit()
    flash("Гласът е изтрит.", "ok")
    return redirect(url_for("admin_results"))


@app.post("/admin/ballots/reset")
@admin_required
def ballots_reset():
    if request.form.get("confirm", "").strip().upper() != "ИЗТРИЙ":
        flash("За да изтриете всички гласове, напишете ИЗТРИЙ.", "error")
    else:
        db().execute("DELETE FROM ballot_members")
        db().execute("DELETE FROM ballots")
        db().commit()
        flash("Всички гласове са изтрити.", "ok")
    return redirect(url_for("admin_results"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=True)
