import os
import re
import time
from datetime import datetime, timedelta

import pymongo
import requests
from flask import Flask, request, jsonify
from pymongo.errors import DuplicateKeyError, PyMongoError

app = Flask(__name__)

REGISTER_URL = os.environ.get("REGISTER_URL", "http://register:8000")

# Shares the Mongo instance with register, but uses its own database and collection
client = pymongo.MongoClient(os.environ.get("MONGO_URI", "mongodb://mongo-users:27017/"))
db = client["trainer_db"]
trainers = db["trainers"]   # {_id: user-id, name, not-avail: [dates], appts: [dates]}

DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
START_DATE = datetime(2026, 11, 15)
END_DATE = datetime(2026, 12, 15)


def init_db():
    # Only checks that Mongo is reachable; _id already gives one document per trainer
    while True:
        try:
            client.admin.command("ping")
            return
        except PyMongoError as e:
            print(f"waiting for MongoDB: {e}", flush=True)
            time.sleep(1)


def parse_date(value):
    """Returns a datetime for a well-formed DD/MM/YYYY string, else None."""
    if not isinstance(value, str) or not DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%d/%m/%Y")
    except ValueError:
        return None


def date_key(value):
    """Sort key for dates already stored in DD/MM/YYYY form."""
    return datetime.strptime(value, "%d/%m/%Y")


def call_with_retry(method, url, **kwargs):
    """The other service may be restarting after /kill: retry a refused connection a few times."""
    for _ in range(5):
        try:
            return requests.request(method, url, timeout=5, **kwargs)
        except requests.ConnectionError:
            time.sleep(0.5)
    return requests.request(method, url, timeout=5, **kwargs)


def authenticate(user_id):
    """
    Checks X-Api-Key through the register MS's /validate/{user-id}.
    Returns (role, error_response).
    """
    api_key = request.headers.get("X-Api-Key")
    if not api_key:
        return None, (jsonify({"error": "Unauthorized: missing API key"}), 401)
    try:
        resp = call_with_retry("POST", f"{REGISTER_URL}/validate/{user_id}", json={"API-key": api_key})
    except requests.RequestException:
        return None, (jsonify({"error": "register service unavailable"}), 502)
    if resp.status_code != 200:
        return None, (jsonify({"error": "Unauthorized: API key does not match user-id"}), 401)
    return resp.json().get("role"), None


@app.errorhandler(404)
@app.errorhandler(405)
def json_http_error(err):
    return jsonify({"error": err.name}), err.code


@app.errorhandler(PyMongoError)
def db_unavailable(err):
    # e.g. the Mongo container is restarting; answer in JSON instead of an HTML 500 page
    return jsonify({"error": "database unavailable, try again"}), 503


# ==========================================
# /trainers
# ==========================================

@app.route("/trainers", methods=["POST"])
def add_trainer():
    if not request.headers.get("X-Api-Key"):
        return jsonify({"error": "Unauthorized: missing API key"}), 401

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"name", "user-id", "not-avail"}:
        return jsonify({"error": "Malformed request: exactly 'name', 'user-id' and 'not-avail' are required"}), 400

    name, uid, not_avail = data["name"], data["user-id"], data["not-avail"]
    if not isinstance(name, str) or len(name.strip()) == 0:
        return jsonify({"error": "Malformed request: 'name' cannot be empty"}), 400
    if not isinstance(uid, int) or isinstance(uid, bool):
        return jsonify({"error": "Malformed request: 'user-id' must be an integer"}), 400
    if not isinstance(not_avail, list) or any(parse_date(d) is None for d in not_avail):
        return jsonify({"error": "Malformed request: 'not-avail' must be a list of DD/MM/YYYY dates"}), 400

    role, err = authenticate(uid)
    if err:
        return err
    if role != "trainer":
        return jsonify({"error": "Forbidden: only trainers can POST /trainers"}), 403

    try:
        trainers.insert_one({"_id": uid, "name": name.strip(), "not-avail": list(dict.fromkeys(not_avail)), "appts": []})
    except DuplicateKeyError:
        return jsonify({"error": "Trainer already posted"}), 422

    return "", 201


