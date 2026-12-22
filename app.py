"""Прототип: перенос занятий для онлайн-школы.
Недельное расписание не меняется. Перенос - это отдельная запись
об изменении ОДНОГО занятия ОДНОГО ученика на конкретную дату."""
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from flask import Flask, abort, g, redirect, render_template, request, url_for

app = Flask(__name__)
DB = Path(__file__).with_name("crm.db")
MSK = timezone(timedelta(hours=3))  # в Москве нет перехода на летнее время
LIMIT, PARENT_CHILD = 6, 1
DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
ROLES = {"manager": "Менеджер", "teacher": "Преподаватель", "parent": "Родитель"}

SCHEMA = """
CREATE TABLE students(id INTEGER PRIMARY KEY, name TEXT, grade INT);
CREATE TABLE groups(id INTEGER PRIMARY KEY, title TEXT, grade INT,
  weekday INT, time TEXT, individual INT);
CREATE TABLE enrollments(student_id INT REFERENCES students, group_id INT REFERENCES groups,
  PRIMARY KEY(student_id, group_id));
CREATE TABLE changes(id INTEGER PRIMARY KEY, student_id INT, group_id INT, lesson_date TEXT,
  kind TEXT CHECK(kind IN ('video','guest','move')), target_id INT, new_start TEXT,
  reason TEXT, created TEXT, cancelled TEXT);
CREATE UNIQUE INDEX one_active ON changes(student_id, group_id, lesson_date)
  WHERE cancelled IS NULL;
"""

def seed(con):
    con.executescript(SCHEMA)
    names = ["Алиса Морозова", "Борис Ким", "Вера Соколова", "Глеб Орлов", "Дарья Лебедева",
             "Егор Павлов", "Жанна Белова", "Захар Титов", "Ирина Волкова", "Кирилл Зайцев"]
    for i, n in enumerate(names, 1):
        con.execute("INSERT INTO students VALUES(?,?,?)", (i, n, 5 if i <= 8 else 6))
    groups = [(1, "Группа 5А", 5, 0, "16:00", 0), (2, "Группа 5Б", 5, 2, "16:00", 0),
              (3, "Группа 6А", 6, 1, "17:00", 0), (4, "Группа 6Б", 6, 3, "17:00", 0),
              (5, "Индивидуально: Кирилл", 6, 4, "15:00", 1),
              (6, "Индивидуально: Захар", 5, 5, "11:00", 1)]
    con.executemany("INSERT INTO groups VALUES(?,?,?,?,?,?)", groups)
    pairs = [(s, 1) for s in range(1, 7)] + [(7, 2), (8, 2), (9, 3), (10, 4), (10, 5), (8, 6)]
    con.executemany("INSERT INTO enrollments VALUES(?,?)", pairs)
    con.commit()

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, isolation_level=None)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close(_):
    if "db" in g:
        g.db.close()

def q(sql, *args):
    return db().execute(sql, args).fetchall()

def now():
    return datetime.now(MSK).replace(tzinfo=None)

def at(day, time):
    return datetime.fromisoformat(f"{day}T{time}")

def fmt(dt):
    return f"{DAYS[dt.weekday()]} {dt:%d.%m %H:%M}"

def dates(weekday, start, end):
    d = start + timedelta((weekday - start.weekday()) % 7)
    while d <= end:
        yield d
        d += timedelta(7)

def teacher_busy(start, skip_group, skip_date):
    """Пересекается ли урок в 60 минут с другими уроками преподавателя."""
    near = lambda other: abs(other - start) < timedelta(hours=1)
    day = start.date()
    for gr in q("SELECT * FROM groups"):
        for d in dates(gr["weekday"], day - timedelta(1), day + timedelta(1)):
            if gr["id"] == skip_group and d.isoformat() == skip_date:
                continue
            moved = q("SELECT 1 FROM changes WHERE kind='move' AND cancelled IS NULL "
                      "AND group_id=? AND lesson_date=?", gr["id"], d.isoformat())
            if not (gr["individual"] and moved) and near(at(d, gr["time"])):
                return True
    return any(near(datetime.fromisoformat(r["new_start"])) for r in
               q("SELECT new_start FROM changes WHERE kind='move' AND cancelled IS NULL"))

