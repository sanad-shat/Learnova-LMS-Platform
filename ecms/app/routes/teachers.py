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
            radio_map = {"a": opt_a, "b": opt_b, "c": opt_c, "d": opt_d}
            if selected_radio and radio_map.get(selected_radio):
                answer = radio_map.get(selected_radio)
            elif not answer and choices:
                answer = choices[0]
        else:
            choices = [item.strip() for item in options.split(",") if item.strip()]

        if len(choices) < 2:
            raise ValueError(f"Question {number} needs at least two choices.")
        if not answer:
            answer = choices[0]
        options = ",".join(choices)

    elif question_type in {"true_false", "boolean"}:
        question_type = "true_false"
        options = "True,False"
        normalized = answer.lower()
        if normalized not in {"true", "false"}:
            answer = "True"
        else:
            answer = "True" if normalized == "true" else "False"
    elif question_type == "short_answer" and not answer:
        raise ValueError(f"Question {number} needs a correct answer.")
    elif question_type == "essay":
        answer = answer or "Manual grading required"
        options = ""

    return {
        "question_text": text,
        "question_type": question_type,
        "options": options,
        "answer": answer,
        "score": score,
    }


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


def _teacher_nav_context(teacher):
    try:
        ungraded = (
            Submission.query.join(Assignment)
            .join(Course)
            .filter(Course.teacher_id == teacher.id, Submission.grade.is_(None))
            .count()
        )
        unread = Notification.query.filter_by(
            user_id=teacher.id, is_read=False
        ).count()
        return {"nav_ungraded": ungraded, "nav_notifications": unread}
    except Exception:
        return {"nav_ungraded": 0, "nav_notifications": 0}


# ------------------------- Authentication -------------------------
@teachers_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated and getattr(current_user, "role", "").lower() == "teacher":
        return redirect(url_for("teachers.dashboard", teacher_id=current_user.id))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if (email in ["instructor@learnova.edu", "demo_instructor", "teacher@learnova.edu", "demo@learnova.edu"]) and password == "demo123":
            try:
                db.session.rollback()
                demo_teacher = User.query.filter(User.role.ilike("teacher")).first()
                if demo_teacher:
                    session["is_demo"] = True
                    login_user(demo_teacher)

                    try:
                        db.session.add(
                            Notification(
                                user_id=demo_teacher.id,
                                title="System Login",
                                message=f"Logged in successfully via Demo Account on {datetime.now().strftime('%d %b %Y, %I:%M %p')}.",
                                link=f"/teacher/{demo_teacher.id}/dashboard",
                                is_read=False,
                                created_at=datetime.now(timezone.utc),
                            )
                        )
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                    flash("Signed in successfully with Demo Instructor Account.", "success")
                    return redirect(url_for("teachers.dashboard", teacher_id=demo_teacher.id))
            except Exception:
                db.session.rollback()

        session.pop("is_demo", None)
        try:
            user = User.query.filter((User.email == email) | (User.username == email)).first()
            is_valid = False
            if user:
                if hasattr(user, "check_password"):
                    is_valid = user.check_password(password)
                else:
                    is_valid = (user.password == password)

            if user and is_valid and getattr(user, "role", "").lower() == "teacher":
                login_user(user)

                try:
                    db.session.add(
                        Notification(
                            user_id=user.id,
                            title="System Login",
                            message=f"Logged in successfully on {datetime.now().strftime('%d %b %Y, %I:%M %p')}.",
                            link=f"/teacher/{user.id}/dashboard",
                            is_read=False,
                            created_at=datetime.now(timezone.utc),
                        )
                    )
                    db.session.commit()
                except Exception:
                    db.session.rollback()

                return redirect(url_for("teachers.dashboard", teacher_id=user.id))
        except Exception:
            db.session.rollback()

        flash("Invalid credentials or not authorized as an instructor.", "danger")
    return render_template("teacher/login.html")


