"""
Module: app.py
Purpose: Person B - Main Flask API Application integrating Person C Intelligence,
Person D Privacy, Patient Memory, and Frontends.

Connects:
Frontend / Button Phone UI
      ↓
POST /chat
      ↓
Privacy Filter (privacy.py)
      ↓
Person C Intelligence (repetition.py, distress.py, escalation.py)
      ↓
Response Generator (Gemini API or patient-grounded static fallback)
      ↓
Escalation & Caregiver Timeline Recording
      ↓
Structured JSON Response
      ↓
Frontend + Caregiver Dashboard
"""

import json
import os
import re
import sys
import uuid
from functools import wraps
from typing import Any, Dict, Optional
import urllib.error
import urllib.request

from flask import Flask, jsonify, request, send_from_directory, g
from werkzeug.utils import secure_filename

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend.privacy import PrivacyFilter
from backend.repetition import RepetitionTracker
from backend.distress import DistressScorer
from backend.escalation import EscalationManager
from backend.intelligence import IntelligenceEngine
from backend.prompt import PromptBuilder
from backend.static_responses import StaticResponseGenerator
from backend.call_session import call_session_manager
from backend.auth import auth_enabled, create_token, credential_matches, token_role, verify_token

# Optional dotenv loading
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
except ImportError:
    pass

# Flask application setup
app = Flask(__name__)