def guest_options(student, group, lesson_date):
    """Группы того же класса, куда можно временно записать ученика (до 14 дней)."""
    result = []
    end = date.fromisoformat(lesson_date) + timedelta(14)
    others = q("SELECT * FROM groups WHERE individual=0 AND grade=? AND id NOT IN "
               "(SELECT group_id FROM enrollments WHERE student_id=?)", student["grade"], student["id"])
    for gr in others:
        for d in dates(gr["weekday"], now().date(), end):
            if at(d, gr["time"]) <= now():
                continue
            members = q("SELECT COUNT(*) FROM enrollments WHERE group_id=?", gr["id"])[0][0]
            guests = q("SELECT student_id FROM changes WHERE kind='guest' AND cancelled IS NULL "
                       "AND target_id=? AND new_start LIKE ?", gr["id"], f"{d}%")
            taken = members + len(guests)
            if taken < LIMIT and student["id"] not in [r[0] for r in guests]:
                label = f"{gr['title']}, {fmt(at(d, gr['time']))} (мест: {LIMIT - taken})"
                result.append((at(d, gr["time"]), f"guest:{gr['id']}:{d}", label))
    return [(value, label) for _, value, label in sorted(result)]

def lessons(student):
    """Ближайшие 4 занятия ученика (размер пакета) с учётом переносов."""
    rows, today = [], now().date()
    for gr in q("SELECT g.* FROM groups g JOIN enrollments e ON e.group_id=g.id "
                "WHERE e.student_id=?", student["id"]):
        for d in dates(gr["weekday"], today - timedelta(63), today + timedelta(35)):
            found = q("SELECT c.*, t.title AS target FROM changes c LEFT JOIN groups t ON t.id=c.target_id "
                      "WHERE student_id=? AND group_id=? AND lesson_date=? AND cancelled IS NULL",
                      student["id"], gr["id"], d.isoformat())
            change = found[0] if found else None
            original = at(d, gr["time"])
            actual = datetime.fromisoformat(change["new_start"]) if change and change["new_start"] else original
            if actual > now():
                status = ""
                if change:
                    status = {"video": "Видеозанятие вместо урока",
                              "guest": f"Временно в группе «{change['target']}»: {fmt(actual)}",
                              "move": f"Перенесено на {fmt(actual)}"}[change["kind"]]
                rows.append(dict(sort=actual, group=gr, date=d.isoformat(), when=fmt(original),
                                 change=change, status=status, can_edit=original > now()))
    return sorted(rows, key=lambda r: r["sort"])[:4]

def role():
    r = request.cookies.get("role")
    return r if r in ROLES else "manager"

def visible(sid):
    if role() == "parent" and sid != PARENT_CHILD:
        abort(403)
    found = q("SELECT * FROM students WHERE id=?", sid)
    return found[0] if found else abort(404)

@app.context_processor
def common():
    return dict(roles=ROLES, role=role(), today=fmt(now()))

@app.post("/role")
def set_role():
    response = redirect(url_for("index"))
    response.set_cookie("role", request.form["role"], samesite="Strict")
    return response

@app.get("/")
def index():
    rows = q("SELECT * FROM students ORDER BY name")
    if role() == "parent":
        rows = [s for s in rows if s["id"] == PARENT_CHILD]
    slots = {s["id"]: ", ".join(f"{r['title']} ({DAYS[r['weekday']]} {r['time']})" for r in
             q("SELECT g.* FROM groups g JOIN enrollments e ON e.group_id=g.id WHERE student_id=?", s["id"]))
             for s in rows}
    return render_template("page.html", students=rows, slots=slots, student=None)