@teachers_bp.route("/demo-login", methods=["POST"])
def demo_login():
    try:
        db.session.rollback()
        demo_teacher = (
            User.query.filter(
                User.role.ilike("teacher"),
                User.email.in_([
                    "instructor@learnova.edu",
                    "teacher@learnova.edu",
                    "demo@learnova.edu",
                ]),
            ).first()
            or User.query.filter(User.role.ilike("teacher")).first()
        )

        if not demo_teacher:
            flash("No demo instructor account is available right now.", "danger")
            return redirect(url_for("teachers.login"))

        session["is_demo"] = True
        login_user(demo_teacher)

        try:
            db.session.add(
                Notification(
                    user_id=demo_teacher.id,
                    title="Demo Studio Login",
                    message=f"Signed in via Demo Instructor Access on {datetime.now().strftime('%d %b %Y, %I:%M %p')}.",
                    link=f"/teacher/{demo_teacher.id}/dashboard",
                    is_read=False,
                    created_at=datetime.now(timezone.utc),
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        flash("Signed in successfully with Demo Instructor Account.", "success")
        return redirect(url_for("teachers.dashboard", teacher_id=demo_teacher.id))
    except Exception:
        db.session.rollback()
        flash("Could not sign in with the demo instructor account.", "danger")
        return redirect(url_for("teachers.login"))


@teachers_bp.route("/logout")
@login_required
def logout():
    session.pop("is_demo", None)
    logout_user()
    return redirect(url_for("teachers.login"))


# ------------------------- Dashboard -------------------------
@teachers_bp.route("/<int:teacher_id>/dashboard")
@login_required
def dashboard(teacher_id):
    teacher = User.query.get_or_404(teacher_id)
    if current_user.id != teacher.id or current_user.role != "teacher":
        flash("Access denied.", "danger")
        return redirect(url_for("teachers.login"))

    courses = Course.query.filter_by(teacher_id=teacher.id).all()
    student_ids = {e.student_id for c in courses for e in getattr(c, "enrollments", [])}
    assignment_count = sum(len(getattr(c, "assignments", [])) for c in courses)
    quiz_count = sum(len(getattr(c, "quizzes", [])) for c in courses)
    ungraded = (
        Submission.query.join(Assignment)
        .join(Course)
        .filter(Course.teacher_id == teacher.id, Submission.grade.is_(None))
        .count()
    )
    upcoming = sorted(
        [a for c in courses for a in getattr(c, "assignments", []) if a.due_date and a.due_date >= datetime.now()],
        key=lambda a: a.due_date,
    )[:5]
    stats = {
        "courses": len(courses),
        "students": len(student_ids),
        "assignments": assignment_count,
        "quizzes": quiz_count,
        "ungraded": ungraded,
    }
    return render_template(
        "teacher/dashboard.html",
        teacher=teacher,
        courses=courses,
        stats=stats,
        upcoming=upcoming,
        **_teacher_nav_context(teacher),
    )


# ------------------------- Courses List -------------------------
@teachers_bp.route("/<int:teacher_id>/courses")
@login_required
def courses(teacher_id):
    teacher = User.query.get_or_404(teacher_id)
    if current_user.id != teacher.id or current_user.role != "teacher":
        flash("Access denied.", "danger")
        return redirect(url_for("teachers.login"))
    courses = Course.query.filter_by(teacher_id=teacher.id).all()
    student_ids = {e.student_id for c in courses for e in c.enrollments}
    stats = {
        "students": len(student_ids),
        "assignments": sum(len(c.assignments) for c in courses),
        "quizzes": sum(len(c.quizzes) for c in courses),
    }
    return render_template(
        "teacher/courses.html",
        teacher=teacher,
        courses=courses,
        stats=stats,
        **_teacher_nav_context(teacher),
    )


# ------------------------- Students List -------------------------
@teachers_bp.route("/<int:teacher_id>/students")
@login_required
def students(teacher_id):
    teacher = User.query.get_or_404(teacher_id)
    enrolled_students = set()
    for course in teacher.courses:
        for enrollment in course.enrollments:
            enrolled_students.add(enrollment.student)

    return render_template(
        "teacher/students.html",
        teacher=teacher,
        students=list(enrolled_students),
        **_teacher_nav_context(teacher),
    )


# ------------------------- Assignments List -------------------------
@teachers_bp.route("/<int:teacher_id>/assignments")
@login_required
def assignments(teacher_id):
    teacher = User.query.get_or_404(teacher_id)
    items = (
        Assignment.query.join(Course)
        .filter(Course.teacher_id == teacher.id)
        .all()
    )
    return render_template(
        "teacher/assignments.html",
        teacher=teacher,
        assignments=items,
        **_teacher_nav_context(teacher),
    )


# ------------------------- View Course -------------------------
@teachers_bp.route("/<int:teacher_id>/courses/<int:course_id>")
@login_required
def view_course(teacher_id, course_id):
    teacher = User.query.get_or_404(teacher_id)
    course = Course.query.options(
        joinedload(Course.units),
        joinedload(Course.assignments),
        joinedload(Course.quizzes).joinedload(Quiz.questions),
        joinedload(Course.exams).joinedload(Exam.questions),
        joinedload(Course.enrollments).joinedload(Enrollment.student),
    ).get_or_404(course_id)

    return render_template(
        "teacher/view_course.html",
        teacher=teacher,
        course=course,
        units=course.units,
        assignments=course.assignments,
        quizzes=course.quizzes,
        exams=course.exams,
        students=[enrollment.student for enrollment in course.enrollments],
    )


# ------------------------- Add Unit -------------------------
@teachers_bp.route("/<int:teacher_id>/courses/<int:course_id>/add_unit", methods=["GET", "POST"])
@login_required
def add_unit(teacher_id, course_id):
    teacher = User.query.get_or_404(teacher_id)
    course = Course.query.get_or_404(course_id)

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        file = request.files.get("file")

        if not title:
            flash("Unit title is required.", "danger")
            return render_template("teacher/add_unit.html", teacher=teacher, course=course, course_id=course_id)

        filename = None
        file_bytes = None
        file_mimetype = None

        if file and file.filename and file.filename.strip() != "":
            if allowed_file(file.filename):
                try:
                    original = secure_filename(file.filename)
                    filename = original
                    file_mimetype = file.content_type
                    file_bytes = file.read()

                    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
                    local_stored_name = f"{uuid.uuid4().hex}_{original}"
                    with open(os.path.join(UPLOAD_FOLDER, local_stored_name), "wb") as f:
                        f.write(file_bytes)
                except Exception:
                    pass

        try:
            unit = Unit(
                title=title,
                file_path=filename,
                file_data=file_bytes,
                file_mimetype=file_mimetype,
                course_id=course_id,
            )
            db.session.add(unit)
            db.session.commit()
            flash("Unit added successfully.", "success")

            try:
                notify_course_students(
                    course,
                    "New learning unit",
                    f"A new unit “{title}” was added to {course.name}.",
                    f"/student/courses/{course.id}",
                )
                db.session.commit()
            except Exception:
                db.session.rollback()

            return redirect(url_for("teachers.view_course", teacher_id=teacher_id, course_id=course_id))

        except Exception as exc:
            db.session.rollback()
            flash(f"Could not add unit: {exc}", "danger")
            return render_template("teacher/add_unit.html", teacher=teacher, course=course, course_id=course_id)

    return render_template("teacher/add_unit.html", teacher=teacher, course=course, course_id=course_id)


# ------------------------- Add Assignment -------------------------
@teachers_bp.route("/<int:teacher_id>/courses/<int:course_id>/add_assignment", methods=["GET", "POST"])
@login_required
def add_assignment(teacher_id, course_id):
    teacher = User.query.get_or_404(teacher_id)
    course = Course.query.get_or_404(course_id)

    if current_user.id != teacher.id and current_user.role.lower() != "admin":
        flash("Access denied.", "danger")
        return redirect(url_for("teachers.dashboard", teacher_id=current_user.id))

    if course.teacher_id != teacher.id and current_user.role.lower() != "admin":
        flash("You do not have permission to modify this course.", "danger")
        return redirect(url_for("teachers.courses", teacher_id=teacher.id))

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip()
        assignment_type = (request.form.get("assignment_type") or "homework").strip()

        if assignment_type not in {"homework", "project"}:
            flash("Please use the Quiz Builder to create quizzes.", "warning")
            return redirect(url_for("teachers.add_quiz", teacher_id=teacher.id, course_id=course.id))

        if not title:
            flash("Assignment title is required.", "danger")
            return render_template("teacher/add_assignment.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

        try:
            start_date = _parse_datetime(request.form.get("start_date"), "Start date")
            due_date = _parse_datetime(request.form.get("due_date"), "Due date")
            if due_date <= start_date:
                raise ValueError("Due date must be after the start date.")
        except ValueError as exc:
            flash(str(exc), "danger")
            return render_template("teacher/add_assignment.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

        assignment_file = request.files.get("assignment_file")
        if assignment_file and assignment_file.filename and not allowed_file(assignment_file.filename):
            flash("Unsupported assignment file type.", "danger")
            return render_template("teacher/add_assignment.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

        try:
            assignment = Assignment(
                title=title,
                description=description,
                assignment_type=assignment_type,
                start_date=start_date,
                due_date=due_date,
                course_id=course.id,
            )
            db.session.add(assignment)
            db.session.flush()

            if assignment_file and assignment_file.filename:
                original_name = secure_filename(assignment_file.filename)
                stored_name = f"assignment_{assignment.id}_{uuid.uuid4().hex}_{original_name}"
                os.makedirs(UPLOAD_FOLDER, exist_ok=True)
                assignment_file.save(os.path.join(UPLOAD_FOLDER, stored_name))

            db.session.commit()
            flash("Assignment created successfully.", "success")

            try:
                notify_course_students(
                    course,
                    "New assignment",
                    f"‘{title}’ was added to {course.name}. Due: {due_date:%d %b %Y %H:%M}.",
                    f"/student/courses/{course.id}",
                )
                db.session.commit()
            except Exception:
                db.session.rollback()

            return redirect(url_for("teachers.view_course", teacher_id=teacher.id, course_id=course.id))
        except Exception as exc:
            db.session.rollback()
            flash(f"Could not create assignment: {exc}", "danger")
            return render_template("teacher/add_assignment.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

    return render_template("teacher/add_assignment.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))


@teachers_bp.route("/assignments/<int:assignment_id>/attachment")
@login_required
def assignment_attachment(assignment_id):
    assignment = Assignment.query.get_or_404(assignment_id)
    course = assignment.course

    is_teacher_owner = (current_user.role.lower() == "teacher" and course.teacher_id == current_user.id)
    is_enrolled_student = (
        current_user.role.lower() == "student"
        and Enrollment.query.filter_by(student_id=current_user.id, course_id=course.id).first() is not None
    )
    is_admin = current_user.role.lower() == "admin"

    if not (is_teacher_owner or is_enrolled_student or is_admin):
        flash("Access denied.", "danger")
        return redirect(url_for("teachers.login"))

    prefix = f"assignment_{assignment.id}_"
    matches = []
    if os.path.exists(UPLOAD_FOLDER):
        matches = sorted(filename for filename in os.listdir(UPLOAD_FOLDER) if filename.startswith(prefix))

    if not matches:
        flash("No attachment was uploaded for this assignment.", "warning")
        if current_user.role.lower() == "teacher":
            return redirect(url_for("teachers.view_course", teacher_id=current_user.id, course_id=course.id))
        return redirect(url_for("students.view_course", course_id=course.id))

    return send_from_directory(UPLOAD_FOLDER, matches[-1], as_attachment=True, download_name=matches[-1].split("_", 3)[-1])


# ------------------------- Add Quiz -------------------------
@teachers_bp.route("/<int:teacher_id>/courses/<int:course_id>/add_quiz", methods=["GET", "POST"])
@login_required
def add_quiz(teacher_id, course_id):
    teacher = User.query.get_or_404(teacher_id)
    course = Course.query.get_or_404(course_id)

    if current_user.id != teacher.id and current_user.role.lower() != "admin":
        flash("Access denied.", "danger")
        return redirect(url_for("teachers.dashboard", teacher_id=current_user.id))

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip()
        if not title:
            flash("Quiz title is required.", "danger")
            return render_template("teacher/add_quiz.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

        try:
            start_date = _parse_datetime(request.form.get("start_date"), "Start date")
            end_date = _parse_datetime(request.form.get("end_date"), "End date")
            if end_date <= start_date:
                raise ValueError("End date must be after the start date.")
            numbers = _question_numbers(request.form)
            if not numbers:
                raise ValueError("Add at least one quiz question.")
            questions = [_question_payload(request.form, number) for number in numbers]
        except ValueError as exc:
            flash(str(exc), "danger")
            return render_template("teacher/add_quiz.html", teacher=teacher, course=course, **_teacher_nav_context(teacher))

        try:
            assignment = Assignment(
                title=title,
                description=description,
                assignment_type="quiz",
                start_date=start_date,
                due_date=end_date,
                course_id=course.id,
            )
            db.session.add(assignment
