"""
Tests for the register MS (POST/GET /register, POST /validate, /kill/register restart).
Run against the running stack:  python3 tests/test_register.py [http://localhost:5001]
Uses only the standard library.
"""
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:5001"
ADMIN_KEY = "ytngh52@gb&&ubt8"
RUN = uuid.uuid4().hex[:6]   # unique names so the test can run again on the same DB
failures = 0


def call(method, path, body=None, key=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key is not None:
        req.add_header("X-Api-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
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


def wait_until_up(timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            call("GET", "/register", key=ADMIN_KEY)
            return True
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.5)
    return False


# ---------- POST /register ----------
s, cust = call("POST", "/register", {"name": f"dana-{RUN}", "role": "cust"})
check("register cust -> 201", s, 201)
check("register cust fields", sorted(cust.keys()), ["API-key", "name", "role", "user-id"])
check("register cust role", cust["role"], "cust")
check("API-key is 16 chars", len(cust["API-key"]), 16)
check("user-id is int > 0", isinstance(cust["user-id"], int) and cust["user-id"] > 0, True)

s, trainer = call("POST", "/register", {"name": f"tom-{RUN}", "role": "trainer"})
check("register trainer -> 201", s, 201)
check("register trainer role", trainer["role"], "trainer")
check("ids differ", trainer["user-id"] != cust["user-id"], True)
check("keys differ", trainer["API-key"] != cust["API-key"], True)

check("duplicate name -> 422", call("POST", "/register", {"name": f"dana-{RUN}", "role": "cust"})[0], 422)
check("duplicate name, other role -> 422", call("POST", "/register", {"name": f"dana-{RUN}", "role": "trainer"})[0], 422)
check("name 'admin' -> 422", call("POST", "/register", {"name": "admin", "role": "cust"})[0], 422)
check("role mngr -> 422", call("POST", "/register", {"name": f"boss-{RUN}", "role": "mngr"})[0], 422)
check("unknown role -> 400", call("POST", "/register", {"name": f"x-{RUN}", "role": "coach"})[0], 400)
check("role not a string -> 400", call("POST", "/register", {"name": f"x-{RUN}", "role": 1})[0], 400)
check("missing role -> 400", call("POST", "/register", {"name": f"x-{RUN}"})[0], 400)
check("missing name -> 400", call("POST", "/register", {"role": "cust"})[0], 400)
check("empty name -> 400", call("POST", "/register", {"name": "", "role": "cust"})[0], 400)
check("blank name -> 400", call("POST", "/register", {"name": "   ", "role": "cust"})[0], 400)
check("name not a string -> 400", call("POST", "/register", {"name": 5, "role": "cust"})[0], 400)
check("extra field -> 400", call("POST", "/register", {"name": f"y-{RUN}", "role": "cust", "age": 3})[0], 400)
check("not JSON -> 400", call("POST", "/register", raw=b"not json")[0], 400)
check("JSON array -> 400", call("POST", "/register", [1, 2])[0], 400)

# ---------- GET /register ----------
s, users = call("GET", "/register", key=ADMIN_KEY)
check("GET /register as mngr -> 200", s, 200)
admin_rows = [u for u in users if u["user-id"] == 0]
check("admin listed once", len(admin_rows), 1)
check("admin row", admin_rows[0], {"name": "admin", "user-id": 0, "role": "mngr", "API-key": ADMIN_KEY})
check("new users listed", {u["user-id"] for u in users} >= {cust["user-id"], trainer["user-id"]}, True)
check("GET rows have 4 fields", all(sorted(u) == ["API-key", "name", "role", "user-id"] for u in users), True)
check("GET no key -> 401", call("GET", "/register")[0], 401)
check("GET bad key -> 401", call("GET", "/register", key="nope")[0], 401)
check("GET cust key -> 403", call("GET", "/register", key=cust["API-key"])[0], 403)
check("GET trainer key -> 403", call("GET", "/register", key=trainer["API-key"])[0], 403)

# ---------- POST /validate/{user-id} ----------
check("validate cust", call("POST", f"/validate/{cust['user-id']}", {"API-key": cust["API-key"]}), (200, {"role": "cust"}))
check("validate trainer", call("POST", f"/validate/{trainer['user-id']}", {"API-key": trainer["API-key"]}), (200, {"role": "trainer"}))
check("validate admin", call("POST", "/validate/0", {"API-key": ADMIN_KEY}), (200, {"role": "mngr"}))
check("validate wrong key -> 401", call("POST", f"/validate/{cust['user-id']}", {"API-key": trainer["API-key"]})[0], 401)
check("validate unknown id -> 401", call("POST", "/validate/999999", {"API-key": cust["API-key"]})[0], 401)
check("validate non-int id -> 401", call("POST", "/validate/abc", {"API-key": cust["API-key"]})[0], 401)
check("validate missing key field -> 400", call("POST", f"/validate/{cust['user-id']}", {})[0], 400)
check("validate extra field -> 400", call("POST", f"/validate/{cust['user-id']}", {"API-key": cust["API-key"], "x": 1})[0], 400)
check("validate key not string -> 400", call("POST", f"/validate/{cust['user-id']}", {"API-key": 7})[0], 400)
check("GET /validate -> 405", call("GET", f"/validate/{cust['user-id']}")[0], 405)

# ---------- /kill/register: restart and persistence ----------
try:
    call("GET", "/kill/register")
except (urllib.error.URLError, ConnectionError, OSError):
    pass   # the process exits without answering
check("register came back after /kill", wait_until_up(), True)

s, users_after = call("GET", "/register", key=ADMIN_KEY)
check("users survive restart", sorted(users_after, key=lambda u: u["user-id"]) == sorted(users, key=lambda u: u["user-id"]), True)
check("admin not re-created", len([u for u in users_after if u["user-id"] == 0]), 1)
check("validate after restart", call("POST", f"/validate/{cust['user-id']}", {"API-key": cust["API-key"]}), (200, {"role": "cust"}))
check("duplicate still 422 after restart", call("POST", "/register", {"name": f"dana-{RUN}", "role": "cust"})[0], 422)
s, late = call("POST", "/register", {"name": f"late-{RUN}", "role": "cust"})
check("register after restart -> 201", s, 201)
check("new id does not collide", late["user-id"] > max(u["user-id"] for u in users), True)

print(f"\n{failures} failure(s)")
sys.exit(1 if failures else 0)
