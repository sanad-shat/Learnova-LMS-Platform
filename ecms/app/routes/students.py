import os
import uuid
from datetime import datetime, timezone

from PIL import Image, ImageDraw, ImageFont
from flask import (
    Blueprint,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename

from app import db, login_manager
from app.models import (
    Activity,
    Assignment,
    Certificate,
    Course,
    Enrollment,
    Exam,
    ExamQuestion,
    Grade,
    Notification,
    Quiz,
    QuizQuestion,
    Submission,
    Unit,
    User,
)
from app.services import (
    course_progress,
    final_grade,
    issue_certificate,
    notify_course_students,
)

try:
    from app.models import StudentActivity
except ImportError:
    StudentActivity = None

teachers_bp = Blueprint("teachers", __name__, url_prefix="/teacher")

if os.environ.get("VERCEL"):
    UPLOAD_FOLDER = "/tmp/uploads"
else:
    UPLOAD_FOLDER = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
    )

ALLOWED_EXTENSIONS = {
    "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "txt", "jpg", "jpeg", "png", "zip"
}
try:
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
except Exception:
    pass


def allowed_file(filename):
    if not filename:
        return False
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _parse_datetime(value, label):
    if not value:
        raise ValueError(f"{label} is required.")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {label.lower()}.") from exc


def _question_numbers(form):
    numbers = []
    for key in form.keys():
        if key.startswith("question_"):
            suffix = key.removeprefix("question_")
            if suffix.isdigit():
                numbers.append(int(suffix))
    return sorted(set(numbers))


def _question_payload(form, number):
    text = (form.get(f"question_{number}") or "").strip()
    question_type = (form.get(f"type_{number}") or "short_answer").strip()
    options = (form.get(f"options_{number}") or "").strip()
    answer = (form.get(f"answer_{number}") or "").strip()

    try:
        score = float(form.get(f"score_{number}") or 1)
    except ValueError as exc:
        raise ValueError(f"Question {number} has an invalid score.") from exc

    if not text:
        raise ValueError(f"Question {number} text is required.")
    if score <= 0:
        raise ValueError(f"Question {number} score must be greater than zero.")

    allowed_types = {"mcq", "true_false", "boolean", "short_answer", "essay"}
    if question_type not in allowed_types:
        raise ValueError(f"Question {number} has an unsupported type.")

    if question_type == "mcq":
        opt_a = (form.get(f"opt_a_{number}") or "").strip()
        opt_b = (form.get(f"opt_b_{number}") or "").strip()
        opt_c = (form.get(f"opt_c_{number}") or "").strip()
        opt_d = (form.get(f"opt_d_{number}") or "").strip()

        direct_choices = [c for c in [opt_a, opt_b, opt_c, opt_d] if c]
        if direct_choices:
            choices = direct_choices
            options = ",".join(choices)
            selected_radio = form.get(f"mcq_radio_{number}")
            radio_map = {"a": opt_a, "b": opt_b, "c": opt_c, "d
