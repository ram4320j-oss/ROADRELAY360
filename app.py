
from flask import Flask, render_template, request, jsonify
import sqlite3
import os
import uuid
import secrets
import json
from datetime import datetime, timezone
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY", "roadrelay360_demo_key"
)

DATABASE = "database.db"
UPLOAD_FOLDER = "static/uploads"

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

CATEGORIES = {
    "accident", "pothole", "waterlogging", "road damage",
    "road issue", "traffic congestion", "heavy vehicle breakdown",
    "tree breakdown", "damaged signal", "blocked footpath",
    "near miss", "other"
}

SEVERITIES = {"low", "medium", "high", "critical"}
STATUSES = {"pending", "verified", "resolved", "rejected"}

BBMP_STATUSES = {
    "awaiting_authority_access",
    "ready_for_submission",
    "submitted",
    "acknowledged",
    "in_progress",
    "resolved",
    "rejected"
}


# ---------------- DATABASE ----------------

def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


def create_table():
    conn = get_db()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS hazards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            location TEXT NOT NULL,
            description TEXT NOT NULL,
            latitude REAL,
            longitude REAL,
            photo TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            severity TEXT NOT NULL DEFAULT 'medium',
            created_at TEXT,
            updated_at TEXT
        )
    """)

    existing_columns = {
        row["name"]
        for row in conn.execute(
            "PRAGMA table_info(hazards)"
        ).fetchall()
    }

    migrations = {
        "status": "TEXT NOT NULL DEFAULT 'pending'",
        "severity": "TEXT NOT NULL DEFAULT 'medium'",
        "created_at": "TEXT",
        "updated_at": "TEXT"
    }

    for column, definition in migrations.items():
        if column not in existing_columns:
            conn.execute(
                f"ALTER TABLE hazards ADD COLUMN {column} {definition}"
            )

    now = datetime.now(timezone.utc).isoformat()

    conn.execute("""
        UPDATE hazards
        SET created_at = COALESCE(created_at, ?),
            updated_at = COALESCE(updated_at, ?)
    """, (now, now))

    conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            endpoint TEXT NOT NULL UNIQUE,
            subscription_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    # BBMP integration tracking table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bbmp_integrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hazard_id INTEGER NOT NULL UNIQUE,
            integration_status TEXT NOT NULL DEFAULT
                'awaiting_authority_access',
            external_reference TEXT,
            payload_json TEXT,
            response_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (hazard_id) REFERENCES hazards(id)
        )
    """)

    conn.commit()
    conn.close()


# ---------------- HELPERS ----------------

def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def parse_coordinates(latitude, longitude):
    try:
        lat = float(latitude)
        lng = float(longitude)
    except (TypeError, ValueError):
        return None

    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None

    return lat, lng


def valid_coordinates(latitude, longitude):
    if latitude is None and longitude is None:
        return True

    if latitude is None or longitude is None:
        return False

    return parse_coordinates(latitude, longitude) is not None


def admin_authorized():
    admin_pin = os.environ.get("ROADRELAY_ADMIN_PIN")

    if not admin_pin:
        return False

    supplied_pin = request.headers.get("X-Admin-Pin", "")

    return secrets.compare_digest(supplied_pin, admin_pin)


def save_hazard(
    category, location, description,
    latitude=None, longitude=None,
    severity="medium", photo=None
):
    now = datetime.now(timezone.utc).isoformat()

    conn = get_db()

    cursor = conn.execute("""
        INSERT INTO hazards (
            category, location, description,
            latitude, longitude, photo,
            status, severity, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
    """, (
        category, location, description,
        latitude, longitude, photo,
        severity, now, now
    ))

    report_id = cursor.lastrowid

    # Automatically queue pothole reports for BBMP preparation.
    if category.lower() == "pothole":
        conn.execute("""
            INSERT OR IGNORE INTO bbmp_integrations (
                hazard_id,
                integration_status,
                created_at,
                updated_at
            )
            VALUES (?, 'awaiting_authority_access', ?, ?)
        """, (report_id, now, now))

    conn.commit()
    conn.close()

    return report_id


def build_bbmp_payload(hazard):
    """Prepare a structured complaint for an authorised BBMP connector."""

    return {
        "source": "RoadRelay360",
        "roadrelay_report_id": hazard["id"],
        "category": hazard["category"],
        "description": hazard["description"],
        "location": hazard["location"],
        "coordinates": {
            "latitude": hazard["latitude"],
            "longitude": hazard["longitude"]
        },
        "severity": hazard["severity"],
        "photo_reference": (
            f"/static/uploads/{hazard['photo']}"
            if hazard["photo"] else None
        ),
        "reported_at": hazard["created_at"]
    }


# ---------------- HOME ----------------

@app.route("/")
def home():
    return render_template("index.html")


# ---------------- FULL HAZARD REPORT ----------------

