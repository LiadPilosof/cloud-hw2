"""
End-to-end test from the host, the way the TA calls the application:
  - customers and trainers go through NGINX (host port 80)
  - the manager calls register (5001) and schedule (5003) directly
Covers a real API-Ninjas lookup, registration, trainer sign-up, booking, PUT, DELETE,
and /kill restarts with persistence.

Expects a FRESH database (docker compose down -v, then up) and a valid NINJA_API_KEY in .env:

  python3 tests/test_e2e.py

Uses only the standard library.
"""
import json
import sys
import time
import urllib.error
import urllib.request

NGINX = "http://localhost"
REGISTER = "http://localhost:5001"
SCHEDULE = "http://localhost:5003"
ADMIN = "ytngh52@gb&&ubt8"
PERIODS = ["morning", "afternoon", "evening"]
EXERCISE_FIELDS = ["difficulty", "exercise-code", "muscle-group", "name", "type"]
APPT_FIELDS = ["appt-id", "date", "exercise-code", "period", "user-id"]
UNAVAILABLE = (422, {"availability": False})
failures = 0


def call(method, url, body=None, key=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key is not None:
        req.add_header("X-Api-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode()
            return r.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            return e.code, json.loads(text)
        except ValueError:
            return e.code, text


def check(name, got, expected):
    global failures
    ok = got == expected
    if not ok:
        failures += 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  (got {got!r}, expected {expected!r})"))


def register(name, role):
    s, u = call("POST", f"{NGINX}/register", {"name": name, "role": role})
    check(f"register {name} ({role}) -> 201", s, 201)
    return u["user-id"], u["API-key"]


def trainer_dates(tid, key):
    return call("GET", f"{NGINX}/trainers/{tid}/appts", key=key)[1]


def book(uid, key, code, date, period=None):
    body = {"date": date} if period is None else {"date": date, "period": period}
    return call("POST", f"{NGINX}/schedule/{uid}/{code}", body, key=key)


def appt(uid, key, aid, method="GET", body=None):
    return call(method, f"{NGINX}/schedule/{uid}/appts/{aid}", body, key=key)


# ---------------------------------------------------------------- exercises
print("---- exercises: manager on port 5003, real API-Ninjas lookup")
s, ex1 = call("POST", f"{SCHEDULE}/exercises", {"name": "Incline Hammer Curls"}, key=ADMIN)
check("POST /exercises 'Incline Hammer Curls' -> 201", s, 201)
if s != 201:
    print(f"cannot continue without an exercise (got {ex1!r}): is NINJA_API_KEY set in .env?")
    sys.exit(1)
check("exercise has the 5 fields", sorted(ex1), EXERCISE_FIELDS)
check("exercise-code = first 3 letters + 1", ex1["exercise-code"], "inc1")
check("muscle-group comes from Ninja's 'muscle'", ex1["muscle-group"], "biceps")
E1 = ex1["exercise-code"]

ex2 = None
for name in ("hammer curls", "barbell curl", "concentration curl", "zottman curl"):
    s, body = call("POST", f"{SCHEDULE}/exercises", {"name": name}, key=ADMIN)
    if s == 201:
        ex2 = body
        break
check("second exercise, name given in lower case -> 201", ex2 is not None, True)
if ex2 is None:
    sys.exit(1)
E2 = ex2["exercise-code"]
check("second exercise-code", E2, ex2["name"][:3].lower() + "1")

check("unknown exercise -> 422", call("POST", f"{SCHEDULE}/exercises", {"name": "Zzz Not An Exercise"}, key=ADMIN)[0], 422)
check("partial name, no exact match -> 422", call("POST", f"{SCHEDULE}/exercises", {"name": "Incline Hammer"}, key=ADMIN)[0], 422)
check("empty name -> 400", call("POST", f"{SCHEDULE}/exercises", {"name": ""}, key=ADMIN)[0], 400)
check("POST /exercises without key -> 401", call("POST", f"{SCHEDULE}/exercises", {"name": "Hammer Curls"})[0], 401)
check("POST /exercises through NGINX -> 403", call("POST", f"{NGINX}/exercises", {"name": "Hammer Curls"}, key=ADMIN)[0], 403)

s, exs = call("GET", f"{NGINX}/exercises")
check("GET /exercises through NGINX", (s, sorted(e["exercise-code"] for e in exs)), (200, sorted([E1, E2])))
check("GET /exercises/{code}", call("GET", f"{NGINX}/exercises/{E1}"), (200, ex1))
s, exs = call("GET", f"{NGINX}/exercises?muscle-group=biceps")
check("?muscle-group=biceps includes inc1", (s, E1 in [e["exercise-code"] for e in exs]), (200, True))
check("?difficulty=nope -> []", call("GET", f"{NGINX}/exercises?difficulty=nope"), (200, []))
check("?color=red -> 400", call("GET", f"{NGINX}/exercises?color=red")[0], 400)

# ---------------------------------------------------------------- users
print("---- register: customers and trainers through NGINX")
A, ka = register("alice", "cust")
B, kb = register("bob", "cust")
T1, tk1 = register("tina", "trainer")
T2, tk2 = register("tom", "trainer")
check("user-ids are distinct and > 0", len({A, B, T1, T2}) == 4 and min(A, B, T1, T2) > 0, True)
check("API-keys are 16 characters", [len(k) for k in (ka, kb, tk1, tk2)], [16] * 4)
check("register the same name twice -> 422", call("POST", f"{NGINX}/register", {"name": "alice", "role": "cust"})[0], 422)
check("register empty name -> 400", call("POST", f"{NGINX}/register", {"name": "", "role": "cust"})[0], 400)
check("register in mngr role is refused", call("POST", f"{NGINX}/register", {"name": "boss", "role": "mngr"})[0] in (400, 422), True)

s, users = call("GET", f"{REGISTER}/register", key=ADMIN)
check("GET /register as mngr: admin + 4 users", (s, sorted(u["user-id"] for u in users)), (200, sorted([0, A, B, T1, T2])))
check("GET /register as cust -> 403", call("GET", f"{REGISTER}/register", key=ka)[0], 403)
check("GET /register through NGINX -> 403", call("GET", f"{NGINX}/register", key=ADMIN)[0], 403)

# ---------------------------------------------------------------- trainers
print("---- trainers through NGINX")
check("no trainer has signed up yet -> booking refused", book(A, ka, E1, "21/11/2026", "morning"), UNAVAILABLE)
s, body = call("POST", f"{NGINX}/trainers", {"name": "tina", "user-id": T1, "not-avail": ["20/11/2026"]}, key=tk1)
check("POST /trainers -> 201, no JSON", (s, body), (201, None))
check("POST /trainers second trainer -> 201", call("POST", f"{NGINX}/trainers", {"name": "tom", "user-id": T2, "not-avail": ["20/11/2026", "21/11/2026"]}, key=tk2)[0], 201)
check("POST /trainers twice -> 422", call("POST", f"{NGINX}/trainers", {"name": "tina", "user-id": T1, "not-avail": []}, key=tk1)[0], 422)
check("POST /trainers by a customer -> 403", call("POST", f"{NGINX}/trainers", {"name": "alice", "user-id": A, "not-avail": []}, key=ka)[0], 403)
check("GET own appts -> []", call("GET", f"{NGINX}/trainers/{T1}/appts", key=tk1), (200, []))
check("GET another trainer's appts -> 401", call("GET", f"{NGINX}/trainers/{T1}/appts", key=tk2)[0], 401)
check("avail-dates through NGINX -> 403", call("GET", f"{NGINX}/trainers/avail-dates")[0], 403)
check("internal POST appts through NGINX -> 403", call("POST", f"{NGINX}/trainers/{T1}/appts", {"date": "30/11/2026"})[0], 403)

# ---------------------------------------------------------------- booking
print("---- booking through NGINX")
check("20/11: no trainer available -> 422", book(A, ka, E1, "20/11/2026", "morning"), UNAVAILABLE)
s, a1 = book(A, ka, E1, "21/11/2026", "morning")
check("alice books inc1 21/11 morning -> 201", s, 201)
check("booking reply", a1, {"appt-id": a1.get("appt-id"), "user-id": A, "availability": True, "exercise-code": E1, "date": "21/11/2026", "period": "morning"})
check("appt-id > 0", a1["appt-id"] > 0, True)
check("tina (only trainer free on 21/11) got the date", trainer_dates(T1, tk1), ["21/11/2026"])
check("same exercise, date and period -> 422", book(B, kb, E1, "21/11/2026", "morning"), UNAVAILABLE)
check("other exercise but no trainer left on 21/11 -> 422", book(B, kb, E2, "21/11/2026", "morning"), UNAVAILABLE)

s, a2 = book(A, ka, E1, "22/11/2026", "morning")
check("alice books inc1 22/11 morning -> 201", s, 201)
check("alice, other exercise, same date and period -> 422", book(A, ka, E2, "22/11/2026", "morning")[0], 422)
s, a3 = book(A, ka, E2, "22/11/2026", "afternoon")
check("alice books second exercise 22/11 afternoon -> 201", s, 201)
check("each trainer is booked once on 22/11", (trainer_dates(T1, tk1) + trainer_dates(T2, tk2)).count("22/11/2026"), 2)
check("alice's 4th active appointment -> 422", book(A, ka, E1, "23/11/2026", "morning")[0], 422)

check("date before 15/11/2026 -> 422", book(B, kb, E1, "14/11/2026", "morning")[0], 422)
check("date after 15/12/2026 -> 422", book(B, kb, E1, "16/12/2026", "morning")[0], 422)
check("first day of range is accepted", book(B, kb, E1, "15/11/2026", "morning")[0], 201)
s, b2 = book(B, kb, E1, "23/11/2026")
check("no period given -> 201 with some period", (s, b2.get("period") in PERIODS), (201, True))

check("a trainer cannot schedule -> 403", book(T1, tk1, E1, "30/11/2026", "morning")[0], 403)
check("the mngr cannot schedule -> 403", book(0, ADMIN, E1, "30/11/2026", "morning")[0], 403)
check("booking for someone else -> 401", book(B, ka, E1, "30/11/2026", "morning")[0], 401)
check("booking without key -> 401", book(B, None, E1, "30/11/2026", "morning")[0], 401)

# ---------------------------------------------------------------- GET / PUT / DELETE
print("---- GET, PUT, DELETE an appointment through NGINX")
check("GET appt", appt(A, ka, a1["appt-id"]), (200, {"appt-id": a1["appt-id"], "user-id": A, "exercise-code": E1, "date": "21/11/2026", "period": "morning"}))
check("GET appt with another user's key -> 401", appt(A, kb, a1["appt-id"])[0], 401)
check("GET missing appt -> 404", appt(A, ka, 9999)[0], 404)

s, p = appt(A, ka, a1["appt-id"], "PUT", {"date": "21/11/2026", "period": "evening"})
check("PUT same date, new period -> 200, same appt-id", (s, p.get("period"), p.get("appt-id"), p.get("availability")), (200, "evening", a1["appt-id"], True))
check("  same trainer keeps 21/11", "21/11/2026" in trainer_dates(T1, tk1), True)

s, p = appt(A, ka, a1["appt-id"], "PUT", {"date": "24/11/2026", "period": "morning"})
check("PUT new date -> 200, same appt-id", (s, p.get("date"), p.get("appt-id")), (200, "24/11/2026", a1["appt-id"]))
both = trainer_dates(T1, tk1) + trainer_dates(T2, tk2)
check("  old date 21/11 released, new date 24/11 reserved", ("21/11/2026" in both, both.count("24/11/2026")), (False, 1))

before = appt(A, ka, a1["appt-id"])[1]
dates_before = (trainer_dates(T1, tk1), trainer_dates(T2, tk2))
check("PUT to a date with no trainer -> 422", appt(A, ka, a1["appt-id"], "PUT", {"date": "20/11/2026", "period": "morning"}), UNAVAILABLE)
check("PUT to an occupied slot -> 422", appt(A, ka, a1["appt-id"], "PUT", {"date": "23/11/2026", "period": b2["period"]}), UNAVAILABLE)
check("PUT to a date out of range -> 422", appt(A, ka, a1["appt-id"], "PUT", {"date": "01/01/2027", "period": "morning"})[0], 422)
check("  failed PUTs leave the appointment unchanged", appt(A, ka, a1["appt-id"])[1], before)
check("  failed PUTs leave the trainers unchanged", (trainer_dates(T1, tk1), trainer_dates(T2, tk2)), dates_before)

check("DELETE appt -> 204", appt(A, ka, a1["appt-id"], "DELETE")[0], 204)
check("  GET after DELETE -> 404", appt(A, ka, a1["appt-id"])[0], 404)
check("  DELETE again -> 404", appt(A, ka, a1["appt-id"], "DELETE")[0], 404)
check("  trainer's 24/11 released", "24/11/2026" in trainer_dates(T1, tk1) + trainer_dates(T2, tk2), False)
s, a4 = book(A, ka, E1, "15/12/2026", "evening")
check("after cancelling alice can book again (last day of range); appt-id not reused", (s, a4.get("appt-id", 0) > a3["appt-id"]), (201, True))

# ---------------------------------------------------------------- manager views
print("---- manager: GET /schedule, DELETE /exercises on port 5003")
s, all_appts = call("GET", f"{SCHEDULE}/schedule", key=ADMIN)
check("GET /schedule -> 200 with the 5 active appointments", (s, len(all_appts)), (200, 5))
check("  rows have exactly the 5 appointment fields", all(sorted(r) == APPT_FIELDS for r in all_appts), True)
s, rows = call("GET", f"{SCHEDULE}/schedule?exercise-code={E2}", key=ADMIN)
check("?exercise-code filter", (s, [(r["user-id"], r["appt-id"]) for r in rows]), (200, [(A, a3["appt-id"])]))
check("?exercise-code=none -> []", call("GET", f"{SCHEDULE}/schedule?exercise-code=none", key=ADMIN), (200, []))
check("?owner=lilly -> 400", call("GET", f"{SCHEDULE}/schedule?owner=lilly", key=ADMIN)[0], 400)
check("GET /schedule as cust -> 403", call("GET", f"{SCHEDULE}/schedule", key=ka)[0], 403)
check("GET /schedule through NGINX -> 403", call("GET", f"{NGINX}/schedule", key=ADMIN)[0], 403)

check("DELETE exercise through NGINX -> 403", call("DELETE", f"{NGINX}/exercises/{E2}", key=ADMIN)[0], 403)
check("DELETE exercise as cust -> 403", call("DELETE", f"{SCHEDULE}/exercises/{E2}", key=ka)[0], 403)
check("DELETE exercise as mngr -> 204", call("DELETE", f"{SCHEDULE}/exercises/{E2}", key=ADMIN)[0], 204)
check("  GET deleted exercise -> 404", call("GET", f"{NGINX}/exercises/{E2}")[0], 404)
check("  GET /exercises no longer lists it", [e["exercise-code"] for e in call("GET", f"{NGINX}/exercises")[1]], [E1])
check("  booking a deleted exercise -> 404", book(B, kb, E2, "26/11/2026", "morning")[0], 404)
check("  PUT on an appointment of a deleted exercise -> 422", appt(A, ka, a3["appt-id"], "PUT", {"date": "26/11/2026", "period": "morning"})[0], 422)
check("  that appointment still exists, unchanged", appt(A, ka, a3["appt-id"]), (200, {"appt-id": a3["appt-id"], "user-id": A, "exercise-code": E2, "date": "22/11/2026", "period": "afternoon"}))

# ---------------------------------------------------------------- kill, restart, persistence
print("---- /kill through NGINX, automatic restart, persistence")
users_before = call("GET", f"{REGISTER}/register", key=ADMIN)[1]
appts_before = call("GET", f"{SCHEDULE}/schedule", key=ADMIN)[1]
trainers_before = (trainer_dates(T1, tk1), trainer_dates(T2, tk2))

for path in ("/kill/register", "/kill/trainer", "/kill/schedule", "/kill/schedule"):
    check(f"GET {path} -> 502", call("GET", NGINX + path)[0], 502)


def everything_up():
    try:
        return (call("POST", f"{NGINX}/register", {})[0] == 400
                and call("GET", f"{REGISTER}/register", key=ADMIN)[0] == 200
                and call("GET", f"{SCHEDULE}/exercises")[0] == 200
                and call("GET", f"{NGINX}/exercises")[0] == 200
                and call("GET", f"{NGINX}/trainers/{T1}/appts", key=tk1)[0] == 200)
    except (urllib.error.URLError, ConnectionError, OSError):
        return False


deadline = time.time() + 40
while time.time() < deadline and not everything_up():
    time.sleep(0.5)
check("all services answer again", everything_up(), True)
time.sleep(3)   # the second schedule instance has no host port to poll

users_after = call("GET", f"{REGISTER}/register", key=ADMIN)[1]
check("users survive the restart", users_after, users_before)
check("admin exists exactly once", len([u for u in users_after if u["user-id"] == 0]), 1)
check("appointments survive", call("GET", f"{SCHEDULE}/schedule", key=ADMIN)[1], appts_before)
check("trainers' dates survive", (trainer_dates(T1, tk1), trainer_dates(T2, tk2)), trainers_before)
check("exercises survive, deleted one stays deleted", [e["exercise-code"] for e in call("GET", f"{NGINX}/exercises")[1]], [E1])
check("old API-key still works", appt(A, ka, a2["appt-id"])[0], 200)

C, kc = register("carol", "cust")
check("new user-id does not collide with earlier ones", C > max(u["user-id"] for u in users_before), True)
check("trainer sign-up is remembered -> 422", call("POST", f"{NGINX}/trainers", {"name": "tina", "user-id": T1, "not-avail": []}, key=tk1)[0], 422)
s, b3 = book(B, kb, E1, "27/11/2026", "morning")
check("booking works after restart; appt-id keeps growing", (s, b3.get("appt-id", 0) > b2["appt-id"]), (201, True))
check("slot rules still hold after restart", book(C, kc, E1, "27/11/2026", "morning"), UNAVAILABLE)

print(f"\n{failures} failure(s)")
sys.exit(1 if failures else 0)
