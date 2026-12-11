import os
import re
import time
from datetime import datetime

import pymongo
import requests
from flask import Flask, request, jsonify
from pymongo.errors import DuplicateKeyError, PyMongoError

app = Flask(__name__)

# The Ninja key reaches the container only through env_file: .env in docker-compose.yml
NINJA_API_KEY = os.environ.get("NINJA_API_KEY", "")
REGISTER_URL = os.environ.get("REGISTER_URL", "http://register:8000")
TRAINER_URL = os.environ.get("TRAINER_URL", "http://trainer:8000")

# Both schedule instances share this database, so neither keeps any state in memory
client = pymongo.MongoClient(os.environ.get("MONGO_URI", "mongodb://mongo-schedule:27017/"))
db = client["schedule_db"]
exercises = db["exercises"]        # {_id: exercise-code, exercise-code, name, type, muscle-group, difficulty, active}
appointments = db["appointments"]  # {user-id, appt-id, exercise-code, date, period, trainer-id, slot}
counters = db["counters"]          # {_id: "prefix:<abc>" | "appt:<user-id>", seq}

START_DATE = datetime(2026, 11, 15)
END_DATE = datetime(2026, 12, 15)
VALID_PERIODS = ["morning", "afternoon", "evening"]
MAX_ACTIVE_APPTS = 3
EXERCISE_FIELDS = ["name", "type", "muscle-group", "difficulty", "exercise-code"]


def init_db():
    """Unique indexes make the slot rules hold even when both instances book at the same moment."""
    while True:
        try:
            appointments.create_index([("user-id", 1), ("appt-id", 1)], unique=True)
            appointments.create_index([("exercise-code", 1), ("date", 1), ("period", 1)], unique=True)
            appointments.create_index([("user-id", 1), ("date", 1), ("period", 1)], unique=True)
            # Each active appointment holds one of the user's slots 1..3, so the database itself
            # refuses a 4th even when requests race. Partial: documents without a slot are ignored.
            appointments.create_index(
                [("user-id", 1), ("slot", 1)], unique=True, name="user_slot",
                partialFilterExpression={"slot": {"$exists": True}},
            )
            return
        except PyMongoError as e:
            # depends_on does not wait until Mongo is ready to accept connections
            print(f"waiting for MongoDB: {e}", flush=True)
            time.sleep(1)


def next_seq(counter_id):
    """Atomic counter in Mongo: safe across the two instances and across restarts."""
    doc = counters.find_one_and_update(
        {"_id": counter_id},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=pymongo.ReturnDocument.AFTER,
    )
    return doc["seq"]


# ==========================================
# Validation & Authentication Helpers
# ==========================================

def error(message, code):
    return jsonify({"error": message}), code


def unavailable():
    # Slide 16: a booking that cannot be made returns 422 with the single field availability=false
    return jsonify({"availability": False}), 422


def too_many_appts():
    return error(f"User cannot have more than {MAX_ACTIVE_APPTS} active appointments", 422)


def call_with_retry(method, url, **kwargs):
    """The other service may be restarting after /kill: retry a refused connection a few times."""
    for _ in range(5):
        try:
            return requests.request(method, url, timeout=5, **kwargs)
        except requests.ConnectionError:
            time.sleep(0.5)
    return requests.request(method, url, timeout=5, **kwargs)


def authenticate(user_id=None, role=None):
    """
    Checks X-Api-Key by calling the register MS's /validate/{user-id}.
    role='mngr' validates against user-id 0 (the only mngr).
    Returns (caller_role, error_response).
    """
    api_key = request.headers.get("X-Api-Key")
    if not api_key:
        return None, error("Unauthorized: missing API key", 401)

    target = 0 if role == "mngr" else user_id
    try:
        resp = call_with_retry("POST", f"{REGISTER_URL}/validate/{target}", json={"API-key": api_key})
    except requests.RequestException:
        return None, error("register service unavailable", 502)

    if resp.status_code != 200:
        if role == "mngr":
            return None, error("Forbidden: mngr only", 403)
        return None, error("Unauthorized: API key does not match user-id", 401)

    caller_role = resp.json().get("role")
    if role is not None and caller_role != role:
        return None, error(f"Forbidden: only role '{role}' can do this", 403)
    return caller_role, None