PATIENT_FILE_PATH = os.path.join(os.path.dirname(__file__), "patient.json")
ALLOWED_CORS_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("SHECODES_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]

# Enable CORS for all routes (Person A frontend compatibility)
try:
    from flask_cors import CORS
    CORS(
        app,
        resources={r"/api/*": {"origins": ALLOWED_CORS_ORIGINS or "null"}},
        supports_credentials=True,
    )
except ImportError:
    # Manual CORS headers fallback if flask_cors is not installed
    @app.after_request
    def add_cors_headers(response):
        allowed_origin = request.headers.get("Origin", "")
        if allowed_origin in ALLOWED_CORS_ORIGINS:
            response.headers["Access-Control-Allow-Origin"] = allowed_origin
            response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        return response


# ==============================================================================
# INITIALIZE BACKEND SERVICES
# ==============================================================================

privacy_filter = PrivacyFilter()
prompt_builder = PromptBuilder()
patient_profile = prompt_builder.patient_profile
static_responder = StaticResponseGenerator(patient_profile=patient_profile)
escalation_manager = EscalationManager()

intelligence_engine = IntelligenceEngine(
    conversation_id="eleanor_session",
    escalation_manager=escalation_manager,
)


def save_patient_profile() -> None:
    """Persist patient memory updates without replacing the active profile."""
    temporary_path = f"{PATIENT_FILE_PATH}.tmp"
    with open(temporary_path, "w", encoding="utf-8") as profile_file:
        json.dump(patient_profile, profile_file, ensure_ascii=False, indent=2)
    os.replace(temporary_path, PATIENT_FILE_PATH)


def bearer_auth_required(roles=("patient", "caregiver")):
    """Require a patient-scoped bearer token with an allowed role."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if auth_enabled():
                header = request.headers.get("Authorization", "")
                supplied = header.removeprefix("Bearer ").strip()
                patient_id = patient_profile.get("patient_id", "")
                if not supplied or not verify_token(supplied, patient_id):
                    return jsonify({"error": "Unauthorized"}), 401
                role = token_role(supplied)
                if role is None:
                    return jsonify({"error": "Unauthorized"}), 401
                if role not in roles:
                    return jsonify({"error": "Forbidden"}), 403
                g.auth_role = role
            else:
                g.auth_role = "caregiver"
            return view(*args, **kwargs)
        return wrapped
    return decorator


@app.route("/api/auth/token", methods=["POST"])
def issue_auth_token():
    data = request.get_json(silent=True) or {}
    patient_id = str(data.get("patient_id", ""))
    role = str(data.get("role", "patient"))
    credential = str(data.get("credential", ""))
    expected_id = str(patient_profile.get("patient_id", ""))
    if patient_id != expected_id or role not in ("patient", "caregiver"):
        return jsonify({"error": "Invalid authentication request"}), 400
    if not auth_enabled():
        return jsonify({"error": "Authentication is not configured"}), 503
    if not credential_matches(patient_id, role, credential):
        return jsonify({"error": "Invalid credentials"}), 401
    token = create_token(patient_id, role)
    return jsonify({"access_token": token, "token_type": "Bearer"}), 200


def validate_patient_id(payload: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Validate an explicit patient ID while preserving legacy frontend calls."""
    expected_id = patient_profile.get("patient_id")
    requested_id = (
        request.headers.get("X-Patient-ID")
        or request.args.get("patient_id")
        or (payload or {}).get("patient_id")
    )
    if requested_id and str(requested_id) != str(expected_id):
        return "Unknown patient_id"
    return None


def _is_valid_24_hour_time(value: Any) -> bool:
    match = re.fullmatch(r"(\d{2}):(\d{2})", str(value))
    return bool(
        match
        and int(match.group(1)) < 24
        and int(match.group(2)) < 60
    )


def validate_module2_state(state: Dict[str, Any]) -> Optional[str]:
    for key in ("reminders", "alarms", "familiar_people"):
        if key in state and not isinstance(state[key], list):
            return f"{key} must be a list"
    reminder_categories = {
        "Medicine", "Breakfast", "Lunch", "Dinner", "Drinking Water",
        "Doctor Appointment", "Daily Activities",
    }
    for reminder in state.get("reminders", []):
        if not isinstance(reminder, dict):
            return "Invalid reminder"
        if not reminder.get("id") or not reminder.get("title"):
            return "Reminder id and title are required"
        if reminder.get("category") not in reminder_categories:
            return "Invalid reminder category"
        if not _is_valid_24_hour_time(reminder.get("time", "")):
            return "Invalid reminder time"
    for alarm in state.get("alarms", []):
        if not isinstance(alarm, dict):
            return "Invalid alarm"
        if not alarm.get("id") or not _is_valid_24_hour_time(alarm.get("time", "")):
            return "Alarm id and valid time are required"
        if alarm.get("repeat") not in ("Once", "Daily", "Custom"):
            return "Invalid alarm repeat option"
        weekdays = alarm.get("weekdays", [])
        if not isinstance(weekdays, list) or any(
            not isinstance(day, int) or day not in range(1, 8)
            for day in weekdays
        ):
            return "Invalid alarm weekdays"
    for person in state.get("familiar_people", []):
        if not isinstance(person, dict):
            return "Invalid familiar person"
        if not person.get("id") or not person.get("name") or not person.get("relationship"):
            return "Familiar person id, name, and relationship are required"
        if person.get("consentRecorded") is not True:
            return "Familiar person consent is required"
    return None

# Optional Gemini API Client
gemini_client = None
gemini_api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
if gemini_api_key:
    try:
        from google import genai
        gemini_client = genai.Client(api_key=gemini_api_key)
        print("[Info] Google Gemini Client successfully initialized.")
    except Exception as e:
        print(f"[Info] Running with offline grounded responder: {e}")


COMMON_NON_NAMES = {
    "terrified", "frightened", "scared", "afraid", "lost", "confused",
    "dizzy", "fine", "okay", "good", "sick", "panicking", "worried",
    "in", "at", "not", "here", "ready", "sorry", "tired", "back", "home",
    "alone", "trying", "feeling", "well", "great", "bad", "terrible",
    "better", "worse", "trouble", "pain", "faint", "help", "someone",
    "somebody", "there", "myself", "sure", "wondering", "just", "so",
    "very", "a", "an", "the", "old", "dying", "hurting", "hurt", "bleeding",
    "choking", "freezing", "cold", "warm", "hot", "hungry", "thirsty",
    "sitting", "standing", "lying", "awake", "asleep", "leaving", "going"
}


def detect_and_update_name(raw_text: str, payload_data: Dict[str, Any]) -> None:
    """Detect if patient introduces themselves by name or supplies name in payload."""
    if "preferred_name" in payload_data and payload_data["preferred_name"]:
        new_name = str(payload_data["preferred_name"]).strip()
        patient_profile["preferred_name"] = new_name
        patient_profile["name"] = new_name
        static_responder.update_profile(patient_profile)
        prompt_builder.update_profile(patient_profile)
        return
    if "name" in payload_data and payload_data["name"]:
        new_name = str(payload_data["name"]).strip()
        patient_profile["name"] = new_name
        patient_profile["preferred_name"] = new_name.split()[0]
        static_responder.update_profile(patient_profile)
        prompt_builder.update_profile(patient_profile)
        return

    # Explicit introduction: "my name is Aadil", "name is Aadil", "call me Aadil"
    name_match = re.search(
        r"\b(?:my name is|name is|call me)\s+([A-Za-z]+)\b",
        raw_text,
        re.IGNORECASE,
    )
    if not name_match:
        # Secondary: "I am Aadil", "I'm Aadil" - must NOT be an adjective/participle
        intro_match = re.search(
            r"\b(?:i am|i'm|this is)\s+([A-Za-z]+)\b",
            raw_text,
            re.IGNORECASE,
        )
        if intro_match:
            cand = intro_match.group(1).lower()
            if (
                cand not in COMMON_NON_NAMES
                and not cand.endswith(("ed", "ing", "ful", "less", "able", "ive", "y"))
                and len(cand) >= 2
            ):
                name_match = intro_match

    if name_match:
        cand = name_match.group(1).strip()
        if cand.lower() not in COMMON_NON_NAMES and len(cand) >= 2:
            formatted_name = cand.capitalize()
            patient_profile["preferred_name"] = formatted_name
            patient_profile["name"] = formatted_name
            static_responder.update_profile(patient_profile)
            prompt_builder.update_profile(patient_profile)


def call_gemini_rest_api(turn_prompt: str, api_key: str) -> Optional[str]:
    """Call Google Gemini 2.5 Flash endpoint via REST without external SDK dependencies."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{
            "parts": [{"text": turn_prompt}]
        }],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 120,
        }
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            if resp.status == 200:
                result = json.loads(resp.read().decode("utf-8"))
                candidates = result.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and "text" in parts[0]:
                        return parts[0]["text"].strip()
    except Exception as e:
        print(f"[Info] Gemini REST call skipped/fallback: {e}")
    return None


def generate_llm_reply(
    sanitized_message: str,
    conversation_history: Optional[list],
    intelligence_result: Dict[str, Any],
) -> str:
    """
    Generate conversational reply via Gemini API if configured,
    or use patient-grounded static fallback.
    """
    if gemini_api_key:
        try:
            turn_prompt = prompt_builder.build_turn_prompt(
                sanitized_message=sanitized_message,
                conversation_history=conversation_history,
                intelligence_result=intelligence_result,
            )
            # Try REST API (works without google-genai package)
            rest_reply = call_gemini_rest_api(turn_prompt, gemini_api_key)
            if rest_reply:
                return rest_reply

            # Try SDK client if available
            if gemini_client:
                response = gemini_client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=turn_prompt,
                )
                if response and response.text:
                    return response.text.strip()
        except Exception as e:
            print(f"[Warning] Gemini API call failed, using grounded fallback: {e}")

    # Grounded offline fallback
    return static_responder.generate_response(
        sanitized_message=sanitized_message,
        intelligence_result=intelligence_result,
    )


# ==============================================================================
# API ENDPOINTS
# ==============================================================================

@app.route("/chat", methods=["POST"])
@bearer_auth_required(roles=("patient",))
def chat():
    """
    Main conversational interaction endpoint.
    
    Accepts:
        {
            "message": "Where is my daughter?",
            "history": ["optional prior messages"]
        }
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    patient_error = validate_patient_id(data)
    if patient_error:
        return jsonify({"error": patient_error}), 400
    raw_message = data.get("message")
    if not isinstance(raw_message, str) or not raw_message.strip():
        return jsonify({"error": "message must be a non-empty string"}), 400
    history = data.get("history", None)
    if history is not None and (
        not isinstance(history, list)
        or any(not isinstance(message, str) for message in history)
    ):
        return jsonify({"error": "history must be a list of strings"}), 400

    # 0. Dynamic patient profile / name update
    detect_and_update_name(raw_message, data)

    # 1. Privacy filtering (Person D)
    privacy_res = privacy_filter.filter_text(raw_message)
    sanitized_message = privacy_res["sanitized_text"]

    # 2. Intelligence Layer: Repetition, Distress, Risk, Escalation (Person C)
    intelligence_res = intelligence_engine.process_message(
        patient_message=sanitized_message,
        conversation_history=history,
    )

    # 3. Response Generation (Person B)
    reply = generate_llm_reply(
        sanitized_message=sanitized_message,
        conversation_history=history,
        intelligence_result=intelligence_res,
    )

    # 4. Record event for Caregiver Dashboard & generate alert if escalated
    patient_id = patient_profile.get("patient_id", "PATIENT-84920")
    alert_record = escalation_manager.record_interaction(
        patient_message=sanitized_message,
        reply=reply,
        intelligence_result=intelligence_res,
        patient_id=patient_id,
    )

    # 4b. Phase 4: RED escalation -> create or reuse waiting WebRTC call session
    if intelligence_res.get("risk_level") == "RED" or intelligence_res.get("escalate"):
        existing_session = call_session_manager.get_active_session(patient_id=patient_id)
        if existing_session and existing_session.is_active():
            active_call_session = existing_session
        else:
            alert_id = alert_record.get("alert_id") if alert_record else None
            active_call_session = call_session_manager.create_session(
                patient_id=patient_id,
                alert_id=alert_id,
            )
        if alert_record and active_call_session:
            alert_record["session_id"] = active_call_session.session_id

    # 5. Return structured JSON matching all team contracts
    return jsonify({
        "reply": reply,
        "intelligence": intelligence_res,
        "privacy": {
            "pii_detected": privacy_res["pii_detected"],
            "redactions": privacy_res["redactions"],
            "safety_warning": privacy_res["safety_warning"],
        },
        "patient": {
            "name": patient_profile.get("preferred_name", "Lakshmi"),
            "room": patient_profile.get("room_number", "Suite 14"),
        },
    }), 200


@app.route("/api/patient", methods=["GET", "POST", "PUT"])
@bearer_auth_required(roles=("patient", "caregiver"))
def get_patient():
    """Returns or updates persistent patient memory profile."""
    if request.method in ["POST", "PUT"]:
        if g.auth_role != "caregiver":
            return jsonify({"error": "Forbidden"}), 403
        data = request.get_json(silent=True) or {}
        patient_error = validate_patient_id(data)
        if patient_error:
            return jsonify({"error": patient_error}), 400
        if "preferred_name" in data and data["preferred_name"]:
            patient_profile["preferred_name"] = str(data["preferred_name"]).strip()
        if "name" in data and data["name"]:
            patient_profile["name"] = str(data["name"]).strip()
            if "preferred_name" not in data:
                patient_profile["preferred_name"] = patient_profile["name"].split()[0]
        for k, v in data.items():
            if k not in ["preferred_name", "name"]:
                patient_profile[k] = v
        static_responder.update_profile(patient_profile)
        prompt_builder.update_profile(patient_profile)
        save_patient_profile()
        return jsonify(patient_profile), 200
    return jsonify(patient_profile), 200


@app.route("/api/patient/module2", methods=["GET", "PUT"])
@bearer_auth_required(roles=("patient", "caregiver"))
def get_module2_state():
    """Read or update Module 2 caregiver-managed state for the central patient."""
    if request.method == "PUT":
        if g.auth_role != "caregiver":
            return jsonify({"error": "Forbidden"}), 403
        data = request.get_json(silent=True) or {}
        patient_error = validate_patient_id(data)
        if patient_error:
            return jsonify({"error": patient_error}), 400

        module2_state = data.get("module2")
        if not isinstance(module2_state, dict):
            return jsonify({"error": "module2 must be an object"}), 400
        validation_error = validate_module2_state(module2_state)
        if validation_error:
            return jsonify({"error": validation_error}), 400

        patient_profile["module2"] = module2_state
        save_patient_profile()
        return jsonify({"module2": module2_state}), 200

    return jsonify({"module2": patient_profile.get("module2", {})}), 200


@app.route("/api/patient/module2/familiar-person", methods=["POST"])
@bearer_auth_required(roles=("caregiver",))
def register_familiar_person():
    """Store a caregiver-approved familiar-person photograph."""
    name = str(request.form.get("name", "")).strip()
    relationship = str(request.form.get("relationship", "")).strip()
    consent = request.form.get("consent", "").lower() == "true"
    photo = request.files.get("photo")
    if not name or not relationship or not consent or photo is None:
        return jsonify({"error": "Name, relationship, consent, and photo are required"}), 400
    if photo.mimetype not in ("image/jpeg", "image/png"):
        return jsonify({"error": "Only JPEG and PNG photographs are allowed"}), 400
    photo.stream.seek(0, os.SEEK_END)
    size = photo.stream.tell()
    photo.stream.seek(0)
    if size > 5 * 1024 * 1024:
        return jsonify({"error": "Photograph exceeds 5 MB"}), 400

    patient_id = str(patient_profile.get("patient_id", "patient"))
    upload_dir = os.path.join(PROJECT_ROOT, "uploads", patient_id)
    os.makedirs(upload_dir, exist_ok=True)
    person_id = uuid.uuid4().hex
    filename = f"{person_id}_{secure_filename(photo.filename or 'photo')}"
    photo.save(os.path.join(upload_dir, filename))

    person = {
        "id": person_id,
        "name": name,
        "relationship": relationship,
        "photoUri": f"/api/patient/module2/familiar-person/{person_id}/photo",
        "consentRecorded": True,
    }
    module2 = patient_profile.setdefault("module2", {})
    module2.setdefault("familiar_people", []).append(person)
    save_patient_profile()
    return jsonify({"person": person}), 201


@app.route("/api/patient/module2/familiar-person/<person_id>/photo", methods=["GET"])
@bearer_auth_required(roles=("patient", "caregiver"))
def familiar_person_photo(person_id):
    module2 = patient_profile.get("module2", {})
    person = next(
        (item for item in module2.get("familiar_people", []) if item.get("id") == person_id),
        None,
    )
    if not person:
        return jsonify({"error": "Familiar person not found"}), 404
    patient_id = str(patient_profile.get("patient_id", "patient"))
    upload_dir = os.path.join(PROJECT_ROOT, "uploads", patient_id)
    if not os.path.isdir(upload_dir):
        return jsonify({"error": "Photograph not found"}), 404
    filename = next(
        (
            item
            for item in os.listdir(upload_dir)
            if item.startswith(f"{person_id}_")
        ),
        None,
    )
    if filename is None:
        return jsonify({"error": "Photograph not found"}), 404
    return send_from_directory(upload_dir, filename)


@app.route("/api/caregiver/status", methods=["GET"])
@bearer_auth_required(roles=("caregiver",))
def get_caregiver_status():
    """Returns real-time dashboard data for the caregiver interface."""
    summary = escalation_manager.get_dashboard_summary()
    patient_id = patient_profile.get("patient_id", "PATIENT-84920")
    active_call = call_session_manager.get_active_session(patient_id=patient_id)
    summary["active_call_session"] = active_call.to_dict() if active_call else None
    summary["patient"] = {
        "name": patient_profile.get("name", "Lakshmi Narayanan"),
        "preferred_name": patient_profile.get("preferred_name", "Lakshmi"),
        "age": patient_profile.get("age", 72),
        "condition": patient_profile.get("condition", "Mild Dementia"),
        "room_number": patient_profile.get("room_number", "Anna Nagar, Chennai"),
        "primary_caregiver": patient_profile.get("family_and_contacts", {}).get("primary_caregiver", {}),
    }
    return jsonify(summary), 200


@app.route("/api/caregiver/acknowledge", methods=["POST"])
@bearer_auth_required(roles=("caregiver",))
def acknowledge_alert():
    """Allows caregiver to acknowledge an active alert."""
    data = request.get_json(silent=True) or {}
    alert_id = data.get("alert_id")
    if not alert_id:
        return jsonify({"error": "Missing alert_id"}), 400
    
    success = escalation_manager.acknowledge_alert(alert_id)
    return jsonify({"success": success, "alert_id": alert_id}), 200


@app.route("/api/health", methods=["GET"])
def health_check():
    """Basic health check endpoint."""
    return jsonify({
        "status": "healthy",
        "service": "SHECODES-Dementia-Companion-Backend",
        "version": "1.0.0",
        "gemini_active": gemini_client is not None,
    }), 200


# ==============================================================================
# WEBRTC CALL SIGNALING APIS (CAREGIVER <-> PATIENT LIVE SESSION)
# ==============================================================================

@app.route("/api/call/session", methods=["POST"])
def create_call_session():
    """Create or reset a WebRTC call session."""
    data = request.get_json(silent=True) or {}
    patient_id = data.get("patient_id", patient_profile.get("patient_id", "PATIENT-84920"))
    session_id = data.get("session_id")
    alert_id = data.get("alert_id")
    session = call_session_manager.create_session(patient_id=patient_id, session_id=session_id, alert_id=alert_id)
    return jsonify(session.to_dict()), 201


@app.route("/api/call/session/active", methods=["GET"])
def get_active_call_session():
    """Get currently active or waiting call session."""
    patient_id = request.args.get("patient_id", patient_profile.get("patient_id", "PATIENT-84920"))
    session = call_session_manager.get_active_session(patient_id=patient_id)
    if not session:
        return jsonify({"session": None}), 200
    return jsonify({"session": session.to_dict()}), 200


@app.route("/api/call/session/<session_id>", methods=["GET"])
def get_call_session(session_id):
    """Get current session state."""
    session = call_session_manager.get_session(session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404
    return jsonify(session.to_dict()), 200


@app.route("/api/call/session/<session_id>/join", methods=["POST"])
def join_call_session(session_id):
    """Caregiver or patient joins the call session."""
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Malformed JSON payload"}), 400
    role = data.get("role", "caregiver")
    success, err_msg, session = call_session_manager.join_session(session_id, role=role)
    if not success:
        status_code = 404 if err_msg == "Session not found" else 400
        return jsonify({"error": err_msg}), status_code
    return jsonify({"success": True, "session": session.to_dict()}), 200


@app.route("/api/call/session/<session_id>/offer", methods=["POST"])
def submit_call_offer(session_id):
    """Submit WebRTC SDP offer."""
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Malformed JSON payload"}), 400
    offer = data.get("offer")
    role = data.get("role", "caregiver")
    if not offer:
        return jsonify({"error": "Missing 'offer' in request body"}), 400
    success, err_msg, session = call_session_manager.set_offer(session_id, offer=offer, role=role)
    if not success:
        status_code = 404 if err_msg == "Session not found" else 400
        return jsonify({"error": err_msg}), status_code
    return jsonify({"success": True, "session": session.to_dict()}), 200


@app.route("/api/call/session/<session_id>/answer", methods=["POST"])
def submit_call_answer(session_id):
    """Submit WebRTC SDP answer."""
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Malformed JSON payload"}), 400
    answer = data.get("answer")
    role = data.get("role", "patient")
    if not answer:
        return jsonify({"error": "Missing 'answer' in request body"}), 400
    success, err_msg, session = call_session_manager.set_answer(session_id, answer=answer, role=role)
    if not success:
        status_code = 404 if err_msg == "Session not found" else 400
        return jsonify({"error": err_msg}), status_code
    return jsonify({"success": True, "session": session.to_dict()}), 200


@app.route("/api/call/session/<session_id>/ice", methods=["POST"])
def submit_call_ice(session_id):
    """Submit ICE candidate."""
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Malformed JSON payload"}), 400
    candidate = data.get("candidate")
    role = data.get("role")
    if not role:
        return jsonify({"error": "Missing 'role' (caregiver or patient)"}), 400
    if candidate is None:
        return jsonify({"error": "Missing 'candidate' object"}), 400
    success, err_msg, count = call_session_manager.add_ice_candidate(session_id, candidate=candidate, role=role)
    if not success:
        status_code = 404 if err_msg == "Session not found" else 400
        return jsonify({"error": err_msg}), status_code
    return jsonify({"success": True, "count": count}), 200


@app.route("/api/call/session/<session_id>/end", methods=["POST"])
def end_call_session(session_id):
    """End an active call session."""
    data = request.get_json(silent=True) or {}
    ended_by = data.get("role", "user")
    success, err_msg, session = call_session_manager.end_session(session_id, ended_by=ended_by)
    if not success:
        return jsonify({"error": err_msg}), 404
    return jsonify({"success": True, "session": session.to_dict()}), 200


# ==============================================================================
# STATIC FRONTEND SERVING (PERSON A & CAREGIVER DASHBOARD)
# ==============================================================================

FRONTEND_DIR = os.path.join(PROJECT_ROOT, "frontend")
CAREGIVER_DIR = os.path.join(PROJECT_ROOT, "caregiver")


@app.route("/")
def serve_index():
    """Serve Person A's Button Phone Simulator."""
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.route("/frontend/<path:filename>")
def serve_frontend_static(filename):
    return send_from_directory(FRONTEND_DIR, filename)


@app.route("/<path:filename>")
def serve_root_fallback(filename):
    """Fallback handler for root-relative static assets like style.css or script.js."""
    if os.path.exists(os.path.join(FRONTEND_DIR, filename)):
        return send_from_directory(FRONTEND_DIR, filename)
    elif os.path.exists(os.path.join(CAREGIVER_DIR, filename)):
        return send_from_directory(CAREGIVER_DIR, filename)
    return jsonify({"error": "File not found"}), 404


@app.route("/caregiver")
def serve_caregiver_index():
    """Serve Caregiver Monitoring Dashboard."""
    return send_from_directory(CAREGIVER_DIR, "caregiver.html")


@app.route("/caregiver/<path:filename>")
def serve_caregiver_static(filename):
    return send_from_directory(CAREGIVER_DIR, filename)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"Starting SHECODES Dementia Companion Backend on http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
    