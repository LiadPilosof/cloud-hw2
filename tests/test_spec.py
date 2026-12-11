"""
Spec-driven test suite for Assignment #2, run from the host against the docker-compose stack.

It covers what the other test files do not: the edge cases spelled out in the slides, races
between the two schedule instances, exact weighted-round-robin order, /kill on both schedule
instances, MongoDB restarts, a full `docker compose down`/`up`, and static checks of the
compose file.

It needs a FRESH database, because trainer availability depends on every trainer in the DB.
Pass --reset to wipe and rebuild this project's stack first (docker compose down -v, up --build):

  COMPOSE_PROJECT_NAME=a2test python3 tests/test_spec.py --reset

Without --reset it refuses to run on a non-empty database. --skip-ninja skips the parts that
call the real API-Ninjas. Uses only the standard library plus the docker CLI.

Result lines: PASS / FAIL (the slides require it) / NOTE (a judgment call the slides leave open).
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NGINX = "http://localhost"
REGISTER = "http://localhost:5001"
SCHEDULE = "http://localhost:5003"
ADMIN = "ytngh52@gb&&ubt8"
PERIODS = ["morning", "afternoon", "evening"]
EX_FIELDS = ["difficulty", "exercise-code", "muscle-group", "name", "type"]
APPT_FIELDS = ["appt-id", "date", "exercise-code", "period", "user-id"]
UNAVAILABLE = (422, {"availability": False})
failures = 0
notes = 0


# ---------------------------------------------------------------- helpers

def call(method, url, body=None, key=None, raw=None, headers=None, timeout=20) -> tuple[Any, Any]:
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key is not None:
        req.add_header("X-Api-Key", key)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode()
            try:
                return r.status, (json.loads(text) if text else None)
            except ValueError:
                return r.status, text
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            return e.code, json.loads(text)
        except ValueError:
            return e.code, text
    except (urllib.error.URLError, ConnectionError, OSError):
        return None, None


def check(name, got, expected):
    global failures
    ok = got == expected
    if not ok:
        failures += 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  (got {got!r}, expected {expected!r})"))
    return ok


def note(name, got, preferred):
    """For behaviour the slides leave open: report, do not fail."""
    global notes
    if got == preferred:
        print(f"PASS  {name}")
    else:
        notes += 1
        print(f"NOTE  {name}  (got {got!r}; {preferred!r} would be safer)")


def section(title):
    print(f"\n---- {title}")


def compose(*args, check_rc=True, capture=True):
    r = subprocess.run(["docker", "compose", *args], cwd=ROOT, capture_output=capture, text=True)
    if check_rc and r.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{r.stderr}")
    return r.stdout


def container(svc):
    return compose("ps", "-q", svc).strip()


def restarts(svc):
    return int(subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}}", container(svc)],
                              capture_output=True, text=True).stdout.strip())


def running(svc):
    cid = container(svc)
    return bool(cid) and subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", cid],
                                        capture_output=True, text=True).stdout.strip() == "true"


def mongo_eval(svc, db, js):
    return subprocess.run(["docker", "compose", "exec", "-T", svc, "mongosh", "--quiet", db, "--eval", js],
                          cwd=ROOT, capture_output=True, text=True).stdout.strip()


def wait(pred, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def stack_up():
    return (call("POST", f"{NGINX}/register", {})[0] == 400
            and call("GET", f"{REGISTER}/register", key=ADMIN)[0] == 200
            and call("GET", f"{SCHEDULE}/exercises")[0] == 200
            and call("GET", f"{NGINX}/exercises")[0] == 200
            and call("GET", f"{NGINX}/trainers/0/appts", key=ADMIN)[0] in (403, 404)
            and running("schedule2"))


def register(name, role):
    s, u = call("POST", f"{NGINX}/register", {"name": name, "role": role})
    assert s == 201, (name, s, u)
    return u["user-id"], u["API-key"]


def post_trainer(tid, key, name, not_avail=()):
    return call("POST", f"{NGINX}/trainers", {"name": name, "user-id": tid, "not-avail": list(not_avail)}, key=key)


def tdates(tid, key):
    return call("GET", f"{NGINX}/trainers/{tid}/appts", key=key)[1]


def book(uid, key, code, date, period=None, base=NGINX):
    body = {"date": date} if period is None else {"date": date, "period": period}
    return call("POST", f"{base}/schedule/{uid}/{code}", body, key=key)


def appt(uid, key, aid, method="GET", body=None):
    return call(method, f"{NGINX}/schedule/{uid}/appts/{aid}", body, key=key)


def all_appts(**q):
    qs = "&".join(f"{k}={v}" for k, v in q.items())
    return call("GET", f"{SCHEDULE}/schedule" + (f"?{qs}" if qs else ""), key=ADMIN)[1]


def parallel(fns):
    out = [None] * len(fns)
    barrier = threading.Barrier(len(fns))

    def run(i, fn):
        barrier.wait()
        out[i] = fn()

    threads = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


# ---------------------------------------------------------------- setup

args = set(sys.argv[1:])
os.chdir(ROOT)

section("compose file (static)")
cfg = json.loads(compose("config", "--format", "json"))
svcs = cfg["services"]
check("services present", sorted(svcs), sorted(["mongo-users", "mongo-schedule", "register", "trainer", "schedule", "schedule2", "nginx"]))
for s in ("register", "trainer", "schedule", "schedule2"):
    check(f"{s} has a restart policy that restarts on a crash", svcs[s].get("restart") in ("always", "on-failure", "unless-stopped"), True)
host_ports = {s: sorted(str(p.get("published")) for p in svcs[s].get("ports", []) if p.get("published")) for s in svcs}
check("register host port 5001", host_ports["register"], ["5001"])
check("schedule host port 5003", host_ports["schedule"], ["5003"])
check("nginx host port 80", host_ports["nginx"], ["80"])
check("schedule2, trainer and both mongos have no host port", [host_ports[s] for s in ("schedule2", "trainer", "mongo-users", "mongo-schedule")], [[], [], [], []])
check("both mongos keep /data/db on a named volume", all(any(v.get("target") == "/data/db" and v.get("type") == "volume" for v in svcs[s].get("volumes", [])) for s in ("mongo-users", "mongo-schedule")), True)
check("register depends on mongo-users", "mongo-users" in svcs["register"].get("depends_on", {}), True)
check("schedule depends on register, trainer, mongo-schedule", {"register", "trainer", "mongo-schedule"} <= set(svcs["schedule"].get("depends_on", {})), True)
check("nginx depends on all app services", {"register", "trainer", "schedule", "schedule2"} <= set(svcs["nginx"].get("depends_on", {})), True)
ninja_key = ""
for line in open(os.path.join(ROOT, ".env")):
    if line.startswith("NINJA_API_KEY="):
        ninja_key = line.split("=", 1)[1].strip()
leaks = []
if ninja_key:
    for d, _, files in os.walk(ROOT):
        if "/.git" in d or "/tests" in d:
            continue
        for f in files:
            if f == ".env":
                continue
            try:
                if ninja_key in open(os.path.join(d, f), errors="ignore").read():
                    leaks.append(os.path.relpath(os.path.join(d, f), ROOT))
            except OSError:
                pass
check("Ninja API key is only in .env, not in code/Dockerfile/compose", leaks, [])

if "--reset" in args:
    print("resetting: docker compose down -v && up -d --build")
    compose("down", "-v")
    compose("up", "-d", "--build")
check("stack answers", wait(stack_up, 120), True)
s, users = call("GET", f"{REGISTER}/register", key=ADMIN)
if s != 200 or len(users) != 1:
    print("database is not fresh (more users than the admin): rerun with --reset")
    sys.exit(2)
cid = mongo_eval("mongo-schedule", "schedule_db", "db.exercises.countDocuments({})")
if cid not in ("", "0"):
    print("schedule database is not fresh: rerun with --reset")
    sys.exit(2)

# Seed exercises straight into Mongo for the scheduling tests, so they do not depend on API-Ninjas
SEED = [("aaa1", "Alpha Lift", "strength", "biceps", "beginner"),
        ("bbb1", "Beta Row", "strength", "lats", "intermediate"),
        ("ccc1", "Gamma Run", "cardio", "quadriceps", "beginner"),
        ("ddd1", "Delta Press", "strength", "chest", "expert")]
docs = ",".join(json.dumps({"_id": c, "exercise-code": c, "name": n, "type": t, "muscle-group": m, "difficulty": d, "active": True}) for c, n, t, m, d in SEED)
mongo_eval("mongo-schedule", "schedule_db", f"db.exercises.insertMany([{docs}])")
check("seeded 4 exercises are served", sorted(e["exercise-code"] for e in call("GET", f"{NGINX}/exercises")[1]), ["aaa1", "bbb1", "ccc1", "ddd1"])

# ---------------------------------------------------------------- register MS

section("register MS: POST /register (slide 7)")
s, u = call("POST", f"{NGINX}/register", {"name": "alice", "role": "cust"})
check("POST -> 201", s, 201)
check("reply has exactly name, role, user-id, API-key", sorted(u), ["API-key", "name", "role", "user-id"])
check("user-id is an int > 0", isinstance(u["user-id"], int) and not isinstance(u["user-id"], bool) and u["user-id"] > 0, True)
check("API-key is a 16-char string", isinstance(u["API-key"], str) and len(u["API-key"]) == 16, True)
check("name and role echoed", (u["name"], u["role"]), ("alice", "cust"))
A, ka = u["user-id"], u["API-key"]
check("same name again -> 422", call("POST", f"{NGINX}/register", {"name": "alice", "role": "cust"})[0], 422)
check("same name, other role -> 422", call("POST", f"{NGINX}/register", {"name": "alice", "role": "trainer"})[0], 422)
check("empty name -> 400", call("POST", f"{NGINX}/register", {"name": "", "role": "cust"})[0], 400)
check("missing role -> 400", call("POST", f"{NGINX}/register", {"name": "zed"})[0], 400)
check("missing name -> 400", call("POST", f"{NGINX}/register", {"role": "cust"})[0], 400)
check("unknown role -> 400", call("POST", f"{NGINX}/register", {"name": "zed", "role": "boss"})[0], 400)
check("name not a string -> 400", call("POST", f"{NGINX}/register", {"name": 5, "role": "cust"})[0], 400)
check("not JSON -> 400", call("POST", f"{NGINX}/register", raw=b"name=zed")[0], 400)
check("mngr role refused (4xx, no second mngr)", call("POST", f"{NGINX}/register", {"name": "boss", "role": "mngr"})[0] in (400, 403, 422), True)
check("'admin' name is taken -> 422", call("POST", f"{NGINX}/register", {"name": "admin", "role": "cust"})[0], 422)
keys = set()
ids = set()
for i in range(8):
    uid, k = register(f"bulk-{i}", "cust")
    ids.add(uid)
    keys.add(k)
check("8 more users: unique ids and keys", (len(ids), len(keys)), (8, 8))

section("register MS: GET /register (mngr only)")
s, users = call("GET", f"{REGISTER}/register", key=ADMIN)
check("mngr GET -> 200", s, 200)
admin_rows = [x for x in users if x["user-id"] == 0]
check("admin row: id 0, name admin, role mngr, given key", admin_rows, [{"name": "admin", "user-id": 0, "role": "mngr", "API-key": ADMIN}])
check("every row has the 4 fields", all(sorted(x) == ["API-key", "name", "role", "user-id"] for x in users), True)
check("cust GET -> 403", call("GET", f"{REGISTER}/register", key=ka)[0], 403)
check("no key -> 401", call("GET", f"{REGISTER}/register")[0], 401)
check("garbage key -> 401", call("GET", f"{REGISTER}/register", key="nope")[0], 401)

section("register MS: POST /validate/{user-id} (slide 8)")
check("right id + key -> 200 role cust", call("POST", f"{REGISTER}/validate/{A}", {"API-key": ka}), (200, {"role": "cust"}))
check("admin -> role mngr", call("POST", f"{REGISTER}/validate/0", {"API-key": ADMIN}), (200, {"role": "mngr"}))
check("wrong key -> 401", call("POST", f"{REGISTER}/validate/{A}", {"API-key": ADMIN})[0], 401)
check("unknown id -> 401 (not 404)", call("POST", f"{REGISTER}/validate/99999", {"API-key": ka})[0], 401)
check("non-numeric id -> 401 (not 404)", call("POST", f"{REGISTER}/validate/abc", {"API-key": ka})[0], 401)

# ---------------------------------------------------------------- trainer MS

section("trainer MS (slides 20-22)")
c = {}
for n in ("c1", "c2", "c3", "c4", "c5", "c6"):
    c[n] = register(f"cust-{n}", "cust")
t = {}
for n in ("t1", "t2", "t3", "t4"):
    t[n] = register(f"trainer-{n}", "trainer")
(c1, k1), (c2, k2), (c3, k3), (c4, k4), (c5, k5), (c6, k6) = c.values()
(t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4) = t.values()

check("booking before any trainer POSTed /trainers -> 422 availability false", book(c1, k1, "aaa1", "25/11/2026", "morning"), UNAVAILABLE)
check("POST /trainers -> 201, empty body", post_trainer(t1, tk1, "trainer-t1", ["20/11/2026", "21/11/2026"]), (201, None))
check("POST twice -> 422", post_trainer(t1, tk1, "trainer-t1")[0], 422)
check("POST by cust -> 403", post_trainer(c1, k1, "cust-c1")[0], 403)
check("POST by mngr -> 403", post_trainer(0, ADMIN, "admin")[0], 403)
check("POST with another trainer's key -> 401", post_trainer(t2, tk1, "trainer-t2")[0], 401)
check("POST without key -> 401", call("POST", f"{NGINX}/trainers", {"name": "x", "user-id": t2, "not-avail": []})[0], 401)
check("POST missing not-avail -> 400", call("POST", f"{NGINX}/trainers", {"name": "x", "user-id": t2}, key=tk2)[0], 400)
check("GET own appts -> 200 []", call("GET", f"{NGINX}/trainers/{t1}/appts", key=tk1), (200, []))
check("GET another trainer's appts -> 401", call("GET", f"{NGINX}/trainers/{t1}/appts", key=tk2)[0], 401)
check("GET appts as cust (own id) -> 403", call("GET", f"{NGINX}/trainers/{c1}/appts", key=k1)[0], 403)
check("trainer not POSTed yet is never offered: 20/11 nobody free -> 422", book(c1, k1, "aaa1", "20/11/2026", "morning"), UNAVAILABLE)

# avail-dates is internal: call it from inside the Docker network
def avail(query=""):
    out = subprocess.run(["docker", "compose", "exec", "-T", "schedule", "python", "-c",
                          "import requests,json,sys;r=requests.get('http://trainer:8000/trainers/avail-dates'+sys.argv[1]);print(r.status_code);print(r.text)",
                          query], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    return int(out[0]), json.loads(out[1])

s, rows = avail("?date=20/11/2026")
check("avail-dates 20/11 (t1 not-avail) -> []", (s, rows), (200, []))
s, rows = avail("?date=22/11/2026")
check("avail-dates 22/11 -> t1", (s, rows), (200, [{"user-id": t1, "date": "22/11/2026"}]))
s, rows = avail()
check("avail-dates no query: rows have user-id and date", s == 200 and all(sorted(r) == ["date", "user-id"] for r in rows), True)
check("avail-dates no query: every in-range date except t1's 2 not-avail dates", len({r["date"] for r in rows}), 29)
check("avail-dates bad param -> 400", avail("?when=22/11/2026")[0], 400)

# ---------------------------------------------------------------- exercises

section("schedule MS: /exercises (slides 9-11)")
check("GET ?type=strength", sorted(e["exercise-code"] for e in call("GET", f"{NGINX}/exercises?type=strength")[1]), ["aaa1", "bbb1", "ddd1"])
check("GET ?muscle-group=chest", [e["exercise-code"] for e in call("GET", f"{NGINX}/exercises?muscle-group=chest")[1]], ["ddd1"])
check("GET ?difficulty=beginner", sorted(e["exercise-code"] for e in call("GET", f"{NGINX}/exercises?difficulty=beginner")[1]), ["aaa1", "ccc1"])
check("GET ?difficulty=nope -> 200 []", call("GET", f"{NGINX}/exercises?difficulty=nope"), (200, []))
check("GET ?previous-owner=Lilly -> 400 (slide 19)", call("GET", f"{NGINX}/exercises?previous-owner=Lilly")[0], 400)
check("GET /exercises rows have the 5 fields", all(sorted(e) == EX_FIELDS for e in call("GET", f"{NGINX}/exercises")[1]), True)
check("GET /exercises/aaa1", call("GET", f"{NGINX}/exercises/aaa1"), (200, {"name": "Alpha Lift", "type": "strength", "muscle-group": "biceps", "difficulty": "beginner", "exercise-code": "aaa1"}))
check("GET unknown code -> 404", call("GET", f"{NGINX}/exercises/zzz9")[0], 404)
check("DELETE as cust -> 403", call("DELETE", f"{SCHEDULE}/exercises/ddd1", key=k1)[0], 403)
check("DELETE as trainer -> 403", call("DELETE", f"{SCHEDULE}/exercises/ddd1", key=tk1)[0], 403)
check("POST /exercises as trainer -> 403", call("POST", f"{SCHEDULE}/exercises", {"name": "Pushups"}, key=tk1)[0], 403)
check("POST /exercises empty name -> 400", call("POST", f"{SCHEDULE}/exercises", {"name": ""}, key=ADMIN)[0], 400)

if "--skip-ninja" not in args:
    section("API-Ninjas (slides 9, 12, 13)")
    s, e1 = call("POST", f"{SCHEDULE}/exercises", {"name": "Barbell Full Squat"}, key=ADMIN)
    check("POST 'Barbell Full Squat' -> 201", s, 201)
    if s == 201:
        check("code bar1", e1["exercise-code"], "bar1")
        check("muscle-group from Ninja 'muscle'", (e1["type"], e1["muscle-group"], e1["difficulty"]), ("strength", "quadriceps", "intermediate"))
        s, e2 = call("POST", f"{SCHEDULE}/exercises", {"name": "barbell deadlift"}, key=ADMIN)
        check("POST 'barbell deadlift' (lower case) -> 201, same prefix -> bar2", (s, e2.get("exercise-code")), (201, "bar2"))
        note("name in reply is the name as POSTed", e2.get("name"), "barbell deadlift")
        s, e3 = call("POST", f"{SCHEDULE}/exercises", {"name": "Push-press"}, key=ADMIN)
        check("'Push-press' -> pus1 (letters only, lower case)", (s, e3.get("exercise-code")), (201, "pus1"))
        s, e4 = call("POST", f"{SCHEDULE}/exercises", {"name": "Pushups"}, key=ADMIN)
        check("'Pushups' -> pus2", (s, e4.get("exercise-code")), (201, "pus2"))
        check("partial name 'Barbell' (many matches, none exact) -> 422", call("POST", f"{SCHEDULE}/exercises", {"name": "Barbell"}, key=ADMIN)[0], 422)
        check("nonsense name -> 422", call("POST", f"{SCHEDULE}/exercises", {"name": "Qwzx Plonk"}, key=ADMIN)[0], 422)
        for code in ("bar1", "bar2", "pus1", "pus2"):
            call("DELETE", f"{SCHEDULE}/exercises/{code}", key=ADMIN)

    # A third schedule container with a bad Ninja key on the same network: any Ninja error -> 502
    img = subprocess.run(["docker", "inspect", "-f", "{{.Config.Image}}", container("schedule")], capture_output=True, text=True).stdout.strip()
    net = subprocess.run(["docker", "inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}", container("schedule")], capture_output=True, text=True).stdout.strip()
    name = f"badninja-{uuid.uuid4().hex[:6]}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "--network", net, "-p", "5099:8080",
                    "-e", "NINJA_API_KEY=not-a-real-key", "-e", "MONGO_URI=mongodb://mongo-schedule:27017/",
                    "-e", "REGISTER_URL=http://register:8000", "-e", "TRAINER_URL=http://trainer:8000", img], capture_output=True)
    wait(lambda: call("GET", "http://localhost:5099/exercises")[0] == 200, 30)
    check("Ninja rejects the key -> 502", call("POST", "http://localhost:5099/exercises", {"name": "Pushups"}, key=ADMIN)[0], 502)
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)

# ---------------------------------------------------------------- scheduling

section("scheduling rules (slides 14-17, 23)")
# Only t1 is a posted trainer so far.
s, a = book(c1, k1, "aaa1", "01/12/2026", "morning")
check("book c1 aaa1 01/12 morning -> 201", s, 201)
check("reply fields and values", a, {"appt-id": a.get("appt-id"), "user-id": c1, "availability": True, "exercise-code": "aaa1", "date": "01/12/2026", "period": "morning"})
check("t1 holds 01/12", tdates(t1, tk1), ["01/12/2026"])
check("only trainer busy on 01/12: other exercise, other period -> 422 (slide 16)", book(c2, k2, "bbb1", "01/12/2026", "afternoon"), UNAVAILABLE)
check("same exercise, other period, same trainer busy -> 422", book(c2, k2, "aaa1", "01/12/2026", "evening"), UNAVAILABLE)
check("t1 still holds 01/12 once", tdates(t1, tk1), ["01/12/2026"])

check("t2 POSTs /trainers", post_trainer(t2, tk2, "trainer-t2", ["03/12/2026"])[0], 201)
s, b = book(c2, k2, "bbb1", "01/12/2026", "afternoon")
check("now t2 is free on 01/12 -> 201", s, 201)
check("t2 holds 01/12", tdates(t2, tk2), ["01/12/2026"])
check("both trainers used on 01/12 -> third booking 422", book(c3, k3, "ccc1", "01/12/2026", "evening"), UNAVAILABLE)
check("slot (exercise, date, period) taken -> 422 availability false", book(c3, k3, "aaa1", "01/12/2026", "morning"), UNAVAILABLE)

check("t3 POSTs /trainers", post_trainer(t3, tk3, "trainer-t3")[0], 201)
check("t4 POSTs /trainers", post_trainer(t4, tk4, "trainer-t4")[0], 201)
# no period: all three periods of ccc1 on 02/12 get filled, then the 4th is refused
got = [book(x, k, "ccc1", "02/12/2026") for x, k in ((c3, k3), (c4, k4), (c5, k5))]
check("3 bookings with no period -> 201 each", [g[0] for g in got], [201, 201, 201])
check("  they took 3 different periods", sorted(g[1]["period"] for g in got), sorted(PERIODS))
check("4th booking, no period, all periods taken -> 422 availability false (slide 14)", book(c6, k6, "ccc1", "02/12/2026"), UNAVAILABLE)
check("  3 distinct trainers hold 02/12", sum("02/12/2026" in tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))), 3)

s, x = book(c6, k6, "ddd1", "02/12/2026", "morning")
check("4th trainer still free on 02/12 -> 201", s, 201)
check("user same date+period, other exercise -> 422", book(c6, k6, "aaa1", "02/12/2026", "morning")[0], 422)
check("user same date, other period, but all 4 trainers busy on 02/12 -> 422", book(c6, k6, "aaa1", "02/12/2026", "evening"), UNAVAILABLE)

check("date 15/11/2026 accepted", book(c4, k4, "aaa1", "15/11/2026", "morning")[0], 201)
check("date 15/12/2026 accepted", book(c4, k4, "aaa1", "15/12/2026", "morning")[0], 201)
check("4th active appointment -> 422", book(c4, k4, "bbb1", "10/12/2026", "morning")[0], 422)
check("date 14/11/2026 -> 422", book(c5, k5, "aaa1", "14/11/2026", "morning")[0], 422)
check("date 16/12/2026 -> 422", book(c5, k5, "aaa1", "16/12/2026", "morning")[0], 422)
check("date 31/11/2026 (no such day) -> 400", book(c5, k5, "aaa1", "31/11/2026", "morning")[0], 400)
check("date 2026-12-01 -> 400", book(c5, k5, "aaa1", "2026-12-01", "morning")[0], 400)
check("period 'night' -> 400", book(c5, k5, "aaa1", "05/12/2026", "night")[0], 400)
check("missing date -> 400", call("POST", f"{NGINX}/schedule/{c5}/aaa1", {"period": "morning"}, key=k5)[0], 400)
check("unknown exercise -> 404", book(c5, k5, "zzz9", "05/12/2026", "morning")[0], 404)
check("trainer cannot book -> 403", book(t1, tk1, "aaa1", "05/12/2026", "morning")[0], 403)
check("mngr cannot book -> 403", book(0, ADMIN, "aaa1", "05/12/2026", "morning")[0], 403)
check("mngr cannot book through 5003 either -> 403", book(0, ADMIN, "aaa1", "05/12/2026", "morning", base=SCHEDULE)[0], 403)
check("book for someone else -> 401", book(c5, k1, "aaa1", "05/12/2026", "morning")[0], 401)
check("failed bookings left trainers alone", sorted(tdates(t3, tk3) + tdates(t4, tk4)).count("05/12/2026"), 0)

section("appointments: GET / PUT / DELETE (slides 17, 23)")
aid = a["appt-id"]
check("GET own appt -> exactly the 5 fields", appt(c1, k1, aid), (200, {"appt-id": aid, "user-id": c1, "exercise-code": "aaa1", "date": "01/12/2026", "period": "morning"}))
check("GET as another user (their key, path uid=c1) -> 401", appt(c1, k2, aid)[0], 401)
check("GET as another user (own uid, c1's appt-id) -> 404 or other appt", appt(c2, k2, 99)[0], 404)
check("non-numeric appt-id -> 400 or 404", appt(c1, k1, "x")[0] in (400, 404), True)

s, p = appt(c1, k1, aid, "PUT", {"date": "01/12/2026", "period": "evening"})
check("PUT same date, new period -> 200 same appt-id", (s, p.get("appt-id"), p.get("period"), p.get("availability")), (200, aid, "evening", True))
check("  same trainer kept (t1 still holds 01/12)", tdates(t1, tk1).count("01/12/2026"), 1)
check("  reply has the POST fields", sorted(p), sorted(APPT_FIELDS + ["availability"]))
s, p = appt(c1, k1, aid, "PUT", {"date": "01/12/2026"})
check("PUT same date, no period -> 200", (s, p.get("date")), (200, "01/12/2026"))
s, p = appt(c1, k1, aid, "PUT", {"date": "01/12/2026", "period": "afternoon"})
check("PUT into another exercise's period on same date is fine (slot is per exercise)", s, 200)

before = appt(c1, k1, aid)[1]
tbefore = [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))]
# 02/12: all 4 trainers busy
check("PUT to 02/12, no trainer free -> 422 availability false", appt(c1, k1, aid, "PUT", {"date": "02/12/2026", "period": "afternoon"}), UNAVAILABLE)
check("PUT to a taken slot (ccc1 is not this exercise; aaa1 15/12 morning is c4's) -> 422", appt(c1, k1, aid, "PUT", {"date": "15/12/2026", "period": "morning"}), UNAVAILABLE)
check("PUT out of range -> 422", appt(c1, k1, aid, "PUT", {"date": "16/12/2026", "period": "morning"})[0], 422)
check("PUT malformed -> 400", appt(c1, k1, aid, "PUT", {"when": "05/12/2026"})[0], 400)
check("  failed PUTs: appointment unchanged", appt(c1, k1, aid)[1], before)
check("  failed PUTs: trainers unchanged", [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))], tbefore)

s, p = appt(c1, k1, aid, "PUT", {"date": "05/12/2026", "period": "morning"})
check("PUT to new date -> 200 same appt-id", (s, p.get("appt-id"), p.get("date")), (200, aid, "05/12/2026"))
holders = [x for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4)) if "05/12/2026" in tdates(x, k)]
check("  exactly one trainer took 05/12", len(holders), 1)
check("  t1's 01/12 released", "01/12/2026" in tdates(t1, tk1), False)
check("  c1 still has 1 active appointment (PUT does not add one)", len([r for r in all_appts() if r["user-id"] == c1]), 1)

# deleted exercise: appointments remain, PUT -> 422, POST -> 404
s, d = book(c5, k5, "ddd1", "06/12/2026", "morning")
check("c5 books ddd1 06/12 -> 201", s, 201)
check("mngr DELETE ddd1 -> 2xx", call("DELETE", f"{SCHEDULE}/exercises/ddd1", key=ADMIN)[0] in (200, 204), True)
check("  GET /exercises/ddd1 -> 404", call("GET", f"{NGINX}/exercises/ddd1")[0], 404)
check("  not in GET /exercises", "ddd1" in [e["exercise-code"] for e in call("GET", f"{NGINX}/exercises")[1]], False)
check("  appointment still there", appt(c5, k5, d["appt-id"])[0], 200)
check("  still listed in GET /schedule?exercise-code=ddd1", len(all_appts(**{"exercise-code": "ddd1"})), 2)
check("  PUT -> 422", appt(c5, k5, d["appt-id"], "PUT", {"date": "07/12/2026", "period": "morning"})[0], 422)
check("  PUT same date new period -> 422 too", appt(c5, k5, d["appt-id"], "PUT", {"date": "06/12/2026", "period": "evening"})[0], 422)
check("  appointment unchanged", appt(c5, k5, d["appt-id"])[1]["period"], "morning")
check("  POST -> 404", book(c5, k5, "ddd1", "07/12/2026", "morning")[0], 404)
check("  DELETE again -> 404", call("DELETE", f"{SCHEDULE}/exercises/ddd1", key=ADMIN)[0], 404)

holder = [(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4)) if "06/12/2026" in tdates(x, k)]
check("DELETE appointment of deleted exercise -> 2xx", appt(c5, k5, d["appt-id"], "DELETE")[0] in (200, 204), True)
check("  its trainer date released", "06/12/2026" in tdates(*holder[0]), False)
check("  GET after DELETE -> 404", appt(c5, k5, d["appt-id"])[0], 404)
check("  DELETE again -> 404", appt(c5, k5, d["appt-id"], "DELETE")[0], 404)
c4_appts = [r for r in all_appts() if r["user-id"] == c4]
appt(c4, k4, next(r["appt-id"] for r in c4_appts if r["date"] == "15/11/2026"), "DELETE")
s, n = book(c4, k4, "bbb1", "10/12/2026", "morning")
check("after a cancel c4 can book a 3rd again; appt-id never reused", (s, n.get("appt-id", 0) > max(r["appt-id"] for r in c4_appts)), (201, True))

section("GET /schedule (slide 18)")
rows = all_appts()
check("rows have exactly the 5 fields", all(sorted(r) == APPT_FIELDS for r in rows), True)
check("?exercise-code=ccc1 -> 3 rows", sorted(r["period"] for r in all_appts(**{"exercise-code": "ccc1"})), sorted(PERIODS))
check("?exercise-code=zzz9 -> []", all_appts(**{"exercise-code": "zzz9"}), [])
check("?user-id=1 -> 400", call("GET", f"{SCHEDULE}/schedule?user-id=1", key=ADMIN)[0], 400)
check("cust -> 403", call("GET", f"{SCHEDULE}/schedule", key=k1)[0], 403)
check("trainer -> 403", call("GET", f"{SCHEDULE}/schedule", key=tk1)[0], 403)
check("no key -> 401", call("GET", f"{SCHEDULE}/schedule")[0], 401)
note("garbage key -> 401", call("GET", f"{SCHEDULE}/schedule", key="garbage")[0], 401)
check("trainer GET appts lists only dates, a JSON array of strings", all(isinstance(x, str) for x in tdates(t1, tk1)), True)

# ---------------------------------------------------------------- concurrency

section("races between the two schedule instances (through NGINX)")
racers = [register(f"racer-{i}", "cust") for i in range(8)]
res = parallel([lambda u=u, k=k: book(u, k, "bbb1", "08/12/2026", "evening") for u, k in racers])
check("8 parallel bookings of one slot -> exactly one 201", sorted(r[0] for r in res), [201] + [422] * 7)
held = sum("08/12/2026" in tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4)))
check("  exactly one trainer holds 08/12", held, 1)
res = parallel([lambda u=u, k=k, p=p: book(u, k, "ccc1", "09/12/2026", p) for (u, k), p in zip(racers, PERIODS * 3)])
codes = sorted(r[0] for r in res)
held = sum("09/12/2026" in tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4)))
check("8 parallel bookings, 3 periods, 4 trainers -> 3 succeed", codes.count(201), 3)
check("  trainers booked on 09/12 == appointments on 09/12", held, len([r for r in all_appts() if r["date"] == "09/12/2026"]))
u, k = racers[0]
had = len([r for r in all_appts() if r["user-id"] == u])
res = parallel([lambda d=d: book(u, k, "aaa1", d, "afternoon") for d in ("11/12/2026", "12/12/2026", "13/12/2026", "14/12/2026", "10/12/2026")])
check(f"one user (had {had}), 5 parallel bookings -> still at most 3 active (slide 15)", min(3, len([r for r in all_appts() if r["user-id"] == u])), len([r for r in all_appts() if r["user-id"] == u]))
race_dates = ("10/12/2026", "11/12/2026", "12/12/2026", "13/12/2026", "14/12/2026")
booked = sum(r["date"] in race_dates for r in all_appts())
held = sum(d in race_dates for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4)) for d in tdates(x, k))
check("  refused racers gave their trainer dates back (trainer dates == appointments)", held, booked)
res = parallel([lambda: call("POST", f"{NGINX}/register", {"name": "same-name", "role": "cust"}) for _ in range(6)])
check("6 parallel registrations of one name -> one 201", sorted(r[0] for r in res), [201] + [422] * 5)

# ---------------------------------------------------------------- NGINX

section("NGINX (slides 25, 26, 33)")
check("HEAD /exercises (GET only) -> 403", call("HEAD", f"{NGINX}/exercises")[0], 403)
r0 = restarts("register")
check("HEAD /kill/register -> 403", call("HEAD", f"{NGINX}/kill/register")[0], 403)
time.sleep(2)
check("  register was not killed by HEAD", restarts("register"), r0)
check("OPTIONS /exercises -> 403", call("OPTIONS", f"{NGINX}/exercises")[0], 403)
check("PATCH /schedule/1/appts/1 -> 403", call("PATCH", f"{NGINX}/schedule/1/appts/1", {})[0], 403)
check("/schedule/1/appts/1/x -> 403", call("GET", f"{NGINX}/schedule/1/appts/1/x")[0], 403)
check("/exercises/ (trailing slash) not forwarded as GET /exercises -> 403 or 404", call("GET", f"{NGINX}/exercises/")[0] in (403, 404), True)
check("/validate/0 -> 403", call("POST", f"{NGINX}/validate/0", {"API-key": ADMIN})[0], 403)
check("/kill/mongo-users -> 403", call("GET", f"{NGINX}/kill/mongo-users")[0], 403)
check("POST /register?x=1 forwarded", call("POST", f"{NGINX}/register?x=1", {})[0], 400)
check("GET /exercises/../register -> not forwarded to register", call("GET", f"{NGINX}/exercises/%2e%2e/register")[0] in (403, 404), True)


def lb_order(n=24):
    """Sends n tagged GETs and returns, per request index, which instance served it."""
    tag = f"wrr{uuid.uuid4().hex[:8]}"
    for i in range(n):
        call("GET", f"{NGINX}/exercises?difficulty={tag}-{i}")
    time.sleep(1)
    who = {}
    for svc in ("schedule", "schedule2"):
        for line in compose("logs", "--no-log-prefix", "--since", "2m", svc).splitlines():
            if f"{tag}-" in line:
                i = int(line.split(f"{tag}-")[1].split()[0].split("&")[0])
                who[i] = svc
    return [who.get(i) for i in range(n)]


order = lb_order(40)
check("every request served by one of the instances", None in order, False)
check("40 requests -> 30 schedule / 10 schedule2", (order.count("schedule"), order.count("schedule2")), (30, 10))
idx = [i for i, s in enumerate(order) if s == "schedule2"]
check("schedule2 gets every 4th request (A A B A ... smooth WRR)", {b - a for a, b in zip(idx, idx[1:])}, {4})

# ---------------------------------------------------------------- /kill and restart

section("/kill/schedule twice crashes BOTH instances, from every WRR phase (slide 32)")
for phase in range(4):
    for _ in range(phase):
        call("GET", f"{NGINX}/exercises")
    before = (restarts("schedule"), restarts("schedule2"))
    k1s = call("GET", f"{NGINX}/kill/schedule")[0]
    k2s = call("GET", f"{NGINX}/kill/schedule")[0]
    wait(lambda: running("schedule") and running("schedule2") and call("GET", f"{SCHEDULE}/exercises")[0] == 200, 60)
    time.sleep(2)
    after = (restarts("schedule"), restarts("schedule2"))
    check(f"phase {phase}: both kills -> 502", (k1s, k2s), (502, 502))
    check(f"phase {phase}: each instance restarted once", (after[0] - before[0], after[1] - before[1]), (1, 1))
    time.sleep(11)   # NGINX fail_timeout (10s) before the next round

section("/kill register and trainer, persistence (slides 4, 31, 35)")
users_before = call("GET", f"{REGISTER}/register", key=ADMIN)[1]
appts_before = all_appts()
tr_before = [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))]
for svc in ("register", "trainer"):
    r0 = restarts(svc)
    check(f"/kill/{svc} -> 502", call("GET", f"{NGINX}/kill/{svc}")[0], 502)
    check(f"  {svc} restarted", wait(lambda: restarts(svc) == r0 + 1 and running(svc), 30), True)
check("stack answers again", wait(stack_up, 60), True)
check("users survive", call("GET", f"{REGISTER}/register", key=ADMIN)[1], users_before)
check("appointments survive", all_appts(), appts_before)
check("trainer dates survive", [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))], tr_before)

section("MongoDB containers restart (slide 35: MongoDB is persistent)")
compose("restart", "mongo-users", "mongo-schedule")
check("services recover after Mongo restart", wait(lambda: stack_up() and call("POST", f"{REGISTER}/validate/{c1}", {"API-key": k1})[0] == 200, 60), True)
check("users survive", call("GET", f"{REGISTER}/register", key=ADMIN)[1], users_before)
check("appointments survive", all_appts(), appts_before)
check("trainer dates survive", [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))], tr_before)

section("full docker compose down / up, volumes kept")
compose("down")
compose("up", "-d")
check("stack answers after down/up", wait(stack_up, 120), True)
users_after = call("GET", f"{REGISTER}/register", key=ADMIN)[1]
check("users survive down/up", users_after, users_before)
check("admin exists once, key unchanged", [x for x in users_after if x["user-id"] == 0], [{"name": "admin", "user-id": 0, "role": "mngr", "API-key": ADMIN}])
check("appointments survive down/up", all_appts(), appts_before)
check("trainer dates survive down/up", [tdates(x, k) for x, k in ((t1, tk1), (t2, tk2), (t3, tk3), (t4, tk4))], tr_before)
check("deleted exercise stays deleted", call("GET", f"{NGINX}/exercises/ddd1")[0], 404)
nid, nk = register("after-restart", "cust")
check("new user-id is larger than every earlier one", nid > max(x["user-id"] for x in users_before), True)
check("trainer POST still remembered -> 422", post_trainer(t1, tk1, "trainer-t1")[0], 422)
check("slot rules still hold: 02/12 ccc1 full -> 422", book(nid, nk, "ccc1", "02/12/2026"), UNAVAILABLE)
order = lb_order(20)
check("load balancing still 3:1 after down/up", (order.count("schedule"), order.count("schedule2")), (15, 5))

print(f"\n{failures} failure(s), {notes} note(s)")
sys.exit(1 if failures else 0)