def validate_date(date_str):
    """DD/MM/YYYY (400 if malformed) between 15/11/2026 and 15/12/2026 (422 if outside)."""
    if not isinstance(date_str, str) or not re.match(r"^\d{2}/\d{2}/\d{4}$", date_str):
        return error("Malformed date: format must be DD/MM/YYYY", 400)
    try:
        parsed_date = datetime.strptime(date_str, "%d/%m/%Y")
    except ValueError:
        return error("Invalid date", 400)
    if parsed_date < START_DATE or parsed_date > END_DATE:
        return error("Date must be between 15/11/2026 and 15/12/2026 inclusive", 422)
    return None


def parse_booking_body():
    """Body of POST /schedule and PUT /schedule/.../appts: date, optional period."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not ({"date"} <= set(data.keys()) <= {"date", "period"}):
        return None, None, error("Malformed request: 'date' is required with optional 'period'", 400)
    err = validate_date(data["date"])
    if err:
        return None, None, err
    period = data.get("period")
    if "period" in data and period not in VALID_PERIODS:
        return None, None, error("Malformed period: must be morning, afternoon, or evening", 400)
    return data["date"], period, None


def parse_ids(*values):
    try:
        return [int(v) for v in values], None
    except (ValueError, TypeError):
        return None, error("Invalid user-id or appt-id", 400)


def appt_json(appt, with_availability=False):
    """GET shape; POST/PUT add availability=true after user-id, as in the spec's field order."""
    out = {"appt-id": appt["appt-id"], "user-id": appt["user-id"]}
    if with_availability:
        out["availability"] = True
    out.update({"exercise-code": appt["exercise-code"], "date": appt["date"], "period": appt["period"]})
    return out


def choose_period(uid, exercise_code, date, period, exclude=None):
    """
    Returns (period, error_response). exclude is the _id of the appointment being moved by a PUT.
    """
    others = {"_id": {"$ne": exclude}} if exclude is not None else {}
    taken = {a["period"] for a in appointments.find({**others, "exercise-code": exercise_code, "date": date})}
    user_busy = {a["period"] for a in appointments.find({**others, "user-id": uid, "date": date})}

    if period is not None:
        # A user cannot have two exercises in the same date and period
        if period in user_busy:
            return None, error("User already has an appointment in this date and period", 422)
        if period in taken:
            return None, unavailable()
        return period, None

    for p in VALID_PERIODS:
        if p not in taken and p not in user_busy:
            return p, None
    return None, unavailable()


# ==========================================
# Trainer MS calls
# ==========================================

class TrainerDown(Exception):
    pass


def reserve_trainer(date):
    """
    Finds a trainer free on date and books the date with POST /trainers/{x}/appts.
    Returns the trainer's user-id, or None if no trainer could be booked.
    """
    try:
        resp = call_with_retry("GET", f"{TRAINER_URL}/trainers/avail-dates", params={"date": date})
        if resp.status_code != 200:
            raise TrainerDown()
        for entry in resp.json():
            r = call_with_retry("POST", f"{TRAINER_URL}/trainers/{entry['user-id']}/appts", json={"date": date})
            if r.status_code == 201:
                return entry["user-id"]
            # 422: another schedule instance just took this trainer, try the next one
    except requests.RequestException:
        raise TrainerDown()
    return None


def release_trainer(trainer_id, date):
    """PUT /trainers/{x}/appts with remove-date. Raises TrainerDown if the trainer MS cannot be reached."""
    try:
        call_with_retry("PUT", f"{TRAINER_URL}/trainers/{trainer_id}/appts",
                        json={"add-date": None, "remove-date": date})
    except requests.RequestException:
        raise TrainerDown()


def give_back_trainer(trainer_id, date):
    """Undo a trainer booking after the appointment itself could not be saved."""
    try:
        release_trainer(trainer_id, date)
    except TrainerDown:
        print(f"could not release trainer {trainer_id} on {date}", flush=True)


@app.errorhandler(404)
@app.errorhandler(405)
def json_http_error(err):
    return jsonify({"error": err.name}), err.code


@app.errorhandler(PyMongoError)
def db_unavailable(err):
    # e.g. the Mongo container is restarting; answer in JSON instead of an HTML 500 page
    return jsonify({"error": "database unavailable, try again"}), 503


# ==========================================
# /exercises
# ==========================================