@app.route("/report", methods=["GET", "POST"])
def report():
    if request.method == "POST":

        category = request.form.get(
            "category", ""
        ).strip().lower()

        location = request.form.get(
            "location", ""
        ).strip()

        description = request.form.get(
            "description", ""
        ).strip()

        latitude = request.form.get("latitude") or None
        longitude = request.form.get("longitude") or None

        severity = request.form.get(
            "severity", "medium"
        ).lower()

        if not category or not location or not description:
            return "Please complete all required fields.", 400

        if category not in CATEGORIES:
            return "Invalid hazard category.", 400

        if severity not in SEVERITIES:
            return "Invalid severity.", 400

        if not valid_coordinates(latitude, longitude):
            return "Invalid GPS coordinates.", 400

        if latitude is not None:
            latitude, longitude = parse_coordinates(
                latitude, longitude
            )

        filename = None
        photo = request.files.get("photo")

        if photo and photo.filename:
            if not allowed_file(photo.filename):
                return "Unsupported photo format.", 400

            safe_name = secure_filename(photo.filename)
            extension = safe_name.rsplit(".", 1)[1].lower()

            filename = f"{uuid.uuid4().hex}.{extension}"

            photo.save(
                os.path.join(
                    app.config["UPLOAD_FOLDER"], filename
                )
            )

        report_id = save_hazard(
            category, location, description,
            latitude, longitude, severity, filename
        )

        return f"""
        <h2>Report submitted successfully!</h2>
        <p>Report ID: {report_id}</p>
        <p>Your report is awaiting verification.</p>
        <a href="/">Return to homepage</a>
        """

    return render_template("report.html")


# ---------------- ONE-TAP GPS REPORT ----------------

@app.route("/api/quick-report", methods=["POST"])
def quick_report():
    data = request.get_json(silent=True) or {}

    coordinates = parse_coordinates(
        data.get("latitude"),
        data.get("longitude")
    )

    if coordinates is None:
        return jsonify({
            "error": "Valid GPS coordinates are required."
        }), 400

    latitude, longitude = coordinates

    report_id = save_hazard(
        category="road issue",
        location=f"GPS: {latitude}, {longitude}",
        description="Quick road issue report submitted by a road user.",
        latitude=latitude,
        longitude=longitude
    )

    return jsonify({
        "success": True,
        "id": report_id,
        "status": "pending",
        "message": "Quick road issue report submitted."
    })


# ---------------- VOICE REPORT ----------------

@app.route("/api/voice-report", methods=["POST"])
def voice_report():
    data = request.get_json(silent=True) or {}

    description = str(
        data.get("description", "")
    ).strip()

    category = str(
        data.get("category", "other")
    ).strip().lower()

    if not description:
        return jsonify({
            "error": "Please provide a voice complaint."
        }), 400

    if len(description) > 1000:
        return jsonify({
            "error": "Complaint must be under 1000 characters."
        }), 400

    if category not in CATEGORIES:
        category = "other"

    coordinates = parse_coordinates(
        data.get("latitude"),
        data.get("longitude")
    )

    if coordinates is None:
        return jsonify({
            "error": "Valid GPS coordinates are required."
        }), 400

    latitude, longitude = coordinates

    report_id = save_hazard(
        category=category,
        location=f"GPS: {latitude}, {longitude}",
        description=description,
        latitude=latitude,
        longitude=longitude
    )

    return jsonify({
        "success": True,
        "id": report_id,
        "status": "pending",
        "message": "Voice complaint submitted successfully."
    })


# ---------------- GET ALL HAZARDS ----------------

@app.route("/api/hazards", methods=["GET"])
def get_hazards():
    conn = get_db()

    hazards = conn.execute("""
        SELECT * FROM hazards
        ORDER BY id DESC
    """).fetchall()

    conn.close()

    return jsonify([dict(hazard) for hazard in hazards])


# ---------------- ADMIN: UPDATE REPORT STATUS ----------------

@app.route("/api/hazards/<int:hazard_id>/status", methods=["PATCH"])
def update_hazard_status(hazard_id):
    if not admin_authorized():
        return jsonify({
            "error": "Admin authorization required."
        }), 401

    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status", "")).lower()

    if new_status not in STATUSES:
        return jsonify({
            "error": "Invalid status."
        }), 400

    conn = get_db()

    result = conn.execute("""
        UPDATE hazards
        SET status = ?, updated_at = ?
        WHERE id = ?
    """, (
        new_status,
        datetime.now(timezone.utc).isoformat(),
        hazard_id
    ))

    conn.commit()
    changed = result.rowcount
    conn.close()

    if changed == 0:
        return jsonify({"error": "Report not found."}), 404

    return jsonify({
        "message": "Report status updated.",
        "id": hazard_id,
        "status": new_status
    })


# ==================================================
# BBMP INTEGRATION MODULE
# ==================================================