@app.get("/students/<int:sid>")
def student_page(sid):
    student = visible(sid)
    rows = lessons(student)
    for r in rows:
        if role() == "manager" and r["can_edit"] and not r["change"]:
            r["guests"] = [] if r["group"]["individual"] else guest_options(student, r["group"], r["date"])
    history = q("SELECT c.*, g.title FROM changes c JOIN groups g ON g.id=c.group_id "
                "WHERE student_id=? ORDER BY c.id DESC", sid)
    return render_template("page.html", student=student, lessons=rows, history=history,
                           error=request.args.get("error"))

@app.post("/students/<int:sid>/change")
def change(sid):
    if role() != "manager":
        abort(403)
    student, form = visible(sid), request.form
    back = lambda error=None: redirect(url_for("student_page", sid=sid, error=error))
    con = db()
    con.execute("BEGIN IMMEDIATE")  # проверка и запись - одной транзакцией
    try:
        found = q("SELECT g.* FROM groups g JOIN enrollments e ON e.group_id=g.id "
                  "WHERE student_id=? AND g.id=?", sid, int(form["group"]))
        day = date.fromisoformat(form["date"])
        if not found or day.weekday() != found[0]["weekday"] or at(day, found[0]["time"]) <= now():
            return back("Это занятие нельзя изменить: оно прошло или не найдено.")
        gr, action = found[0], form["action"]
        if q("SELECT 1 FROM changes WHERE student_id=? AND group_id=? AND lesson_date=? "
             "AND cancelled IS NULL", sid, gr["id"], str(day)):
            return back("Занятие уже перенесено. Сначала отмените прежний перенос.")
        kind, target, new_start = action, None, None
        if action.startswith("guest:") and not gr["individual"] \
                and action in [v for v, _ in guest_options(student, gr, str(day))]:
            kind, target, target_day = action.split(":")
            time = q("SELECT time FROM groups WHERE id=?", target)[0][0]
            new_start = f"{target_day}T{time}"
        elif action == "move" and gr["individual"]:
            if not form.get("new_start"):
                return back("Укажите новые дату и время.")
            new = datetime.fromisoformat(form["new_start"])
            if not now() < new <= now() + timedelta(60):
                return back("Новое время должно быть в будущем, не дальше 60 дней.")
            if teacher_busy(new, gr["id"], str(day)):
                return back("Преподаватель занят в это время. Выберите другое.")
            new_start = new.isoformat(timespec="minutes")
        elif action != "video":
            return back("Этот вариант недоступен: возможно, в группе не осталось мест.")
        con.execute("INSERT INTO changes(student_id,group_id,lesson_date,kind,target_id,new_start,reason,created) "
                    "VALUES(?,?,?,?,?,?,?,?)", (sid, gr["id"], str(day), kind, target, new_start,
                    form.get("reason", "").strip()[:200], now().isoformat(" ", "minutes")))
        con.execute("COMMIT")
        return back()
    finally:
        if con.in_transaction:
            con.execute("ROLLBACK")

@app.post("/changes/<int:cid>/cancel")
def cancel(cid):
    if role() != "manager":
        abort(403)
    con = db()
    con.execute("BEGIN IMMEDIATE")
    try:
        found = q("SELECT c.*, g.time, g.individual FROM changes c JOIN groups g ON g.id=c.group_id "
                  "WHERE c.id=? AND cancelled IS NULL", cid)
        if not found:
            abort(404)
        c = found[0]
        original = at(c["lesson_date"], c["time"])
        error = None
        if original <= now():
            error = "Исходное время уже прошло, отменить перенос нельзя."
        elif c["kind"] == "move" and teacher_busy(original, c["group_id"], c["lesson_date"]):
            error = "Исходное время уже занято другим уроком."
        else:
            con.execute("UPDATE changes SET cancelled=? WHERE id=?",
                        (now().isoformat(" ", "minutes"), cid))
            con.execute("COMMIT")
        return redirect(url_for("student_page", sid=c["student_id"], error=error))
    finally:
        if con.in_transaction:
            con.execute("ROLLBACK")

if not DB.exists():
    with sqlite3.connect(DB) as connection:
        seed(connection)

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