@app.route("/exercises", methods=["POST"])
def add_exercise():
    _, err = authenticate(role="mngr")
    if err:
        return err

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"name"}:
        return error("Malformed request: exactly 'name' field is required", 400)
    name = data["name"]
    if not isinstance(name, str) or len(name.strip()) == 0:
        return error("Malformed request: 'name' cannot be empty", 400)
    clean_name = name.strip()

    try:
        ninja_resp = requests.get(
            "https://api.api-ninjas.com/v1/exercises",
            headers={"X-Api-Key": NINJA_API_KEY},
            params={"name": clean_name},
            timeout=10,
        )
    except Exception:
        return error("External service communication failure", 502)
    if ninja_resp.status_code != 200:
        return error("External service returned an error", 502)
    try:
        results = ninja_resp.json()
    except ValueError:
        return error("External service unexpected response", 502)
    if not isinstance(results, list):
        return error("External service unexpected response", 502)

    # Exact name match, ignoring capitalization; skip rows that are not objects
    exact_match = None
    for item in results:
        if isinstance(item, dict) and str(item.get("name", "")).strip().lower() == clean_name.lower():
            exact_match = item
            break
    if not exact_match:
        return error("Exercise name not found or no exact match in API-Ninjas", 422)

    # First 3 letters (lower case) + a per-prefix number
    letters_only = re.sub(r"[^a-zA-Z]", "", clean_name).lower()
    prefix = (letters_only + "xxx")[:3]
    exercise_code = f"{prefix}{next_seq('prefix:' + prefix)}"

    doc = {
        "_id": exercise_code,
        "name": exact_match.get("name", clean_name),
        "type": exact_match.get("type", ""),
        "muscle-group": exact_match.get("muscle", ""),   # Ninja calls it 'muscle'
        "difficulty": exact_match.get("difficulty", ""),
        "exercise-code": exercise_code,
        "active": True,
    }
    exercises.insert_one(doc)
    return jsonify({f: doc[f] for f in EXERCISE_FIELDS}), 201


@app.route("/exercises", methods=["GET"])
def get_exercises():
    allowed_params = {"type", "muscle-group", "difficulty"}
    for param in request.args.keys():
        if param not in allowed_params:
            return error(f"Nonsensical query parameter: '{param}'", 400)

    query = {"active": True}
    query.update({k: request.args[k] for k in allowed_params if k in request.args})
    result = [{f: ex[f] for f in EXERCISE_FIELDS} for ex in exercises.find(query)]
    return jsonify(result), 200


# ==========================================
# /exercises/{exercise-code}
# ==========================================

@app.route("/exercises/<exercise_code>", methods=["GET"])
def get_exercise_by_code(exercise_code):
    ex = exercises.find_one({"_id": exercise_code, "active": True})
    if ex is None:
        return error("Exercise not found", 404)
    return jsonify({f: ex[f] for f in EXERCISE_FIELDS}), 200


@app.route("/exercises/<exercise_code>", methods=["DELETE"])
def delete_exercise(exercise_code):
    _, err = authenticate(role="mngr")
    if err:
        return err

    # No longer offered; existing appointments stay
    result = exercises.update_one({"_id": exercise_code, "active": True}, {"$set": {"active": False}})
    if result.matched_count == 0:
        return error("Exercise not found", 404)
    return "", 204


# ==========================================
# /schedule/{user-id}/{exercise-code}
# ==========================================

@app.route("/schedule/<user_id>/<exercise_code>", methods=["POST"])
def schedule_appointment(user_id, exercise_code):
    ids, err = parse_ids(user_id)
    if err:
        return err
    uid = ids[0]

    # Only a cust, for himself/herself; mngr and trainer cannot schedule
    _, err = authenticate(uid, role="cust")
    if err:
        return err

    if exercises.find_one({"_id": exercise_code, "active": True}) is None:
        return error("Exercise is not offered", 404)

    date, requested_period, err = parse_booking_body()
    if err:
        return err

    # Active = not cancelled, whether or not the date has passed. Quick check before booking a
    # trainer; the user_slot index below is what enforces it when requests race.
    if appointments.count_documents({"user-id": uid}) >= MAX_ACTIVE_APPTS:
        return too_many_appts()

    period, err = choose_period(uid, exercise_code, date, requested_period)
    if err:
        return err

    try:
        trainer_id = reserve_trainer(date)
    except TrainerDown:
        return error("trainer service unavailable", 502)
    if trainer_id is None:
        return unavailable()

    appt = {
        "user-id": uid,
        "appt-id": next_seq(f"appt:{uid}"),
        "exercise-code": exercise_code,
        "date": date,
        "period": period,
        "trainer-id": trainer_id,
    }
    for slot in range(1, MAX_ACTIVE_APPTS + 1):
        appt["slot"] = slot
        appt.pop("_id", None)   # insert_one sets _id even when the insert fails
        try:
            appointments.insert_one(appt)
            return jsonify(appt_json(appt, with_availability=True)), 201
        except DuplicateKeyError as e:
            if "user_slot" in str(e):
                continue   # this slot is held by another active appointment: try the next one
            # The other schedule instance took this date/period at the same moment
            give_back_trainer(trainer_id, date)
            return unavailable()

    # All 3 slots held: a racing request booked the user's 3rd appointment first
    give_back_trainer(trainer_id, date)
    return too_many_appts()


