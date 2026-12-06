import os
import secrets
import time

import pymongo
from flask import Flask, request, jsonify
from pymongo.errors import DuplicateKeyError, PyMongoError

app = Flask(__name__)

# Mongo connection string comes from docker-compose (Mongo primer: os.environ["MONGO_URI"])
client = pymongo.MongoClient(os.environ.get("MONGO_URI", "mongodb://mongo-users:27017/"))
db = client["register_db"]
users = db["users"]          # {_id: user-id, name, role, API-key}
counters = db["counters"]    # {_id: "user-id", seq}

ADMIN = {"_id": 0, "name": "admin", "role": "mngr", "API-key": "ytngh52@gb&&ubt8"}
REGISTER_ROLES = {"trainer", "cust"}   # 'mngr' cannot be registered through the API


def init_db():
    """Create indexes and the admin. Safe to run on every start: nothing is reset."""
    while True:
        try:
            users.create_index("name", unique=True)
            users.create_index("API-key", unique=True)
            # $setOnInsert writes the admin only the first time; an existing admin is left untouched
            users.update_one({"_id": 0}, {"$setOnInsert": ADMIN}, upsert=True)
            return
        except PyMongoError as e:
            # depends_on does not wait until Mongo is ready to accept connections
            print(f"waiting for MongoDB: {e}", flush=True)
            time.sleep(1)


def next_user_id():
    """Atomic counter in Mongo, so ids keep growing after a crash and restart."""
    doc = counters.find_one_and_update(
        {"_id": "user-id"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=pymongo.ReturnDocument.AFTER,
    )
    return doc["seq"]


def user_json(u):
    return {"name": u["name"], "user-id": u["_id"], "role": u["role"], "API-key": u["API-key"]}


@app.errorhandler(404)
@app.errorhandler(405)
def json_http_error(err):
    return jsonify({"error": err.name}), err.code


@app.errorhandler(PyMongoError)
def db_unavailable(err):
    # e.g. the Mongo container is restarting; answer in JSON instead of an HTML 500 page
    return jsonify({"error": "database unavailable, try again"}), 503


# ==========================================
# /register
# ==========================================

@app.route("/register", methods=["POST"])
def register_user():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"name", "role"}:
        return jsonify({"error": "Malformed request: exactly 'name' and 'role' fields are required"}), 400

    name, role = data["name"], data["role"]
    if not isinstance(name, str) or len(name.strip()) == 0:
        return jsonify({"error": "Malformed request: 'name' cannot be empty"}), 400
    if not isinstance(role, str):
        return jsonify({"error": "Malformed request: 'role' must be a string"}), 400
    if role == "mngr":
        return jsonify({"error": "Cannot register in the mngr role"}), 422
    if role not in REGISTER_ROLES:
        return jsonify({"error": "Malformed request: 'role' must be 'trainer' or 'cust'"}), 400

    clean_name = name.strip()
    if users.find_one({"name": clean_name}) is not None:
        return jsonify({"error": "User already registered"}), 422

    user_id = next_user_id()
    while True:
        doc = {"_id": user_id, "name": clean_name, "role": role, "API-key": secrets.token_hex(8)}
        try:
            users.insert_one(doc)
            break
        except DuplicateKeyError as e:
            if "API-key" in str(e):
                continue   # 16-char key collided, draw a new one
            # same name inserted at the same moment by another request
            return jsonify({"error": "User already registered"}), 422

    return jsonify(user_json(doc)), 201


@app.route("/register", methods=["GET"])
def get_all_users():
    api_key = request.headers.get("X-Api-Key")
    caller = users.find_one({"API-key": api_key}) if api_key else None
    if caller is None:
        return jsonify({"error": "Unauthorized: invalid or missing API key"}), 401
    if caller["role"] != "mngr":
        return jsonify({"error": "Forbidden: mngr only"}), 403

    return jsonify([user_json(u) for u in users.find({}).sort("_id", 1)]), 200


# ==========================================
# /validate/{user-id}  (called by the other services)
# ==========================================

@app.route("/validate/<user_id>", methods=["POST"])
def validate_user(user_id):
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"API-key"} or not isinstance(data["API-key"], str):
        return jsonify({"error": "Malformed request: exactly 'API-key' field is required"}), 400

    # Same 401 for a wrong user-id or a wrong API-key; never 404
    user = users.find_one({"_id": uid})
    if user is None or user["API-key"] != data["API-key"]:
        return jsonify({"error": "Unauthorized"}), 401

    return jsonify({"role": user["role"]}), 200


@app.route("/kill/register", methods=["GET"])
def kill_container():
    os._exit(1)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