# ==========================================
# /trainers/{user-id}/appts
# ==========================================

@app.route("/trainers/<user_id>/appts", methods=["GET"])
def get_trainer_appts(user_id):
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user-id"}), 400

    role, err = authenticate(uid)
    if err:
        return err
    if role != "trainer":
        return jsonify({"error": "Forbidden: only the trainer can view these appointments"}), 403

    trainer = trainers.find_one({"_id": uid})
    if trainer is None:
        return jsonify({"error": "Trainer not found"}), 404

    return jsonify(sorted(trainer["appts"], key=date_key)), 200


def reserve(uid, date):
    """
    Adds date to the trainer's appts in one conditional update, so two schedule
    instances can never book the same trainer on the same date.
    """
    result = trainers.update_one(
        {"_id": uid, "not-avail": {"$ne": date}, "appts": {"$ne": date}},
        {"$push": {"appts": date}},
    )
    return result.modified_count == 1


def release(uid, date):
    result = trainers.update_one({"_id": uid, "appts": date}, {"$pull": {"appts": date}})
    return result.modified_count == 1


# Internal: called only by the schedule MS (NGINX does not forward it)
@app.route("/trainers/<user_id>/appts", methods=["POST"])
def add_trainer_appt(user_id):
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user-id"}), 400

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"date"} or parse_date(data["date"]) is None:
        return jsonify({"error": "Malformed request: exactly 'date' (DD/MM/YYYY) is required"}), 400

    if trainers.find_one({"_id": uid}) is None:
        return jsonify({"success": False}), 404
    if not reserve(uid, data["date"]):
        return jsonify({"success": False}), 422
    return jsonify({"success": True}), 201


# Internal: called only by the schedule MS (NGINX does not forward it)
@app.route("/trainers/<user_id>/appts", methods=["PUT"])
def update_trainer_appt(user_id):
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user-id"}), 400

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"add-date", "remove-date"}:
        return jsonify({"error": "Malformed request: exactly 'add-date' and 'remove-date' are required"}), 400

    add_date, remove_date = data["add-date"], data["remove-date"]
    if (add_date is None) == (remove_date is None):
        return jsonify({"error": "Malformed request: exactly one of 'add-date' and 'remove-date' must be null"}), 400
    date = add_date if add_date is not None else remove_date
    if parse_date(date) is None:
        return jsonify({"error": "Malformed date: format must be DD/MM/YYYY"}), 400

    if trainers.find_one({"_id": uid}) is None:
        return jsonify({"success": False}), 404

    ok = reserve(uid, add_date) if add_date is not None else release(uid, remove_date)
    if not ok:
        return jsonify({"success": False}), 422
    return jsonify({"success": True}), 200


# ==========================================
# /trainers/avail-dates  (internal, no validation)
# ==========================================

@app.route("/trainers/avail-dates", methods=["GET"])
def avail_dates():
    for param in request.args.keys():
        if param != "date":
            return jsonify({"error": f"Nonsensical query parameter: '{param}'"}), 400

    if "date" in request.args:
        if parse_date(request.args["date"]) is None:
            return jsonify({"error": "Malformed date: format must be DD/MM/YYYY"}), 400
        dates = [request.args["date"]]
    else:
        days = (END_DATE - START_DATE).days
        dates = [(START_DATE + timedelta(days=i)).strftime("%d/%m/%Y") for i in range(days + 1)]

    # Every free trainer is listed (the spec allows more than one per date), so the
    # schedule MS can try the next one if another instance books the first at the same time.
    result = []
    for t in trainers.find({}).sort("_id", 1):
        busy = set(t["not-avail"]) | set(t["appts"])
        result.extend({"user-id": t["_id"], "date": d} for d in dates if d not in busy)
    result.sort(key=lambda r: date_key(r["date"]))
    return jsonify(result), 200


@app.route("/kill/trainer", methods=["GET"])
def kill_container():
    os._exit(1)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
