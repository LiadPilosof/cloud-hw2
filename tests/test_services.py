"""
Tests for the trainer and schedule MSs, run INSIDE the Docker network (trainer has no host port):

  docker run --rm --network hw2_default -v "$PWD/tests:/tests:ro" python:3.11-slim python /tests/test_services.py

Expects a fresh database, with exercises tst1, tst2 and tst3 seeded straight into mongo-schedule
(POST /exercises needs a working Ninja key). Uses only the standard library.
"""
import json
import sys
import time
import urllib.error
import urllib.request

REGISTER = "http://register:8000"
SCHEDULE = "http://schedule:8080"
TRAINER = "http://trainer:8000"
ADMIN = "ytngh52@gb&&ubt8"
failures = 0


def call(method, url, body=None, key=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key is not None:
        req.add_header("X-Api-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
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
    s, u = call("POST", f"{REGISTER}/register", {"name": name, "role": role})
    assert s == 201, (s, u)
    return u["user-id"], u["API-key"]


def trainer_dates(tid, key):
    return call("GET", f"{TRAINER}/trainers/{tid}/appts", key=key)[1]


def book(uid, key, code, date, period=None):
    body = {"date": date} if period is None else {"date": date, "period": period}
    return call("POST", f"{SCHEDULE}/schedule/{uid}/{code}", body, key=key)


def appt(uid, key, aid, method="GET", body=None):
    return call(method, f"{SCHEDULE}/schedule/{uid}/appts/{aid}", body, key=key)


def wait_until_up(url, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            call("GET", url)
            return True
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.5)
    return False


c1, k1 = register("cust-one", "cust")
c2, k2 = register("cust-two", "cust")
c3, k3 = register("cust-three", "cust")
t1, tk1 = register("trainer-one", "trainer")
t2, tk2 = register("trainer-two", "trainer")
t3, tk3 = register("trainer-three", "trainer")   # never POSTs /trainers

print("---- trainer MS: POST /trainers")
s, body = call("POST", f"{TRAINER}/trainers", {"name": "trainer-one", "user-id": t1, "not-avail": ["20/11/2026"]}, key=tk1)
check("POST /trainers -> 201", s, 201)
check("POST /trainers has no JSON", body, None)
check("POST /trainers twice -> 422", call("POST", f"{TRAINER}/trainers", {"name": "trainer-one", "user-id": t1, "not-avail": []}, key=tk1)[0], 422)
check("POST /trainers t2 -> 201", call("POST", f"{TRAINER}/trainers", {"name": "trainer-two", "user-id": t2, "not-avail": ["20/11/2026", "21/11/2026"]}, key=tk2)[0], 201)
check("POST /trainers no key -> 401", call("POST", f"{TRAINER}/trainers", {"name": "x", "user-id": t3, "not-avail": []})[0], 401)
check("POST /trainers wrong key -> 401", call("POST", f"{TRAINER}/trainers", {"name": "x", "user-id": t3, "not-avail": []}, key=tk1)[0], 401)
check("POST /trainers by cust -> 403", call("POST", f"{TRAINER}/trainers", {"name": "cust-one", "user-id": c1, "not-avail": []}, key=k1)[0], 403)
check("POST /trainers by mngr -> 403", call("POST", f"{TRAINER}/trainers", {"name": "admin", "user-id": 0, "not-avail": []}, key=ADMIN)[0], 403)
check("POST /trainers missing field -> 400", call("POST", f"{TRAINER}/trainers", {"name": "x", "user-id": t3}, key=tk3)[0], 400)
check("POST /trainers bad date -> 400", call("POST", f"{TRAINER}/trainers", {"name": "x", "user-id": t3, "not-avail": ["1/12/2026"]}, key=tk3)[0], 400)
check("POST /trainers user-id string -> 400", call("POST", f"{TRAINER}/trainers", {"name": "x", "user-id": str(t3), "not-avail": []}, key=tk3)[0], 400)
check("POST /trainers empty name -> 400", call("POST", f"{TRAINER}/trainers", {"name": "", "user-id": t3, "not-avail": []}, key=tk3)[0], 400)

print("---- trainer MS: GET /trainers/{id}/appts")
check("GET own appts -> 200 []", call("GET", f"{TRAINER}/trainers/{t1}/appts", key=tk1), (200, []))
check("GET other trainer's appts -> 401", call("GET", f"{TRAINER}/trainers/{t1}/appts", key=tk2)[0], 401)
check("GET appts no key -> 401", call("GET", f"{TRAINER}/trainers/{t1}/appts")[0], 401)
check("GET appts by cust for own id -> 403", call("GET", f"{TRAINER}/trainers/{c1}/appts", key=k1)[0], 403)
check("GET appts of trainer who never POSTed -> 404", call("GET", f"{TRAINER}/trainers/{t3}/appts", key=tk3)[0], 404)

print("---- trainer MS: avail-dates")
s, avail = call("GET", f"{TRAINER}/trainers/avail-dates?date=20/11/2026")
check("avail 20/11: nobody", (s, avail), (200, []))
s, avail = call("GET", f"{TRAINER}/trainers/avail-dates?date=21/11/2026")
check("avail 21/11: only t1", (s, avail), (200, [{"user-id": t1, "date": "21/11/2026"}]))
s, avail = call("GET", f"{TRAINER}/trainers/avail-dates")
check("avail no query: every date in range covered", s == 200 and len({a["date"] for a in avail}) == 30, True)
check("avail never lists t3 (not POSTed)", all(a["user-id"] != t3 for a in avail), True)
check("avail bad query key -> 400", call("GET", f"{TRAINER}/trainers/avail-dates?day=21/11/2026")[0], 400)
check("avail bad date -> 400", call("GET", f"{TRAINER}/trainers/avail-dates?date=2026-11-21")[0], 400)

print("---- trainer MS: internal POST/PUT appts")
check("POST appts date -> 201 success", call("POST", f"{TRAINER}/trainers/{t1}/appts", {"date": "30/11/2026"}), (201, {"success": True}))
check("POST appts same date -> 422", call("POST", f"{TRAINER}/trainers/{t1}/appts", {"date": "30/11/2026"}), (422, {"success": False}))
check("POST appts not-avail date -> 422", call("POST", f"{TRAINER}/trainers/{t1}/appts", {"date": "20/11/2026"}), (422, {"success": False}))
check("POST appts malformed -> 400", call("POST", f"{TRAINER}/trainers/{t1}/appts", {"day": "30/11/2026"})[0], 400)
check("trainer sees the date", trainer_dates(t1, tk1), ["30/11/2026"])
check("PUT remove -> 200", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": None, "remove-date": "30/11/2026"}), (200, {"success": True}))
check("PUT remove again -> 422", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": None, "remove-date": "30/11/2026"}), (422, {"success": False}))
check("PUT add -> 200", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": "30/11/2026", "remove-date": None}), (200, {"success": True}))
check("PUT add again -> 422", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": "30/11/2026", "remove-date": None}), (422, {"success": False}))
check("PUT both null -> 400", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": None, "remove-date": None})[0], 400)
check("PUT both set -> 400", call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": "01/12/2026", "remove-date": "30/11/2026"})[0], 400)
call("PUT", f"{TRAINER}/trainers/{t1}/appts", {"add-date": None, "remove-date": "30/11/2026"})   # clean up

print("---- schedule MS: /exercises")
s, exs = call("GET", f"{SCHEDULE}/exercises")
check("GET /exercises -> 200, 3 seeded", (s, sorted(e["exercise-code"] for e in exs)), (200, ["tst1", "tst2", "tst3"]))
check("exercise has 5 fields", sorted(exs[0]), ["difficulty", "exercise-code", "muscle-group", "name", "type"])
check("GET ?muscle-group=biceps", sorted(e["exercise-code"] for e in call("GET", f"{SCHEDULE}/exercises?muscle-group=biceps")[1]), ["tst1"])
check("GET ?type=cardio -> []", call("GET", f"{SCHEDULE}/exercises?type=cardio"), (200, []))
check("GET ?owner=x -> 400", call("GET", f"{SCHEDULE}/exercises?owner=x")[0], 400)
s, ex = call("GET", f"{SCHEDULE}/exercises/tst1")
check("GET /exercises/tst1 includes exercise-code", (s, ex.get("exercise-code")), (200, "tst1"))
check("GET /exercises/nope -> 404", call("GET", f"{SCHEDULE}/exercises/nope")[0], 404)
check("POST /exercises no key -> 401", call("POST", f"{SCHEDULE}/exercises", {"name": "x"})[0], 401)
check("POST /exercises by cust -> 403", call("POST", f"{SCHEDULE}/exercises", {"name": "x"}, key=k1)[0], 403)
check("POST /exercises malformed -> 400", call("POST", f"{SCHEDULE}/exercises", {"title": "x"}, key=ADMIN)[0], 400)
check("POST /exercises empty name -> 400", call("POST", f"{SCHEDULE}/exercises", {"name": ""}, key=ADMIN)[0], 400)
check("DELETE exercise by cust -> 403", call("DELETE", f"{SCHEDULE}/exercises/tst3", key=k1)[0], 403)
check("DELETE exercise no key -> 401", call("DELETE", f"{SCHEDULE}/exercises/tst3")[0], 401)
check("DELETE exercise -> 204", call("DELETE", f"{SCHEDULE}/exercises/tst3", key=ADMIN)[0], 204)
check("DELETE again -> 404", call("DELETE", f"{SCHEDULE}/exercises/tst3", key=ADMIN)[0], 404)
check("GET deleted -> 404", call("GET", f"{SCHEDULE}/exercises/tst3")[0], 404)
check("GET /exercises hides deleted", sorted(e["exercise-code"] for e in call("GET", f"{SCHEDULE}/exercises")[1]), ["tst1", "tst2"])

print("---- schedule MS: POST /schedule/{uid}/{code}")
check("no trainer on 20/11 -> 422 availability false", book(c1, k1, "tst1", "20/11/2026", "morning"), (422, {"availability": False}))
s, a1 = book(c1, k1, "tst1", "22/11/2026", "morning")
check("book c1 tst1 22/11 morning -> 201", s, 201)
check("booking body", a1, {"appt-id": a1["appt-id"], "user-id": c1, "availability": True, "exercise-code": "tst1", "date": "22/11/2026", "period": "morning"})
check("appt-id > 0", a1["appt-id"] > 0, True)
tr_a1 = t1 if "22/11/2026" in trainer_dates(t1, tk1) else t2
check("a trainer got 22/11", "22/11/2026" in trainer_dates(t1, tk1) + trainer_dates(t2, tk2), True)
check("slot taken -> 422 availability false", book(c2, k2, "tst1", "22/11/2026", "morning"), (422, {"availability": False}))
s, a2 = book(c2, k2, "tst2", "22/11/2026", "morning")
check("other exercise same slot, second trainer -> 201", s, 201)
check("both trainers booked 22/11", ("22/11/2026" in trainer_dates(t1, tk1), "22/11/2026" in trainer_dates(t2, tk2)), (True, True))
check("no trainer left on 22/11 -> 422", book(c3, k3, "tst1", "22/11/2026", "afternoon"), (422, {"availability": False}))
s, a3 = book(c1, k1, "tst2", "23/11/2026", "morning")
check("c1 second appt -> 201", s, 201)
check("same user same date+period -> 422", book(c1, k1, "tst1", "23/11/2026", "morning")[0], 422)
s, a4 = book(c1, k1, "tst1", "24/11/2026")
check("no period given -> 201 with a period", (s, a4.get("period")), (201, "morning"))
check("4th active appointment -> 422", book(c1, k1, "tst2", "25/11/2026", "morning")[0], 422)
check("date before range -> 422", book(c2, k2, "tst1", "14/11/2026", "morning")[0], 422)
check("date after range -> 422", book(c2, k2, "tst1", "16/12/2026", "morning")[0], 422)
check("malformed date -> 400", book(c2, k2, "tst1", "1/12/2026", "morning")[0], 400)
check("bad period -> 400", book(c2, k2, "tst1", "01/12/2026", "night")[0], 400)
check("extra field -> 400", call("POST", f"{SCHEDULE}/schedule/{c2}/tst1", {"date": "01/12/2026", "x": 1}, key=k2)[0], 400)
check("deleted exercise -> 404", book(c2, k2, "tst3", "01/12/2026", "morning")[0], 404)
check("trainer cannot schedule -> 403", book(t1, tk1, "tst1", "01/12/2026", "morning")[0], 403)
check("mngr cannot schedule -> 403", book(0, ADMIN, "tst1", "01/12/2026", "morning")[0], 403)
check("someone else's user-id -> 401", book(c2, k1, "tst1", "01/12/2026", "morning")[0], 401)
check("no key -> 401", call("POST", f"{SCHEDULE}/schedule/{c2}/tst1", {"date": "01/12/2026"})[0], 401)
check("non-int user-id -> 400", book("abc", k2, "tst1", "01/12/2026")[0], 400)

print("---- schedule MS: /schedule/{uid}/appts/{aid}")
check("GET appt", appt(c1, k1, a1["appt-id"]), (200, {"appt-id": a1["appt-id"], "user-id": c1, "exercise-code": "tst1", "date": "22/11/2026", "period": "morning"}))
check("GET appt with other user's key -> 401", appt(c1, k2, a1["appt-id"])[0], 401)
check("GET missing appt -> 404", appt(c1, k1, 999)[0], 404)

s, p = appt(c1, k1, a1["appt-id"], "PUT", {"date": "22/11/2026", "period": "evening"})
check("PUT same date new period -> 200", (s, p.get("period"), p.get("appt-id"), p.get("availability")), (200, "evening", a1["appt-id"], True))
check("same date keeps trainer", "22/11/2026" in trainer_dates(tr_a1, tk1 if tr_a1 == t1 else tk2), True)

s, p = appt(c1, k1, a1["appt-id"], "PUT", {"date": "26/11/2026", "period": "morning"})
check("PUT new date -> 200, same appt-id", (s, p.get("date"), p.get("appt-id")), (200, "26/11/2026", a1["appt-id"]))
check("old trainer released 22/11", "22/11/2026" in trainer_dates(tr_a1, tk1 if tr_a1 == t1 else tk2), False)
check("a trainer got 26/11", "26/11/2026" in trainer_dates(t1, tk1) + trainer_dates(t2, tk2), True)

before = appt(c1, k1, a1["appt-id"])[1]
dates_before = (trainer_dates(t1, tk1), trainer_dates(t2, tk2))
check("PUT to date with no trainer -> 422", appt(c1, k1, a1["appt-id"], "PUT", {"date": "20/11/2026", "period": "morning"}), (422, {"availability": False}))
check("  appointment unchanged", appt(c1, k1, a1["appt-id"])[1], before)
check("  trainers unchanged", (trainer_dates(t1, tk1), trainer_dates(t2, tk2)), dates_before)
check("c3 books tst1 27/11 morning", book(c3, k3, "tst1", "27/11/2026", "morning")[0], 201)
check("PUT to a taken slot -> 422", appt(c1, k1, a1["appt-id"], "PUT", {"date": "27/11/2026", "period": "morning"}), (422, {"availability": False}))
check("  appointment unchanged", appt(c1, k1, a1["appt-id"])[1], before)
check("PUT malformed -> 400", appt(c1, k1, a1["appt-id"], "PUT", {"day": "27/11/2026"})[0], 400)
check("PUT date out of range -> 422", appt(c1, k1, a1["appt-id"], "PUT", {"date": "01/01/2027"})[0], 422)

# deleted exercise: existing appointments stay, but cannot be changed
s, a5 = book(c3, k3, "tst2", "28/11/2026", "morning")
check("c3 books tst2 -> 201", s, 201)
check("mngr deletes tst2 -> 204", call("DELETE", f"{SCHEDULE}/exercises/tst2", key=ADMIN)[0], 204)
check("PUT on deleted exercise -> 422", appt(c3, k3, a5["appt-id"], "PUT", {"date": "29/11/2026", "period": "morning"})[0], 422)
check("  appointment still there, unchanged", appt(c3, k3, a5["appt-id"])[1]["date"], "28/11/2026")
check("  other tst2 appointments remain", appt(c2, k2, a2["appt-id"])[0], 200)

dates_before = trainer_dates(t1, tk1) + trainer_dates(t2, tk2)
check("DELETE appt -> 204", appt(c1, k1, a1["appt-id"], "DELETE")[0], 204)
check("trainer date released", (trainer_dates(t1, tk1) + trainer_dates(t2, tk2)).count("26/11/2026"), dates_before.count("26/11/2026") - 1)
check("GET deleted appt -> 404", appt(c1, k1, a1["appt-id"])[0], 404)
check("DELETE again -> 404", appt(c1, k1, a1["appt-id"], "DELETE")[0], 404)
check("DELETE someone else's -> 401", appt(c2, k1, a2["appt-id"], "DELETE")[0], 401)
s, a6 = book(c1, k1, "tst1", "02/12/2026", "morning")
check("after cancel c1 can book again; appt-id not reused", (s, a6.get("appt-id") > a4["appt-id"]), (201, True))

print("---- schedule MS: GET /schedule")
s, allappts = call("GET", f"{SCHEDULE}/schedule", key=ADMIN)
check("GET /schedule -> 200", s, 200)
check("rows have 5 fields, no trainer-id", all(sorted(a) == ["appt-id", "date", "exercise-code", "period", "user-id"] for a in allappts), True)
check("?exercise-code=tst2", {a["exercise-code"] for a in call("GET", f"{SCHEDULE}/schedule?exercise-code=tst2", key=ADMIN)[1]}, {"tst2"})
check("?exercise-code=none -> []", call("GET", f"{SCHEDULE}/schedule?exercise-code=none", key=ADMIN), (200, []))
check("?owner=x -> 400", call("GET", f"{SCHEDULE}/schedule?owner=x", key=ADMIN)[0], 400)
check("GET /schedule by cust -> 403", call("GET", f"{SCHEDULE}/schedule", key=k1)[0], 403)
check("GET /schedule no key -> 401", call("GET", f"{SCHEDULE}/schedule")[0], 401)

print("---- restart and persistence")
for svc, base in [("schedule", SCHEDULE), ("trainer", TRAINER)]:
    try:
        call("GET", f"{base}/kill/{svc}")
    except (urllib.error.URLError, ConnectionError, OSError):
        pass
    time.sleep(1)
    check(f"{svc} came back after /kill", wait_until_up(f"{base}/kill-check-not-a-route"), True)
check("appointments survive", call("GET", f"{SCHEDULE}/schedule", key=ADMIN)[1], allappts)
check("trainer dates survive", "02/12/2026" in trainer_dates(t1, tk1) + trainer_dates(t2, tk2), True)
check("deleted exercise stays deleted", call("GET", f"{SCHEDULE}/exercises/tst3")[0], 404)
check("POST /trainers still 422 after restart", call("POST", f"{TRAINER}/trainers", {"name": "trainer-one", "user-id": t1, "not-avail": []}, key=tk1)[0], 422)
call("DELETE", f"{SCHEDULE}/schedule/{c1}/appts/{a6['appt-id']}", key=k1)
s, a7 = book(c1, k1, "tst1", "03/12/2026", "morning")
check("appt-id keeps growing after restart", (s, a7.get("appt-id") > a6["appt-id"]), (201, True))

print(f"\n{failures} failure(s)")
sys.exit(1 if failures else 0)