# ==========================================
# /schedule/{user-id}/appts/{appt-id}
# ==========================================

def find_own_appt(user_id, appt_id):
    """Parses ids, checks the caller is this user, and loads the appointment."""
    ids, err = parse_ids(user_id, appt_id)
    if err:
        return None, err
    uid, aid = ids
    _, err = authenticate(uid)
    if err:
        return None, err
    appt = appointments.find_one({"user-id": uid, "appt-id": aid})
    if appt is None:
        return None, error("Appointment not found", 404)
    return appt, None


@app.route("/schedule/<user_id>/appts/<appt_id>", methods=["GET"])
def get_appointment(user_id, appt_id):
    appt, err = find_own_appt(user_id, appt_id)
    if err:
        return err
    return jsonify(appt_json(appt)), 200


@app.route("/schedule/<user_id>/appts/<appt_id>", methods=["PUT"])
def update_appointment(user_id, appt_id):
    appt, err = find_own_appt(user_id, appt_id)
    if err:
        return err

    new_date, requested_period, err = parse_booking_body()
    if err:
        return err

    exercise_code = appt["exercise-code"]
    if exercises.find_one({"_id": exercise_code, "active": True}) is None:
        return error("Exercise is no longer offered", 422)

    period, err = choose_period(appt["user-id"], exercise_code, new_date, requested_period, exclude=appt["_id"])
    if err:
        return err

    # Same date: keep the trainer. New date: book a trainer there first, so a failure changes nothing.
    old_trainer, old_date = appt["trainer-id"], appt["date"]
    trainer_id = old_trainer
    if new_date != old_date:
        try:
            trainer_id = reserve_trainer(new_date)
        except TrainerDown:
            return error("trainer service unavailable", 502)
        if trainer_id is None:
            return unavailable()

    try:
        appointments.update_one(
            {"_id": appt["_id"]},
            {"$set": {"date": new_date, "period": period, "trainer-id": trainer_id}},
        )
    except DuplicateKeyError:
        # Slot taken by the other instance in the meantime: undo the new booking
        if new_date != old_date:
            give_back_trainer(trainer_id, new_date)
        return unavailable()

    if new_date != old_date:
        try:
            release_trainer(old_trainer, old_date)
        except TrainerDown:
            print(f"could not release trainer {old_trainer} on {old_date}", flush=True)

    appt.update({"date": new_date, "period": period})
    return jsonify(appt_json(appt, with_availability=True)), 200


@app.route("/schedule/<user_id>/appts/<appt_id>", methods=["DELETE"])
def cancel_appointment(user_id, appt_id):
    appt, err = find_own_appt(user_id, appt_id)
    if err:
        return err

    # Release the trainer first; if the trainer MS is down, keep the appointment so the two stay in step
    try:
        release_trainer(appt["trainer-id"], appt["date"])
    except TrainerDown:
        return error("trainer service unavailable", 502)

    appointments.delete_one({"_id": appt["_id"]})
    return "", 204


# ==========================================
# /schedule
# ==========================================

@app.route("/schedule", methods=["GET"])
def get_all_schedules():
    _, err = authenticate(role="mngr")
    if err:
        return err

    for param in request.args.keys():
        if param != "exercise-code":
            return error(f"Nonsensical query parameter: '{param}'", 400)

    query = {}
    if "exercise-code" in request.args:
        query["exercise-code"] = request.args["exercise-code"]
    result = [appt_json(a) for a in appointments.find(query).sort([("user-id", 1), ("appt-id", 1)])]
    return jsonify(result), 200


@app.route("/kill/schedule", methods=["GET"])
def kill_container():
    os._exit(1)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