# Get all pothole complaints in the BBMP integration queue.
@app.route("/api/bbmp/complaints", methods=["GET"])
def get_bbmp_complaints():
    if not admin_authorized():
        return jsonify({
            "error": "Admin authorization required."
        }), 401

    conn = get_db()

    rows = conn.execute("""
        SELECT
            b.id AS integration_id,
            b.hazard_id,
            b.integration_status,
            b.external_reference,
            b.created_at,
            b.updated_at,
            h.category,
            h.location,
            h.description,
            h.latitude,
            h.longitude,
            h.severity,
            h.photo,
            h.status AS roadrelay_status
        FROM bbmp_integrations b
        JOIN hazards h ON h.id = b.hazard_id
        ORDER BY b.id DESC
    """).fetchall()

    conn.close()

    return jsonify([dict(row) for row in rows])


# Prepare a complaint for authorised BBMP submission.
@app.route(
    "/api/bbmp/complaints/<int:hazard_id>/prepare",
    methods=["POST"]
)
def prepare_bbmp_complaint(hazard_id):
    if not admin_authorized():
        return jsonify({
            "error": "Admin authorization required."
        }), 401

    conn = get_db()

    hazard = conn.execute("""
        SELECT * FROM hazards
        WHERE id = ?
    """, (hazard_id,)).fetchone()

    if not hazard:
        conn.close()
        return jsonify({
            "error": "RoadRelay360 report not found."
        }), 404

    if hazard["category"].lower() != "pothole":
        conn.close()
        return jsonify({
            "error": "Only pothole complaints are currently included."
        }), 400

    payload = build_bbmp_payload(hazard)
    now = datetime.now(timezone.utc).isoformat()

    existing = conn.execute("""
        SELECT * FROM bbmp_integrations
        WHERE hazard_id = ?
    """, (hazard_id,)).fetchone()

    if existing:
        if existing["integration_status"] not in {
            "awaiting_authority_access",
            "ready_for_submission"
        }:
            conn.close()
            return jsonify({
                "error": "Complaint has already progressed beyond preparation."
            }), 409

        conn.execute("""
            UPDATE bbmp_integrations
            SET payload_json = ?,
                integration_status = 'ready_for_submission',
                updated_at = ?
            WHERE hazard_id = ?
        """, (
            json.dumps(payload),
            now,
            hazard_id
        ))

    else:
        conn.execute("""
            INSERT INTO bbmp_integrations (
                hazard_id,
                integration_status,
                payload_json,
                created_at,
                updated_at
            )
            VALUES (?, 'ready_for_submission', ?, ?, ?)
        """, (
            hazard_id,
            json.dumps(payload),
            now,
            now
        ))

    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "message": "Complaint prepared. It has NOT been submitted to BBMP.",
        "integration_status": "ready_for_submission",
        "payload": payload
    })


# Read the integration status of one complaint.
@app.route(
    "/api/bbmp/complaints/<int:hazard_id>",
    methods=["GET"]
)
def get_bbmp_complaint_status(hazard_id):
    if not admin_authorized():
        return jsonify({
            "error": "Admin authorization required."
        }), 401

    conn = get_db()

    row = conn.execute("""
        SELECT
            b.*,
            h.category,
            h.location,
            h.latitude,
            h.longitude
        FROM bbmp_integrations b
        JOIN hazards h ON h.id = b.hazard_id
        WHERE b.hazard_id = ?
    """, (hazard_id,)).fetchone()

    conn.close()

    if not row:
        return jsonify({
            "error": "No BBMP integration record found."
        }), 404

    result = dict(row)

    if result["payload_json"]:
        result["payload"] = json.loads(result["payload_json"])
    else:
        result["payload"] = None

    if result["response_json"]:
        result["response"] = json.loads(result["response_json"])
    else:
        result["response"] = None

    return jsonify(result)


# Update BBMP tracking after an authorised external response
# or an explicitly documented manual status confirmation.
@app.route(
    "/api/bbmp/complaints/<int:hazard_id>/status",
    methods=["PATCH"]
)
def update_bbmp_status(hazard_id):
    if not admin_authorized():
        return jsonify({
            "error": "Admin authorization required."
        }), 401

    data = request.get_json(silent=True) or {}

    new_status = str(
        data.get("integration_status", "")
    ).lower()

    if new_status not in BBMP_STATUSES:
        return jsonify({
            "error": "Invalid BBMP integration status."
        }), 400

    external_reference = data.get("external_reference")
    response = data.get("response")

    now = datetime.now(timezone.utc).isoformat()

    conn = get_db()

    existing = conn.execute("""
        SELECT hazard_id FROM bbmp_integrations
        WHERE hazard_id = ?
    """, (hazard_id,)).fetchone()

    if not existing:
        conn.close()
        return jsonify({
            "error": "BBMP integration record not found."
        }), 404

    conn.execute("""
        UPDATE bbmp_integrations
        SET integration_status = ?,
            external_reference = COALESCE(?, external_reference),
            response_json = COALESCE(?, response_json),
            updated_at = ?
        WHERE hazard_id = ?
    """, (
        new_status,
        external_reference,
        json.dumps(response) if response is not None else None,
        now,
        hazard_id
    ))

    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "hazard_id": hazard_id,
        "integration_status": new_status,
        "message": "Integration tracking status updated."
    })


# ---------------- START APPLICATION ----------------

create_table()

if __name__ == "__main__":
    app.run(debug=True)
